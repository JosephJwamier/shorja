"""الطلب المسبق «يُشحن من الخارج» (2026-12-02).

متجر في الصين، والبضاعة تصل خلال 20–45 يوماً. ما يُحرَس هنا:
  • المنتج لا يُعرض «من الخارج» ناقصاً — بلا مدة أو بلا نقطة استلام في العراق.
  • المشتري يوافق على المدة صراحةً، وتُجمَّد الشروط على طلبه.
  • يلغي مجاناً حتى يُسجَّل الشحن، ثم لا يُلغي إلا إن تجاوز الطلب وعد البائع بأسبوع.
  • لا يغادر الطلب نقطة الاستلام بلا شحن مسجَّل، والمندوب يأخذه من هناك.
  • تذكير «سلّم طلبك» ينتظر وصوله العراق، والتنبيهات تخرج مرّة واحدة.
"""
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from core.models import (
    AuctionListing, DeliveryCompany, DeliveryOrder, Item, Location, Reservation,
)
from core.monitoring import ops
from core.tasks import (
    abroad_notices_due, remind_sellers_to_hand_over, send_abroad_order_notices,
)
from core.tests.test_money_faults import api, bal, res, user, w  # noqa
from core.wallet_utils import complete_reservation

pytestmark = pytest.mark.django_db

START = 5000000


@pytest.fixture(autouse=True)
def clean():
    cache.clear()
    yield
    cache.clear()


def agent(w):
    """نقطة استلام البائع في العراق — وكيله أو مستودعه."""
    return Location.objects.create(user=w.seller, name='وكيل البصرة', address_line1='شارع الوكيل',
                                   city='البصرة', state=w.loc.state, contact_person='وكيل',
                                   contact_phone='07701234567')


def make_abroad(w, low=20, high=45):
    w.agent = agent(w)
    Item.objects.filter(pk=w.item.pk).update(
        ships_from_abroad=True, origin_country='الصين', abroad_min_days=low,
        abroad_max_days=high, abroad_receiving_location=w.agent)
    w.item.refresh_from_db()
    return w


def paid(w, days_ago=0):
    """طلب مدفوع بالكامل، دُفع قبل `days_ago` يوماً."""
    r = res(w, abroad_terms_accepted_at=timezone.now())
    with transaction.atomic():
        complete_reservation(r, 'full')
    if days_ago:
        back = timezone.now() - timedelta(days=days_ago)
        Reservation.objects.filter(pk=r.pk).update(
            reserved_at=back, completed_at=back,
            abroad_due_at=back + timedelta(days=r.abroad_max_days))
    r.refresh_from_db()
    return r


def ship(w, r, tracking='YT2309114455CN', who=None):
    return api(who or w.seller).post(f'/api/reservations/{r.id}/abroad-shipped/',
                                     {'tracking_number': tracking, 'carrier': 'YunExpress'},
                                     format='json')


def arrive(w, r, who=None):
    return api(who or w.seller).post(f'/api/reservations/{r.id}/abroad-arrived/')


def company():
    return DeliveryCompany.objects.create(name='dc', account=user('dc'), is_active=True,
                                          intra_governorate_fee=5000, inter_governorate_fee=10000)


# ---------------------------------------------------------------------------
# البائع يضيف المنتج
# ---------------------------------------------------------------------------

def item_payload(w, **over):
    data = {
        'title': 'سماعات', 'description': 'سماعات لاسلكية', 'category': w.cat.id,
        'condition': 'new', 'quantity': 50,
        'ships_from_abroad': True, 'origin_country': 'الصين',
        'abroad_min_days': 20, 'abroad_max_days': 45,
        'abroad_receiving_location_id': w.agent.id,
    }
    data.update(over)
    return data


