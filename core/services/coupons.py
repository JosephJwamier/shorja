"""Store coupons: collecting, stopping, and telling people about them.

The rules the API, the admin and the tasks share, from the coupons report
(2026-12-09). Using a coupon on an order is in views.coupon_refusal and
views.coupon_discount_for; the platform's share of it is frozen on the order
(Reservation.platform_subsidy).
"""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

# «ينتهي قريباً»: how long before its end a collected, unused coupon is recalled.
REMIND_BEFORE = timedelta(hours=48)
# One «new coupon» push to a store's followers a day, however many it posts.
FOLLOWER_NOTICE_GAP = timedelta(hours=24)
# A coupon the platform pays for is not for an account opened this week: the
# cheap way to farm one is fresh accounts buying from your own store.
PLATFORM_COUPON_ACCOUNT_AGE = timedelta(days=7)


def platform_coupon_problem(*, amount, max_uses, expires_at, finance, superuser):
    """Why this staff member may not save a coupon the platform pays for, or
    None. The platform's money: finance's decision, bounded in count and
    time, and above the manager's line (CORRECTION_MANAGER_ABOVE, as for
    correction entries) only with the manager. Cost = value x count."""
    from django.conf import settings

    if not finance:
        return 'كوبون تدفعه الشورجة يقرّره قسم المالية'
    if not max_uses or not expires_at:
        return 'كوبون الشورجة يحتاج عدداً وتاريخ انتهاء'
    cost = (amount or 0) * max_uses
    if cost > settings.CORRECTION_MANAGER_ABOVE and not superuser:
        return 'كلفة الكوبون %s د.ع (القيمة × العدد) فوق حدّ %s: ينشئه المدير' % (
            f'{cost:,.0f}', f'{settings.CORRECTION_MANAGER_ABOVE:,.0f}')
    return None


class CollectRefused(Exception):
    """Why a coupon cannot be collected, in Arabic, with a code the app reads."""

    def __init__(self, message, code):
        super().__init__(message)
        self.message = message
        self.code = code


def collect(user, coupon):
    """Collects `coupon` for `user` and returns the CouponCollection (the one
    they already hold, if any), or raises CollectRefused."""
    from ..models import CouponCollection, StoreCoupon
    from .open_sellers import is_open

    if not coupon.is_valid:
        raise CollectRefused('انتهت صلاحية الكوبون أو أوقفه المتجر', 'coupon_invalid')
    store = coupon.store
    if store.user_id == user.id:
        raise CollectRefused('هذا كوبون متجرك — يجمعه زبائنك', 'own_coupon')
    # A closed store sells nothing: its coupon would only take a place from
    # the count and lock the number until it reopens.
    if store.suspended_by_admin or not is_open(store.user):
        raise CollectRefused('المتجر مغلق الآن — اجمع الكوبون حين يعود', 'store_closed')
    # One account per person: a verified number. Otherwise a coupon is
    # collected again by every account its owner opens.
    if not user.phone_verified:
        raise CollectRefused('وثّق رقم هاتفك أولاً لتجمع الكوبونات', 'phone_unverified')
    if coupon.platform_funded and user.date_joined > timezone.now() - PLATFORM_COUPON_ACCOUNT_AGE:
        raise CollectRefused('كوبونات الشورجة لحسابات عمرها أسبوع أو أكثر', 'account_too_new')

    with transaction.atomic():
        # Locked, so two customers cannot both take the last one.
        locked = StoreCoupon.objects.select_for_update().get(pk=coupon.pk)
        held = CouponCollection.objects.filter(user=user, coupon=locked).first()
        if held is not None:
            return held
        if user.phone and CouponCollection.objects.filter(coupon=locked, phone=user.phone).exists():
            raise CollectRefused('جُمع هذا الكوبون برقم هاتفك من قبل', 'coupon_taken_by_number')
        if locked.max_uses is not None and locked.collections.count() >= locked.max_uses:
            raise CollectRefused('نفدت كمية هذا الكوبون', 'coupon_exhausted')
        return CouponCollection.objects.create(user=user, coupon=locked, phone=user.phone or '')


