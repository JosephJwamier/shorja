"""ما بقي معلّقاً بلا شركة توصيل، وتذكيرات تقول ما ليس صحيحاً (2026-11-27)."""
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from core.models import DeliveryCompany, InstallmentPlan, Reservation, Wallet
from core.tasks import (
    auto_complete_unclaimed_auction_reservations, remind_to_complete_reservation,
    send_pending_reservation_reminders,
)
from core.tests.test_money_faults import bal, res, user, w, win  # noqa

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def clean():
    cache.clear()
    yield
    cache.clear()


def lapsed(w):
    return win(w, expires_at=timezone.now() - timedelta(hours=1))


# ---- an unclaimed auction win, with nobody to collect the rest

def test_no_courier_the_rest_is_paid_from_the_wallet(w):
    r = lapsed(w)
    auto_complete_unclaimed_auction_reservations()
    r.refresh_from_db()
    assert (r.status, r.is_deposit_only) == ('completed', False)
    # 1000 of the bid deposit while bidding, the other 1000 now.
    assert bal(w.buyer) == D(4998000)


def test_no_courier_and_no_money_the_win_is_off(w):
    r = lapsed(w)
    Wallet.objects.filter(user=w.buyer).update(balance=0)
    with patch('core.notifications.notify_push') as push:
        auto_complete_unclaimed_auction_reservations()
    r.refresh_from_db()
    assert r.status == 'cancelled'
    assert bal(w.seller) == D(1000)  # the deposit, as when a winner backs out
    r.item.refresh_from_db()
    assert r.item.status == 'draft'
    assert {c.args[0] for c in push.call_args_list} == {w.buyer, w.seller}


def test_with_a_courier_the_deposit_default_stays(w):
    DeliveryCompany.objects.create(name='dc', account=user('dc'), is_active=True)
    r = lapsed(w)
    auto_complete_unclaimed_auction_reservations()
    r.refresh_from_db()
    assert (r.status, r.is_deposit_only) == ('completed', True)
    assert bal(w.buyer) == D(4999000)


# ---- a buyer waiting on an installment review is not told their order ends

def requested(w):
    r = res(w)
    InstallmentPlan.objects.create(
        reservation=r, buyer=w.buyer, provider='qicard', reference='X', state='requested', principal=1, months=10,
        customer_fee_percent=0, customer_fee_amount=0, total_payable=1, monthly_amount=1, merchant_fee_percent=0,
        merchant_fee_amount=0, platform_settlement=1, seller_fee_amount=0, expires_at=timezone.now() + timedelta(days=3))
    return r


def test_the_periodic_reminder_skips_an_installment_request(w):
    soon = timezone.now() + timedelta(hours=4)
    Reservation.objects.filter(pk=requested(w).pk).update(expires_at=soon)
    plain = res(w, buyer=user('b3', 1), expires_at=soon)
    with patch('core.notifications.notify_reservation_expiring') as remind:
        send_pending_reservation_reminders()
    assert [c.args[0].pk for c in remind.call_args_list] == [plain.pk]


def test_the_one_hour_reminder_skips_it_too(w):
    r = requested(w)
    with patch('core.notifications.notify_complete_your_reservation') as remind:
        assert 'installment' in remind_to_complete_reservation(r.id)
    remind.assert_not_called()


# ---- what the order page offers matches what the server will do

def seen_by(u, r):
    from core.tests.test_money_faults import api
    return api(u).get(f'/api/reservations/{r.id}/').data


def test_handed_over_the_buyer_can_confirm_even_with_a_courier(w):
    DeliveryCompany.objects.create(name='dc', account=user('dc'), is_active=True)
    r = res(w, status='completed', completed_at=timezone.now())
    assert seen_by(w.buyer, r)['can_approve'] is False
    Reservation.objects.filter(pk=r.pk).update(handed_over_at=timezone.now())
    assert seen_by(w.buyer, r)['can_approve'] is True
    assert seen_by(w.seller, r)['can_request_payment_release'] is True


def test_a_deposit_order_is_not_offered_a_confirm_it_would_refuse(w):
    r = res(w, status='completed', completed_at=timezone.now(), is_deposit_only=True)
    assert seen_by(w.buyer, r)['can_approve'] is False


# ---- a live sale with no courier is paid in full

def live_setup():
    # The helpers only: test_live_shopping's autouse courier must not come along.
    from core.tests.test_live_shopping import (
        make_category, make_item, make_queue_item, make_session, make_store, make_user,
    )
    from core.models import Location
    owner = make_user('live_owner')
    buyer = make_user('live_buyer')
    Location.objects.create(user=buyer, name='h', address_line1='x', city='Baghdad', state='بغداد',
                            country='Iraq', contact_person='p', contact_phone='1')
    session = make_session(make_store(owner), status='live')
    item = make_item(owner, make_category(), quantity=5)
    entry = make_queue_item(session, item, price='100.00', deposit='20.00')
    Wallet.objects.filter(user=buyer).delete()
    from core.models import get_or_create_wallet
    get_or_create_wallet(buyer).credit(D('1000'))
    return buyer, session, entry


