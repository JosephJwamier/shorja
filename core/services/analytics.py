"""
Admin dashboard data (Phase 4). Every function here does one aggregation;
get_dashboard_data() composes them and is the only thing the dashboard
template/callback calls, cached for CACHE_TTL_SECONDS so opening the admin
index doesn't re-run a dozen aggregate queries on every request.

Money the platform takes: release_reservation_payment() credits the
platform account its commission on a sale (and on delivery, wholesale and
installments) as 'commission' / 'installment_fee' rows, and debits it
'coupon_subsidy' for the reward coupons it grants. Representatives'
commissions are the same transaction type on their own accounts, so the
two are told apart by account, never by type.
"""
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from ..iraq_governorates import IRAQ_GOVERNORATES
from ..models import (
    Dispute, LiveSession, Reservation, Transaction, User, UserStore, Wallet,
    WithdrawalRequest,
)
from .support import SUPPORT_USERNAME

CACHE_KEY = 'admin_dashboard_data_v1'
CACHE_TTL_SECONDS = 5 * 60

# A reservation counts as an actual sale once it's been paid and not
# disputed away — 'confirmed' (settled) or 'completed' (paid, awaiting the
# buyer's receipt confirmation).
SOLD_STATUSES = ('confirmed', 'completed')


def _real_users():
    """Registered users, excluding the fixed system support account
    (core/services/support.py) — it's not a real signup and shouldn't
    inflate registration KPIs."""
    return User.objects.exclude(
        username__in=[SUPPORT_USERNAME, settings.PLATFORM_ACCOUNT_USERNAME])


def _registration_counts(now):
    # Baghdad midnight, not UTC midnight — same day boundary TruncDate uses below.
    today_start = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=today_start.weekday())
    month_start = today_start.replace(day=1)
    prev_week_start = week_start - timedelta(days=7)

    today = _real_users().filter(created_at__gte=today_start).count()
    this_week = _real_users().filter(created_at__gte=week_start).count()
    this_month = _real_users().filter(created_at__gte=month_start).count()
    prev_week = _real_users().filter(
        created_at__gte=prev_week_start, created_at__lt=week_start
    ).count()

    if prev_week:
        growth_pct = round(((this_week - prev_week) / prev_week) * 100, 1)
    else:
        growth_pct = 100.0 if this_week else 0.0

    return {'today': today, 'this_week': this_week, 'this_month': this_month, 'growth_pct': growth_pct}


def _active_users_count(now, days=7):
    return User.objects.filter(last_login__gte=now - timedelta(days=days)).count()


def _gmv_stats(now, days=30):
    agg = Reservation.objects.filter(
        status__in=SOLD_STATUSES, completed_at__gte=now - timedelta(days=days),
    ).aggregate(total=Coalesce(Sum('total_price'), Decimal('0.00')), orders=Count('id'))
    return {'gmv': agg['total'], 'orders': agg['orders']}


def _dispute_stats(now, days=30):
    open_count = Dispute.objects.filter(status__in=('open', 'investigating')).count()
    pairs = Dispute.objects.filter(
        status='resolved', resolved_at__gte=now - timedelta(days=days)
    ).values_list('created_at', 'resolved_at')
    durations = [(resolved - created).total_seconds() for created, resolved in pairs if resolved]
    avg_hours = round((sum(durations) / len(durations)) / 3600, 1) if durations else None
    return {'open_count': open_count, 'avg_resolution_hours': avg_hours}


def _withdrawal_stats():
    agg = WithdrawalRequest.objects.filter(status='pending').aggregate(
        count=Count('id'), total=Coalesce(Sum('amount'), Decimal('0.00'))
    )
    return {'pending_count': agg['count'], 'pending_amount': agg['total']}


def _installment_request_stats():
    from core.models import InstallmentPlan
    agg = InstallmentPlan.objects.filter(state=InstallmentPlan.STATE_REQUESTED).aggregate(
        count=Count('id'), total=Coalesce(Sum('principal'), Decimal('0.00'))
    )
    return {'pending_count': agg['count'], 'pending_amount': agg['total']}


def _live_now_stats():
    agg = LiveSession.objects.filter(status='live').aggregate(
        sessions=Count('id'), viewers=Coalesce(Sum('current_viewer_count'), 0)
    )
    return {'sessions': agg['sessions'], 'viewers': agg['viewers']}


def _representative_commission_stats(now, days=30):
    """Representatives' only: the platform's commission is the same type."""
    from .commission import platform_account
    agg = Transaction.objects.filter(
        transaction_type='commission', status='completed',
        created_at__gte=now - timedelta(days=days),
    ).exclude(user=platform_account()).aggregate(
        total=Coalesce(Sum('amount'), Decimal('0.00')), count=Count('id'))
    return {'total': agg['total'], 'count': agg['count']}


def _platform_income_stats(now, days=30):
    """What the platform took in the window, by kind, less the reward
    coupons it paid for; and its account's balance now (it may be below
    zero: the coupons are paid from it)."""
    from .commission import platform_account
    platform = platform_account()
    rows = Transaction.objects.filter(
        user=platform, status='completed', created_at__gte=now - timedelta(days=days),
    )

    def total(kind):
        return rows.filter(transaction_type=kind).aggregate(
            t=Coalesce(Sum('amount'), Decimal('0.00')))['t']
    commission, installment_fee, coupons = (
        total('commission'), total('installment_fee'), total('coupon_subsidy'))
    # As in core/money/books.platform_earned: the two pages show one number.
    courier_loss = total('courier_write_off') - total('courier_adjust')
    transfer_loss = total('transfer_loss') - total('transfer_gain')
    wallet = Wallet.objects.filter(user=platform).first()
    return {
        'commission': commission,
        'installment_fee': installment_fee,
        'coupon_subsidy': coupons,
        'courier_loss': courier_loss,
        'transfer_loss': transfer_loss,
        'net': commission + installment_fee - coupons - courier_loss - transfer_loss,
        'balance': wallet.balance if wallet else Decimal('0.00'),
    }