def find_by_code(code, store=None):
    """The live coupon a typed code names, or raises CollectRefused. Codes are
    unique per store only, so without a store a code two stores share is
    refused rather than guessed."""
    from ..models import StoreCoupon

    code = str(code or '').strip()
    if not code:
        raise CollectRefused('اكتب كود الكوبون', 'code_missing')
    matches = StoreCoupon.objects.filter(code__iexact=code, is_active=True).select_related(
        'store', 'store__user')
    if store is not None:
        matches = matches.filter(store=store)
    live = [c for c in matches[:5] if c.is_valid]
    if not live:
        raise CollectRefused('لا يوجد كوبون فعّال بهذا الكود', 'code_unknown')
    if len(live) > 1:
        raise CollectRefused('الكود موجود في أكثر من متجر — اكتبه من صفحة المتجر', 'code_ambiguous')
    return live[0]


def unused_holders(coupon):
    """Collected copies of `coupon` not spent on an order."""
    from ..models import CouponCollection

    return CouponCollection.objects.filter(
        coupon=coupon, used_in_reservation__isnull=True).select_related('user')


def stop_coupon(coupon, *, by_staff=False):
    """Stops a coupon and tells everyone holding an unused copy. Returns True
    when it was running. Orders that already used it keep their discount."""
    if not coupon.is_active:
        return False
    coupon.is_active = False
    coupon.stopped_by_staff = by_staff
    coupon.save(update_fields=['is_active', 'stopped_by_staff'])
    from ..tasks import notify_coupon_stopped
    coupon_id = coupon.pk
    transaction.on_commit(lambda: notify_coupon_stopped.delay(coupon_id, by_staff))
    return True


def _money(value):
    return f'{value:,.0f} د.ع'


def notify_stopped(coupon, *, by_staff=False):
    from ..notifications import bidi_isolate, notify_push

    store = bidi_isolate(coupon.store.name)
    title = (f'أوقفت الشورجة كوبوناً جمعته من {store}' if by_staff
             else f'أوقف {store} كوبوناً جمعته')
    body = f'الكوبون {bidi_isolate(coupon.code)} (خصم {_money(coupon.amount)}) لم يعد يعمل.'
    for collection in unused_holders(coupon):
        notify_push(collection.user, title, body, data={
            'type': 'coupon_stopped', 'store_id': str(coupon.store_id), 'coupon_id': str(coupon.pk)})


def notify_followers(coupon):
    """Tells the store's followers about a new coupon, once a day at most per
    store. Returns how many were told."""
    from django.core.cache import cache

    from ..models import StoreFollow
    from ..notifications import bidi_isolate, notify_push

    if not coupon.is_valid:
        return 0
    # Once a day per store, counted from the last notice actually sent (a
    # coupon that told nobody holds nothing back).
    if not cache.add(f'coupon_notice:{coupon.store_id}', 1, int(FOLLOWER_NOTICE_GAP.total_seconds())):
        return 0
    store = bidi_isolate(coupon.store.name)
    body = f'خصم {_money(coupon.amount)}'
    if coupon.min_order_amount:
        body += f' للطلبات فوق {_money(coupon.min_order_amount)}'
    body += ' — اجمعه قبل أن ينفد.'
    told = 0
    for follow in StoreFollow.objects.filter(store_id=coupon.store_id).select_related('follower'):
        if follow.follower_id == coupon.store.user_id:
            continue
        notify_push(follow.follower, f'كوبون جديد من {store}', body, data={
            'type': 'coupon_new', 'store_id': str(coupon.store_id), 'coupon_id': str(coupon.pk)})
        told += 1
    return told


def remind_expiring(now=None):
    """Recalls collected, unused coupons that end within REMIND_BEFORE, once
    each. Returns how many reminders went out."""
    from ..models import CouponCollection
    from ..notifications import bidi_isolate, notify_push

    now = now or timezone.now()
    due = CouponCollection.objects.filter(
        expiry_reminded_at__isnull=True, used_in_reservation__isnull=True,
        coupon__is_active=True, coupon__expires_at__gt=now,
        coupon__expires_at__lte=now + REMIND_BEFORE,
    ).select_related('user', 'coupon', 'coupon__store')
    sent = 0
    for collection in due:
        coupon = collection.coupon
        notify_push(
            collection.user, f'كوبونك من {bidi_isolate(coupon.store.name)} ينتهي قريباً',
            f'{bidi_isolate(coupon.code)}: خصم {_money(coupon.amount)} — استعمله قبل أن ينتهي.',
            data={'type': 'coupon_expiring', 'store_id': str(coupon.store_id),
                  'coupon_id': str(coupon.pk)})
        CouponCollection.objects.filter(pk=collection.pk).update(expiry_reminded_at=now)
        sent += 1
    return sent
