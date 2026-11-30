"""The home page, second round: what «مقترح لك» ranks and leaves out, the
interest a view, a search, a chat or an offer leaves behind, «شاهدتها مؤخراً»,
real daily deals, and «في محافظتك»."""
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
from core.services.home_ranking import Candidate, bayes_rating, diversify, rank

pytestmark = pytest.mark.django_db
NOW = timezone.now()


def api(user=None):
    c = APIClient()
    if user is not None:
        c.force_authenticate(user=user)
    return c


def make_user(name):
    return User.objects.create_user(username=name, password='x')


@pytest.fixture
def buyer():
    return make_user('home_buyer')


@pytest.fixture
def seller():
    return make_user('home_seller')


@pytest.fixture
def watches():
    return Category.objects.create(name='ساعات', slug='watches')


@pytest.fixture
def bags():
    return Category.objects.create(name='حقائب', slug='bags')


def place(user, state):
    return Location.objects.create(
        user=user, name='n', address_line1='a', city='c', state=state,
        contact_person='p', contact_phone='07701234567', is_primary=True)


def listing(owner, category, *, price=1000, original=None, title='منتج', status='active',
            daily=False, location=None):
    item = Item.objects.create(owner=owner, title=title, description='d', category=category,
                               condition='new', quantity=3, status=status, is_daily_deal=daily,
                               current_location=location)
    return FixedPriceListing.objects.create(
        item=item, price=Decimal(price), original_price=Decimal(original) if original else None,
        deposit_amount=0, deposit_percentage=0)


def ids(response):
    return [row['id'] for row in response.data['results']]


@pytest.fixture(autouse=True)
def clean_cache():
    cache.clear()
    yield
    cache.clear()


# ── the arithmetic ──────────────────────────────────────────────────────

def cand(pk, *, cat=1, owner=1, rating=0, reviews=0, age_days=0, gov=''):
    return Candidate(pk=pk, category_id=cat, parent_category_id=None, owner_id=owner,
                     rating=rating, reviews=reviews,
                     created_at=NOW - timedelta(days=age_days), governorate=gov)


def test_one_review_does_not_beat_a_hundred():
    assert bayes_rating(4.8, 100) > bayes_rating(5.0, 1)


def test_interest_and_governorate_lift_a_listing():
    ranked = rank([cand(1, cat=1), cand(2, cat=2), cand(3, cat=1, gov='Basra')],
                  affinity={2: 10}, governorate='Basra', now=NOW)
    assert [c.pk for c in ranked][:1] == [2]
    assert [c.pk for c in ranked].index(3) < [c.pk for c in ranked].index(1)


def test_new_items_get_a_lift():
    ranked = rank([cand(1, age_days=60), cand(2, age_days=0)], affinity={}, governorate='', now=NOW)
    assert ranked[0].pk == 2


def test_no_store_three_in_a_row_and_no_category_floods_ten():
    # One store ranked on top with three items of one category, then six
    # others: it is spread, not stacked.
    many = [cand(i, owner=1, cat=1) for i in range(3)] + [cand(10 + i, owner=2 + i, cat=2 + i)
                                                       for i in range(6)]
    out = diversify(many)
    assert len(out) == 9
    assert out[0].owner_id == 1  # the best still leads
    owners = [c.owner_id for c in out]
    assert not any(owners[i] == owners[i + 1] == owners[i + 2] for i in range(len(owners) - 2))
    assert sum(1 for c in out[:10] if c.category_id == 1) <= 3


def test_a_single_store_catalogue_is_not_dropped():
    out = diversify([cand(i, owner=1) for i in range(5)])
    assert sorted(c.pk for c in out) == list(range(5))


# ── «مقترح لك» ──────────────────────────────────────────────────────────

def test_recommended_leaves_out_mine_reserved_and_bought(buyer, seller, watches):
    mine = listing(buyer, watches, title='لي')
    bought = listing(seller, watches, title='اشتريته')
    Reservation.objects.create(item=bought.item, buyer=buyer, quantity=1,
                               deposit_amount=0, total_price=Decimal(1000),
                               expires_at=timezone.now() + timedelta(days=1))
    held = listing(seller, watches, title='محجوز', status='reserved')
    fine = listing(seller, watches, title='متاح')
    got = ids(api(buyer).get('/api/listings/fixed/recommended/'))
    assert fine.id in got
    assert mine.id not in got and bought.id not in got and held.id not in got


