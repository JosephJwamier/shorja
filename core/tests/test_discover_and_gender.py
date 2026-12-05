"""«اكتشف المزيد» as the whole shop in four bands, and what a person's sex
changes in the ordering: the category's audience lifts or sinks a listing,
and someone with no interests yet starts from what people like them like."""
import importlib
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import (
    Category, FixedPriceListing, Item, Location, Reservation, User, UserCategoryAffinity,
)
from core.services.home_ranking import (
    BAND_INTEREST, BAND_NEAR, BAND_OTHER_SEX, BAND_REST, Candidate, band, discover_order, rank,
)

pytestmark = pytest.mark.django_db
NOW = timezone.now()
PW = 'Zx9!kQ2#long'
DISCOVER = '/api/listings/fixed/discover/'


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


def api(user=None):
    c = APIClient()
    if user is not None:
        c.force_authenticate(user=user)
    return c


def make_user(name, gender=''):
    return User.objects.create_user(username=name, password='x', gender=gender)


def category(slug, audience='all', parent=None):
    return Category.objects.create(name=slug, slug=slug, audience=audience, parent=parent)


def place(user, state):
    return Location.objects.create(
        user=user, name='n', address_line1='a', city='c', state=state,
        contact_person='p', contact_phone='07701234567', is_primary=True)


def listing(owner, cat, *, status='active', location=None, title='منتج'):
    item = Item.objects.create(owner=owner, title=title, description='d', category=cat,
                               condition='new', quantity=3, status=status,
                               current_location=location)
    return FixedPriceListing.objects.create(item=item, price=Decimal(1000),
                                            deposit_amount=0, deposit_percentage=0)


def ids(response):
    return [row['id'] for row in response.data['results']]


def cand(pk, *, cat=1, owner=None, audience='all', gov='', age_days=0):
    return Candidate(pk=pk, category_id=cat, parent_category_id=None,
                     owner_id=owner if owner is not None else pk, rating=0, reviews=0,
                     created_at=NOW - timedelta(days=age_days), governorate=gov,
                     audience=audience)


# ── the arithmetic ──────────────────────────────────────────────────────

def test_made_for_them_rises_made_for_the_other_sex_sinks():
    ranked = rank([cand(1, audience='men'), cand(2, audience='all'), cand(3, audience='women')],
                  affinity={}, governorate='', now=NOW, gender='female')
    assert [c.pk for c in ranked] == [3, 2, 1]


def test_without_a_gender_the_audience_changes_nothing():
    ranked = rank([cand(1, audience='men'), cand(2, audience='women')],
                  affinity={}, governorate='', now=NOW, gender='')
    assert ranked[0].score == ranked[1].score


def test_interest_overrules_the_other_sex_penalty():
    # He opened bags (category 5): women's bags are no longer pushed down.
    bag, plain = cand(1, cat=5, audience='women'), cand(2, cat=5, audience='all')
    rank([bag, plain], affinity={5: 3}, governorate='', now=NOW, gender='male')
    assert bag.score == plain.score


def test_the_four_bands():
    args = dict(affinity={7: 2}, governorate='Basra', gender='male')
    assert band(cand(1, cat=7, audience='women'), **args) == BAND_INTEREST
    assert band(cand(2, cat=8, gov='Basra'), **args) == BAND_NEAR
    assert band(cand(3, cat=8), **args) == BAND_REST
    assert band(cand(4, cat=8, audience='women', gov='Basra'), **args) == BAND_OTHER_SEX


def test_discover_keeps_every_candidate_in_band_order():
    cands = [cand(1, cat=8, audience='women'), cand(2, cat=8), cand(3, cat=8, gov='Basra'),
             cand(4, cat=7, age_days=30)]
    out = discover_order(cands, affinity={7: 1}, governorate='Basra', now=NOW, gender='male')
    assert [c.pk for c in out] == [4, 3, 2, 1]


def test_effective_audience_is_inherited():
    women = category('women-wear', audience='women')
    dresses = category('dresses', parent=women)
    assert dresses.effective_audience() == 'women'
    assert category('tools').effective_audience() == 'all'


def test_the_migration_guesses_only_the_clear_cases():
    guess = importlib.import_module(
        'core.migrations.0111_user_gender_category_audience').guess_audience
    assert guess("Men's Clothing", 'ملابس رجالية') == 'men'
    assert guess("Women's Clothing", 'ملابس نسائية') == 'women'
    assert guess('Makeup', 'مكياج') == 'women'
    assert guess('x', 'أزياء نسائية ورجالية') == 'all'
    assert guess('Shoes', 'أحذية') == 'all'


# ── /listings/fixed/discover/ ──────────────────────────────────────────