def test_the_seller_adds_an_item_shipped_from_abroad(w):
    w.agent = agent(w)
    x = api(w.seller).post('/api/items/', item_payload(w), format='json')
    assert x.status_code == 201, x.data
    assert x.data['data']['abroad'] == {'country': 'الصين', 'min_days': 20, 'max_days': 45}
    # صاحبه يرى نقطة الاستلام ليعدّلها…
    assert x.data['data']['abroad_receiving_location']['id'] == w.agent.id
    item = Item.objects.get(pk=x.data['data']['id'])
    assert item.ships_from_abroad and item.abroad_receiving_location_id == w.agent.id


@pytest.mark.parametrize('over, field', [
    ({'origin_country': '  '}, 'origin_country'),
    ({'abroad_min_days': 0}, 'abroad_min_days'),
    ({'abroad_min_days': 30, 'abroad_max_days': 20}, 'abroad_max_days'),
    ({'abroad_max_days': 10000}, 'abroad_max_days'),
    ({'abroad_receiving_location_id': None}, 'abroad_receiving_location_id'),
])
def test_an_item_from_abroad_is_never_half_described(w, over, field):
    w.agent = agent(w)
    x = api(w.seller).post('/api/items/', item_payload(w, **over), format='json')
    assert x.status_code == 400
    assert field in x.data['errors'], x.data


def test_the_receiving_point_must_be_the_sellers_own(w):
    w.agent = agent(w)
    x = api(w.seller).post('/api/items/', item_payload(w, abroad_receiving_location_id=w.loc.id),
                           format='json')
    assert x.status_code == 400 and 'abroad_receiving_location_id' in x.data['errors']


def test_turning_it_off_clears_every_term(w):
    make_abroad(w)
    x = api(w.seller).patch(f'/api/items/{w.item.id}/', {'ships_from_abroad': False}, format='json')
    assert x.status_code == 200, x.data
    w.item.refresh_from_db()
    assert not w.item.ships_from_abroad
    assert (w.item.origin_country, w.item.abroad_min_days, w.item.abroad_max_days,
            w.item.abroad_receiving_location_id) == ('', None, None, None)


def test_an_edit_that_leaves_the_terms_alone_is_not_blocked_by_them(w):
    make_abroad(w)
    Location.objects.filter(pk=w.agent.pk).update(is_active=False)
    x = api(w.seller).patch(f'/api/items/{w.item.id}/', {'title': 'اسم جديد'}, format='json')
    assert x.status_code == 200, x.data


def test_the_buyer_sees_the_terms_but_not_the_receiving_address(w):
    make_abroad(w)
    x = api(w.buyer).get(f'/api/items/{w.item.id}/')
    assert x.data['abroad'] == {'country': 'الصين', 'min_days': 20, 'max_days': 45}
    assert x.data['abroad_receiving_location'] is None


def test_auctions_and_live_do_not_take_items_from_abroad(w):
    make_abroad(w)
    Item.objects.filter(pk=w.item.pk).update(status='draft', quantity=1)
    v = w.item.default_variant
    v.quantity = 1
    v.save()
    now = timezone.now()
    x = api(w.seller).post(f'/api/items/{w.item.id}/create_auction/', {
        'starting_price': '10000', 'minimum_increment': '1000', 'bid_deposit': '0',
        'start_time': now.isoformat(), 'end_time': (now + timedelta(days=1)).isoformat(),
    }, format='json')
    assert x.status_code == 400 and not AuctionListing.objects.exists()


# ---------------------------------------------------------------------------
# المشتري يحجز
# ---------------------------------------------------------------------------

def reserve(w, **over):
    data = {'item_id': w.item.id, 'quantity': 1, 'delivery_location_id': w.loc.id}
    data.update(over)
    return api(w.buyer).post('/api/reservations/create_reservation/', data, format='json')


