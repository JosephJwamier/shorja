"""أي شركة توصيل تحمل الطلب، ونقل الطلبات من شركة إلى أخرى.

الاختيار مرّة واحدة، حين تُحسب أجرة التوصيل (company_for)، ويُحفظ على الطلب:
الزبون يدفع تعرفة شركة بعينها، فهي التي تحمله. ولا يُعاد الاختيار عند الإرسال
إلا إن صارت تلك الشركة لا تستطيع: أُوقفت، أو لا تستلم جديداً، أو امتلأ يومها
وعند غيرها مكان. وعندها تبقى الأجرة ما دفعه الزبون، ويأخذها من حمل الطلب.

من تُسأل: الشركات العاملة التي تستلم جديداً وتخدم محافظتي الاستلام والتسليم،
ولم تبلغ حدّها اليوم. وبينها تختار الطريقة التي تحدّدها الإدارة
(DispatchSettings): بالترتيب، أو بالحصص، أو الأقل انشغالاً.

ولا يُترك طلب بلا شركة ما دامت شركة تعمل: إن لم تخدم المسار أي منها ذهب إلى
الأولى بالترتيب (وصفحة التوزيع تنبّه إلى المحافظات التي لا يخدمها أحد)، وإن
امتلأ يوم الجميع وُزّع كأنه لا حدّ.
"""
from collections import Counter
from datetime import timedelta

from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from ..models import (
    DeliveryBatch, DeliveryCompany, DeliveryOrder, DeliveryTransfer, DispatchSettings, Reservation,
)
from .commission import delivery_commission_for
from .trip_terms import terms_for

OPEN = ('assigned', 'picked_up')
SHARE_WINDOW = timedelta(days=7)
# A paid order its seller never sent stops counting as work after this long.
WAITING_WINDOW = timedelta(days=14)
QUOTE_TTL = 60 * 60


class TransferRefused(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------------
# What each company has
# ---------------------------------------------------------------------------

def _trips(orders):
    """{company_id: trips}. Orders combined into one trip are one."""
    rows = orders.order_by().values('company_id').annotate(
        alone=Count('pk', filter=Q(batch__isnull=True)), merged=Count('batch', distinct=True))
    return Counter({r['company_id']: r['alone'] + r['merged'] for r in rows})


def _waiting():
    """Paid orders priced for a company and not sent to it yet."""
    rows = (Reservation.objects
            .filter(status='completed', delivery_company__isnull=False, handed_over_at__isnull=True,
                    completed_at__gte=timezone.now() - WAITING_WINDOW)
            .exclude(delivery_orders__direction='outbound')
            .order_by().values('delivery_company_id').annotate(n=Count('pk', distinct=True)))
    return Counter({r['delivery_company_id']: r['n'] for r in rows})


def _sent_since(when):
    return _trips(DeliveryOrder.objects.filter(
        direction='outbound', assigned_at__gte=when).exclude(status='cancelled'))


def open_trips():
    return _trips(DeliveryOrder.objects.filter(status__in=OPEN))


def today_trips():
    return _sent_since(timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0))


def share_window_start(settings=None):
    settings = settings or DispatchSettings.current()
    return max(timezone.now() - SHARE_WINDOW, settings.balance_from)


def restart_shares():
    """Counts the shares from now: whoever may take orders, or how many,
    has just changed."""
    DispatchSettings.current()
    DispatchSettings.objects.filter(pk=1).update(balance_from=timezone.now())


# ---------------------------------------------------------------------------
# Choosing
# ---------------------------------------------------------------------------

def companies():
    """Those that may be given a new order, in the owner's order."""
    return list(DeliveryCompany.objects.filter(is_active=True, accepts_new=True).order_by('priority', 'pk'))


def serves(company, *governorates):
    """Both ends must be places it goes. An end nobody wrote is not held
    against it."""
    covered = company.governorates or []
    return not covered or all(g in covered for g in governorates if g)


def _able(from_governorate, to_governorate):
    everyone = companies()
    return [c for c in everyone if serves(c, from_governorate, to_governorate)] or everyone[:1]


def _with_room(able):
    """Those with room today; all of them if nobody has any."""
    if not any(c.daily_capacity for c in able):
        return able
    today = today_trips()
    return [c for c in able if not c.daily_capacity or today[c.pk] < c.daily_capacity] or able


def _pick(able):
    able = _with_room(able)
    if len(able) < 2:
        return able[0] if able else None
    settings = DispatchSettings.current()
    if settings.method == DispatchSettings.METHOD_PRIORITY:
        return able[0]
    has = (open_trips() if settings.method == DispatchSettings.METHOD_LOAD
           else _sent_since(share_window_start(settings)))
    has += _waiting()
    # The one that this order would leave furthest below its share.
    return min(able, key=lambda c: ((has[c.pk] + 1) / c.share, c.priority, c.pk))