def test_discover_is_the_whole_shop_but_mine_and_the_reserved():
    buyer, seller = make_user('d_buyer'), make_user('d_seller')
    cat = category('things')
    mine = listing(buyer, cat)
    held = listing(seller, cat, status='reserved')
    bought = listing(seller, cat)
    Reservation.objects.create(item=bought.item, buyer=buyer, quantity=1, deposit_amount=0,
                               total_price=Decimal(1000),
                               expires_at=timezone.now() + timedelta(days=1))
    others = [listing(seller, cat) for _ in range(3)]
    got = ids(api(buyer).get(DISCOVER, {'page_size': 50}))
    # Unlike «مقترح لك», what they bought before stays: it is the shop.
    assert set(got) == {bought.id, *(o.id for o in others)}
    assert mine.id not in got and held.id not in got


def test_discover_orders_interest_then_governorate_then_rest_then_other_sex():
    buyer = make_user('o_buyer', gender='male')
    seller = make_user('o_seller')
    place(buyer, 'Basra')
    watches, tools = category('watches-x'), category('tools-x')
    women = category('women-x', audience='women')
    UserCategoryAffinity.objects.create(user=buyer, category=watches, score=4)
    basra = place(seller, 'Basra')
    baghdad = place(seller, 'Baghdad')
    dress = listing(seller, women, location=basra, title='فستان')
    far = listing(seller, tools, location=baghdad, title='بعيد')
    near = listing(seller, tools, location=basra, title='قريب')
    watch = listing(seller, watches, location=baghdad, title='ساعة')
    got = ids(api(buyer).get(DISCOVER))
    assert got == [watch.id, near.id, far.id, dress.id]


def test_discover_is_open_to_guests_and_pages():
    seller = make_user('g_seller')
    cat = category('g-things')
    made = [listing(seller, cat) for _ in range(5)]
    first = api().get(DISCOVER, {'page_size': 2})
    assert first.status_code == 200 and len(first.data['results']) == 2
    assert first.data['next'] is not None
    seen = []
    page = 1
    while True:
        r = api().get(DISCOVER, {'page_size': 2, 'page': page})
        seen += ids(r)
        if r.data['next'] is None:
            break
        page += 1
    assert sorted(seen) == sorted(m.id for m in made)


def test_a_new_account_starts_from_people_of_the_same_sex():
    seller = make_user('c_seller')
    bags, watches = category('c-bags'), category('c-watches')
    for n in ('w1', 'w2'):
        UserCategoryAffinity.objects.create(user=make_user(n, gender='female'),
                                            category=bags, score=1)
    newcomer = make_user('w_new', gender='female')
    watch = listing(seller, watches, title='ساعة')  # newer: would lead on freshness
    bag = listing(seller, bags, title='حقيبة')
    FixedPriceListing.objects.filter(pk=bag.pk).update(created_at=NOW - timedelta(days=3))
    assert ids(api(newcomer).get(DISCOVER))[0] == bag.id
    # A seed, not a claim: the interests prompt still shows.
    assert api(newcomer).get('/api/listings/fixed/recommended/').data['personalized'] is False
    assert watch.id in ids(api(newcomer).get(DISCOVER))


def test_one_person_is_not_a_cohort():
    seller = make_user('s_seller')
    bags, watches = category('s-bags'), category('s-watches')
    UserCategoryAffinity.objects.create(user=make_user('only', gender='female'),
                                        category=bags, score=9)
    bag = listing(seller, bags)
    FixedPriceListing.objects.filter(pk=bag.pk).update(created_at=NOW - timedelta(days=3))
    watch = listing(seller, watches)
    assert ids(api(make_user('n2', gender='female')).get(DISCOVER))[0] == watch.id


# ── gender on the account ──────────────────────────────────────────────

def register(**extra):
    body = {'first_name': 'a', 'last_name': 'b', 'phone': '07701110000',
            'password': PW, 'password2': PW, **extra}
    return APIClient().post('/api/auth/register/', body, format='json')


def test_signing_up_keeps_the_gender():
    r = register(gender='female')
    assert r.status_code in (200, 201), r.data
    assert User.objects.get(phone='+9647701110000').gender == 'female'
    assert r.data['user']['gender'] == 'female'


def test_an_older_app_signs_up_without_it():
    r = register()
    assert r.status_code in (200, 201), r.data
    assert User.objects.get(phone='+9647701110000').gender == ''


def test_a_third_value_is_refused():
    assert register(gender='other').status_code == 400


def test_gender_is_private():
    owner, other = make_user('p_owner', gender='male'), make_user('p_other')
    assert 'gender' not in api(other).get(f'/api/users/{owner.id}/').data


def test_setting_it_drops_the_cached_ordering():
    user = make_user('cache_user')
    api(user).get(DISCOVER)
    assert cache.get(f'discover_listing_ids:{user.id}') is not None
    r = api(user).patch('/api/auth/profile/update/', {'gender': 'male'}, format='json')
    assert r.status_code == 200, r.data
    assert r.data['gender'] == 'male'
    assert cache.get(f'discover_listing_ids:{user.id}') is None