def test_reserving_needs_the_buyers_tick_on_the_wait(w):
    make_abroad(w)
    x = reserve(w)
    assert x.status_code == 400 and x.data['code'] == 'abroad_terms_required'
    assert not Reservation.objects.exists()
    x = reserve(w, abroad_terms_accepted=True)
    assert x.status_code == 201, x.data
    r = Reservation.objects.get()
    assert r.ships_from_abroad and r.abroad_terms_accepted_at is not None
    assert (r.origin_country, r.abroad_min_days, r.abroad_max_days) == ('الصين', 20, 45)
    assert x.data['data']['abroad']['stage'] == 'not_paid'


def test_an_ordinary_item_needs_no_tick(w):
    x = reserve(w)
    assert x.status_code == 201, x.data
    assert x.data['data']['abroad'] is None


def test_the_terms_the_buyer_agreed_to_are_the_ones_that_count(w):
    make_abroad(w)
    reserve(w, abroad_terms_accepted=True)
    Item.objects.filter(pk=w.item.pk).update(abroad_max_days=90)
    r = Reservation.objects.get()
    x = api(w.buyer).post(f'/api/reservations/{r.id}/complete/', {'payment_type': 'full'},
                          format='json')
    assert x.status_code == 200, x.data
    r.refresh_from_db()
    assert r.abroad_max_days == 45
    assert r.abroad_due_at == r.completed_at + timedelta(days=45)


def test_an_item_switched_to_abroad_after_reserving_must_be_reserved_again(w):
    r = res(w)
    make_abroad(w)
    x = api(w.buyer).post(f'/api/reservations/{r.id}/complete/', {'payment_type': 'full'},
                          format='json')
    assert x.status_code == 400 and x.data['code'] == 'abroad_terms_changed'
    assert bal(w.buyer) == START


# ---------------------------------------------------------------------------
# الإلغاء والاسترداد
# ---------------------------------------------------------------------------

def test_the_buyer_cancels_free_until_it_is_shipped(w):
    make_abroad(w)
    r = paid(w, days_ago=6)  # بعد مهلة الساعتين بكثير
    assert api(w.buyer).get(f'/api/reservations/{r.id}/').data['can_cancel'] is True
    x = api(w.buyer).post(f'/api/reservations/{r.id}/cancel/')
    assert x.status_code == 200, x.data
    assert bal(w.buyer) == START


def test_once_shipped_the_buyer_waits_for_the_promise(w):
    make_abroad(w)
    r = paid(w, days_ago=3)
    assert ship(w, r).status_code == 200
    x = api(w.buyer).post(f'/api/reservations/{r.id}/cancel/')
    assert x.status_code == 400 and x.data['code'] == 'abroad_shipped'
    assert Reservation.objects.get(pk=r.pk).status == 'completed'


def test_past_the_promise_and_the_grace_the_money_comes_back(w):
    make_abroad(w)
    r = paid(w, days_ago=3)
    ship(w, r)
    # وعد 45 يوماً + أسبوع سماح = 52. دُفع قبل 53.
    paid_at = timezone.now() - timedelta(days=45 + settings.ABROAD_LATE_GRACE_DAYS + 1)
    Reservation.objects.filter(pk=r.pk).update(
        completed_at=paid_at, abroad_due_at=paid_at + timedelta(days=45))
    data = api(w.buyer).get(f'/api/reservations/{r.id}/').data
    assert data['abroad']['is_late'] is True and data['can_cancel'] is True
    x = api(w.buyer).post(f'/api/reservations/{r.id}/cancel/')
    assert x.status_code == 200, x.data
    assert bal(w.buyer) == START


def test_one_day_inside_the_grace_is_not_late(w):
    make_abroad(w)
    r = paid(w)
    ship(w, r)
    r.refresh_from_db()
    just_before = r.abroad_due_at + timedelta(days=settings.ABROAD_LATE_GRACE_DAYS) - timedelta(hours=1)
    assert r.abroad_is_late(just_before) is False
    assert r.abroad_is_late(just_before + timedelta(hours=2)) is True


# ---------------------------------------------------------------------------
# البائع يشحن ويسجّل الوصول
# ---------------------------------------------------------------------------