def live_reserve(buyer, session, entry, **extra):
    from core.tests.test_live_shopping import make_screenshot
    from core.tests.test_money_faults import api
    body = {'queue_item_id': entry.id, 'quantity': 1, 'screenshot': make_screenshot(), **extra}
    return api(buyer).post(f'/api/live-sessions/{session.id}/reserve/', body, format='multipart')


def test_live_without_a_courier_charges_the_whole_price(w):
    buyer, session, entry = live_setup()
    x = live_reserve(buyer, session, entry, pay_in_full='true')
    assert x.status_code == 201, x.data
    r = Reservation.objects.get(buyer=buyer)
    assert (r.status, r.is_deposit_only) == ('completed', False)
    assert bal(buyer) == D('900')


def test_an_old_app_is_told_to_update_rather_than_charged_unseen(w):
    buyer, session, entry = live_setup()
    x = live_reserve(buyer, session, entry)
    assert x.status_code == 400 and x.data['code'] == 'update_app'
    assert bal(buyer) == D('1000') and not Reservation.objects.filter(buyer=buyer).exists()


def test_the_queue_says_whether_the_price_is_paid_now(w):
    from core.serializers import LiveSessionItemSerializer
    _, _, entry = live_setup()
    assert LiveSessionItemSerializer(entry).data['pay_in_full'] is True
    DeliveryCompany.objects.create(name='dc', account=user('dc'), is_active=True)
    assert LiveSessionItemSerializer(entry).data['pay_in_full'] is False


# ---- token prices make neither a sale nor a store's reputation

@pytest.fixture
def real_floors(settings):
    settings.MIN_ITEM_PRICE = 250
    settings.MIN_TRUSTED_SALE = 5000


def confirmed_sale(w, price):
    r = res(w, total_price=D(price), status='confirmed', completed_at=timezone.now(),
            payment_released_to_seller=True, payment_released_at=timezone.now())
    return r


def test_a_price_under_the_floor_is_refused(w, real_floors):
    from core.serializers import FixedPriceListingCreateSerializer, MessageOfferSerializer
    assert not FixedPriceListingCreateSerializer(data={'price': '100', 'deposit_percentage': 10}).is_valid()
    assert FixedPriceListingCreateSerializer(data={'price': '250', 'deposit_percentage': 10}).is_valid()
    assert not MessageOfferSerializer(data={'offer_amount': '1', 'quantity': 1}).is_valid()
    assert MessageOfferSerializer(data={'offer_amount': '250', 'quantity': 1}).is_valid()


def test_token_sales_do_not_raise_a_store_level(w, real_floors):
    from core.models import UserStore
    from core.services.store_badges import store_stats
    store = UserStore.objects.create(user=w.seller, name='s', is_active=True)
    for _ in range(3):
        confirmed_sale(w, 1000)
    confirmed_sale(w, 5000)
    assert store_stats(store)['sales'] == 1


def test_a_token_purchase_earns_no_review(w, real_floors):
    from core.serializers import has_bought
    confirmed_sale(w, 1000)
    assert has_bought(w.buyer, owner=w.seller) is False
    confirmed_sale(w, 5000)
    assert has_bought(w.buyer, owner=w.seller) is True


def test_an_order_handed_over_in_person_can_be_reviewed(w):
    from core.serializers import has_bought
    res(w, status='completed', completed_at=timezone.now(), handed_over_at=timezone.now())
    assert has_bought(w.buyer, item=w.item) is True


# ---- a closed store sells nothing, on air included

def closed_live(w):
    from core.models import LiveSession, UserStore
    store = UserStore.objects.create(user=w.seller, name='s', is_active=True)
    session = LiveSession.objects.create(store=store, title='t', status='live', started_at=timezone.now())
    return store, session


def test_closing_a_store_ends_its_stream(w):
    from core.services.moderation import close_store
    store, session = closed_live(w)
    close_store(store)
    session.refresh_from_db()
    assert session.status != 'live' and not store.is_active


def test_the_owner_closing_it_ends_the_stream_too(w):
    from core.tests.test_money_faults import api
    store, session = closed_live(w)
    x = api(w.seller).post(f'/api/stores/{store.id}/toggle_active/', {'is_active': 'false'})
    assert x.status_code == 200, x.data
    store.refresh_from_db(); session.refresh_from_db()
    assert not store.is_active and session.status != 'live'


def test_a_closed_store_cannot_go_live(w):
    from core.models import LiveSession, UserStore
    from core.tests.test_money_faults import api
    UserStore.objects.create(user=w.seller, name='s', is_active=False)
    x = api(w.seller).post('/api/live-sessions/', {'title': 't', 'start_immediately': True}, format='json')
    # IsStoreOwner turns a closed store away first (403); the view's own
    # store_closed check is the same rule for a scheduled session's go_live.
    assert x.status_code in (400, 403)
    assert not LiveSession.objects.filter(store__user=w.seller).exists()