def _active_stores_count():
    return UserStore.objects.filter(is_active=True).count()


def _wallet_anomaly_count():
    """Neither case should ever happen — Wallet.debit()/hold() check
    available_balance before moving anything — so any hit here means a bug
    or direct DB edit worth investigating, not normal operation. The
    platform's own account is the one exception: it pays the reward
    coupons and may go below zero (see _platform_income_stats)."""
    from .commission import platform_account
    return Wallet.objects.filter(Q(balance__lt=0) | Q(held_balance__gt=F('balance'))).exclude(
        user=platform_account()).count()


def _fill_daily_series(start_date, days, values_by_date, default=0.0):
    return [
        {
            'date': (start_date + timedelta(days=i)).isoformat(),
            'value': values_by_date.get(start_date + timedelta(days=i), default),
        }
        for i in range(days)
    ]


def registrations_timeseries(days=30):
    since_date = timezone.localdate() - timedelta(days=days - 1)
    rows = (
        _real_users().filter(created_at__date__gte=since_date)
        .annotate(day=TruncDate('created_at'))
        .values('day')
        .annotate(count=Count('id'))
    )
    counts = {row['day']: row['count'] for row in rows}
    return _fill_daily_series(since_date, days, counts, default=0)


def sales_timeseries(days=30):
    since_date = timezone.localdate() - timedelta(days=days - 1)
    rows = (
        Reservation.objects.filter(status__in=SOLD_STATUSES, completed_at__date__gte=since_date)
        .annotate(day=TruncDate('completed_at'))
        .values('day')
        .annotate(total=Coalesce(Sum('total_price'), Decimal('0.00')))
    )
    totals = {row['day']: float(row['total']) for row in rows}
    return _fill_daily_series(since_date, days, totals, default=0.0)


def top_categories(limit=5, days=30):
    since_date = timezone.localdate() - timedelta(days=days)
    rows = (
        Reservation.objects.filter(status__in=SOLD_STATUSES, completed_at__date__gte=since_date)
        .values('item__category__name_ar', 'item__category__name')
        .annotate(total=Coalesce(Sum('total_price'), Decimal('0.00')), orders=Count('id'))
        .order_by('-total')[:limit]
    )
    return [
        {
            'name': row['item__category__name_ar'] or row['item__category__name'] or '—',
            'total': row['total'],
            'orders': row['orders'],
        }
        for row in rows
    ]


def top_stores(limit=5, days=30):
    since_date = timezone.localdate() - timedelta(days=days)
    rows = (
        Reservation.objects.filter(status__in=SOLD_STATUSES, completed_at__date__gte=since_date)
        .values('item__owner__store__name')
        .annotate(total=Coalesce(Sum('total_price'), Decimal('0.00')), orders=Count('id'))
        .order_by('-total')[:limit]
    )
    return [
        {'name': row['item__owner__store__name'] or '—', 'total': row['total'], 'orders': row['orders']}
        for row in rows
    ]


def active_governorates(limit=None, days=30):
    """Every one of Iraq's 18 governorates, ranked by order count in the
    window — governorates with zero orders still appear (at zero), so this
    reads as coverage, not just a top-N leaderboard."""
    since_date = timezone.localdate() - timedelta(days=days)
    rows = (
        Reservation.objects.filter(
            status__in=SOLD_STATUSES, completed_at__date__gte=since_date,
            delivery_location__isnull=False,
        )
        .values('delivery_location__state')
        .annotate(total=Coalesce(Sum('total_price'), Decimal('0.00')), orders=Count('id'))
    )
    by_state = {row['delivery_location__state']: row for row in rows}

    ranked = [
        {
            'name': gov['name'],
            'total': by_state.get(gov['name'], {}).get('total', Decimal('0.00')),
            'orders': by_state.get(gov['name'], {}).get('orders', 0),
        }
        for gov in IRAQ_GOVERNORATES
    ]
    ranked.sort(key=lambda row: row['orders'], reverse=True)
    return ranked[:limit] if limit else ranked


def _compute_dashboard_data():
    now = timezone.now()
    return {
        'generated_at': now,
        'registrations': _registration_counts(now),
        'active_users': _active_users_count(now),
        'gmv': _gmv_stats(now),
        'disputes': _dispute_stats(now),
        'withdrawals': _withdrawal_stats(),
        'installment_requests': _installment_request_stats(),
        'live_now': _live_now_stats(),
        'commissions': _representative_commission_stats(now),
        'platform_income': _platform_income_stats(now),
        'active_stores': _active_stores_count(),
        'wallet_anomalies': _wallet_anomaly_count(),
        'registrations_series': registrations_timeseries(),
        'sales_series': sales_timeseries(),
        'top_categories': top_categories(),
        'top_stores': top_stores(),
        # All 18, not just a top-N — a governorate with zero orders is
        # itself useful information (where bala has no reach yet).
        'active_governorates': active_governorates(),
    }


def get_dashboard_data(use_cache=True):
    if use_cache:
        cached = cache.get(CACHE_KEY)
        if cached is not None:
            return cached

    data = _compute_dashboard_data()
    cache.set(CACHE_KEY, data, CACHE_TTL_SECONDS)
    return data
