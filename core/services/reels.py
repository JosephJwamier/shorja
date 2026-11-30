"""Permanent reel deletion, shared by the owner's delete button and account
deletion so both leave the bucket and the moderation trail the same way."""
import logging

from django.db import transaction

from .. import aws_utils

logger = logging.getLogger(__name__)


def _purge_objects(reel_id, keys):
    for key in keys:
        if not key:
            continue
        try:
            aws_utils.delete_object(key)
        except Exception:
            # The row is already gone; a failed delete leaves an unreachable
            # object, not a broken reel. Logged for the bucket audit.
            logger.exception('Failed to delete storage object %s for reel %s', key, reel_id)


def delete_reel_for_good(reel):
    """The row and its video/thumbnail objects. A reel someone reported keeps a
    tombstone row (status='deleted', keys blanked) because Report.reported_reel
    is CASCADE: dropping it would erase the evidence against the store.

    The objects go after the commit: storage is not transactional, and an
    orphaned object is recoverable garbage while a live row pointing at
    deleted media is a broken reel."""
    reel_id = reel.id
    keys = (reel.video_key, reel.thumbnail_key)
    if reel.reports.exists():
        reel.status = 'deleted'
        reel.video_key = ''
        reel.thumbnail_key = ''
        reel.save(update_fields=['status', 'video_key', 'thumbnail_key'])
    else:
        reel.delete()
    transaction.on_commit(lambda: _purge_objects(reel_id, keys))


def delete_user_reels(user):
    """Every reel of every store the user owns, on account deletion. The
    account is gone; its face and voice should not keep playing in the feed."""
    from ..models import Reel
    for reel in Reel.objects.filter(store__user=user).exclude(status='deleted'):
        delete_reel_for_good(reel)