def test_a_closed_stores_stream_is_hidden(w):
    from core.models import UserStore
    from core.tests.test_money_faults import api
    store, session = closed_live(w)
    UserStore.objects.filter(pk=store.pk).update(is_active=False)
    lives = api(w.buyer).get('/api/live-sessions/').data
    rows = lives.get('results', lives) if isinstance(lives, dict) else lives
    assert all(r['id'] != session.id for r in rows)


def test_no_bid_on_a_closed_stores_auction(w):
    from core.models import UserStore
    from core.tests.test_money_faults import api, auction
    a = auction(w, deposit=0)
    a.status = 'active'; a.end_time = timezone.now() + timedelta(days=1); a.save()
    UserStore.objects.create(user=w.seller, name='s', is_active=False)
    x = api(w.buyer).post(f'/api/auctions/{a.id}/place_bid/', {'amount': '5000'}, format='json')
    assert x.status_code == 400, x.data


# ---- auction news reaches the phone, not only an open screen

def pushed(push):
    return [(c.args[0].pk, c.kwargs['data']['type']) for c in push.call_args_list]


def test_a_bid_tells_the_seller_and_the_one_overtaken(w):
    from core.tests.test_seventh_audit import auc, bid
    a = auc(w)
    with patch('core.notifications.notify_push') as push:
        assert bid(w.buyer, a, 2000) == 201
        assert bid(w.buyer2, a, 3000) == 201
    sent = pushed(push)
    assert (w.seller.pk, 'new_bid') in sent
    assert (w.buyer.pk, 'outbid') in sent
    assert (w.buyer2.pk, 'outbid') not in sent


def test_the_end_tells_the_losers_and_a_bidless_end_tells_the_seller(w):
    from core.tests.test_seventh_audit import auc, bid, end
    a = auc(w)
    bid(w.buyer, a, 2000); bid(w.buyer2, a, 3000)
    with patch('core.notifications.notify_push') as push:
        end(a)
    assert (w.buyer.pk, 'auction_lost') in pushed(push)

    empty = auc(w)
    with patch('core.notifications.notify_push') as push:
        end(empty)
    assert (w.seller.pk, 'auction_no_winner') in pushed(push)


def test_bidders_hear_once_that_the_end_is_near(w):
    from core.models import AuctionListing
    from core.tasks import remind_auctions_ending_soon
    from core.tests.test_seventh_audit import auc, bid
    a = auc(w)
    bid(w.buyer, a, 2000)
    AuctionListing.objects.filter(pk=a.pk).update(end_time=timezone.now() + timedelta(minutes=12))
    with patch('core.notifications.notify_push') as push:
        remind_auctions_ending_soon()
    assert (w.buyer.pk, 'auction_ending_soon') in pushed(push)
    AuctionListing.objects.filter(pk=a.pk).update(end_time=timezone.now() + timedelta(minutes=7))
    with patch('core.notifications.notify_push') as push:
        remind_auctions_ending_soon()
    assert push.call_count == 0


# ---- the news that moves money reaches the phone

def test_both_sides_hear_how_a_dispute_ended(w):
    from django.db import transaction
    from core.models import Dispute
    from core.services.disputes import resolve_dispute
    from core.wallet_utils import complete_reservation
    r = res(w)
    with transaction.atomic():
        complete_reservation(r, 'full')
    d = Dispute.objects.create(item=w.item, reservation=r, complainant=w.buyer, defendant=w.seller,
                               title='t', description='d', status='open')
    Reservation.objects.filter(pk=r.pk).update(status='disputed')
    with patch('core.notifications.notify_push') as push, \
            patch('django.db.transaction.on_commit', side_effect=lambda f, **_: f()):
        resolve_dispute(d, resolution_action='refund_buyer', resolution='السلعة معيبة')
    sent = pushed(push)
    assert (w.buyer.pk, 'dispute_resolved') in sent and (w.seller.pk, 'dispute_resolved') in sent


def test_the_seller_hears_the_money_arrived(w):
    from django.db import transaction
    from core.tests.test_money_faults import api
    from core.wallet_utils import complete_reservation
    r = res(w)
    with transaction.atomic():
        complete_reservation(r, 'full')
    from core.tasks import send_payment_release_notification
    with patch('core.notifications.notify_push') as push, \
            patch('django.db.transaction.on_commit', side_effect=lambda f, **_: f()), \
            patch.object(send_payment_release_notification, 'delay',
                         side_effect=lambda *a, **k: send_payment_release_notification(*a, **k)):
        assert api(w.buyer).post(f'/api/reservations/{r.id}/approve_and_release_payment/').status_code == 200
    assert (w.seller.pk, 'payment_released') in pushed(push)


def test_an_expired_reservation_tells_its_buyer(w):
    from core.tasks import process_expired_reservations
    r = res(w, expires_at=timezone.now() - timedelta(hours=1))
    with patch('core.notifications.notify_push') as push, \
            patch('django.db.transaction.on_commit', side_effect=lambda f, **_: f()):
        process_expired_reservations()
    assert (w.buyer.pk, 'reservation_expired') in pushed(push)
    r.refresh_from_db()
    assert r.status == 'expired'


