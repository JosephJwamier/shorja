"""متجري, second round: a store the platform shut stays shut, the owner's own
product list (no deleted items, every page, filters with counts), pausing a
fixed-price item, putting a no-bid auction up again, and store numbers that
must be numbers."""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import (
    AuctionListing, AuctionReminder, Category, FixedPriceListing, Item, User, UserStore,
)
from core.phone_utils import clean_store_contact
from core.services.moderation import lift_store_suspension, suspend_store

pytestmark = pytest.mark.django_db


def api(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


@pytest.fixture
def seller():
    return User.objects.create_user(username='st_seller', password='x')


@pytest.fixture
def store(seller):
    return UserStore.objects.create(user=seller, name='متجر', is_active=True)


@pytest.fixture
def category():
    return Category.objects.create(name='c', slug='c')


def make_item(owner, category, *, status='active', title='منتج', quantity=3, price=None):
    item = Item.objects.create(owner=owner, title=title, description='d', category=category,
                               condition='new', quantity=quantity, status=status)
    if price is not None:
        FixedPriceListing.objects.create(item=item, price=Decimal(price), deposit_amount=0,
                                         deposit_percentage=0)
    return item


# ── suspension ──────────────────────────────────────────────────────────

def test_owner_cannot_reopen_a_store_the_platform_suspended(seller, store):
    suspend_store(store)
    store.refresh_from_db()
    assert not store.is_active and store.suspended_by_admin

    r = api(seller).post(f'/api/stores/{store.id}/toggle_active/', {'is_active': 'true'})
    assert r.status_code == 403
    store.refresh_from_db()
    assert not store.is_active


def test_editing_the_store_does_not_reopen_it(seller, store):
    suspend_store(store)
    r = api(seller).patch(f'/api/stores/{store.id}/', {'name': 'متجر', 'is_active': 'true'})
    assert r.status_code in (200, 202)
    store.refresh_from_db()
    assert not store.is_active


def test_owner_pause_is_still_theirs_to_undo(seller, store):
    c = api(seller)
    assert c.post(f'/api/stores/{store.id}/toggle_active/', {'is_active': 'false'}).status_code == 200
    assert c.post(f'/api/stores/{store.id}/toggle_active/', {'is_active': 'true'}).status_code == 200
    store.refresh_from_db()
    assert store.is_active


def test_staff_lift_reopens(store):
    suspend_store(store)
    lift_store_suspension(store)
    store.refresh_from_db()
    assert store.is_active and not store.suspended_by_admin


# ── the owner's list ────────────────────────────────────────────────────

def test_mine_hides_deleted_items_and_counts_each_filter(seller, store, category):
    make_item(seller, category, status='active', price=1000)
    make_item(seller, category, status='draft', price=1000)   # paused
    make_item(seller, category, status='draft')               # never listed
    make_item(seller, category, status='sold', price=1000)
    make_item(seller, category, status='archived', price=1000)

    r = api(seller).get('/api/items/mine/')
    assert r.status_code == 200
    assert r.data['count'] == 4
    assert all(row['status'] != 'archived' for row in r.data['results'])
    assert r.data['counts'] == {
        'all': 4, 'active': 1, 'paused': 1, 'draft': 1, 'reserved': 0, 'sold': 1,
    }

    paused = api(seller).get('/api/items/mine/?filter=paused')
    assert paused.data['count'] == 1


def test_mine_pages_past_twenty_and_searches(seller, store, category):
    for i in range(25):
        make_item(seller, category, title=f'قطعة {i}', price=1000)
    make_item(seller, category, title='ساعة ذهبية', price=1000)
    c = api(seller)
    first = c.get('/api/items/mine/')
    assert first.data['count'] == 26 and first.data['next']
    assert len(c.get('/api/items/mine/?page=2').data['results']) == 6
    assert c.get('/api/items/mine/?q=ساعة').data['count'] == 1


def test_mine_is_only_mine(seller, store, category):
    other = User.objects.create_user(username='st_other', password='x')
    make_item(other, category, price=1000)
    assert api(seller).get('/api/items/mine/').data['count'] == 0


def test_store_total_items_leaves_deleted_out(seller, store, category):
    make_item(seller, category, price=1000)
    make_item(seller, category, status='archived', price=1000)
    r = api(seller).get('/api/stores/my_store/')
    assert r.data['data']['total_items'] == 1


# ── pause / resume ──────────────────────────────────────────────────────

def test_pause_and_resume_a_fixed_price_item(seller, store, category):
    item = make_item(seller, category, price=5000)
    c = api(seller)
    assert c.post(f'/api/items/{item.id}/set_paused/', {'paused': True}, format='json').status_code == 200
    item.refresh_from_db()
    assert item.status == 'draft' and item.fixed_listing.price == Decimal('5000')
    assert c.post(f'/api/items/{item.id}/set_paused/', {'paused': False}, format='json').status_code == 200
    item.refresh_from_db()
    assert item.status == 'active'


def test_resume_refuses_an_empty_item(seller, store, category):
    item = make_item(seller, category, status='draft', quantity=0, price=5000)
    r = api(seller).post(f'/api/items/{item.id}/set_paused/', {'paused': False}, format='json')
    assert r.status_code == 400


def test_pause_is_the_owners_only_and_fixed_price_only(seller, store, category):
    item = make_item(seller, category, price=5000)
    other = User.objects.create_user(username='st_other2', password='x')
    assert api(other).post(f'/api/items/{item.id}/set_paused/', {'paused': True},
                           format='json').status_code == 403
    unlisted = make_item(seller, category)
    assert api(seller).post(f'/api/items/{unlisted.id}/set_paused/', {'paused': True},
                            format='json').status_code == 400


# ── relisting an auction ────────────────────────────────────────────────

def _ended_auction(seller, category, *, status='ended'):
    item = make_item(seller, category, status='draft', quantity=1)
    now = timezone.now()
    return AuctionListing.objects.create(
        item=item, starting_price=Decimal(10000), current_price=Decimal(10000),
        minimum_increment=Decimal(1000), bid_deposit=0,
        start_time=now - timedelta(days=2), end_time=now - timedelta(days=1), status=status)


def _relist(user, auction, end):
    now = timezone.now()
    return api(user).patch(
        f'/api/items/{auction.item_id}/update_auction/{auction.id}/',
        {'start_time': (now + timedelta(minutes=5)).isoformat(), 'end_time': end.isoformat()},
        format='json')


@pytest.mark.parametrize('status', ['ended', 'cancelled'])
def test_a_no_bid_auction_goes_up_again(seller, store, category, status):
    auction = _ended_auction(seller, category, status=status)
    AuctionReminder.objects.create(auction=auction, user=seller)
    r = _relist(seller, auction, timezone.now() + timedelta(days=2))
    assert r.status_code == 200, r.data
    auction.refresh_from_db()
    auction.item.refresh_from_db()
    assert auction.status == 'upcoming'
    assert auction.item.status == 'active'
    assert not AuctionReminder.objects.filter(auction=auction).exists()


def test_relist_needs_a_future_end(seller, store, category):
    auction = _ended_auction(seller, category)
    r = _relist(seller, auction, timezone.now() - timedelta(minutes=1))
    assert r.status_code == 400


def test_a_sold_auction_cannot_go_up_again(seller, store, category):
    auction = _ended_auction(seller, category)
    auction.winner = User.objects.create_user(username='st_winner', password='x')
    auction.save(update_fields=['winner'])
    r = _relist(seller, auction, timezone.now() + timedelta(days=2))
    assert r.status_code == 400


# ── store numbers ───────────────────────────────────────────────────────

@pytest.mark.parametrize('raw, whatsapp, expected', [
    ('0770 123 4567', False, '+9647701234567'),
    ('07701234567', True, '+9647701234567'),
    ('017123456', False, '017123456'),       # Baghdad landline
    ('+971501234567', True, '+971501234567'),
    ('', True, ''),
])
def test_store_numbers_are_cleaned(raw, whatsapp, expected):
    assert clean_store_contact(raw, whatsapp=whatsapp) == expected


@pytest.mark.parametrize('raw, whatsapp', [
    ('call me', False),
    ('017123456', True),     # a landline cannot hold WhatsApp
    ('12', False),
])
def test_bad_store_numbers_are_refused(raw, whatsapp):
    with pytest.raises(ValueError):
        clean_store_contact(raw, whatsapp=whatsapp)


def test_store_edit_refuses_a_word_for_a_number(seller, store):
    r = api(seller).patch(f'/api/stores/{store.id}/', {'whatsapp_number': 'abc'})
    assert r.status_code == 400
