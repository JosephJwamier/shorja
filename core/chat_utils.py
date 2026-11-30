"""Small shared pieces of the chat: what a quoted reply shows, when an offer
stops counting, what a message reads as in a push or the inbox, and who is
in a chat right now.

Kept apart from consumers.py and views.py so both, and the serializers,
use the very same rules."""
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from .money_text import iqd

DELETED_TEXT = 'حُذفت هذه الرسالة'


def reply_preview(message):
    """The quoted message above a reply, or None."""
    quoted = getattr(message, 'reply_to', None)
    if quoted is None:
        return None
    gone = quoted.is_deleted_for_everyone
    return {
        'id': quoted.id,
        'sender_id': quoted.sender_id,
        'sender_name': quoted.sender.username if quoted.sender else 'System',
        'content': '' if gone else (quoted.content or '')[:200],
        'type': quoted.message_type,
        'has_image': bool(quoted.attachment) and not gone,
        'is_deleted': gone,
    }


def offer_expires_at(message):
    """When an offer stops counting: a pending one OFFER_VALID_HOURS after
    it was made, an accepted one that long after it was accepted (the same
    clock the reservation uses). None for anything else."""
    if message.message_type not in ('offer', 'counter_offer'):
        return None
    if message.offer_status == 'pending':
        start = message.created_at
    elif message.offer_status == 'accepted':
        start = message.offer_accepted_at or message.created_at
    else:
        return None
    return start + timedelta(hours=settings.OFFER_VALID_HOURS)


def offer_has_expired(message, now=None):
    expires = offer_expires_at(message)
    return expires is not None and (now or timezone.now()) > expires


def preview_text(message):
    """What a message reads as in a push or the inbox row."""
    if message.is_deleted_for_everyone:
        return DELETED_TEXT
    if message.message_type in ('offer', 'counter_offer') and message.offer_amount is not None:
        label = 'عرض مضاد' if message.message_type == 'counter_offer' else 'عرض سعر'
        return f'{label}: {iqd(message.offer_amount)}'
    if message.attachment and not (message.content or '').strip():
        return '📷 صورة'
    if message.attachment:
        return f'📷 {message.content}'
    return message.content or ''


# ---- who is in a chat right now ---------------------------------------------
#
# A count of open sockets per person per chat, not a flag: a second phone, or
# a reconnect that opens before the old socket closes, used to be wiped out
# by the other socket's disconnect. The count expires on its own unless the
# app's heartbeat renews it, so a phone killed mid-chat stops counting as
# present within PRESENCE_TTL instead of silencing pushes for ten minutes.

PRESENCE_TTL = 90  # seconds; the app pings every 30


def _presence_key(chat_id, user_id):
    return f'chat_presence:{chat_id}:{user_id}'


def presence_join(chat_id, user_id):
    key = _presence_key(chat_id, user_id)
    cache.add(key, 0, PRESENCE_TTL)
    try:
        cache.incr(key)
    except ValueError:  # expired between the two calls
        cache.set(key, 1, PRESENCE_TTL)
    cache.touch(key, PRESENCE_TTL)


def presence_leave(chat_id, user_id):
    key = _presence_key(chat_id, user_id)
    try:
        left = cache.decr(key)
    except ValueError:
        return
    if left <= 0:
        cache.delete(key)


def presence_renew(chat_id, user_id):
    """The app's heartbeat: still here. A count that expired meanwhile
    (a long stall) is set back to one."""
    key = _presence_key(chat_id, user_id)
    if not cache.touch(key, PRESENCE_TTL):
        cache.set(key, 1, PRESENCE_TTL)


def is_present(chat_id, user_id):
    try:
        return int(cache.get(_presence_key(chat_id, user_id)) or 0) > 0
    except (TypeError, ValueError):
        return False