# ---- a coupon the platform grants comes out of the platform's money

def platform_coupon_sale(w, funded=True):
    from django.db import transaction
    from core.models import CouponCollection, StoreCoupon, UserStore
    from core.wallet_utils import complete_reservation
    st = UserStore.objects.create(user=w.seller, name='s', is_active=True)
    c = StoreCoupon.objects.create(store=st, code='G', amount=D(5000), min_order_amount=0, platform_funded=funded)
    from core.tests.test_money_faults import P
    # As booking does: the platform's promise is fixed on the order (platform_subsidy).
    r = res(w, total_price=P - D(5000), coupon_discount=D(5000), platform_commission_amount=D(0),
            platform_subsidy=D(5000) if funded else D(0),
            applied_coupon=CouponCollection.objects.create(coupon=c, user=w.buyer))
    with transaction.atomic():
        complete_reservation(r, 'full')
    return r


def test_the_seller_gets_the_full_price_of_a_platform_coupon_sale(w):
    from django.db import transaction
    from core.services.commission import platform_account
    from core.tests.test_money_faults import P, total
    from core.wallet_utils import release_reservation_payment
    r = platform_coupon_sale(w)
    # The buyer's payment sits in escrow, in no wallet, until release.
    before = total() + r.amount_charged
    with transaction.atomic():
        release_reservation_payment(r)
    assert bal(w.seller) == P            # the price the buyer paid, and the discount
    assert bal(platform_account()) == D(-5000)
    assert total() == before              # money moved, none was made


def test_a_stores_own_coupon_is_still_the_stores(w):
    from django.db import transaction
    from core.tests.test_money_faults import P
    from core.wallet_utils import release_reservation_payment
    r = platform_coupon_sale(w, funded=False)
    with transaction.atomic():
        release_reservation_payment(r)
    assert bal(w.seller) == P - D(5000)


def test_a_refund_after_release_gives_the_platform_its_discount_back(w):
    from django.db import transaction
    from core.services.commission import platform_account
    from core.wallet_utils import claw_back_release, release_reservation_payment
    r = platform_coupon_sale(w)
    with transaction.atomic():
        release_reservation_payment(r)
        claw_back_release(r, r.amount_charged)
    assert bal(platform_account()) == D(0) and bal(w.seller) == D(0)


# ---- the schedule lives in one place, and the setup command is safe to repeat

def test_store_levels_and_the_weekly_cleanups_are_scheduled():
    from django.conf import settings
    tasks = {e['task'] for e in settings.CELERY_BEAT_SCHEDULE.values()}
    assert {'core.tasks.recompute_store_levels', 'core.tasks.purge_archived_items',
            'core.tasks.decay_category_affinities'} <= tasks


def test_running_setup_celery_tasks_twice_keeps_every_task(db):
    from django.conf import settings
    from django.core.management import call_command
    from django_celery_beat.models import PeriodicTask
    call_command('setup_celery_tasks')
    call_command('setup_celery_tasks')
    names = set(PeriodicTask.objects.values_list('name', flat=True))
    assert set(settings.CELERY_BEAT_SCHEDULE) <= names


# ---- held wholesale money: the other side hears when it moves

def test_the_seller_hears_the_held_money_was_released(w):
    from core.tests.test_wholesale_money import act, approve, ask
    t = approve(w, ask(w, 2))
    with patch('core.notifications.notify_push') as push, \
            patch('django.db.transaction.on_commit', side_effect=lambda f, **_: f()):
        act(w.buyer, t, 'confirm_received')
    assert any(c.args[0].pk == w.seller.pk and 'transfer_id' in c.kwargs['data']
               for c in push.call_args_list)


def test_the_reseller_hears_the_refund_came_back(w):
    from core.tests.test_wholesale_money import act, approve, ask
    t = approve(w, ask(w, 2))
    act(w.buyer, t, 'request_refund')
    with patch('core.notifications.notify_push') as push, \
            patch('django.db.transaction.on_commit', side_effect=lambda f, **_: f()):
        act(w.seller, t, 'accept_refund')
    assert any(c.args[0].pk == w.buyer.pk for c in push.call_args_list)


# ---- a reservation made through a representative reaches the owner's phone

def test_the_owner_is_pushed_about_a_representative_reservation(w):
    from core.tasks import send_reservation_created_notification
    r = res(w, representative=w.rep)
    with patch('core.notifications.notify_push') as push:
        send_reservation_created_notification(r.id, w.seller.id)
    assert any(c.args[0].pk == w.seller.pk for c in push.call_args_list)


# ---- coupons: a set number, for verified numbers only

def a_store_coupon(w, **kw):
    from core.models import StoreCoupon, UserStore
    st = UserStore.objects.filter(user=w.seller).first() or UserStore.objects.create(
        user=w.seller, name='s', is_active=True)
    return st, StoreCoupon.objects.create(store=st, code=kw.pop('code', 'C'), amount=D(1000), **kw)


