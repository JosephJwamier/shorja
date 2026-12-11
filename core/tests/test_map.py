"""The app's map: circles from afar, products close up, and the closest hundred
for the apps that still ask the old way."""
import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from core.models import (
    AuctionListing, Category, FixedPriceListing, Item, ItemImage, Location, User, UserStore,
)
from core.services import map_search

pytestmark = pytest.mark.django_db
BAGHDAD, MOSUL = (33.3152, 44.3661), (36.3350, 43.1189)
URL, LIST, SHOPS = '/api/map/', '/api/map/items/', '/api/map/stores/'


@pytest.fixture(autouse=True)
def fresh_memory():
    cache.clear()
    yield
    cache.clear()


def place(user, at=BAGHDAD, state='بغداد'):
    return Location.objects.create(
        user=user, name='محل', address_line1='شارع', city='c', state=state, contact_person='p',
        contact_phone='07701234567', latitude=round(at[0], 6), longitude=round(at[1], 6))


def make_seller(name, at=BAGHDAD, state='بغداد'):
    user = User.objects.create_user(username=name, password='x')
    UserStore.objects.create(user=user, name=f'متجر {name}', is_active=True,
                             default_location=place(user, at, state))
    return user


def section(name, parent=None):
    return Category.objects.create(name=name, name_ar=name, slug=name, parent=parent)


def sell(user, category, at=None, price=1000, **fields):
    where = user.store.default_location if at is None else place(user, at)
    item = Item.objects.create(
        owner=user, current_holder=user, title=fields.pop('title', 'منتج'), description='d',
        category=category, condition='new', quantity=1, status=fields.pop('status', 'active'),
        current_location=where, **fields)
    if price is not None:
        FixedPriceListing.objects.create(item=item, price=price, deposit_amount=0, deposit_percentage=0)
    return item


def screen(at=BAGHDAD, zoom=13, width=400, height=800):
    """The bbox a phone asks for."""
    step = 360 / (256 * 2 ** zoom)
    return ','.join(str(edge) for edge in (
        at[1] - step * width / 2, at[0] - step * .84 * height / 2,
        at[1] + step * width / 2, at[0] + step * .84 * height / 2))


def ask(url=URL, at=BAGHDAD, zoom=13, **params):
    response = APIClient().get(url, {'bbox': screen(at, zoom), 'zoom': zoom, **params})
    assert response.status_code == 200, response.data
    return response.json()


@pytest.fixture
def seller():
    return make_seller('map_seller')


@pytest.fixture
def phones():
    return section('هواتف', parent=section('إلكترونيات'))


def test_one_product_is_a_pin_with_what_its_marker_draws(seller, phones):
    item = sell(seller, phones, title='هاتف', price=250000)
    ItemImage.objects.create(item=item, image='item_images/second.jpg', order=2)
    ItemImage.objects.create(item=item, image='item_images/first.jpg', order=1)
    layer = ask()['items']
    assert (layer['total'], layer['clusters'], len(layer['pins'])) == (1, [], 1)
    pin = layer['pins'][0]
    assert (pin['id'], pin['title'], pin['condition']) == (item.id, 'هاتف', 'new')
    assert float(pin['price']) == 250000
    assert pin['category'] == phones.parent_id, 'the section the strip of the app shows'
    assert pin['image'].startswith('http') and pin['image'].endswith('first.jpg')
    assert (pin['lat'], pin['lng']) == BAGHDAD
    # Nothing about the person: the pin is not the seller's card.
    assert set(pin) == {'id', 'title', 'condition', 'category', 'price', 'image', 'lat', 'lng'}


def test_an_auction_shows_its_current_price(seller, phones):
    from datetime import timedelta
    from django.utils import timezone
    item = sell(seller, phones, price=None)
    AuctionListing.objects.create(
        item=item, starting_price=1000, current_price=7000, minimum_increment=500, bid_deposit=0,
        start_time=timezone.now(),
        end_time=timezone.now() + timedelta(days=1), status='active')
    assert float(ask()['items']['pins'][0]['price']) == 7000


def test_one_shop_is_one_circle_with_its_true_number(seller, phones):
    for _ in range(45):
        sell(seller, phones)
    layer = ask()['items']
    assert (layer['total'], layer['pins'], len(layer['clusters'])) == (45, [], 1)
    circle = layer['clusters'][0]
    assert (circle['count'], circle['category']) == (45, phones.parent_id)
    west, south, east, north = circle['bbox']
    assert (west, south) == (east, north), 'all on one spot: the app opens a list, not a closer look'


def test_a_circle_of_mixed_sections_claims_none(seller, phones):
    sell(seller, phones)
    sell(seller, section('ملابس'))
    assert ask()['items']['clusters'][0]['category'] is None