def choose(from_governorate, to_governorate):
    return _pick(_able(from_governorate, to_governorate))


def _route(reservation):
    from ..delivery_utils import pickup_governorate
    location = reservation.delivery_location
    return pickup_governorate(reservation.item), location.state if location else ''


def _quote_key(buyer_id, item, location_id):
    return f'courier-quote:{buyer_id}:{item.current_holder_id or item.owner_id}:{location_id}'


def company_for_quote(buyer, item, location, from_governorate):
    """The company whose price the buyer is shown. Remembered for an hour, so
    the order they then pay for is priced by the same one."""
    able = _able(from_governorate, location.state)
    key = _quote_key(buyer.pk, item, location.pk)
    quoted = cache.get(key)
    company = next((c for c in able if c.pk == quoted), None) or _pick(able)
    if company is not None:
        cache.set(key, company.pk, QUOTE_TTL)
    return company


def remember(reservation, company):
    # Asked about a finished order (a staff page recomputing its fee), the
    # answer is only an answer.
    if (company is not None and reservation.delivery_company_id != company.pk
            and reservation.status in ('pending', 'completed')):
        reservation.delivery_company = company
        Reservation.objects.filter(pk=reservation.pk).update(delivery_company=company)
    return company


def company_for(reservation):
    """The company that prices this order, and will carry it."""
    able = _able(*_route(reservation))
    kept = next((c for c in able if c.pk == reservation.delivery_company_id), None)
    if kept is None:
        quoted = cache.get(_quote_key(reservation.buyer_id, reservation.item, reservation.delivery_location_id))
        kept = next((c for c in able if c.pk == quoted), None) or _pick(able)
    return remember(reservation, kept)


def company_to_send(reservation):
    """The company the order is handed to now: the one that priced it, unless
    its day is full and another has room."""
    able = _with_room(_able(*_route(reservation)))
    kept = next((c for c in able if c.pk == reservation.delivery_company_id), None)
    return remember(reservation, kept or _pick(able))


def company_to_return(reservation):
    """Goods go back with the company that brought them, new orders or not."""
    outbound = (reservation.delivery_orders.filter(direction='outbound', company__is_active=True)
                .select_related('company').first())
    if outbound is not None:
        return outbound.company
    seller_side, buyer_side = _route(reservation)
    return choose(buyer_side, seller_side)


# ---------------------------------------------------------------------------
# Moving orders from one company to another
# ---------------------------------------------------------------------------

def can_transfer(user):
    return user.is_active and user.is_staff and user.has_perm('core.change_deliveryorder')


def transfer(order_ids, company, *, by, reason, goods_moved=False):
    """Moves open orders to `company`. Returns
    {'moved': orders, 'with_courier': n, 'at_door': n, 'same': n, 'closed': n,
     'outside': n, 'underpaid': n}.

    The buyer's fee stays what they paid; commission, cash due and who bears a
    failed trip become the new company's, as if it had been sent to it first.
    A combined trip moves whole: one driver, one fee. `goods_moved` says the
    old company already handed the goods it had collected to the new one."""
    reason = (reason or '').strip()[:300]
    if not can_transfer(by):
        raise TransferRefused('نقل الطلبات لعمليات التوصيل.')
    if not company.is_active:
        raise TransferRefused('الشركة موقوفة ولن ترى الطلبات — فعّلها أولاً.')
    if not reason:
        raise TransferRefused('اكتب سبب النقل: يظهر للشركتين وفي السجلّ.')

    result = Counter()
    moved = []
    with transaction.atomic():
        chosen = DeliveryOrder.objects.filter(pk__in=order_ids)
        batches = [b for b in chosen.values_list('batch_id', flat=True) if b]
        wanted = Q(pk__in=list(chosen.values_list('pk', flat=True))) | Q(batch_id__in=batches)
        # Same order as everywhere: the reservations, then their legs.
        reservation_ids = set(DeliveryOrder.objects.filter(wanted).values_list('reservation_id', flat=True))
        list(Reservation.objects.select_for_update().filter(pk__in=reservation_ids).order_by('pk')
             .values_list('pk', flat=True))
        trips = {}
        for order in DeliveryOrder.objects.select_for_update().filter(wanted).order_by('pk'):
            if order.status != 'cancelled':
                trips.setdefault(('batch', order.batch_id) if order.batch_id else ('order', order.pk),
                                 []).append(order)
            else:
                result['closed'] += 1

        for trip in trips.values():
            if all(o.company_id == company.pk for o in trip):
                result['same'] += len(trip)
                continue
            if any(o.status not in OPEN for o in trip):
                # Reached the buyer, or over: nothing of it is left to carry.
                result['at_door' if any(o.status in OPEN + ('delivered',) for o in trip) else 'closed'] += len(trip)
                continue
            if not goods_moved and any(o.status == 'picked_up' for o in trip):
                result['with_courier'] += len(trip)
                continue
            for order in trip:
                _move(order, company, by=by, reason=reason)
            if trip[0].batch_id:
                DeliveryBatch.objects.filter(pk=trip[0].batch_id).update(company=company)
            moved += trip
        _count_mismatches(moved, company, result)
        if moved:
            _tell_both(moved, company, reason)
    return {'moved': moved, **{k: result[k] for k in (
        'with_courier', 'at_door', 'same', 'closed', 'outside', 'underpaid')}}