def test_only_the_seller_records_the_shipment(w):
    make_abroad(w)
    r = paid(w)
    assert ship(w, r, who=w.buyer).status_code == 403
    assert ship(w, r, tracking='12').status_code == 400


def test_the_shipment_tells_the_buyer_the_tracking_number(w):
    make_abroad(w)
    r = paid(w)
    with patch('core.notifications.notify_push') as push:
        x = ship(w, r)
    assert x.status_code == 200, x.data
    a = x.data['data']['abroad']
    assert a['stage'] == 'shipped' and a['tracking_number'] == 'YT2309114455CN'
    assert a['carrier'] == 'YunExpress'
    (buyer, title, body), _ = push.call_args
    assert buyer == w.buyer and 'YT2309114455CN' in body


def test_the_tracking_number_can_be_corrected_until_it_reaches_iraq(w):
    make_abroad(w)
    r = paid(w)
    ship(w, r)
    first = Reservation.objects.get(pk=r.pk).abroad_shipped_at
    assert ship(w, r, tracking='NEW123456').status_code == 200
    r.refresh_from_db()
    assert r.abroad_tracking_number == 'NEW123456' and r.abroad_shipped_at == first
    assert arrive(w, r).status_code == 200
    assert ship(w, r, tracking='LATE12345').status_code == 400


def test_arrival_needs_a_shipment_first_and_happens_once(w):
    make_abroad(w)
    r = paid(w)
    assert arrive(w, r).status_code == 400
    ship(w, r)
    x = arrive(w, r)
    assert x.status_code == 200 and x.data['data']['abroad']['stage'] == 'arrived'
    assert arrive(w, r).status_code == 400


def test_an_unpaid_order_cannot_be_shipped(w):
    make_abroad(w)
    r = res(w, abroad_terms_accepted_at=timezone.now())
    assert ship(w, r).status_code == 400


# ---------------------------------------------------------------------------
# التسليم
# ---------------------------------------------------------------------------

def test_the_courier_waits_for_the_shipment_and_collects_at_the_receiving_point(w):
    make_abroad(w)
    company()
    r = paid(w)
    assert api(w.seller).get(f'/api/reservations/{r.id}/').data['can_send_to_delivery'] is False
    x = api(w.seller).post(f'/api/reservations/{r.id}/send-to-delivery/')
    assert x.status_code == 400
    ship(w, r)
    x = api(w.seller).post(f'/api/reservations/{r.id}/send-to-delivery/')
    assert x.status_code == 201, x.data
    order = DeliveryOrder.objects.get(reservation=r, direction='outbound')
    assert order.from_address == w.agent.get_full_address()
    # أُرسل مع المندوب، فقد وصل العراق ولو لم يضغط البائع «وصلت».
    r.refresh_from_db()
    assert r.abroad_arrived_at is not None
    assert api(w.buyer).get(f'/api/reservations/{r.id}/').data['abroad']['stage'] == 'with_courier'


def test_a_hand_over_waits_for_the_shipment_too(w):
    make_abroad(w)
    r = paid(w)
    assert api(w.seller).post(f'/api/reservations/{r.id}/hand-over/').status_code == 400
    ship(w, r)
    assert api(w.seller).post(f'/api/reservations/{r.id}/hand-over/').status_code == 200
    r.refresh_from_db()
    assert r.abroad_arrived_at is not None and r.abroad_stage == 'received'


# ---------------------------------------------------------------------------
# التذكيرات والتنبيهات
# ---------------------------------------------------------------------------

def run_handover_inside_window():
    noon = timezone.localtime().replace(hour=14, minute=0, second=0)
    with patch('core.tasks.timezone.localtime', return_value=noon):
        return remind_sellers_to_hand_over()