def test_a_circle_breaks_into_products_closer_up(seller, phones):
    for step in range(3):
        sell(seller, phones, at=(BAGHDAD[0], BAGHDAD[1] + step * .002))  # some 190 m apart
    far, near = ask(zoom=11)['items'], ask(zoom=17, at=(BAGHDAD[0], BAGHDAD[1] + .002))['items']
    assert [c['count'] for c in far['clusters']] == [3] and far['pins'] == []
    assert near['clusters'] == [] and near['pins']


def test_the_same_street_is_one_answer(seller, phones, django_assert_num_queries):
    """Nudging the map stays on the same squares, so it costs nothing."""
    sell(seller, phones)
    first = ask()
    with django_assert_num_queries(0):
        assert ask(at=(BAGHDAD[0] + 1e-7, BAGHDAD[1] + 1e-7)) == first


def test_the_cost_does_not_follow_the_number_of_products(phones):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def cost():
        cache.clear()
        with CaptureQueriesContext(connection) as queries:
            ask(zoom=12)
        return len(queries)

    for n in range(3):
        sell(make_seller(f's{n}', (BAGHDAD[0] + n * .01, BAGHDAD[1])), phones)
    few = cost()
    for n in range(3, 15):
        sell(make_seller(f's{n}', (BAGHDAD[0] + n * .004, BAGHDAD[1] + n * .003)), phones)
    assert cost() <= few + 1


def test_only_what_is_on_sale_from_an_open_shop(seller, phones):
    for status in ('draft', 'reserved', 'sold', 'archived'):
        sell(seller, phones, status=status)
    closed = make_seller('closed')
    sell(closed, phones)
    UserStore.objects.filter(user=closed).update(is_active=False)
    body = ask()
    assert body['items']['total'] == 0 and body['items']['pins'] == []
    assert [store['name'] for store in body['stores']['pins']] == ['متجر map_seller']


def test_a_section_is_counted_and_kept_with_its_branches(seller, phones):
    clothes = section('ملابس')
    sell(seller, phones)
    sell(seller, phones.parent)
    sell(seller, clothes)
    body = ask(category=phones.parent_id)['items']
    assert body['total'] == 2 and body['clusters'][0]['count'] == 2
    # The strip still offers the others.
    assert {(s['name'], s['count']) for s in body['categories']} == {('إلكترونيات', 2), ('ملابس', 1)}


def test_a_governorate_counts_all_of_it_and_not_the_screen(seller, phones):
    far = make_seller('far', (BAGHDAD[0] + .3, BAGHDAD[1]))
    for _ in range(30):
        sell(far, phones)
    sell(seller, phones)
    sell(make_seller('mosul', MOSUL, 'نينوى'), phones)
    body = ask(zoom=16, governorate='بغداد')
    assert body['items']['total'] == 31 and len(body['items']['pins']) == 1
    assert body['items']['categories'][0]['count'] == 31
    assert body['stores']['total'] == 2
    # And only of it, wherever the map looks.
    assert ask(at=MOSUL, governorate='بغداد')['items']['pins'] == []


def test_without_a_governorate_only_the_screen_is_counted(seller, phones):
    sell(seller, phones)
    sell(make_seller('mosul', MOSUL, 'نينوى'), phones)
    body = ask()
    assert (body['items']['total'], body['stores']['total']) == (1, 1)


def test_one_layer_can_be_asked_for_alone(seller, phones):
    sell(seller, phones)
    assert ask(show='items')['stores'] is None
    assert ask(show='stores')['items'] is None


@pytest.mark.parametrize('params', [
    {}, {'bbox': ''}, {'bbox': '1,2,3'}, {'bbox': 'a,b,c,d'}, {'bbox': 'nan,nan,nan,nan'},
    {'bbox': '45,33,44,34'}, {'bbox': '-999,0,999,10'}, {'bbox': '44,33,45,34', 'zoom': 'x'},
    {'bbox': '44,33,45,34', 'zoom': 'inf'}, {'bbox': '44,33,45,34', 'governorate': 'Paris'},
    {'bbox': '44,33,45,34', 'category': "1'--"}, {'bbox': '44,33,45,34', 'category': '٣'},
])
def test_bad_input_is_refused_not_a_500(params):
    client = APIClient()
    client.raise_request_exception = False
    assert client.get(URL, params).status_code == 400
    if 'zoom' not in params:
        assert client.get(LIST, params).status_code == 400


def test_the_whole_world_at_the_closest_zoom_is_still_few_squares():
    grid = map_search.Grid((-180, -85, 180, 85), map_search.parse_zoom('18'))
    across = grid.columns[1] - grid.columns[0] + 1
    down = grid.rows[1] - grid.rows[0] + 1
    assert across * down <= 26 * 50