def _move(order, company, *, by, reason):
    order.moved_from_id = order.company_id
    order.company = company
    percent, commission = delivery_commission_for(company, order.delivery_fee)
    # A trip back carries no fee of its own, only the percent for the one its
    # terms may pay it.
    order.platform_commission_percent = (
        company.platform_commission_percent if order.direction == 'return' else percent)
    order.platform_commission_amount = commission
    if order.cash_to_collect > 0:
        order.cash_due_to_platform = order.cash_to_collect - order.delivery_fee + commission
    if order.trip_held is None:
        # A trip back already ruled on keeps the payer and the fee it was given.
        order.trip_bearer, order.trip_bearer_percent = terms_for(company, order.direction)
    order.save(update_fields=['company', 'platform_commission_percent', 'platform_commission_amount',
                              'cash_due_to_platform', 'trip_bearer', 'trip_bearer_percent'])
    DeliveryTransfer.objects.create(
        order=order, from_company_id=order.moved_from_id, to_company=company, reason=reason,
        with_goods=order.status == 'picked_up', moved_by=by)
    if order.direction == 'outbound':
        Reservation.objects.filter(pk=order.reservation_id).update(delivery_company=company)


def _count_mismatches(orders, company, result):
    """What staff should know about what they just moved: places the company
    does not say it serves, and fees below its own tariff."""
    from ..delivery_utils import quote_delivery_fee
    places = dict(Reservation.objects.filter(pk__in=[o.reservation_id for o in orders]).values_list(
        'pk', 'delivery_location__state'))
    sizes = dict(Reservation.objects.filter(pk__in=[o.reservation_id for o in orders]).values_list(
        'pk', 'item__package_size'))
    for order in orders:
        buyer_side = places.get(order.reservation_id) or ''
        if order.direction == 'return':
            # It starts at the buyer; where it ends was never kept apart.
            result['outside'] += not serves(company, buyer_side)
            continue
        result['outside'] += not serves(company, order.from_governorate, buyer_side)
        if order.delivery_fee > 0:
            tariff = quote_delivery_fee(company, order.from_governorate, buyer_side, sizes[order.reservation_id])
            result['underpaid'] += tariff > order.delivery_fee


def _tell_both(orders, company, reason):
    from ..notifications import notify_orders_moved
    left = {}
    for order in orders:
        if order.moved_from_id and order.moved_from_id != company.pk:
            left.setdefault(order.moved_from_id, []).append(order.pk)
    ids = [o.pk for o in orders]
    old = DeliveryCompany.objects.select_related('account').in_bulk(left)

    def tell():
        notify_orders_moved(company, ids, reason, arrived=True)
        for pk, gone in left.items():
            notify_orders_moved(old[pk], gone, reason, arrived=False)
    transaction.on_commit(tell, robust=True)


# ---------------------------------------------------------------------------
# For the staff page
# ---------------------------------------------------------------------------

def overview():
    """One line per company: its settings beside what it is carrying now."""
    from ..iraq_governorates import IRAQ_GOVERNORATES
    settings = DispatchSettings.current()
    opened, today, waiting = open_trips(), today_trips(), _waiting()
    start = share_window_start(settings)
    lately = _sent_since(start) + waiting
    rows = []
    for company in DeliveryCompany.objects.order_by('-is_active', '-accepts_new', 'priority', 'pk'):
        rows.append({
            'company': company, 'open': opened[company.pk], 'today': today[company.pk],
            'waiting': waiting[company.pk], 'lately': lately[company.pk],
            'full': bool(company.daily_capacity and today[company.pk] >= company.daily_capacity),
            'stranded': 0 if company.is_active else opened[company.pk],
        })
    total = sum(r['lately'] for r in rows)
    taking = [r['company'] for r in rows if r['company'].is_active and r['company'].accepts_new]
    shares = sum(c.share for c in taking)
    for row in rows:
        company = row['company']
        row['lately_percent'] = round(100 * row['lately'] / total) if total else 0
        row['share_percent'] = round(100 * company.share / shares) if company in taking else 0
    return {
        'settings': settings, 'rows': rows, 'since': start, 'taking': taking,
        'uncovered': [g['name'] for g in IRAQ_GOVERNORATES
                      if taking and not any(serves(c, g['name']) for c in taking)],
    }