def test_the_handover_reminder_waits_for_the_goods_to_reach_iraq(w):
    make_abroad(w)
    r = paid(w, days_ago=5)
    ship(w, r)
    with patch('core.notifications.notify_push') as push:
        run_handover_inside_window()
    assert not push.called
    Reservation.objects.filter(pk=r.pk).update(abroad_arrived_at=timezone.now() - timedelta(days=2))
    with patch('core.notifications.notify_push') as push:
        run_handover_inside_window()
    assert push.called
    assert 'وصل العراق' in push.call_args[0][2]


def at_day(r, days):
    return r.completed_at + timedelta(days=days)


def test_each_notice_comes_due_in_its_turn(w):
    make_abroad(w)
    r = paid(w)
    ship_days = settings.ABROAD_SHIP_DAYS
    assert abroad_notices_due(r, at_day(r, 1)) == (None, [])
    assert abroad_notices_due(r, at_day(r, ship_days - 1))[0] == 'ship_reminder'
    r.abroad_notices = {'ship_reminder': 'x'}
    assert abroad_notices_due(r, at_day(r, ship_days))[0] == 'not_shipped'
    ship(w, r)
    r.refresh_from_db()
    r.abroad_notices = {'ship_reminder': 'x', 'not_shipped': 'x'}
    assert abroad_notices_due(r, at_day(r, 45))[0] == 'due'
    r.abroad_notices['due'] = 'x'
    assert abroad_notices_due(r, at_day(r, 45 + settings.ABROAD_LATE_GRACE_DAYS))[0] == 'late'


def test_a_missed_stretch_sends_only_the_latest_and_settles_the_rest(w):
    make_abroad(w)
    r = paid(w)
    kind, settled = abroad_notices_due(r, at_day(r, 60))
    assert kind == 'late'
    assert set(settled) == {'ship_reminder', 'not_shipped', 'due', 'late'}


def test_an_order_with_the_courier_gets_no_notices(w):
    make_abroad(w)
    company()
    r = paid(w)
    ship(w, r)
    api(w.seller).post(f'/api/reservations/{r.id}/send-to-delivery/')
    r.refresh_from_db()
    assert abroad_notices_due(r, at_day(r, 60)) == (None, [])


def test_the_daily_sweep_sends_each_notice_once(w):
    make_abroad(w)
    r = paid(w, days_ago=settings.ABROAD_SHIP_DAYS + 1)
    with patch('core.notifications.notify_abroad_not_shipped') as notice:
        send_abroad_order_notices()
        send_abroad_order_notices()
    assert notice.call_count == 1
    assert 'not_shipped' in Reservation.objects.get(pk=r.pk).abroad_notices


def test_a_failed_notice_is_tried_again_tomorrow(w):
    make_abroad(w)
    r = paid(w, days_ago=settings.ABROAD_SHIP_DAYS + 1)
    with patch('core.notifications.notify_abroad_not_shipped', side_effect=RuntimeError):
        send_abroad_order_notices()
    assert Reservation.objects.get(pk=r.pk).abroad_notices == {}


# ---------------------------------------------------------------------------
# شاشة المراقبة
# ---------------------------------------------------------------------------

def abroad_row():
    return next(row for row in ops.overdue_items() if row['key'] == 'abroad_late')


def test_monitoring_counts_an_order_past_its_promise_and_grace(w):
    make_abroad(w)
    paid(w, days_ago=10)
    row = abroad_row()
    assert (row['waiting'], row['overdue'], row['oldest_hours']) == (1, 0, 0)
    paid(w, days_ago=45 + settings.ABROAD_LATE_GRACE_DAYS + 2)
    row = abroad_row()
    assert (row['waiting'], row['overdue']) == (2, 1)


def test_an_order_from_abroad_does_not_count_as_a_stuck_delivery(w):
    """الشحن الطويل لا يُحسب على شركة التوصيل: طلب التوصيل لا يُنشأ إلا
    بعد وصول البضاعة العراق."""
    make_abroad(w)
    paid(w, days_ago=30)
    row = next(row for row in ops.overdue_items() if row['key'] == 'deliveries_pickup')
    assert row['waiting'] == 0
