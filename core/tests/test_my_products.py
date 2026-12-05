"""منتجاتي: a product with an order still running cannot be deleted, and the
owner's list sends its filter counts on the first page only."""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Category, FixedPriceListing, Item, Reservation, User

pytestmark = pytest.mark.django_db


def api(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


@pytest.fixture
def seller():
    return User.objects.create_user(username='mp_seller', password='x')


@pytest.fixture
def buyer():
    return User.objects.create_user(username='mp_buyer', password='x')


@pytest.fixture
def category():
    return Category.objects.create(name='mp', slug='mp')


def make_item(owner, category, *, status='active', quantity=3, title='منتج'):
    item = Item.objects.create(owner=owner, title=title, description='d', category=category,
                               condition='new', quantity=quantity, status=status)
    FixedPriceListing.objects.create(item=item, price=Decimal('5000'), deposit_amount=0,
                                     deposit_percentage=0)
    return item


def order(item, buyer, status, *, released=False):
    return Reservation.objects.create(
        item=item, buyer=buyer, quantity=1,
        deposit_amount=Decimal('0'), total_price=Decimal('5000'),
        status=status, expires_at=timezone.now() + timedelta(hours=1),
        payment_released_to_seller=released,
    )


# ── deleting ────────────────────────────────────────────────────────────

@pytest.mark.parametrize('status, released', [
    ('pending', False),      # not paid yet
    ('confirmed', False),
    ('completed', False),    # paid, money still held
    ('disputed', False),
])
def test_a_product_with_an_order_running_is_not_deleted(seller, buyer, category,
                                                         status, released):
    item = make_item(seller, category, status='reserved')
    order(item, buyer, status, released=released)

    r = api(seller).delete(f'/api/items/{item.id}/')

    assert r.status_code == 400, r.data
    assert 'طلب لم يكتمل' in r.data['message']
    item.refresh_from_db()
    assert item.status == 'reserved'


@pytest.mark.parametrize('status, released', [
    ('completed', True),     # delivered and paid out
    ('cancelled', False),
    ('expired', False),
    ('refunded', False),
])
def test_a_product_whose_orders_are_over_can_be_deleted(seller, buyer, category,
                                                        status, released):
    item = make_item(seller, category)
    order(item, buyer, status, released=released)

    r = api(seller).delete(f'/api/items/{item.id}/')

    assert r.status_code == 200, r.data
    item.refresh_from_db()
    assert item.status == 'archived'


def test_a_product_never_ordered_is_deleted(seller, category):
    item = make_item(seller, category)
    assert api(seller).delete(f'/api/items/{item.id}/').status_code == 200
    item.refresh_from_db()
    assert item.status == 'archived'


def test_deleting_an_already_deleted_product_stays_quiet(seller, buyer, category):
    # Archived by an admin while an order ran: the app no longer lists it,
    # and a repeated delete must not start refusing.
    item = make_item(seller, category, status='archived')
    order(item, buyer, 'completed')
    assert api(seller).delete(f'/api/items/{item.id}/').status_code == 200


# ── the list ────────────────────────────────────────────────────────────

def test_counts_ride_on_the_first_page_only(seller, category):
    for i in range(25):
        make_item(seller, category, title=f'قطعة {i}')
    c = api(seller)

    first = c.get('/api/items/mine/')
    assert first.data['counts']['all'] == 25
    assert first.data['counts']['active'] == 25

    second = c.get('/api/items/mine/?page=2')
    assert len(second.data['results']) == 5
    assert 'counts' not in second.data
