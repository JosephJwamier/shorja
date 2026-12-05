"""الدمج التلقائي: طلبات المشتري نفسه من المتجر نفسه إلى العنوان نفسه تخرج
برحلة توصيل واحدة وأجرة واحدة، ما لم يفصل البائع أحدها (2026-12-05)."""
import pytest
from django.db import transaction

from core.models import DeliveryOrder, FixedPriceListing, Item, Location
from core.tests.test_abuse_holes import company
from core.tests.test_money_faults import api, bal, res, user, w  # noqa
from core.views import sent_together_message
from core.wallet_utils import complete_reservation

pytestmark = pytest.mark.django_db


def paid(w, **k):
    r = res(w, **k)
    with transaction.atomic():
        complete_reservation(r, 'full')
    r.refresh_from_db()
    return r


def send(w, r):
    return api(w.seller).post(f'/api/reservations/{r.id}/send-to-delivery/')


def split(w, r, separately=True, who=None):
    return api(who or w.seller).post(f'/api/reservations/{r.id}/ship-separately/',
                                     {'separately': separately}, format='json')


def left(r):
    return DeliveryOrder.objects.filter(reservation=r, direction='outbound').exists()


def address(owner, name='other'):
    return Location.objects.create(user=owner, name=name, address_line1='a', city='b', state='baghdad',
                                   contact_person='p', contact_phone='07701234567')


def rows(who):
    data = api(who).get('/api/reservations/').data
    return {r['id']: r for r in (data['results'] if isinstance(data, dict) else data)}


def test_the_buyers_orders_from_one_store_leave_together(w):
    company(w)
    a, b = paid(w), paid(w)
    assert b.delivery_fee > 0
    before = bal(w.buyer)

    x = send(w, a)

    assert x.status_code == 201, x.data
    assert (x.data['sent_count'], x.data['trips']) == (2, 1)
    assert x.data['data']['id'] == DeliveryOrder.objects.get(reservation=a).id
    batches = set(DeliveryOrder.objects.filter(direction='outbound').values_list('batch_id', flat=True))
    assert len(batches) == 1 and None not in batches
    # One trip, one fee: the second one went back to the buyer.
    assert bal(w.buyer) == before + b.delivery_fee


def test_a_split_order_stays_behind(w):
    company(w)
    a, b = paid(w), paid(w)
    x = split(w, b)
    assert x.status_code == 200 and x.data['data']['ship_separately'] is True

    send(w, a)

    assert left(a) and not left(b)
    assert DeliveryOrder.objects.get(reservation=a).batch_id is None


def test_a_split_order_leaves_alone(w):
    company(w)
    a, b = paid(w), paid(w)
    split(w, b)
    x = send(w, b)
    assert x.data['sent_count'] == 1
    assert left(b) and not left(a)


def test_putting_it_back_merges_it_again(w):
    company(w)
    a, b = paid(w), paid(w)
    split(w, b)
    assert split(w, b, separately=False).data['data']['ship_separately'] is False
    send(w, a)
    assert left(a) and left(b)


def test_another_address_is_another_trip(w):
    company(w)
    a, b = paid(w), paid(w, delivery_location=address(w.buyer))
    send(w, a)
    assert not left(b)


def test_another_buyers_order_is_not_dragged_along(w):
    company(w)
    a, b = paid(w), paid(w, buyer=w.buyer2, delivery_location=address(w.buyer2))
    send(w, a)
    assert not left(b)


def test_another_stores_order_is_not_dragged_along(w):
    company(w)
    s2 = user('s2')
    address(s2, 'wh2')
    item2 = Item.objects.create(owner=s2, current_holder=s2, title='t2', description='d', category=w.cat,
                                condition='new', quantity=5, status='active')
    FixedPriceListing.objects.create(item=item2, price=100000, deposit_percentage=10)
    a, b = paid(w), paid(w, item=item2)
    send(w, a)
    assert not left(b)


def test_an_unpaid_order_waits_for_its_payment(w):
    company(w)
    a, b = paid(w), res(w)
    assert send(w, a).data['sent_count'] == 1
    assert not left(b)


def test_too_big_for_one_trip_leaves_in_two(w):
    company(w, max_combined_units=2)        # two medium parcels do not fit one trip
    a, b = paid(w), paid(w)
    before = bal(w.buyer)
    x = send(w, a)
    assert (x.data['sent_count'], x.data['trips']) == (2, 2)
    assert left(a) and left(b)
    assert bal(w.buyer) == before           # two trips, two fees: nothing to give back


def test_only_the_seller_splits(w):
    company(w)
    a, _ = paid(w), paid(w)
    assert split(w, a, who=w.buyer).status_code == 403


def test_an_order_already_on_its_way_cannot_be_split(w):
    company(w)
    a, b = paid(w), paid(w)
    send(w, a)
    assert split(w, b).status_code == 400


def test_the_list_tells_the_app_which_orders_ride_together(w):
    company(w)
    a, b = paid(w), paid(w)
    pending = res(w)
    split(w, b)

    seller_rows = rows(w.seller)
    assert seller_rows[a.id]['merge_key'] is not None
    # Split off, it still knows its trip — the app offers to put it back.
    assert seller_rows[b.id]['merge_key'] == seller_rows[a.id]['merge_key']
    assert seller_rows[b.id]['ship_separately'] is True
    assert seller_rows[pending.id]['merge_key'] is None
    # The buyer sees the same grouping.
    assert rows(w.buyer)[a.id]['merge_key'] == seller_rows[a.id]['merge_key']

    send(w, a)
    assert rows(w.seller)[a.id]['merge_key'] is None   # on its way: no longer waiting for a trip


@pytest.mark.parametrize('count,trips,words', [
    (1, 1, 'تم إسناد التوصيل'),
    (2, 1, 'مع منتج آخر'),
    (3, 1, 'مع منتجين آخرين'),
    (4, 1, 'مع 3 منتجات أخرى'),
    (12, 1, 'مع 11 منتجاً آخر'),
    (5, 2, 'في رحلتين'),
    (9, 3, 'في 3 رحلات'),
])
def test_the_seller_is_told_what_left(count, trips, words):
    assert words in sent_together_message(count, trips)