def collect(u, st, c):
    from core.tests.test_money_faults import api
    return api(u).post(f'/api/stores/{st.id}/coupons/{c.id}/collect/')


def verified(*users):
    from core.models import User
    for u in users:
        u.phone_verified = True
        User.objects.filter(pk=u.pk).update(phone_verified=True)


def test_an_unverified_number_cannot_collect_or_use_a_coupon(w):
    from core.models import CouponCollection
    from core.tests.test_money_faults import api
    st, c = a_store_coupon(w)
    x = collect(w.buyer, st, c)
    assert x.status_code == 400 and x.data['code'] == 'phone_unverified'
    # collected before the rule: still not usable
    cc = CouponCollection.objects.create(coupon=c, user=w.buyer)
    x = api(w.buyer).post('/api/reservations/create_reservation/', {
        'item_id': w.item.id, 'quantity': 1, 'delivery_location_id': w.loc.id,
        'coupon_collection_id': cc.id}, format='json')
    assert x.status_code == 400 and x.data['code'] == 'phone_unverified'


def test_a_limited_coupon_runs_out_and_each_person_gets_one(w):
    st, c = a_store_coupon(w, max_uses=1)
    verified(w.buyer, w.buyer2)
    assert collect(w.buyer, st, c).status_code == 200
    assert collect(w.buyer, st, c).status_code == 200  # again: still the one
    assert c.collections.count() == 1
    x = collect(w.buyer2, st, c)
    assert x.status_code == 400 and x.data['code'] == 'coupon_exhausted'


def test_a_second_coupon_from_the_same_store_is_still_collectable(w):
    st, first = a_store_coupon(w, code='A')
    _, second = a_store_coupon(w, code='B')
    verified(w.buyer)
    assert collect(w.buyer, st, first).status_code == 200
    assert collect(w.buyer, st, second).status_code == 200


def test_reward_coupons_are_counted_and_the_store_cannot_change_the_count(w):
    from core.models import UserStore
    from core.services.store_badges import REWARD_COUPON, grant_reward_coupon
    from core.tests.test_money_faults import api
    st = UserStore.objects.create(user=w.seller, name='s', is_active=True)
    c = grant_reward_coupon(st)
    assert c.platform_funded and c.max_uses == REWARD_COUPON['max_uses']
    x = api(w.seller).patch(f'/api/stores/{st.id}/coupons/{c.id}/', {'max_uses': 100000}, format='json')
    assert x.status_code == 403 and x.data['code'] == 'platform_coupon'
    x = api(w.seller).patch(f'/api/stores/{st.id}/coupons/{c.id}/', {'platform_funded': False}, format='json')
    c.refresh_from_db()
    assert c.platform_funded


def test_a_store_sets_its_own_count_or_none(w):
    from core.models import UserStore
    from core.tests.test_money_faults import api
    st = UserStore.objects.create(user=w.seller, name='s', is_active=True)
    x = api(w.seller).post(f'/api/stores/{st.id}/coupons/', {'code': 'M', 'amount': '1000', 'max_uses': 20}, format='json')
    assert x.status_code == 201 and x.data['data']['max_uses'] == 20 and x.data['data']['remaining'] == 20
    x = api(w.seller).post(f'/api/stores/{st.id}/coupons/', {'code': 'N', 'amount': '1000'}, format='json')
    assert x.status_code == 201 and x.data['data']['max_uses'] is None


def test_the_coupon_says_why_it_cannot_be_collected_before_the_tap(w):
    from core.tests.test_money_faults import api
    st, c = a_store_coupon(w, max_uses=1)
    seen = lambda u: api(u).get(f'/api/stores/{st.id}/coupons/').data['data']
    assert seen(w.buyer)[0]['collect_blocker'] == 'phone_unverified'
    verified(w.buyer, w.buyer2)
    assert seen(w.buyer)[0]['collect_blocker'] is None
    assert collect(w.buyer, st, c).status_code == 200
    assert seen(w.buyer)[0]['collect_blocker'] is None      # theirs already
    assert seen(w.buyer2) == []                             # none left for others


# ---- the dashboard tells the platform's money from the representatives'

def test_the_dashboard_splits_platform_income_from_rep_commissions(w):
    from core.models import Transaction
    from core.services.analytics import _compute_dashboard_data
    from core.services.commission import platform_account
    from core.wallet_utils import credit_earnings
    platform = platform_account()
    credit_earnings(platform, D(3000), 'commission')
    credit_earnings(w.rep, D(500), 'commission')
    Transaction.objects.create(user=platform, transaction_type='coupon_subsidy', amount=D(1000), status='completed')
    data = _compute_dashboard_data()
    assert data['commissions']['total'] == D(500)
    assert data['platform_income']['commission'] == D(3000)
    assert data['platform_income']['net'] == D(2000)


