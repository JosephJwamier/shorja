"""أقل كمية للطلب (Item.min_order_quantity): يكتبها البائع على المنتج، ويحكم
بها الخادم على كل طريق يكتب فيه المشتري كمية: الحجز، وحجز المندوب، وعرض
السعر، والبث، وطلب الجملة. فإن بقي أقل منها بِيع الباقي كله معاً."""
from decimal import Decimal as D

import pytest

from core.models import Chat, Item, ItemTransfer, Location, Message, Representative, Reservation
from core.tests.test_live_shopping import (  # noqa: F401
    auth, buyer, category, client, fund_wallet, make_item, make_queue_item, make_screenshot,
    make_session, owner, store,
)
from core.tests.test_money_faults import api, w  # noqa: F401

pytestmark = pytest.mark.django_db


def minimum(item, n):
    Item.objects.filter(pk=item.pk).update(min_order_quantity=n)
    item.refresh_from_db()


def stock_left(item, n):
    """What sales leave behind: the default variant holds `n`."""
    variant = item.default_variant
    variant.quantity = n
    variant.save(update_fields=['quantity'])
    item.sync_stock_from_variants()


def reserve(w, quantity, **extra):
    return api(w.buyer).post('/api/reservations/create_reservation/', {
        'item_id': w.item.id, 'quantity': quantity, 'delivery_location_id': w.loc.id, **extra},
        format='json')


# ---- the rule -----------------------------------------------------------------

@pytest.mark.parametrize('least, available, floor', [
    (1, 10, 1), (5, 10, 5), (5, 5, 5), (5, 3, 3), (5, 0, 1),
])
def test_the_floor_is_the_minimum_or_all_that_is_left(least, available, floor):
    assert Item(min_order_quantity=least).order_floor(available) == floor


def test_the_refusal_says_which_rule_was_missed():
    item = Item(min_order_quantity=6)
    assert item.min_order_refusal(6, 10) is None
    assert item.min_order_refusal(5, 10) == 'أقل كمية للطلب من هذا المنتج 6'
    assert item.min_order_refusal(4, 4) is None
    assert item.min_order_refusal(3, 4) == 'بقي من هذا المنتج 4 فقط، ويُباع الباقي كله معاً'


def test_an_item_sells_by_the_piece_unless_told_otherwise(w):
    assert w.item.min_order_quantity == 1
    assert reserve(w, 1).status_code == 201


# ---- the seller writes it -------------------------------------------------------

@pytest.fixture
def pickup(w):
    """A seller adds items only with a main address the courier collects from."""
    Location.objects.create(user=w.seller, name='wh', address_line1='a', city='b', state='baghdad',
                            contact_person='p', contact_phone='07701234567', is_primary=True)


def item_payload(w, **over):
    data = {'title': 'كارتون أكواب', 'description': 'أكواب زجاج', 'category': w.cat.id,
            'condition': 'new', 'quantity': 50}
    data.update(over)
    return data


def test_the_seller_sets_it_when_adding_the_item(w, pickup):
    x = api(w.seller).post('/api/items/', item_payload(w, min_order_quantity=12), format='json')
    assert x.status_code == 201, x.data
    assert x.data['data']['min_order_quantity'] == 12
    assert Item.objects.get(pk=x.data['data']['id']).min_order_quantity == 12


@pytest.mark.parametrize('value', [0, 51])
def test_a_minimum_of_nothing_or_above_the_stock_is_refused(w, pickup, value):
    x = api(w.seller).post('/api/items/', item_payload(w, min_order_quantity=value), format='json')
    assert x.status_code == 400, x.data
    assert 'min_order_quantity' in str(x.data)
    assert not Item.objects.filter(title='كارتون أكواب').exists()


def test_with_options_it_is_checked_against_one_combination(w, pickup):
    """One order is one colour/size, so 2 × 6 in stock cannot take 10 at once."""
    payload = item_payload(w, min_order_quantity=10, quantity=12,
                           options=[{'name': 'اللون', 'values': ['أحمر', 'أزرق']}],
                           variants=[{'attributes': {'اللون': 'أحمر'}, 'quantity': 6},
                                     {'attributes': {'اللون': 'أزرق'}, 'quantity': 6}])
    assert api(w.seller).post('/api/items/', payload, format='json').status_code == 400
    payload['min_order_quantity'] = 6
    x = api(w.seller).post('/api/items/', payload, format='json')
    assert x.status_code == 201, x.data


def test_the_seller_changes_it_on_edit(w):
    url = f'/api/items/{w.item.id}/'
    assert api(w.seller).patch(url, {'min_order_quantity': 11}, format='json').status_code == 400
    x = api(w.seller).patch(url, {'min_order_quantity': 4}, format='json')
    assert x.status_code == 200, x.data
    w.item.refresh_from_db()
    assert w.item.min_order_quantity == 4