def test_markers_that_would_overlap_are_joined():
    grid = map_search.Grid((44.0, 33.0, 44.2, 33.4), 12)
    edge = grid.dx * 1000

    def row(column, lng, n=1):
        return {'column': column, 'row': 0, 'n': n, 'one': column, 'lat': 33.1 * n, 'lng': lng * n,
                'south': 33.1, 'north': 33.1, 'west': lng, 'east': lng}
    # Either side of a square's edge, a hair apart: one circle of both.
    marks = map_search._marks([row(999, edge - 1e-5), row(1000, edge + 1e-5, 4)], grid)
    assert [(m.n, round(m.box[0], 5), round(m.box[2], 5)) for m in marks] == [
        (5, round(edge - 1e-5, 5), round(edge + 1e-5, 5))]
    # A square apart: two.
    assert len(map_search._marks([row(999, edge - 1e-5), row(1000, edge + grid.dx * .9)], grid)) == 2


def test_the_list_behind_a_circle(seller, phones):
    ids = [sell(seller, phones).id for _ in range(35)]
    sell(seller, section('ملابس'))
    circle = ask(category=phones.parent_id)['items']['clusters'][0]
    ask_list = {'bbox': ','.join(map(str, circle['bbox'])), 'category': phones.parent_id}
    first = APIClient().get(LIST, ask_list).json()
    assert (first['count'], first['next_page'], len(first['data'])) == (35, 2, 30)
    second = APIClient().get(LIST, {**ask_list, 'page': 2}).json()
    assert second['next_page'] is None
    assert [row['id'] for row in first['data'] + second['data']] == ids[::-1]


def test_the_shops_of_one_market_are_listed_not_zoomed(seller):
    """Shops in one building never come apart, however close the map gets."""
    for name in ('ب', 'أ', 'ج'):
        make_seller(f'shop_{name}')
    make_seller('far', at=MOSUL, state='نينوى')
    circle = ask(zoom=18)['stores']['clusters'][0]
    assert circle['count'] == 4
    answer = APIClient().get(SHOPS, {'bbox': ','.join(map(str, circle['bbox']))}).json()
    assert answer['count'] == 4 and answer['next_page'] is None
    assert [row['name'] for row in answer['data']] == sorted(row['name'] for row in answer['data'])
    assert set(answer['data'][0]) == {'id', 'name', 'logo', 'lat', 'lng'}


def test_a_loop_of_categories_does_not_hang_the_map(seller, phones):
    Category.objects.filter(pk=phones.parent_id).update(parent=phones)
    sell(seller, phones)
    assert ask()['items']['total'] == 1


# ---------------------------------------------------------------- the old way

def test_the_closest_hundred_really_are(seller, phones):
    """It used to look for them among the first two thousand rows of the area."""
    far = place(seller, (BAGHDAD[0] + .05, BAGHDAD[1]))
    Item.objects.bulk_create([Item(
        owner=seller, current_holder=seller, title='far', description='d', category=phones,
        condition='new', quantity=1, status='active', current_location=far) for _ in range(120)])
    near = sell(seller, phones, title='near')
    rows = APIClient().get('/api/locations/nearby_items/', {
        'lat': BAGHDAD[0], 'lng': BAGHDAD[1], 'radius': 10}).json()['data']
    assert len(rows) == 100 and rows[0]['id'] == near.id and rows[0]['distance_km'] == 0


@pytest.mark.parametrize('url', ['/api/locations/nearby_items/', '/api/items/nearby/',
                                 '/api/locations/nearby_stores/', '/api/stores/nearby/'])
def test_the_old_lists_do_not_ask_once_per_row(url, phones, django_assert_max_num_queries):
    for n in range(12):
        sell(make_seller(f's{n}', (BAGHDAD[0] + n * .001, BAGHDAD[1])), phones)
    client = APIClient()
    if url == '/api/stores/nearby/':
        # Always for signed-in users; the rest are open to guests.
        client.force_authenticate(User.objects.create_user(username='viewer', password='x'))
    with django_assert_max_num_queries(11):
        body = client.get(url, {'lat': BAGHDAD[0], 'lng': BAGHDAD[1], 'radius': 10}).json()
    assert len(body['data']) == 12


@pytest.mark.parametrize('lat', ['nan', 'inf'])
def test_a_place_that_is_not_a_number_is_refused(lat):
    client = APIClient()
    client.raise_request_exception = False
    assert client.get('/api/locations/nearby_items/', {'lat': lat, 'lng': 1}).status_code == 400