def test_the_platform_going_below_zero_is_not_an_anomaly(w):
    from core.models import Wallet
    from core.services.analytics import _wallet_anomaly_count
    from core.services.commission import platform_account
    from core.models import get_or_create_wallet
    Wallet.objects.filter(pk=get_or_create_wallet(platform_account()).pk).update(balance=D(-5000))
    assert _wallet_anomaly_count() == 0
    Wallet.objects.filter(pk=get_or_create_wallet(w.seller).pk).update(balance=D(-1))
    assert _wallet_anomaly_count() == 1


# ---- a seller's block keeps the buyer out of new orders and bids

def blocked_by_seller(w):
    from core.models import UserBlock
    UserBlock.objects.create(blocker=w.seller, blocked=w.buyer)


def test_a_blocked_buyer_cannot_order_from_the_store(w):
    from core.tests.test_money_faults import api
    blocked_by_seller(w)
    x = api(w.buyer).post('/api/reservations/create_reservation/', {
        'item_id': w.item.id, 'quantity': 1, 'delivery_location_id': w.loc.id}, format='json')
    assert x.status_code == 403 and x.data['message'] == 'هذا المنتج غير متاح لك'
    # someone else still can
    x = api(w.buyer2).post('/api/reservations/create_reservation/', {
        'item_id': w.item.id, 'quantity': 1}, format='json')
    assert x.status_code == 201, x.data


def test_a_blocked_buyer_cannot_bid(w):
    from core.tests.test_seventh_audit import auc, bid
    a = auc(w)
    blocked_by_seller(w)
    assert bid(w.buyer, a, 2000) == 403
    assert bid(w.buyer2, a, 2000) == 201


def test_the_buyer_blocking_the_seller_does_not_stop_them_buying(w):
    from core.models import UserBlock
    from core.tests.test_money_faults import api
    UserBlock.objects.create(blocker=w.buyer, blocked=w.seller)
    x = api(w.buyer).post('/api/reservations/create_reservation/', {
        'item_id': w.item.id, 'quantity': 1, 'delivery_location_id': w.loc.id}, format='json')
    assert x.status_code == 201, x.data


def test_an_order_from_before_the_block_carries_on(w):
    from django.db import transaction
    from core.wallet_utils import complete_reservation
    r = res(w)
    blocked_by_seller(w)
    with transaction.atomic():
        complete_reservation(r, 'full')
    r.refresh_from_db()
    assert r.status == 'completed'


# ---- the platform's coupon: a fixed sum, the admin's alone

def test_the_store_cannot_touch_a_platform_coupon(w):
    from core.models import UserStore
    from core.services.store_badges import grant_reward_coupon
    from core.tests.test_money_faults import api
    st = UserStore.objects.create(user=w.seller, name='s', is_active=True)
    c = grant_reward_coupon(st)
    url = f'/api/stores/{st.id}/coupons/{c.id}/'
    assert api(w.seller).patch(url, {'amount': '700000'}, format='json').status_code == 403
    assert api(w.seller).delete(url).status_code == 403
    c.refresh_from_db()
    assert c.amount == D(5000) and c.is_active


def test_a_platform_coupon_takes_off_its_whole_sum(w):
    from core.models import CouponCollection, UserStore
    from core.services.store_badges import grant_reward_coupon
    from core.tests.test_money_faults import P, api
    st = UserStore.objects.create(user=w.seller, name='s', is_active=True)
    c = grant_reward_coupon(st)
    verified(w.buyer)
    cc = CouponCollection.objects.create(coupon=c, user=w.buyer)
    x = api(w.buyer).post('/api/reservations/create_reservation/', {
        'item_id': w.item.id, 'quantity': 1, 'delivery_location_id': w.loc.id,
        'coupon_collection_id': cc.id}, format='json')
    assert x.status_code == 201, x.data
    r = Reservation.objects.get(pk=x.data['data']['id'])
    assert (r.coupon_discount, r.total_price) == (D(5000), P - D(5000))


def test_a_platform_coupon_needs_a_minimum_above_its_sum(w):
    from django.core.exceptions import ValidationError
    from core.models import StoreCoupon, UserStore
    st = UserStore.objects.create(user=w.seller, name='s', is_active=True)
    c = StoreCoupon(store=st, code='P', amount=D(5000), min_order_amount=D(5000), platform_funded=True)
    with pytest.raises(ValidationError):
        c.full_clean()


# ---- representative requests

def rep_request(w, who):
    from core.tests.test_money_faults import api
    return api(who).post('/api/representatives/create_request/', {
        'item_id': w.item.id, 'commission_percentage': '5'}, format='json')


def test_a_blocked_person_cannot_ask_to_represent(w):
    from core.models import UserBlock
    UserBlock.objects.create(blocker=w.seller, blocked=w.rep)
    x = rep_request(w, w.rep)
    assert x.status_code == 400 and 'غير متاح لك' in str(x.data)


def test_no_second_link_for_the_same_item(w):
    from core.models import Representative
    Representative.objects.create(item=w.item, owner=w.seller, representative=w.rep,
                                  commission_percentage=5, status='accepted')
    x = rep_request(w, w.rep)
    assert x.status_code == 400 and 'مندوب لهذا المنتج بالفعل' in str(x.data)


