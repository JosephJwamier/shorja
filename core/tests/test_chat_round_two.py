"""Chat, second round: presence that counts sockets and expires, one push per
chat that is not saved to the notifications list, offers that answer live,
expire, and can be countered, delete for everyone, edits told live, replies,
the first line kept, the buyer's own messages kept, a faster inbox, «آخر
ظهور», and the socket token in a header."""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Category, Chat, Item, Message, Notification, User

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


def make_user(name):
    return User.objects.create_user(username=name, password='pass12345')


def api(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


@pytest.fixture
def seller():
    return make_user('c2_seller')


@pytest.fixture
def buyer():
    return make_user('c2_buyer')


@pytest.fixture
def item(seller):
    cat = Category.objects.create(name='c', slug='c')
    return Item.objects.create(owner=seller, title='قميص', description='d', category=cat,
                               condition='new', quantity=5, status='active')


@pytest.fixture
def chat(item, buyer, seller):
    return Chat.objects.create(item=item, buyer=buyer, seller=seller)


def offer(buyer, chat, amount='20000'):
    r = api(buyer).post(f'/api/chats/{chat.id}/send_offer/', {'offer_amount': amount, 'quantity': 1},
                        format='json')
    assert r.status_code == 201, r.data
    return Message.objects.get(id=r.data['data']['id'])


# ---- presence ---------------------------------------------------------------

def test_two_sockets_one_leaves_still_present():
    from core.chat_utils import is_present, presence_join, presence_leave
    presence_join(1, 7)
    presence_join(1, 7)
    presence_leave(1, 7)
    assert is_present(1, 7)
    presence_leave(1, 7)
    assert not is_present(1, 7)


def test_the_heartbeat_brings_back_an_expired_presence():
    from core.chat_utils import _presence_key, is_present, presence_join, presence_renew
    presence_join(2, 7)
    cache.delete(_presence_key(2, 7))  # as if the TTL ran out
    assert not is_present(2, 7)
    presence_renew(2, 7)
    assert is_present(2, 7)


def test_presence_expires_without_a_heartbeat():
    from core import chat_utils
    assert chat_utils.PRESENCE_TTL <= 120


# ---- the push ---------------------------------------------------------------

def test_a_message_is_pushed_once_per_chat_and_not_saved(chat, buyer, seller):
    from core.notifications import notify_new_message
    Message.objects.create(chat=chat, sender=buyer, content='أول')
    m = Message.objects.create(chat=chat, sender=buyer, content='ثاني')
    with patch('core.notifications.notify_push') as push:
        notify_new_message(m)
    args, kwargs = push.call_args
    assert args[0] == seller
    assert kwargs['save'] is False and kwargs['group'] == f'chat-{chat.id}'
    assert args[2].startswith('2 رسائل جديدة')
    assert not Notification.objects.filter(notification_type='new_message').exists()


def test_a_picture_reads_as_a_picture():
    from core.chat_utils import preview_text
    m = Message(content='', message_type='image', attachment='chat_attachments/x.jpg')
    assert preview_text(m) == '📷 صورة'


def test_no_push_for_a_picture_the_other_side_is_watching(chat, buyer, seller):
    from core.chat_utils import presence_join
    presence_join(chat.id, seller.id)
    with patch('core.notifications.notify_push') as push:
        r = api(buyer).post(f'/api/chats/{chat.id}/send_message/', {'content': 'مرحبا'}, format='json')
    assert r.status_code == 201
    push.assert_not_called()


# ---- offers -----------------------------------------------------------------

def test_offer_texts_read_like_money_and_arabic(chat, buyer, seller):
    m = offer(buyer, chat)
    assert m.content.startswith('عرض سعر: 20,000 د.ع')
    api(seller).post(f'/api/messages/{m.id}/reject_offer/')
    note = Message.objects.filter(chat=chat, message_type='system').last()
    assert note.content == 'رُفض العرض 20,000 د.ع'


def test_an_answer_is_told_to_the_open_screen(chat, buyer, seller):
    m = offer(buyer, chat)
    with patch('core.consumers.broadcast_offer_update') as told:
        api(seller).post(f'/api/messages/{m.id}/accept_offer/')
    assert told.call_args.args[0].id == m.id
    assert told.call_args.args[0].offer_status == 'accepted'


def test_an_old_pending_offer_cannot_be_accepted(chat, buyer, seller, settings):
    m = offer(buyer, chat)
    Message.objects.filter(id=m.id).update(
        created_at=timezone.now() - timedelta(hours=settings.OFFER_VALID_HOURS + 1))
    r = api(seller).post(f'/api/messages/{m.id}/accept_offer/')
    assert r.status_code == 400 and 'انتهت مدة' in r.data['message']
    assert Message.objects.get(id=m.id).offer_status == 'expired'


def test_no_accepting_an_offer_for_an_item_gone_from_sale(chat, buyer, seller, item):
    m = offer(buyer, chat)
    Item.objects.filter(id=item.id).update(status='archived')
    r = api(seller).post(f'/api/messages/{m.id}/accept_offer/')
    assert r.status_code == 400
    assert Message.objects.get(id=m.id).offer_status == 'pending'


def test_the_buyer_cannot_answer_their_own_offer(chat, buyer):
    m = offer(buyer, chat)
    assert api(buyer).post(f'/api/messages/{m.id}/accept_offer/').status_code == 403


def test_offers_carry_their_clock(chat, buyer):
    offer(buyer, chat)
    row = api(buyer).get(f'/api/chats/{chat.id}/').data['messages'][-1]
    assert row['offer_expires_at'] is not None


# ---- counter-offers ---------------------------------------------------------

def test_the_seller_counters_and_the_buyer_accepts(chat, buyer, seller):
    m = offer(buyer, chat, '20000')
    r = api(seller).post(f'/api/messages/{m.id}/counter_offer/', {'offer_amount': '23000'}, format='json')
    assert r.status_code == 201, r.data
    counter = Message.objects.get(id=r.data['data']['id'])
    assert counter.message_type == 'counter_offer' and counter.offer_status == 'pending'
    assert counter.reply_to_id == m.id
    assert Message.objects.get(id=m.id).offer_status == 'countered'

    # The seller does not answer their own counter-offer; the buyer does.
    assert api(seller).post(f'/api/messages/{counter.id}/accept_offer/').status_code == 403
    r = api(buyer).post(f'/api/messages/{counter.id}/accept_offer/')
    assert r.status_code == 200
    assert Message.objects.get(id=counter.id).offer_status == 'accepted'


def test_a_counter_offer_must_be_higher(chat, buyer, seller):
    m = offer(buyer, chat, '20000')
    r = api(seller).post(f'/api/messages/{m.id}/counter_offer/', {'offer_amount': '19000'}, format='json')
    assert r.status_code == 400


def test_only_the_seller_counters(chat, buyer):
    m = offer(buyer, chat)
    r = api(buyer).post(f'/api/messages/{m.id}/counter_offer/', {'offer_amount': '30000'}, format='json')
    assert r.status_code == 403


# ---- delete for everyone / edit ---------------------------------------------

def test_delete_for_everyone(chat, buyer, seller):
    m = Message.objects.create(chat=chat, sender=buyer, content='سر')
    with patch('core.consumers.broadcast_chat_event') as told:
        r = api(buyer).delete(f'/api/messages/{m.id}/?for=everyone')
    assert r.status_code == 200
    m.refresh_from_db()
    assert m.is_deleted_for_everyone and m.content == ''
    assert told.call_args.args[1] == {'type': 'message_deleted', 'message_id': m.id}
    row = api(seller).get(f'/api/chats/{chat.id}/').data['messages'][-1]
    assert row['is_deleted_for_everyone'] is True and row['content'] == ''


def test_delete_for_everyone_only_for_a_while(chat, buyer, settings):
    m = Message.objects.create(chat=chat, sender=buyer, content='قديم')
    Message.objects.filter(id=m.id).update(
        created_at=timezone.now() - timedelta(minutes=settings.CHAT_DELETE_FOR_EVERYONE_MINUTES + 1))
    assert api(buyer).delete(f'/api/messages/{m.id}/?for=everyone').status_code == 400


def test_an_offer_is_not_deleted_for_everyone(chat, buyer):
    m = offer(buyer, chat)
    assert api(buyer).delete(f'/api/messages/{m.id}/?for=everyone').status_code == 400


def test_an_edit_is_told_live(chat, buyer):
    m = Message.objects.create(chat=chat, sender=buyer, content='قبل')
    with patch('core.consumers.broadcast_chat_event') as told:
        r = api(buyer).patch(f'/api/messages/{m.id}/', {'content': 'بعد'}, format='json')
    assert r.status_code == 200
    payload = told.call_args.args[1]
    assert payload['type'] == 'message_edited' and payload['content'] == 'بعد'


# ---- replies ----------------------------------------------------------------

def test_a_reply_quotes_its_message(chat, buyer, seller):
    q = Message.objects.create(chat=chat, sender=buyer, content='هل متوفر؟')
    r = api(seller).post(f'/api/chats/{chat.id}/send_message/',
                         {'content': 'نعم', 'reply_to': q.id}, format='json')
    assert r.status_code == 201
    quoted = r.data['data']['reply_to']
    assert quoted['id'] == q.id and quoted['content'] == 'هل متوفر؟'


def test_a_message_of_another_chat_cannot_be_quoted(chat, buyer, seller, item):
    other = Chat.objects.create(item=item, buyer=make_user('c2_other'), seller=seller)
    elsewhere = Message.objects.create(chat=other, sender=seller, content='خاص')
    r = api(buyer).post(f'/api/chats/{chat.id}/send_message/',
                        {'content': 'x', 'reply_to': elsewhere.id}, format='json')
    assert r.status_code == 201 and r.data['data']['reply_to'] is None


def test_the_socket_payload_carries_reply_and_client_id(chat, buyer):
    from core.consumers import chat_message_event
    q = Message.objects.create(chat=chat, sender=buyer, content='سؤال')
    m = Message.objects.create(chat=chat, sender=buyer, content='تكملة', reply_to=q)
    event = chat_message_event(m, client_id='c-1')
    assert event['client_id'] == 'c-1' and event['reply_to']['id'] == q.id


# ---- opening a chat, the thread, the inbox ----------------------------------

def test_the_first_line_is_sent_even_when_the_chat_exists(chat, buyer, item):
    r = api(buyer).post('/api/chats/create_or_get/',
                        {'item_id': item.id, 'initial_message': 'ما زال متوفراً؟'}, format='json')
    assert r.status_code == 200
    assert Message.objects.filter(chat=chat, content='ما زال متوفراً؟').exists()


def test_the_first_line_has_the_same_limit(item, buyer):
    r = api(buyer).post('/api/chats/create_or_get/',
                        {'item_id': item.id, 'initial_message': 'x' * 5000}, format='json')
    assert r.status_code == 400


def test_the_sellers_flag_does_not_hide_the_buyers_own_message(chat, buyer):
    mine = Message.objects.create(chat=chat, sender=buyer, content='لي', is_deleted_by_receiver=True)
    ids = [m['id'] for m in api(buyer).get(f'/api/chats/{chat.id}/').data['messages']]
    assert mine.id in ids


def test_the_inbox_row(chat, buyer, seller):
    offer(buyer, chat, '5000')
    Message.objects.create(chat=chat, sender=buyer, content='مرحبا')
    row = api(seller).get('/api/chats/').data['results'][0]
    assert row['unread_count'] == 2
    assert row['latest_message']['content'] == 'مرحبا'


def test_the_inbox_costs_a_fixed_number_of_queries(seller, item, django_assert_max_num_queries):
    for i in range(6):
        b = make_user(f'c2_b{i}')
        c = Chat.objects.create(item=item, buyer=b, seller=seller)
        Message.objects.create(chat=c, sender=b, content=f'رسالة {i}')
    client = api(seller)
    client.get('/api/chats/')  # warm whatever is cached per process
    with django_assert_max_num_queries(40):
        rows = client.get('/api/chats/').data['results']
    assert len(rows) == 6 and all(r['latest_message'] for r in rows)


def test_last_seen_is_shown(chat, buyer, seller):
    User.objects.filter(id=seller.id).update(last_seen_at=timezone.now())
    assert api(buyer).get(f'/api/chats/{chat.id}/').data['other_user_last_seen'] is not None


# ---- the socket token in a header -------------------------------------------

@pytest.mark.django_db(transaction=True)
def test_the_socket_takes_the_token_from_the_header():
    # transaction=True: the middleware reads the user from another thread.
    buyer = make_user('c2_socket')
    from asgiref.sync import async_to_sync
    from rest_framework_simplejwt.tokens import AccessToken
    from core.channels_auth import JWTAuthMiddleware
    seen = {}

    async def inner(scope, receive, send):
        seen['user'] = scope.get('user')

    token = str(AccessToken.for_user(buyer))
    scope = {'type': 'websocket', 'query_string': b'',
             'headers': [(b'authorization', f'Bearer {token}'.encode())]}
    async_to_sync(JWTAuthMiddleware(inner))(scope, None, None)
    assert seen['user'] == buyer