def test_recommended_says_whether_it_knows_you(buyer, seller, watches):
    listing(seller, watches)
    r = api(buyer).get('/api/listings/fixed/recommended/')
    assert r.data['personalized'] is False
    UserCategoryAffinity.objects.create(user=buyer, category=watches, score=5)
    cache.clear()
    r = api(buyer).get('/api/listings/fixed/recommended/')
    assert r.data['personalized'] is True
    assert r.data['top_category_ids'] == [watches.id]


def test_recommended_is_open_to_guests(seller, watches):
    listing(seller, watches)
    r = api().get('/api/listings/fixed/recommended/')
    assert r.status_code == 200 and r.data['personalized'] is False


# ── signals ─────────────────────────────────────────────────────────────

def test_opening_a_product_is_remembered_and_counts_once_an_hour(buyer, seller, watches):
    l = listing(seller, watches)
    c = api(buyer)
    assert c.post(f'/api/listings/fixed/{l.id}/viewed/').status_code == 200
    c.post(f'/api/listings/fixed/{l.id}/viewed/')
    assert ListingView.objects.filter(user=buyer, item=l.item).count() == 1
    assert UserCategoryAffinity.objects.get(user=buyer, category=watches).score == 1
    assert ids_of(c.get('/api/listings/fixed/recently_viewed/')) == [l.id]


def ids_of(response):
    return [row['id'] for row in response.data]


def test_recently_viewed_drops_what_cannot_be_bought(buyer, seller, watches):
    l = listing(seller, watches)
    ListingView.objects.create(user=buyer, item=l.item)
    Item.objects.filter(pk=l.item_id).update(status='sold')
    assert ids_of(api(buyer).get('/api/listings/fixed/recently_viewed/')) == []


def test_my_own_product_is_not_a_view(seller, watches):
    l = listing(seller, watches)
    api(seller).post(f'/api/listings/fixed/{l.id}/viewed/')
    assert not ListingView.objects.exists()


def test_a_search_is_interest(buyer, seller, watches):
    listing(seller, watches, title='ساعة ذهبية')
    api(buyer).get('/api/listings/fixed/?search=ساعة')
    assert UserCategoryAffinity.objects.get(user=buyer, category=watches).score == 1


def test_interest_drops_the_cached_picks(buyer, seller, watches, bags):
    listing(seller, bags, title='حقيبة')
    w = listing(seller, watches, title='ساعة')
    c = api(buyer)
    c.get('/api/listings/fixed/recommended/')
    assert cache.get(f'recommended_listing_ids:{buyer.id}') is not None
    c.post(f'/api/listings/fixed/{w.id}/viewed/')
    assert cache.get(f'recommended_listing_ids:{buyer.id}') is None


def test_starting_a_chat_about_an_item_is_interest(buyer, seller, watches):
    l = listing(seller, watches)
    r = api(buyer).post('/api/chats/create_or_get/', {'item_id': l.item_id}, format='json')
    assert r.status_code in (200, 201), r.data
    assert UserCategoryAffinity.objects.get(user=buyer, category=watches).score == 2


# ── deals and nearby ────────────────────────────────────────────────────

def test_deals_are_real_deals(seller, watches):
    plain = listing(seller, watches)
    cut = listing(seller, watches, price=800, original=1000)
    deep = listing(seller, watches, price=500, original=1000)
    pick = listing(seller, watches, daily=True)
    got = ids(api().get('/api/listings/fixed/deals/'))
    assert plain.id not in got
    assert got == [pick.id, deep.id, cut.id]


def test_near_me_is_my_governorate(buyer, seller, watches):
    place(buyer, 'البصرة')
    here = listing(seller, watches, location=place(seller, 'البصرة'))
    there = listing(seller, watches, location=place(make_user('far'), 'نينوى'))
    got = ids(api(buyer).get('/api/listings/fixed/?near_me=true'))
    assert here.id in got and there.id not in got


def test_near_me_without_an_address_is_empty(buyer, seller, watches):
    listing(seller, watches)
    assert ids(api(buyer).get('/api/listings/fixed/?near_me=true')) == []