# ---- one coupon per phone number, not per account

def test_a_number_moved_to_another_account_cannot_collect_again(w):
    from core.models import User
    st, c = a_store_coupon(w)
    User.objects.filter(pk=w.buyer.pk).update(phone='+9647801111111', phone_verified=True)
    w.buyer.refresh_from_db()
    assert collect(w.buyer, st, c).status_code == 200
    # the first account lets the number go, the second verifies it
    User.objects.filter(pk=w.buyer.pk).update(phone='+9647802222222', phone_verified=False)
    User.objects.filter(pk=w.buyer2.pk).update(phone='+9647801111111', phone_verified=True)
    w.buyer2.refresh_from_db()
    x = collect(w.buyer2, st, c)
    assert x.status_code == 400 and x.data['code'] == 'coupon_taken_by_number'
    assert c.collections.count() == 1


# ---- a spent reward coupon does not hold the next one back

def test_a_used_up_reward_coupon_lets_a_new_one_be_granted(w):
    from core.models import CouponCollection, StoreCoupon, UserStore
    from core.services.store_badges import grant_reward_coupon
    st = UserStore.objects.create(user=w.seller, name='s', is_active=True)
    first = grant_reward_coupon(st)
    assert grant_reward_coupon(st) is None          # not two at once
    StoreCoupon.objects.filter(pk=first.pk).update(max_uses=1)
    CouponCollection.objects.create(coupon=first, user=w.buyer)
    assert grant_reward_coupon(st) is not None      # the first is spent


# ---- the seller hears of the first bid, then at most every half hour

def test_the_seller_is_not_pushed_on_every_bid(w):
    from django.core.cache import cache
    from core.tests.test_seventh_audit import auc, bid
    cache.clear()
    a = auc(w)
    with patch('core.notifications.notify_push') as push:
        bid(w.buyer, a, 2000)
        bid(w.buyer2, a, 3000)
        bid(w.buyer, a, 4000)
    to_seller = [c for c in push.call_args_list if c.args[0].pk == w.seller.pk]
    assert len(to_seller) == 1
    outbid = [c for c in push.call_args_list if c.kwargs['data']['type'] == 'outbid']
    assert len(outbid) == 2                          # every overtaken bidder still hears


# ---- a new dispute or report reaches the people who must act

def test_opening_a_dispute_tells_the_seller_and_the_reviewers(w):
    from django.db import transaction
    from core.models import User
    from core.tests.test_money_faults import api
    from core.wallet_utils import complete_reservation
    boss = User.objects.create_superuser(username='boss', password='x', email='b@example.com')
    r = res(w)
    with transaction.atomic():
        complete_reservation(r, 'full')
    with patch('core.notifications.notify_push') as push, \
            patch('django.db.transaction.on_commit', side_effect=lambda f, **_: f()):
        x = api(w.buyer).post('/api/disputes/create_dispute/', {
            'item_id': w.item.id, 'reservation_id': r.id, 'title': 't', 'description': 'd'}, format='json')
    assert x.status_code == 201, x.data
    told = {c.args[0].pk for c in push.call_args_list}
    assert w.seller.pk in told and boss.pk in told


def test_a_new_report_tells_the_reviewers(w):
    from core.models import Report, User
    from core.tests.test_money_faults import api
    boss = User.objects.create_superuser(username='boss2', password='x', email='c@example.com')
    with patch('core.notifications.notify_push') as push:
        x = api(w.buyer).post('/api/reports/create_report/', {
            'target_type': 'item', 'target_id': w.item.id, 'reason': Report.REASON_CHOICES[0][0]}, format='json')
    assert x.status_code == 201, x.data
    assert boss.pk in {c.args[0].pk for c in push.call_args_list}


def test_the_sidebar_counts_what_waits(w):
    from core.admin_site import open_disputes, pending_reports
    from core.models import Dispute, Report
    assert open_disputes(None) == '' and pending_reports(None) == ''
    Dispute.objects.create(item=w.item, complainant=w.buyer, defendant=w.seller, title='t', description='d', status='open')
    Report.objects.create(reporter=w.buyer, reported_item=w.item, reason=Report.REASON_CHOICES[0][0])
    assert open_disputes(None) == '1' and pending_reports(None) == '1'


# ---- a full refund by decision gives the coupon back

def test_a_refund_decision_returns_the_coupon(w):
    from django.db import transaction
    from core.models import CouponCollection, Dispute
    from core.services.disputes import resolve_dispute
    from core.wallet_utils import complete_reservation
    st, c = a_store_coupon(w)
    cc = CouponCollection.objects.create(coupon=c, user=w.buyer)
    r = res(w, applied_coupon=cc, coupon_discount=D(1000))
    with transaction.atomic():
        complete_reservation(r, 'full')
    d = Dispute.objects.create(item=w.item, reservation=r, complainant=w.buyer, defendant=w.seller,
                               title='t', description='d', status='open')
    Reservation.objects.filter(pk=r.pk).update(status='disputed')
    resolve_dispute(d, resolution_action='refund_buyer')
    r.refresh_from_db()
    assert r.status == 'refunded' and r.applied_coupon_id is None


