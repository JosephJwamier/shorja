"""Auctions, second round: amounts read as «25,000 د.ع», the floors under
the opening price and the step, «ذكّرني», auto-bidding up to a ceiling, and
the auction page told when its auction starts, ends or is cancelled."""
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import (
    AuctionListing, AuctionReminder, AutoBid, Bid, Category, Item, Notification, User,
    get_or_create_wallet,
)
from core.money_text import iqd

pytestmark = pytest.mark.django_db


def make_user(name, balance=0):
    u = User.objects.create_user(username=name, password='x')
    if balance:
        w = get_or_create_wallet(u)
        w.balance = Decimal(balance)
        w.save(update_fields=['balance'])
    return u


def api(user):
    c = APIClient()
    c.force_authenticate(user=user)
    return c


@pytest.fixture
def seller():
    return make_user('ar_seller')


@pytest.fixture
def category():
    return Category.objects.create(name='c', slug='c')


def make_auction(seller, category, *, price=10000, step=1000, deposit=0, status='active', starts=None):
    item = Item.objects.create(owner=seller, title='ساعة', description='d', category=category,
                               condition='new', quantity=1, status='active')
    now = timezone.now()
    return AuctionListing.objects.create(
        item=item, starting_price=Decimal(price), current_price=Decimal(price),
        minimum_increment=Decimal(step), bid_deposit=Decimal(deposit),
        start_time=starts or now - timedelta(hours=1), end_time=now + timedelta(days=1), status=status)


@pytest.fixture
def auction(seller, category):
    return make_auction(seller, category)


def bid(user, auction, amount):
    return api(user).post(f'/api/auctions/{auction.id}/place_bid/', {'amount': str(amount)}, format='json')


def set_auto(user, auction, ceiling):
    return api(user).post(f'/api/auctions/{auction.id}/auto-bid/', {'max_amount': str(ceiling)}, format='json')


def leader(auction):
    return Bid.objects.get(auction=auction, is_winning=True)


@pytest.fixture
def room(monkeypatch):
    """Every event sent to an auction page's room."""
    sent = []
    from core import auction_utils
    monkeypatch.setattr(auction_utils, 'broadcast_auction_room',
                        lambda auction_id, event, data: sent.append((auction_id, event, data)))
    return sent


# ---- amounts read like money ------------------------------------------------

def test_iqd_reads_like_money():
    assert iqd(Decimal('25000.00')) == '25,000 د.ع'
    assert iqd(None) == '0 د.ع'
    assert iqd('1250000.5') == '1,250,000 د.ع'


def test_a_low_bid_is_refused_with_readable_amounts(auction):
    r = bid(make_user('b1'), auction, 10500)
    assert r.status_code == 400
    assert r.data['message'] == 'أقل مزايدة 11,000 د.ع، والسعر الحالي 10,000 د.ع'
    assert '.00' not in r.data['message']


def test_an_accepted_bid_reads_like_money(auction):
    r = bid(make_user('b1'), auction, 11000)
    assert r.status_code == 201
    assert r.data['message'] == 'قُبلت مزايدتك 11,000 د.ع وأنت الأعلى الآن'


def test_my_status_reads_like_money(auction):
    a, b = make_user('b1'), make_user('b2')
    bid(a, auction, 11000)
    bid(b, auction, 12000)
    msg = api(a).get(f'/api/auctions/{auction.id}/my_status/').data['message']
    assert msg == 'لست الأعلى. أعلى مزايدة 12,000 د.ع، وينقصك 1,000 د.ع'


# ---- the floors -------------------------------------------------------------

def auction_payload(**over):
    now = timezone.now()
    data = {'starting_price': '5000', 'minimum_increment': '500', 'bid_deposit': '0',
            'start_time': now.isoformat(), 'end_time': (now + timedelta(days=2)).isoformat()}
    data.update(over)
    return data


@pytest.fixture
def draft(seller, category):
    return Item.objects.create(owner=seller, title='هاتف', description='d', category=category,
                               condition='new', quantity=1, status='draft')


@pytest.fixture
def real_floors(settings):
    settings.AUCTION_MIN_STARTING_PRICE = 1000
    settings.AUCTION_MIN_INCREMENT = 250


