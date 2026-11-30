"""The dashboard, second round: today against yesterday and last week, the
cash that should be in the drawer, what waits on the seller in chats and
auctions, who looked at the products, and the stock that does not move."""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import (
    AuctionListing, Category, Chat, FixedPriceListing, Item, ListingView, Message, StoreFollow,
    User, UserStore,
)
from ledger.models import LedgerEntry

pytestmark = pytest.mark.django_db


@pytest.fixture
def shop():
    user = User.objects.create_user(username='dash_shop', password='x')
    store = UserStore.objects.create(user=user, name='dash store')
    return user, store


@pytest.fixture
def client(shop):
    c = APIClient()
    c.force_authenticate(user=shop[0])
    return c


def item(owner, *, title='قميص', days_old=0, status='active'):
    category, _ = Category.objects.get_or_create(name='cat', slug='cat')
    it = Item.objects.create(owner=owner, title=title, description='d', category=category,
                             condition='new', quantity=5, status=status)
    if days_old:
        Item.objects.filter(pk=it.pk).update(created_at=timezone.now() - timedelta(days=days_old))
    FixedPriceListing.objects.create(item=it, price=Decimal(1000), deposit_amount=0,
                                     deposit_percentage=0)
    return it


def entry(store, kind, amount, *, days_ago=0, item_=None):
    return LedgerEntry.objects.create(
        store=store, kind=kind, amount=Decimal(amount), item=item_,
        occurred_at=timezone.localtime() - timedelta(days=days_ago))


def dash(client, period='month'):
    r = client.get(f'/api/ledger/dashboard/?period={period}')
    assert r.status_code == 200, r.data
    return r.data


def test_today_against_yesterday_and_the_drawer(client, shop):
    _, store = shop
    entry(store, 'sale_cash', 30000)
    entry(store, 'sale_app', 20000)          # in the wallet, not the drawer
    entry(store, 'payment_in', 5000)
    entry(store, 'expense', 4000)
    entry(store, 'sale_cash', 10000, days_ago=1)
    entry(store, 'sale_cash', 7000, days_ago=7)
    today = dash(client)['today']
    assert Decimal(today['revenue']) == Decimal(50000)
    assert today['sales_count'] == 2
    assert Decimal(today['drawer']) == Decimal(31000)
    assert Decimal(today['yesterday_revenue']) == Decimal(10000)
    assert Decimal(today['last_week_revenue']) == Decimal(7000)


def test_what_waits_in_chats_and_auctions(client, shop):
    owner, _ = shop
    buyer = User.objects.create_user(username='dash_buyer', password='x')
    it = item(owner)
    chat = Chat.objects.create(item=it, buyer=buyer, seller=owner)
    Message.objects.create(chat=chat, sender=buyer, content='متوفر؟')
    Message.objects.create(chat=chat, sender=buyer, content='؟؟')
    Message.objects.create(chat=chat, sender=None, message_type='system', content='—')
    Message.objects.create(chat=chat, sender=buyer, message_type='offer', content='عرض',
                           offer_amount=Decimal(800), offer_status='pending')
    lonely = item(owner, title='ساعة')
    now = timezone.now()
    AuctionListing.objects.create(item=lonely, starting_price=Decimal(1000),
                                  current_price=Decimal(1000), minimum_increment=Decimal(250),
                                  bid_deposit=0, start_time=now - timedelta(hours=1),
                                  end_time=now + timedelta(hours=3), status='active')
    att = dash(client)['attention']
    assert att['unread_chats'] == 1
    assert att['pending_offers'] == 1
    assert att['quiet_auctions'] == 1


def test_who_looked_and_what_they_did_not_buy(client, shop):
    owner, store = shop
    popular = item(owner, title='حقيبة')
    sold = item(owner, title='ساعة')
    for n in range(4):
        viewer = User.objects.create_user(username=f'dash_v{n}', password='x')
        ListingView.objects.create(user=viewer, item=popular)
        ListingView.objects.create(user=viewer, item=sold)
    entry(store, 'sale_cash', 1000, item_=sold)
    StoreFollow.objects.create(store=store, follower=User.objects.create_user(
        username='dash_f', password='x'))
    t = dash(client)['traffic']
    assert t['views'] == 8
    assert t['visitors'] == 4
    assert t['new_followers'] == 1
    assert [r['item_id'] for r in t['looked_not_bought']] == [popular.id]


def test_stale_stock_is_old_and_unsold(client, shop):
    owner, store = shop
    old = item(owner, title='قديم', days_old=60)
    old_but_selling = item(owner, title='يُباع', days_old=60)
    entry(store, 'sale_cash', 1000, days_ago=3, item_=old_but_selling)
    item(owner, title='جديد', days_old=5)
    stale = dash(client)['stale_items']
    assert [r['item_id'] for r in stale] == [old.id]
    assert stale[0]['days'] >= 59