# ---- staff see and do what their permissions say, as in the admin console

def plain_staff(name='mod'):
    from core.models import User
    return User.objects.create_user(username=name, password='x', is_staff=True)


def test_staff_without_permission_see_only_their_own(w):
    from core.tests.test_money_faults import api
    r = res(w)
    mod = plain_staff()
    assert api(mod).get(f'/api/reservations/{r.id}/').status_code == 404
    owner = api(mod).get(f'/api/items/{w.item.id}/').data['owner']
    assert 'phone' not in owner and 'email' not in owner


def test_staff_with_the_permission_see_all(w):
    from core.tests.staff_perms import grant
    from core.tests.test_money_faults import api
    r = res(w)
    ops = grant(plain_staff('ops'), 'view_reservation')
    assert api(ops).get(f'/api/reservations/{r.id}/').status_code == 200


def test_only_finance_approves_a_withdrawal(w):
    from core.models import User, WithdrawalRequest
    from core.tests.staff_perms import grant
    from core.tests.test_money_faults import api
    from core.models import get_or_create_wallet
    User.objects.filter(pk=w.buyer.pk).update(phone='+9647801234567', phone_verified=True)
    wallet = get_or_create_wallet(w.buyer)
    wallet.hold(D(5000))
    wd = WithdrawalRequest.objects.create(user=w.buyer, amount=D(5000), card_last4='0123', status='pending')
    mod = plain_staff()
    assert api(mod).post(f'/api/admin/withdrawals/{wd.id}/approve/').status_code == 403
    wd.refresh_from_db()
    assert wd.status == 'pending'
    fin = grant(plain_staff('fin'), 'change_withdrawalrequest', 'view_withdrawalrequest')
    assert api(fin).post(f'/api/admin/withdrawals/{wd.id}/approve/').status_code == 200


def test_only_dispute_staff_resolve_a_dispute(w):
    from core.models import Dispute
    from core.tests.test_money_faults import api
    d = Dispute.objects.create(item=w.item, complainant=w.buyer, defendant=w.seller,
                               title='t', description='d', status='open')
    x = api(plain_staff()).post(f'/api/disputes/{d.id}/resolve/', {
        'resolution': 'x', 'resolution_action': 'no_action'}, format='json')
    assert x.status_code == 403
    d.refresh_from_db()
    assert d.status == 'open'


# ---- representative notices go out after the commit

def test_a_representative_reservation_queues_its_notices_after_the_commit(w):
    from core.models import Representative
    from core.tests.test_money_faults import api
    a = Representative.objects.create(item=w.item, owner=w.seller, representative=w.rep,
                                      commission_percentage=5, status='accepted', can_complete_sale=True)
    queued = []
    with patch('core.tasks.send_representative_sale_notification.delay', side_effect=lambda *a: queued.append('sale')), \
            patch('core.tasks.send_reservation_created_notification.delay', side_effect=lambda *a: queued.append('owner')), \
            patch('django.db.transaction.on_commit', side_effect=lambda f, **_: queued.append('commit') or f()):
        x = api(w.buyer).post(f'/api/representatives/{a.id}/create_reservation_for_buyer/', {
            'item_id': w.item.id, 'quantity': 1}, format='json')
    assert x.status_code == 201, x.data
    # each task is queued from an on_commit callback, never straight away
    assert queued.index('commit') < queued.index('sale')


# ---- the demo catalogue never rewrites a live server's products by mistake

def test_the_demo_catalogue_refuses_outside_debug(settings, db):
    from django.core.management import call_command
    from django.core.management.base import CommandError
    settings.DEBUG = False
    with pytest.raises(CommandError):
        call_command('seed_demo_catalogue', '--skip-images')


# ---- similar listings are cached as ids, never as one viewer's rows

def test_a_sellers_cost_price_is_not_served_to_the_next_viewer(w):
    from core.models import FixedPriceListing, Item, User
    from core.tests.test_money_faults import api
    rival = User.objects.create_user(username='rival', password='x', phone='+9647809999999')
    theirs = Item.objects.create(owner=rival, current_holder=rival, title='t2', description='d',
                                 category=w.cat, condition='new', quantity=3, status='active')
    v = theirs.default_variant
    v.cost_price = D(1234)
    v.save(update_fields=['cost_price'])
    FixedPriceListing.objects.create(item=theirs, price=D(100000), deposit_percentage=10)

    url = f'/api/listings/fixed/{w.lst.id}/similar/'
    first = api(rival).get(url).data                # the rival opens it first
    later = api(w.buyer2).get(url).data             # then anyone else

    def variants(rows):
        return [v for r in rows for v in r['item'].get('variants', [])]
    assert any('cost_price' in v for v in variants(first))      # the rival sees their own
    assert not any('cost_price' in v for v in variants(later))   # nobody else does
    assert all('phone' not in r['item']['owner'] for r in later)