def test_a_one_dinar_step_is_refused(seller, draft, real_floors):
    r = api(seller).post(f'/api/items/{draft.id}/create_auction/',
                         auction_payload(minimum_increment='1'), format='json')
    assert r.status_code == 400
    assert r.data['message'] == 'أقل زيادة للمزايدة 250 د.ع'


def test_a_tiny_opening_price_is_refused(seller, draft, real_floors):
    r = api(seller).post(f'/api/items/{draft.id}/create_auction/',
                         auction_payload(starting_price='500'), format='json')
    assert r.status_code == 400
    assert r.data['message'] == 'أقل سعر افتتاحي للمزاد 1,000 د.ع'


def test_an_auction_at_the_floors_is_accepted(seller, draft, real_floors):
    r = api(seller).post(f'/api/items/{draft.id}/create_auction/',
                         auction_payload(starting_price='1000', minimum_increment='250'), format='json')
    assert r.status_code == 201, r.data


# ---- «ذكّرني» ---------------------------------------------------------------

@pytest.fixture
def upcoming(seller, category):
    return make_auction(seller, category, status='upcoming', starts=timezone.now() + timedelta(hours=2))


def test_remind_me_and_take_it_back(upcoming):
    u = make_user('fan')
    r = api(u).post(f'/api/auctions/{upcoming.id}/remind-me/')
    assert r.status_code == 200 and r.data['is_reminder_set'] is True
    api(u).post(f'/api/auctions/{upcoming.id}/remind-me/')  # twice is one
    assert AuctionReminder.objects.filter(auction=upcoming, user=u).count() == 1
    assert api(u).get(f'/api/auctions/{upcoming.id}/').data['is_reminder_set'] is True

    api(u).delete(f'/api/auctions/{upcoming.id}/remind-me/')
    assert not AuctionReminder.objects.exists()
    assert api(u).get(f'/api/auctions/{upcoming.id}/').data['is_reminder_set'] is False


def test_no_reminder_for_a_running_auction_or_ones_own(auction, upcoming, seller):
    u = make_user('fan')
    assert api(u).post(f'/api/auctions/{auction.id}/remind-me/').status_code == 400
    assert api(seller).post(f'/api/auctions/{upcoming.id}/remind-me/').status_code == 400


def test_the_reminder_is_sent_once_when_bidding_opens(upcoming, room):
    from core.tasks import activate_upcoming_auctions
    u = make_user('fan')
    api(u).post(f'/api/auctions/{upcoming.id}/remind-me/')
    AuctionListing.objects.filter(id=upcoming.id).update(start_time=timezone.now() - timedelta(seconds=1))

    activate_upcoming_auctions()
    activate_upcoming_auctions()

    sent = Notification.objects.filter(user=u, notification_type='auction_started')
    assert sent.count() == 1
    assert '10,000 د.ع' in sent.get().body
    assert AuctionReminder.objects.get(user=u).sent_at is not None
    assert (upcoming.id, 'auction_started') in [(a, e) for a, e, _ in room]


# ---- the page is told -------------------------------------------------------

def test_the_page_hears_the_auction_end(auction, room):
    from core.tasks import process_ended_auctions
    bid(make_user('b1'), auction, 11000)
    AuctionListing.objects.filter(id=auction.id).update(end_time=timezone.now() - timedelta(seconds=1))
    process_ended_auctions()
    ended = [d for a, e, d in room if a == auction.id and e == 'auction_ended']
    assert ended and ended[0]['winner_username'] == 'b1' and ended[0]['final_price'] == '11000.00'


def test_the_page_hears_an_early_end(auction, seller, room):
    api(seller).post(f'/api/auctions/{auction.id}/end_early/')
    assert any(a == auction.id and e == 'auction_ended' for a, e, _ in room)


def test_the_page_hears_a_cancel(auction, seller, room):
    api(seller).post(f'/api/auctions/{auction.id}/cancel/')
    assert any(a == auction.id and e == 'auction_cancelled' for a, e, _ in room)


# ---- auto-bidding -----------------------------------------------------------

def test_a_ceiling_bids_at_once_one_step_above(auction):
    a = make_user('auto_a')
    r = set_auto(a, auction, 20000)
    assert r.status_code == 200, r.data
    assert r.data['auction']['is_winning'] is True
    assert leader(auction).bidder == a and leader(auction).amount == Decimal('11000')
    assert api(a).get(f'/api/auctions/{auction.id}/').data['my_auto_bid']['max_amount'] == '20000.00'