def test_an_untouched_minimum_above_what_is_left_does_not_block_other_edits(w):
    """Sales left 3 of a minimum of 8: renaming the item must still work."""
    minimum(w.item, 8)
    stock_left(w.item, 3)
    x = api(w.seller).patch(f'/api/items/{w.item.id}/',
                            {'title': 'اسم جديد', 'min_order_quantity': 8}, format='json')
    assert x.status_code == 200, x.data


def test_the_buyer_reads_it_on_the_product(w):
    minimum(w.item, 3)
    assert api(w.buyer).get(f'/api/items/{w.item.id}/').data['min_order_quantity'] == 3


# ---- every way a buyer names a quantity -------------------------------------

def test_an_order_under_the_minimum_is_refused_with_the_number_to_use(w):
    minimum(w.item, 4)
    x = reserve(w, 3)
    assert x.status_code == 400
    assert (x.data['code'], x.data['min_quantity']) == ('below_min_order', 4)
    assert not Reservation.objects.exists()
    assert reserve(w, 4).status_code == 201


def test_once_fewer_than_the_minimum_remain_the_rest_goes_whole(w):
    minimum(w.item, 5)
    stock_left(w.item, 3)
    x = reserve(w, 2)
    assert (x.status_code, x.data['min_quantity']) == (400, 3)
    assert 'بقي' in x.data['message']
    assert reserve(w, 3).status_code == 201


def test_an_accepted_offer_keeps_the_quantity_the_seller_agreed_to(w):
    chat = Chat.objects.create(item=w.item, buyer=w.buyer, seller=w.seller)
    offer = Message.objects.create(chat=chat, sender=w.buyer, message_type='offer', content='x',
                                   offer_amount=D(150000), offer_quantity=2, offer_status='accepted')
    minimum(w.item, 5)
    x = reserve(w, 2, offer_message_id=offer.id)
    assert x.status_code == 201, x.data


def test_the_buyer_cannot_offer_under_the_minimum(w):
    minimum(w.item, 5)
    chat = Chat.objects.create(item=w.item, buyer=w.buyer, seller=w.seller)
    url = f'/api/chats/{chat.id}/send_offer/'
    x = api(w.buyer).post(url, {'offer_amount': '300000', 'quantity': 4}, format='json')
    assert (x.status_code, x.data['code']) == (400, 'below_min_order')
    assert not Message.objects.filter(message_type='offer').exists()
    assert api(w.buyer).post(url, {'offer_amount': '400000', 'quantity': 5},
                             format='json').status_code == 201


def test_an_order_through_a_representative_keeps_the_owners_minimum(w):
    minimum(w.item, 4)
    a = Representative.objects.create(item=w.item, owner=w.seller, representative=w.rep,
                                      commission_percentage=5, status='accepted')
    url = f'/api/representatives/{a.id}/create_reservation_for_buyer/'
    body = {'item_id': w.item.id, 'delivery_location_id': w.loc.id}
    x = api(w.buyer).post(url, {**body, 'quantity': 2}, format='json')
    assert (x.status_code, x.data['code']) == (400, 'below_min_order')
    assert api(w.buyer).post(url, {**body, 'quantity': 4}, format='json').status_code == 201


def test_a_wholesale_request_keeps_the_minimum(w):
    minimum(w.item, 5)
    url = '/api/transfers/create_agreement/'
    x = api(w.buyer).post(url, {'item_id': w.item.id, 'quantity': 2}, format='json')
    assert (x.status_code, x.data['code']) == (400, 'below_min_order')
    assert not ItemTransfer.objects.exists()
    assert api(w.buyer).post(url, {'item_id': w.item.id, 'quantity': 5},
                             format='json').status_code == 201


def live_reserve(client, session, entry, quantity):
    # No courier in these tests: a live sale is then paid in full now.
    return client.post(f'/api/live-sessions/{session.id}/reserve/', {
        'queue_item_id': entry.id, 'quantity': quantity, 'pay_in_full': 'true',
        'screenshot': make_screenshot()}, format='multipart')


def test_a_live_reserve_keeps_the_minimum(client, owner, store, category, buyer):
    session = make_session(store, status='live')
    item = make_item(owner, category, quantity=10)
    minimum(item, 3)
    entry = make_queue_item(session, item, price='100.00', deposit='20.00')
    fund_wallet(buyer, '10000.00')
    auth(client, buyer)
    x = live_reserve(client, session, entry, 2)
    assert (x.status_code, x.data['code'], x.data['min_quantity']) == (400, 'below_min_order', 3)
    x = live_reserve(client, session, entry, 3)
    assert x.status_code == 201, x.data


def test_the_live_screen_is_told_the_minimum(client, owner, store, category):
    session = make_session(store, status='live')
    item = make_item(owner, category, quantity=10)
    minimum(item, 3)
    entry = make_queue_item(session, item)
    from core.serializers import LiveSessionItemSerializer
    assert LiveSessionItemSerializer(entry).data['min_order_quantity'] == 3
