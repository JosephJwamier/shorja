"""Editing a fixed price from «منتجاتي»: an old discount must not block a new
price, switching the discount off clears it, the reason for a refusal is
said plainly, and the app is told which items have a fixed price at all."""
from decimal import Decimal
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import AuctionListing, Category, FixedPriceListing, Item, User

pytestmark = pytest.mark.django_db


@pytest.fixture
def seller():
    return User.objects.create_user(username='lp_seller', password='x')


@pytest.fixture
def category():
    return Category.objects.create(name='c', slug='c')


def make_item(seller, category, **extra):
    return Item.objects.create(owner=seller, title='قميص', description='d', category=category,
                               condition='new', quantity=3, status='active', **extra)


@pytest.fixture
def discounted(seller, category):
    item = make_item(seller, category)
    FixedPriceListing.objects.create(item=item, price=Decimal('20000'),
                                     original_price=Decimal('25000'),
                                     deposit_percentage=Decimal('10'))
    return item


def api(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


def patch(user, item, data, fmt='multipart'):
    return api(user).patch(f'/api/items/{item.id}/update_fixed_listing/', data, format=fmt)


def test_raising_the_price_past_an_old_discount_ends_the_discount(seller, discounted):
    # What the app before this fix sends: the price alone.
    r = patch(seller, discounted, {'price': '30000'})
    assert r.status_code == 200, r.data
    listing = FixedPriceListing.objects.get(item=discounted)
    assert listing.price == Decimal('30000') and listing.original_price is None


def test_switching_the_discount_off_clears_it(seller, discounted):
    # What the app sends now: an empty original price when there is no discount.
    r = patch(seller, discounted, {'price': '22000', 'original_price': ''})
    assert r.status_code == 200, r.data
    listing = FixedPriceListing.objects.get(item=discounted)
    assert listing.price == Decimal('22000') and listing.original_price is None


def test_a_discount_can_still_be_set(seller, discounted):
    r = patch(seller, discounted, {'price': '18000', 'original_price': '24000'})
    assert r.status_code == 200, r.data
    listing = FixedPriceListing.objects.get(item=discounted)
    assert listing.original_price == Decimal('24000') and listing.price == Decimal('18000')


def test_a_discount_above_its_reference_is_refused_in_arabic(seller, discounted):
    r = patch(seller, discounted, {'price': '26000', 'original_price': '24000'})
    assert r.status_code == 400
    assert r.data['message'] == 'السعر بعد الخصم يجب أن يكون أقل من السعر قبل الخصم'


def test_the_refusal_says_the_real_reason(seller, discounted, settings):
    settings.MIN_ITEM_PRICE = 250  # conftest lowers it to 0 for every other test
    r = patch(seller, discounted, {'price': '10'})
    assert r.status_code == 400
    assert 'أقل سعر مسموح' in r.data['message']


def test_deposit_follows_the_new_price(seller, discounted):
    patch(seller, discounted, {'price': '30000'})
    assert FixedPriceListing.objects.get(item=discounted).deposit_amount == Decimal('3000')


def test_items_say_how_they_are_listed(seller, category, discounted):
    auctioned = make_item(seller, category)
    now = timezone.now()
    AuctionListing.objects.create(
        item=auctioned, starting_price=Decimal('1000'), current_price=Decimal('1000'),
        minimum_increment=Decimal('500'), bid_deposit=Decimal('0'),
        start_time=now, end_time=now + timedelta(days=1), status='active')
    unlisted = make_item(seller, category, )
    rows = {row['id']: row['listing_type']
            for row in api(seller).get(f'/api/items/?owner={seller.id}').data['results']}
    assert rows[discounted.id] == 'fixed'
    assert rows[auctioned.id] == 'auction'
    assert rows[unlisted.id] is None