def test_a_ceiling_answers_a_hand_bid(auction):
    a, b = make_user('auto_a'), make_user('hand_b')
    set_auto(a, auction, 20000)
    r = bid(b, auction, 13000)
    assert r.status_code == 201
    assert r.data['auction']['is_winning'] is False
    assert 'تجاوزك تلقائياً' in r.data['message']
    lead = leader(auction)
    assert lead.bidder == a and lead.amount == Decimal('14000')


def test_a_hand_bid_past_the_ceiling_wins_and_the_ceiling_owner_is_told(auction):
    a, b = make_user('auto_a'), make_user('hand_b')
    set_auto(a, auction, 15000)
    r = bid(b, auction, 16000)
    assert r.data['auction']['is_winning'] is True
    assert leader(auction).bidder == b
    assert not AutoBid.objects.get(user=a).is_active
    assert Notification.objects.filter(user=a, notification_type='auto_bid_exhausted').count() == 1


def test_a_higher_ceiling_wins_at_its_limit_when_a_full_step_does_not_fit(auction):
    a, b = make_user('auto_a'), make_user('auto_b')
    set_auto(a, auction, 20000)
    set_auto(b, auction, 20500)
    lead = leader(auction)
    # One step above a's 20,000 would be 21,000; b's ceiling is 20,500.
    assert lead.bidder == b and lead.amount == Decimal('20500')


def test_a_ceiling_short_of_the_next_bid_stops(auction):
    a, b = make_user('auto_a'), make_user('hand_b')
    set_auto(a, auction, 14500)
    bid(b, auction, 14000)
    # The next bid must be 15,000; a ceiling of 14,500 cannot make it.
    assert leader(auction).bidder == b
    assert not AutoBid.objects.get(user=a).is_active


def test_two_ceilings_settle_in_one_go(auction):
    a, b = make_user('auto_a'), make_user('auto_b')
    set_auto(a, auction, 30000)
    r = set_auto(b, auction, 20000)
    assert r.data['auction']['is_winning'] is False
    lead = leader(auction)
    assert lead.bidder == a and lead.amount == Decimal('21000')
    # Not a step-by-step duel: b's one bid at its ceiling, a's one answer.
    assert Bid.objects.filter(auction=auction).count() <= 3
    assert not AutoBid.objects.get(user=b).is_active


def test_equal_ceilings_go_to_whoever_set_theirs_first(auction):
    a, b = make_user('auto_a'), make_user('auto_b')
    set_auto(a, auction, 20000)
    set_auto(b, auction, 20000)
    lead = leader(auction)
    assert lead.bidder == a and lead.amount == Decimal('20000')


def test_the_auto_bidder_pays_the_deposit_once(seller, category):
    auction = make_auction(seller, category, deposit=2000)
    a, b = make_user('auto_a', balance=50000), make_user('hand_b', balance=50000)
    set_auto(a, auction, 30000)
    bid(b, auction, 13000)
    bid(b, auction, 16000)
    assert get_or_create_wallet(a).balance == Decimal('48000')


def test_no_ceiling_without_the_deposit(seller, category):
    auction = make_auction(seller, category, deposit=2000)
    poor = make_user('poor')
    r = set_auto(poor, auction, 30000)
    assert r.status_code == 400 and 'عربون' in r.data['message']
    assert not AutoBid.objects.exists() and not Bid.objects.exists()


def test_a_ceiling_below_the_next_bid_or_absurdly_high_is_refused(auction):
    a = make_user('auto_a')
    assert set_auto(a, auction, 10500).status_code == 400
    assert set_auto(a, auction, 10_000_000).status_code == 400


def test_the_seller_cannot_set_a_ceiling(auction, seller):
    assert set_auto(seller, auction, 20000).status_code == 403


def test_switching_it_off_keeps_the_bids(auction):
    a, b = make_user('auto_a'), make_user('hand_b')
    set_auto(a, auction, 20000)
    api(a).delete(f'/api/auctions/{auction.id}/auto-bid/')
    bid(b, auction, 13000)
    assert leader(auction).bidder == b
    assert Bid.objects.filter(bidder=a).exists()
    assert api(a).get(f'/api/auctions/{auction.id}/').data['my_auto_bid'] is None


def test_no_ceiling_on_an_upcoming_auction(upcoming):
    assert set_auto(make_user('auto_a'), upcoming, 20000).status_code == 400
