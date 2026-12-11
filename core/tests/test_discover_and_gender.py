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
    Category, FixedPriceListing, Item, ListingView, Location, Reservation, User,
    UserCategoryAffinity,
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


def listing(owner, cat, *, status='active', location=None, title='منتج', audience=''):
    item = Item.objects.create(owner=owner, title=title, description='d', category=cat,
                               condition='new', quantity=3, status=status,
                               audience=audience, current_location=location)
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


def test_looking_at_womens_bags_lifts_the_penalty_liking_bags_does_not():
    bag, plain = cand(1, cat=5, audience='women'), cand(2, cat=5, audience='all')
    args = dict(affinity={5: 3}, governorate='', now=NOW, gender='male')
    rank([bag, plain], **args)
    assert bag.score == pytest.approx(plain.score - 30)
    rank([bag, plain], crossed={5}, **args)
    assert bag.score == plain.score


def test_the_four_bands():
    args = dict(affinity={7: 2}, governorate='Basra', gender='male')
    assert band(cand(1, cat=7), **args) == BAND_INTEREST
    assert band(cand(1, cat=7, audience='women'), **args) == BAND_OTHER_SEX
    assert band(cand(1, cat=7, audience='women'), crossed={7}, **args) == BAND_INTEREST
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


# ── who the item is for: the seller's choice ────────────────────────────

def shoes_for_each(seller, cat):
    """Women's, for everyone, men's — in this order, so with nothing else to
    go by the newest, the men's, would lead."""
    return (listing(seller, cat, title='نسائي', audience='women'),
            listing(seller, cat, title='للجميع'),
            listing(seller, cat, title='رجالي', audience='men'))


def test_the_sellers_choice_orders_a_category_made_for_everyone():
    seller, shoes = make_user('a_seller'), category('shoes')
    women, every, men = shoes_for_each(seller, shoes)
    assert ids(api(make_user('a_m', 'male')).get(DISCOVER)) == [men.id, every.id, women.id]
    assert ids(api(make_user('a_f', 'female')).get(DISCOVER)) == [women.id, every.id, men.id]


def test_a_man_who_likes_shoes_still_gets_womens_shoes_last():
    seller, shoes, tools = make_user('l_seller'), category('l-shoes'), category('l-tools')
    women, every, men = shoes_for_each(seller, shoes)
    drill = listing(seller, tools)
    buyer = make_user('l_m', 'male')
    UserCategoryAffinity.objects.create(user=buyer, category=shoes, score=5)
    assert ids(api(buyer).get(DISCOVER)) == [men.id, every.id, drill.id, women.id]


def test_opening_one_womens_pair_brings_womens_shoes_up_for_a_month():
    seller, shoes, tools = make_user('v_seller'), category('v-shoes'), category('v-tools')
    women, every, men = shoes_for_each(seller, shoes)
    drill = listing(seller, tools)
    buyer = make_user('v_m', 'male')
    assert api(buyer).post(f'/api/listings/fixed/{women.id}/viewed/').status_code == 200
    got = ids(api(buyer).get(DISCOVER))
    assert got.index(women.id) < got.index(drill.id)

    ListingView.objects.filter(user=buyer).update(viewed_at=timezone.now() - timedelta(days=31))
    cache.clear()
    assert ids(api(buyer).get(DISCOVER))[-1] == women.id


def test_opening_mens_shoes_says_nothing_about_womens():
    seller, shoes = make_user('m_seller'), category('m-shoes')
    women, every, men = shoes_for_each(seller, shoes)
    buyer = make_user('m_m', 'male')
    api(buyer).post(f'/api/listings/fixed/{men.id}/viewed/')
    assert ids(api(buyer).get(DISCOVER))[-1] == women.id


def test_picking_the_whole_of_fashion_is_not_asking_for_womens_clothes():
    """The interests picker offers only the roots."""
    seller = make_user('r_seller')
    fashion, tools = category('fashion'), category('r-tools')
    mens = category('mens', audience='men', parent=fashion)
    womens = category('womens', audience='women', parent=fashion)
    dress, shirt = listing(seller, womens), listing(seller, mens)
    drill = listing(seller, tools)
    buyer = make_user('r_m', 'male')
    UserCategoryAffinity.objects.create(user=buyer, category=fashion, score=5)
    assert ids(api(buyer).get(DISCOVER)) == [shirt.id, drill.id, dress.id]
    r = api(buyer).get('/api/listings/fixed/recommended/')
    assert ids(r) == [shirt.id, drill.id, dress.id]

    # Caring about women's clothing itself does ask for them.
    UserCategoryAffinity.objects.create(user=buyer, category=womens, score=5)
    cache.clear()
    assert ids(api(buyer).get(DISCOVER))[-1] == drill.id


def test_a_tagged_category_speaks_for_those_under_it():
    seller = make_user('u_seller')
    womens = category('u-womens', audience='women')
    dresses, tools = category('u-dresses', parent=womens), category('u-tools')
    dress, drill = listing(seller, dresses), listing(seller, tools)
    buyer = make_user('u_m', 'male')
    assert ids(api(buyer).get(DISCOVER)) == [drill.id, dress.id]
    UserCategoryAffinity.objects.create(user=buyer, category=womens, score=5)
    cache.clear()
    assert ids(api(buyer).get(DISCOVER)) == [dress.id, drill.id]


def test_the_sellers_choice_beats_the_category_for_everyone_included():
    seller = make_user('b_seller')
    womens = category('b-womens', audience='women')
    silent = listing(seller, womens, title='فستان')
    every = listing(seller, womens, title='وشاح', audience='all')
    men = listing(seller, womens, title='بدلة', audience='men')
    assert ids(api(make_user('b_m', 'male')).get(DISCOVER)) == [men.id, every.id, silent.id]


def item_payload(cat, **over):
    return {'title': 'حذاء', 'description': 'حذاء جلد', 'category': cat.id,
            'condition': 'new', 'quantity': 5, **over}


def test_the_seller_says_who_it_is_for_or_leaves_it():
    seller, cat = make_user('w_seller'), category('w-shoes')
    place(seller, 'Basra')
    r = api(seller).post('/api/items/', item_payload(cat, audience='women'), format='json')
    assert r.status_code == 201, r.data
    assert r.data['data']['audience'] == 'women'
    # An older app sends nothing: the item follows its category.
    r = api(seller).post('/api/items/', item_payload(cat), format='json')
    assert r.status_code == 201, r.data
    assert Item.objects.get(pk=r.data['data']['id']).audience == ''
    r = api(seller).post('/api/items/', item_payload(cat, audience='kids'), format='json')
    assert r.status_code == 400


def test_the_seller_changes_it_on_edit_and_other_edits_leave_it():
    seller, cat = make_user('e_seller'), category('e-shoes')
    item = listing(seller, cat, audience='women').item
    url = f'/api/items/{item.id}/'
    assert api(seller).patch(url, {'title': 'جديد'}, format='json').data['audience'] == 'women'
    assert api(seller).patch(url, {'audience': 'all'}, format='json').data['audience'] == 'all'
    item.refresh_from_db()
    assert item.audience == 'all'


def test_the_app_reads_the_tag_of_each_category():
    category('t-women', audience='women')
    category('t-all')
    got = {c['slug']: c['audience'] for c in api().get('/api/categories/').data}
    assert got['t-women'] == 'women' and got['t-all'] == 'all'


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
