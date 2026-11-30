"""
Content and account moderation actions (Phase 6).

Suspension/archiving reasons are appended to the target's own admin_notes
(timestamped, attributed) rather than overwritten, so a history of past
moderation actions stays readable right next to the record — complementing
django-auditlog's raw field-diff trail (Phase 0), which shows *that*
is_active/status changed but not *why* in a moderator's own words.

is_active=False takes effect immediately, not just on the next login:
SimpleJWT's JWTAuthentication.get_user() checks it on every authenticated
request and rejects an existing access token once it flips.
"""
from django.db import transaction
from django.utils import timezone

from ..live_utils import end_live_session
from ..models import LiveSession


def _append_note(existing, actor, action_label, reason=''):
    timestamp = timezone.now().strftime('%Y-%m-%d %H:%M')
    who = actor.username if actor else 'system'
    line = f'[{timestamp} — {who}] {action_label}'
    if reason:
        line += f': {reason}'
    existing = (existing or '').strip()
    return f'{existing}\n{line}'.strip()


def suspend_user(user, *, reason, actor):
    """Suspends login access (is_active=False) without touching the
    username/email — unlike the self-service account-deletion flow, this
    is meant to be reversible and the account should stay recognizable."""
    if not reason or not reason.strip():
        raise ValueError('Suspending a user requires a reason')

    user.is_active = False
    user.admin_notes = _append_note(user.admin_notes, actor, 'تعليق الحساب', reason)
    user.save(update_fields=['is_active', 'admin_notes'])
    # On air is the one thing the next request does not stop.
    for session in LiveSession.objects.filter(store__user=user, status='live'):
        stop_live_session(session)
    return user


def reactivate_user(user, *, actor):
    user.is_active = True
    user.admin_notes = _append_note(user.admin_notes, actor, 'إعادة تفعيل الحساب')
    user.save(update_fields=['is_active', 'admin_notes'])
    return user


def archive_item(item, *, reason, actor):
    """Pulls a listing out of circulation (status='archived') — the same
    status a seller reaches by archiving their own item, so nothing else
    needs to special-case an admin-archived item."""
    if not reason or not reason.strip():
        raise ValueError('Archiving an item requires a reason')

    item.status = 'archived'
    item.admin_notes = _append_note(item.admin_notes, actor, 'أرشفة المنتج', reason)
    item.save(update_fields=['status', 'admin_notes'])
    return item


def archive_reel(reel, *, reason, actor):
    """Pulls a reel out of the public feed (status='archived') — same shape
    as archive_item(), and the same soft-delete path ReelViewSet.destroy()
    uses when a store owner removes their own reel."""
    if not reason or not reason.strip():
        raise ValueError('Archiving a reel requires a reason')

    reel.status = 'archived'
    reel.admin_notes = _append_note(reel.admin_notes, actor, 'أرشفة الريل', reason)
    reel.save(update_fields=['status', 'admin_notes'])
    return reel


def close_store(store):
    """A store stops selling: its owner closed it, or the platform did.
    Its listings already hide (open_seller_q); a stream on air is the one
    thing that would carry on selling, so it ends."""
    if store.is_active:
        store.is_active = False
        store.save(update_fields=['is_active'])
    for session in LiveSession.objects.filter(store=store, status='live'):
        stop_live_session(session)
    return store


def suspend_store(store):
    """The platform closes a store. Unlike close_store, which the owner's own
    switch also uses, this marks it so that switch cannot reopen it."""
    if not store.suspended_by_admin:
        store.suspended_by_admin = True
        store.save(update_fields=['suspended_by_admin'])
    return close_store(store)


def lift_store_suspension(store):
    """Staff reopen a store they closed."""
    store.suspended_by_admin = False
    store.is_active = True
    store.save(update_fields=['suspended_by_admin', 'is_active'])
    return store


def stop_live_session(session):
    """Emergency-stops an active broadcast using the same end_live_session()
    the owner's own "end stream" button and the stale-session cleanup task
    use — so viewers get the identical stream_ended event either way."""
    with transaction.atomic():
        end_live_session(session, reason='admin_stopped')
    return session


class ReportResolutionError(ValueError):
    """action_taken doesn't match this report's target (e.g. 'item_archived'
    on a report filed against a user) or resolve_report was asked to close
    the report out without deciding resolved vs. dismissed."""


def resolve_report(report, *, new_status, action_taken='none', admin_notes='', actor):
    """Admin decision on a Report: closes it out (resolved/dismissed) and,
    if warranted, applies the underlying moderation action to the reported
    item/store/user through the same functions the dedicated admin actions
    use — so a report resolution can never drift from what a direct
    suspend/archive would do. Raises ReportResolutionError if action_taken
    doesn't fit the report's target; nothing is written in that case."""
    if new_status not in ('resolved', 'dismissed'):
        raise ReportResolutionError("new_status must be 'resolved' or 'dismissed'")

    if action_taken == 'item_archived' and not report.reported_item_id:
        raise ReportResolutionError('This report is not against an item')
    if action_taken == 'store_suspended' and not report.reported_store_id:
        raise ReportResolutionError('This report is not against a store')
    if action_taken == 'user_suspended' and not report.reported_user_id:
        raise ReportResolutionError('This report is not against a user')
    if action_taken == 'reel_archived' and not report.reported_reel_id:
        raise ReportResolutionError('This report is not against a reel')

    with transaction.atomic():
        if action_taken == 'item_archived':
            archive_item(report.reported_item, reason=admin_notes or 'بلاغ من المستخدمين', actor=actor)
        elif action_taken == 'user_suspended':
            suspend_user(report.reported_user, reason=admin_notes or 'بلاغ من المستخدمين', actor=actor)
        elif action_taken == 'store_suspended':
            # UserStore has no admin_notes field to attribute a reason to —
            # matches the existing deactivate_stores_action in admin.py.
            suspend_store(report.reported_store)
        elif action_taken == 'reel_archived':
            archive_reel(report.reported_reel, reason=admin_notes or 'بلاغ من المستخدمين', actor=actor)

        report.status = new_status
        report.action_taken = action_taken
        report.admin_notes = admin_notes
        report.reviewed_by = actor
        report.resolved_at = timezone.now()
        report.save(update_fields=[
            'status', 'action_taken', 'admin_notes', 'reviewed_by', 'resolved_at'
        ])
    return report
