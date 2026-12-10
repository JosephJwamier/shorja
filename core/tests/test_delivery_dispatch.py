"""أكثر من شركة توصيل: من يدفع المرفوض والراجع (services/trip_terms.py)،
وتوزيع الطلبات على الشركات ونقلها بينها (services/dispatch.py)، 2026-12-10.

الأرقام: منتج بـ 100,000 عربونه 10,000، وأجرة التوصيل داخل المحافظة 5,000.
"""
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.db import transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.delivery_utils import combine_deliveries, create_outbound_delivery_order
from core.models import (
    DeliveryCompany, DeliveryOrder, DeliveryTransfer, DispatchSettings, Dispute, Location, Reservation, Transaction,
    User,
)
from core.money import dues
from core.services import dispatch, trip_terms
from core.services.commission import platform_account
from core.services.disputes import DisputeResolutionError, resolve_dispute
from core.tests.test_abuse_holes import company
from core.tests.test_money_faults import P, api, bal, res, total, user, w  # noqa
from core.wallet_utils import complete_reservation, release_reservation_payment

pytestmark = pytest.mark.django_db
FEE = D(5000)
START = D(5000000)   # what the buyer's wallet opens with
BAGHDAD, BASRA = 'بغداد', 'البصرة'


@pytest.fixture(autouse=True)
def quiet():
    cache.clear()
    with patch('core.notifications.send_push_notification'):
        yield
    cache.clear()


def another(name='dc2', **k):
    fields = {'intra_governorate_fee': 5000, 'inter_governorate_fee': 10000, **k}
    return DeliveryCompany.objects.create(name=name, account=user(name), **fields)


def paid(w, kind='full', **k):
    r = res(w, **k)
    with transaction.atomic():
        complete_reservation(r, kind)
    return Reservation.objects.get(pk=r.pk)


def sent(w, kind='full', status='assigned', **k):
    order = create_outbound_delivery_order(paid(w, kind, **k))
    return at(order, status)


def at(order, status):
    DeliveryOrder.objects.filter(pk=order.pk).update(
        status=status, delivered_at=timezone.now() if status == 'delivered' else None,
        picked_up_at=None if status in ('assigned', 'cancelled') else timezone.now())
    return DeliveryOrder.objects.get(pk=order.pk)


def fresh(obj):
    return type(obj).objects.get(pk=obj.pk)


def refuse(w, order, reason=''):
    x = api(w.buyer).post(f'/api/delivery-orders/{order.pk}/refuse-receipt/', {'reason': reason}, format='json')
    assert x.status_code == 200, x.data
    return DeliveryOrder.objects.filter(direction='return', reservation=order.reservation_id).get()


def does(co, order, action, **body):
    return api(co.account).post(f'/api/delivery-orders/{order.pk}/{action}/', body, format='json')


def hand_over(co, leg):
    """The goods are with the seller, who does not pay the courier what the
    ruling put on them: it comes out of their wallet. That is on_commit, which
    a test never reaches, so it is called here. Paying the courier in cash is
    in test_trip_dues.py."""
    assert does(co, leg, 'mark-arrived', seller_paid=False).status_code == 200
    dues.collect(leg.reservation.item.owner)


def bring_back(co, leg):
    """The courier takes the goods from the buyer, and hands them to the seller."""
    assert does(co, leg, 'pick-up').status_code == 200
    hand_over(co, leg)


def given_back(co):
    """Fees the company had already, and gave back to collect from the seller."""
    return sum(e.amount for e in co.cash_settlements.filter(kind='fee_back'))


def method(name):
    DispatchSettings.current()
    DispatchSettings.objects.update(method=name)


def staff(name, group):
    u = User.objects.create_user(username=name, password='x', is_staff=True)
    u.groups.add(Group.objects.get(name=group))
    return User.objects.get(pk=u.pk)


def boss(name='owner'):
    return User.objects.create_superuser(username=name, password='x', email=f'{name}@example.com')


# ------------------------------------------------- الرفض بلا سبب

@pytest.mark.parametrize('kind', ['full', 'deposit'])
def test_a_refusal_costs_the_buyer_the_deposit_and_the_company_its_trip(w, kind):
    """The owner's rule, and the default. The deposit is the seller's, whole."""
    before = total()
    co = company(w, platform_commission_percent=10)
    order = sent(w, kind, 'delivered')
    bring_back(co, refuse(w, order))
    assert (bal(co.account), bal(platform_account())) == (0, 0)
    assert (bal(w.seller), bal(w.buyer)) == (10000, START - 10000)
    assert fresh(order).trip_paid == 0
    assert total() == before


def test_the_buyer_may_bear_it_out_of_the_prepaid_fee(w):
    before = total()
    co = company(w, platform_commission_percent=10, refused_bearer='buyer')
    order = sent(w, status='delivered')
    bring_back(co, refuse(w, order))
    assert (bal(co.account), bal(platform_account())) == (4500, 500)
    assert bal(w.seller) == 10000
    assert bal(w.buyer) == START - 10000 - FEE
    assert fresh(order).trip_paid == 4500
    assert total() == before


def test_or_out_of_the_deposit_and_the_seller_gets_the_rest(w):
    before = total()
    co = company(w, platform_commission_percent=10, refused_bearer='buyer')
    bring_back(co, refuse(w, sent(w, 'deposit', 'delivered')))
    assert (bal(co.account), bal(platform_account())) == (4500, 500)
    assert bal(w.seller) == 10000 - FEE
    assert bal(w.buyer) == START - 10000
    assert total() == before


def test_a_deposit_below_the_fee_is_all_the_company_gets(w):
    before = total()
    co = company(w, refused_bearer='buyer')
    bring_back(co, refuse(w, sent(w, 'deposit', 'delivered', deposit_amount=D(3000))))
    assert (bal(co.account), bal(w.seller), bal(w.buyer)) == (3000, 0, START - 3000)
    assert total() == before


def test_who_paid_nothing_loses_nothing_and_the_company_bears_it(w):
    w.lst.deposit_percentage = 0
    w.lst.save()
    before = total()
    co = company(w, refused_bearer='buyer')
    order = sent(w, 'deposit', 'delivered', deposit_amount=D(0))
    bring_back(co, refuse(w, order))
    assert (bal(co.account), bal(w.buyer)) == (0, START)
    assert fresh(order).trip_paid == 0
    assert total() == before


def test_the_part_not_charged_goes_back_to_the_buyer(w):
    co = company(w, refused_bearer='buyer', refused_percent=40)
    bring_back(co, refuse(w, sent(w, status='delivered')))
    assert bal(co.account) == 2000
    assert bal(w.buyer) == START - 10000 - 2000


def test_the_seller_may_bear_it(w):
    before = total()
    co = company(w, refused_bearer='seller')
    bring_back(co, refuse(w, sent(w, status='delivered')))
    assert (bal(co.account), bal(w.seller)) == (FEE, 10000 - FEE)
    assert bal(w.buyer) == START - 10000
    assert Transaction.objects.get(transaction_type='courier_trip').user == w.seller
    assert total() == before


def test_an_empty_seller_wallet_never_holds_the_goods_back(w):
    """A cash order with no deposit: the seller has nothing, the platform pays
    nothing for them, and the company's fee stays on them."""
    w.lst.deposit_percentage = 0
    w.lst.save()
    before = total()
    co = company(w, refused_bearer='seller')
    order = sent(w, 'deposit', 'delivered', deposit_amount=D(0))
    bring_back(co, refuse(w, order))
    assert (bal(co.account), bal(platform_account())) == (0, 0)
    assert dues.owed(w.seller) == FEE
    assert total() == before


def test_the_platform_is_not_a_choice():
    """The owner's rule: it pays for nobody."""
    assert 'platform' not in dict(DeliveryCompany.BEARER_CHOICES)
    assert 'platform' not in dict(Dispute.PAYER_CHOICES)


def test_changing_the_terms_leaves_orders_already_sent(w):
    co = company(w, refused_bearer='buyer')
    order = sent(w, status='delivered')
    DeliveryCompany.objects.filter(pk=co.pk).update(refused_bearer='company')
    bring_back(co, refuse(w, order))
    assert bal(co.account) == FEE


@pytest.mark.parametrize('bearer, kind, got, buyer, seller', [
    ('company', 'full', 0, START - 10000, 10000), ('company', 'deposit', 0, START - 10000, 10000),
    ('buyer', 'full', FEE, START - 10000 - FEE, 10000), ('buyer', 'deposit', FEE, START - 10000, 10000 - FEE)])
def test_a_complaint_turned_down_is_a_refusal_without_a_reason(w, bearer, kind, got, buyer, seller):
    """No payer is asked for: the company's own terms settle its trip."""
    before = total()
    co = company(w, refused_bearer=bearer)
    leg = refuse(w, sent(w, kind, 'delivered'), reason='لم يعجبني')
    resolve_dispute(Dispute.objects.get(), resolution_action='refund_less_deposit')
    bring_back(co, leg)
    assert (bal(co.account), bal(w.buyer), bal(w.seller)) == (got, buyer, seller)
    assert Reservation.objects.get(pk=leg.reservation_id).status == 'refunded'
    assert not Dispute.objects.get().outbound_payer
    assert total() == before and fresh(w.item).quantity == 10


@pytest.mark.parametrize('action', ['pay_seller', 'no_action'])
def test_the_seller_never_gets_both_the_goods_and_their_price(w, action):
    company(w)
    refuse(w, sent(w, status='delivered'), reason='لم يعجبني')
    with pytest.raises(DisputeResolutionError, match='عائدة إلى البائع'):
        resolve_dispute(Dispute.objects.get(), resolution_action=action)
    assert Dispute.objects.get().status == 'open' and bal(w.seller) == 0


def test_a_delivered_trip_is_paid_as_before(w):
    co = company(w, platform_commission_percent=10)
    order = sent(w, status='confirmed')
    release_reservation_payment(Reservation.objects.get(pk=order.reservation_id))
    assert bal(co.account) == 4500 and fresh(order).trip_paid is None


@pytest.mark.parametrize('kind, bearer, says', [
    ('full', 'buyer', 2000), ('deposit', 'buyer', 0), ('full', 'company', 0)])
def test_the_app_is_told_what_refusing_costs_beside_the_deposit(w, kind, bearer, says):
    company(w, refused_bearer=bearer, refused_percent=40)
    order = sent(w, kind, 'delivered')
    data = api(w.buyer).get(f'/api/delivery-orders/{order.pk}/').data
    assert D(data['fee_kept_on_refusal']) == says


# ------------------------------------------------- نزاع أعاد البضاعة: من يدفع الرحلتين

def held():
    from core.money.books import escrow_parts
    return escrow_parts()['total']


def complain(w, order):
    """The buyer took it, and complains: no return leg yet."""
    Reservation.objects.filter(pk=order.reservation_id).update(status='disputed')
    r = Reservation.objects.get(pk=order.reservation_id)
    return Dispute.objects.create(item=w.item, reservation=r, complainant=w.buyer, defendant=w.seller,
                                  title='مكسور', description='د', status='open')


def send_back(dispute, out='seller', back='seller', **k):
    resolve_dispute(dispute, resolution_action='refund_buyer', outbound_payer=out, return_payer=back, **k)


def rich(w, amount=50000):
    from core.models import get_or_create_wallet
    get_or_create_wallet(w.seller).credit(D(amount))


PAYERS = [('buyer', 'buyer'), ('buyer', 'seller'), ('seller', 'buyer'), ('seller', 'seller')]


@pytest.mark.parametrize('kind', ['full', 'deposit'])
@pytest.mark.parametrize('out, back', PAYERS)
def test_the_company_is_paid_both_trips_whoever_pays(w, kind, out, back):
    """Refused at the door with a complaint the admin upheld."""
    rich(w)
    before = total()
    co = company(w, platform_commission_percent=10)
    leg = refuse(w, sent(w, kind, 'delivered'), reason='مكسور')
    send_back(Dispute.objects.get(), out, back)
    bring_back(co, leg)
    on = lambda who: FEE * [out, back].count(who)
    assert bal(co.account) == 9000 and bal(platform_account()) == 1000
    assert bal(w.buyer) == START - on('buyer')
    assert bal(w.seller) == 50000 - on('seller')
    assert total() == before and held() == 0


@pytest.mark.parametrize('kind', ['full', 'deposit'])
@pytest.mark.parametrize('paid_out', [False, True])
@pytest.mark.parametrize('out, back', PAYERS)
def test_goods_the_buyer_received_go_back_the_same_way(w, kind, paid_out, out, back):
    """Received, then a defect: prepaid or cash, before or after the seller
    was paid. Everyone ends in the same place. What the buyer gave the courier
    comes back to their wallet, so only their trips are missing."""
    rich(w, 200000)
    co = company(w, platform_commission_percent=10)
    order = sent(w, kind, 'delivered')
    assert api(w.buyer).post(f'/api/delivery-orders/{order.pk}/confirm-receipt/').status_code == 200
    r = Reservation.objects.get(pk=order.reservation_id)
    cash = order.cash_to_collect
    if paid_out:
        with transaction.atomic():
            release_reservation_payment(r)
    dispute = complain(w, order)
    send_back(dispute, out, back)
    bring_back(co, DeliveryOrder.objects.get(direction='return'))
    on = lambda who: FEE * [out, back].count(who)
    kept_from_cash = D(4500) if kind == 'deposit' else D(0)
    assert bal(co.account) + kept_from_cash - given_back(co) == 9000
    assert bal(platform_account()) == 1000
    assert bal(w.buyer) == START + cash - on('buyer')
    assert bal(w.seller) == 200000 - on('seller')
    assert held() == 0


def test_the_return_fee_waits_for_the_goods_to_arrive(w):
    from core.money.books import position
    rich(w)
    co = company(w, platform_commission_percent=10, return_percent=50)
    leg = refuse(w, sent(w, status='delivered'), reason='مكسور')
    owed = position()['expected']
    send_back(Dispute.objects.get(), 'seller', 'buyer')
    assert bal(w.buyer) == START - P - FEE   # nothing moves before the courier has it
    assert does(co, leg, 'pick-up').status_code == 200
    assert bal(w.buyer) == START - 2500
    # The seller's trip waits for the courier to reach them.
    assert bal(co.account) == 0 and held() == 2500 and bal(w.seller) == 50000
    assert position()['expected'] == owed
    assert api(co.account).get(f'/api/delivery-orders/{leg.pk}/').data['company_fee_share'] == '2250.00'
    hand_over(co, leg)
    assert bal(co.account) == 4500 + 2250 and held() == 0
    assert fresh(leg).trip_paid == 2250
    assert position()['expected'] == owed
    with transaction.atomic():
        trip_terms.settle_return(leg)
    assert bal(co.account) == 4500 + 2250


@pytest.mark.parametrize('deposit, out, back', [
    (3000, 'buyer', 'buyer'), (3000, 'buyer', 'seller'), (0, 'seller', 'buyer')])
def test_no_more_is_put_on_the_buyer_than_goes_back_to_them(w, deposit, out, back):
    """They pay out of what they paid, in the app or at the door. Their wallet
    is full here, and is not asked."""
    w.lst.deposit_percentage = deposit // 1000
    w.lst.save()
    company(w)
    refuse(w, sent(w, 'deposit', 'delivered', deposit_amount=D(deposit)), reason='مكسور')
    with pytest.raises(DisputeResolutionError, match='أكثر مما يعود إليه'):
        send_back(Dispute.objects.get(), out, back)
    assert Dispute.objects.get().status == 'open' and bal(w.buyer) == START - deposit


def test_all_the_buyer_paid_may_go_to_the_trips(w):
    rich(w)
    co = company(w)
    leg = refuse(w, sent(w, 'deposit', 'delivered'), reason='مكسور')
    send_back(Dispute.objects.get(), 'buyer', 'buyer')
    bring_back(co, leg)
    assert (bal(w.buyer), bal(w.seller), bal(co.account)) == (START - 10000, 50000, 2 * FEE)
    assert not Transaction.objects.filter(user=w.buyer, transaction_type='courier_trip').exists()


def test_what_the_buyer_gave_at_the_door_counts_as_paid(w):
    """Received and paid in cash: both trips fit in it, though the deposit
    alone would not have covered them."""
    rich(w)
    co = company(w)
    order = sent(w, 'deposit', 'delivered', deposit_amount=D(3000))
    assert api(w.buyer).post(f'/api/delivery-orders/{order.pk}/confirm-receipt/').status_code == 200
    send_back(complain(w, order), 'buyer', 'buyer')
    bring_back(co, DeliveryOrder.objects.get(direction='return'))
    assert bal(w.buyer) == START + order.cash_to_collect - 2 * FEE


def test_a_ruling_must_say_who_pays_each_trip(w):
    company(w)
    refuse(w, sent(w, status='delivered'), reason='مكسور')
    for out, back in (('', 'seller'), ('seller', ''), ('platform', 'seller')):
        with pytest.raises(DisputeResolutionError):
            send_back(Dispute.objects.get(), out, back)
    assert Dispute.objects.get().status == 'open' and bal(w.seller) == 0


def test_goods_that_never_left_the_seller_bring_no_courier(w):
    """It used to send one to the buyer, and hold the refund until it came
    back with goods the buyer never had."""
    co = company(w)
    order = sent(w)
    send_back(complain(w, order), '', '')
    assert bal(w.buyer) == START and bal(co.account) == 0
    assert fresh(order).status == 'cancelled'
    assert not DeliveryOrder.objects.filter(direction='return').exists()
    assert fresh(w.item).quantity == 10


def test_goods_on_the_way_turn_back_and_the_buyer_waits_for_nothing(w):
    rich(w)
    co = company(w)
    send_back(complain(w, sent(w, status='picked_up')))
    leg = DeliveryOrder.objects.get(direction='return')
    assert leg.status == 'picked_up' and bal(w.buyer) == START
    hand_over(co, leg)
    assert bal(co.account) == 2 * FEE


@pytest.mark.parametrize('paid, buyer', [(True, START + P - 10000 + FEE), (False, START)])
def test_an_order_nobody_confirmed_asks_whether_the_cash_was_paid(w, paid, buyer):
    rich(w)
    co = company(w)
    dispute = complain(w, sent(w, 'deposit', 'delivered'))
    with pytest.raises(DisputeResolutionError):
        send_back(dispute)
    send_back(dispute, cash_taken=paid)
    bring_back(co, DeliveryOrder.objects.get(direction='return'))
    assert bal(w.buyer) == buyer
    assert bal(w.seller) == 50000 - 2 * FEE
    assert (bal(co.account), given_back(co)) == (2 * FEE, FEE if paid else 0)
    # Nobody's tap is awaited on it, and unpaid cash is not in the courier's hand.
    from core.money import couriers
    order = DeliveryOrder.objects.get(direction='outbound')
    assert (order.status, order.cash_collected) == ('confirmed', paid)
    assert couriers.cash_in_hand(co) == 0


@pytest.mark.parametrize('out, back', PAYERS)
def test_a_failed_delivery_is_ruled_on_the_same_way(w, out, back):
    rich(w)
    co = company(w)
    order = sent(w, status='picked_up')
    assert does(co, order, 'mark-failed', reason='الزبون غائب').status_code == 200
    send_back(Dispute.objects.get(), out, back)
    hand_over(co, DeliveryOrder.objects.get(direction='return'))
    assert bal(w.buyer) == START - FEE * [out, back].count('buyer')
    assert bal(co.account) == 2 * FEE


# ------------------------------------------------- كم يعود للزبون من ماله

RULINGS = [('refund_less_deposit', {}, 10000),
           ('partial_refund', {'partial_refund_amount': D(60000), 'goods_back': True}, P + FEE - 60000)]


@pytest.mark.parametrize('action, more, keeps', RULINGS)
@pytest.mark.parametrize('kind', ['full', 'deposit'])
@pytest.mark.parametrize('paid_out', [False, True])
def test_what_the_buyer_does_not_get_back_is_the_sellers(w, action, more, keeps, kind, paid_out):
    """Received, complained, and the goods go back with part of the money."""
    rich(w, 200000)
    co = company(w, platform_commission_percent=10)
    order = sent(w, kind, 'delivered')
    assert api(w.buyer).post(f'/api/delivery-orders/{order.pk}/confirm-receipt/').status_code == 200
    if paid_out:
        with transaction.atomic():
            release_reservation_payment(Reservation.objects.get(pk=order.reservation_id))
    resolve_dispute(complain(w, order), resolution_action=action, outbound_payer='buyer', return_payer='seller', **more)
    bring_back(co, DeliveryOrder.objects.get(direction='return'))
    assert bal(w.buyer) == START + order.cash_to_collect - keeps - FEE
    assert bal(w.seller) == 200000 + keeps - FEE
    assert bal(co.account) + (4500 if kind == 'deposit' else 0) == 9000
    assert bal(platform_account()) == 1000 and held() == 0
    assert fresh(w.item).quantity == 10


def test_part_of_the_money_for_an_order_refused_at_the_door(w):
    """The goods are on their way back: the admin is not asked whether."""
    rich(w)
    co = company(w)
    leg = refuse(w, sent(w, status='delivered'), reason='مكسور')
    resolve_dispute(Dispute.objects.get(), resolution_action='partial_refund', partial_refund_amount=D(60000),
                    outbound_payer='seller', return_payer='seller')
    dispute = Dispute.objects.get()
    assert dispute.goods_back and dispute.refund_amount == 60000
    bring_back(co, leg)
    assert bal(w.buyer) == START - P - FEE + 60000
    assert bal(w.seller) == 50000 + P + FEE - 60000 - 2 * FEE


def test_part_of_the_money_and_the_buyer_keeps_the_goods(w):
    company(w)
    order = sent(w, status='delivered')
    api(w.buyer).post(f'/api/delivery-orders/{order.pk}/confirm-receipt/')
    resolve_dispute(complain(w, order), resolution_action='partial_refund', partial_refund_amount=D(20000))
    assert not Dispute.objects.get().goods_back
    assert not DeliveryOrder.objects.filter(direction='return').exists()
    assert bal(w.buyer) == START - P - FEE + 20000 and fresh(w.item).quantity == 9


def test_no_more_goes_back_than_the_buyer_paid(w):
    company(w)
    refuse(w, sent(w, status='delivered'), reason='مكسور')
    with pytest.raises(DisputeResolutionError, match='أكبر مما دفعه الزبون'):
        resolve_dispute(Dispute.objects.get(), resolution_action='partial_refund',
                        partial_refund_amount=P + FEE + 1, outbound_payer='seller', return_payer='seller')
    assert Dispute.objects.get().status == 'open'


def test_less_the_deposit_before_the_goods_left_the_seller(w):
    company(w)
    resolve_dispute(complain(w, sent(w)), resolution_action='refund_less_deposit')
    assert (bal(w.buyer), bal(w.seller)) == (START - 10000, 10000)
    assert not DeliveryOrder.objects.filter(direction='return').exists()


def test_the_ruling_by_the_api_says_whether_the_goods_go_back(w):
    rich(w)
    company(w)
    order = sent(w, status='delivered')
    api(w.buyer).post(f'/api/delivery-orders/{order.pk}/confirm-receipt/')
    dispute = complain(w, order)
    answer = api(boss()).post(f'/api/disputes/{dispute.pk}/resolve/', {
        'resolution_action': 'partial_refund', 'partial_refund_amount': '60000', 'goods_back': True,
        'outbound_payer': 'seller', 'return_payer': 'seller', 'resolution': 'x'}, format='json')
    assert answer.status_code == 200, answer.data
    data = api(w.buyer).get(f'/api/disputes/{dispute.pk}/').data
    assert (data['goods_back'], D(data['refund_amount'])) == (True, 60000)
    assert DeliveryOrder.objects.filter(direction='return').count() == 1


def test_moving_a_ruled_return_keeps_who_pays_it(w):
    rich(w)
    company(w)
    two = another(priority=2)
    leg = refuse(w, sent(w, status='delivered'), reason='مكسور')
    send_back(Dispute.objects.get(), 'buyer', 'seller')
    co = leg.company
    assert does(co, leg, 'pick-up').status_code == 200
    move([leg], two, goods_moved=True)
    assert fresh(leg).trip_bearer == 'seller'
    assert dues.total(dues.of_company(two)) == FEE   # whoever brings the goods collects it
    hand_over(two, leg)
    assert (bal(co.account), bal(two.account)) == (FEE, FEE)


def test_a_free_order_refused_with_a_complaint_returns_its_stock_once(w):
    w.lst.deposit_percentage = 0
    w.lst.save()
    rich(w)
    co = company(w)
    leg = refuse(w, sent(w, 'deposit', 'delivered', deposit_amount=D(0)), reason='مكسور')
    send_back(Dispute.objects.get())
    bring_back(co, leg)
    assert fresh(w.item).quantity == 10
    assert bal(co.account) == 2 * FEE


def test_each_side_is_told_what_the_ruling_put_on_it(w, django_capture_on_commit_callbacks):
    rich(w)
    company(w)
    refuse(w, sent(w, status='delivered'), reason='مكسور')
    with patch('core.notifications.notify_push') as push, django_capture_on_commit_callbacks(execute=True):
        send_back(Dispute.objects.get(), 'buyer', 'seller')
    said = {c.args[0].pk: c.args[2] for c in push.call_args_list}
    assert 'عليك أجرة التوصيل' in said[w.buyer.pk] and 'عليك أجرة الإرجاع' in said[w.seller.pk]


def test_the_console_offers_what_fits_where_the_goods_are(w):
    company(w)
    client = page(boss())
    url = lambda: reverse('admin:core_dispute_resolve', args=[Dispute.objects.latest('id').pk])
    refuse(w, sent(w, status='delivered'), reason='مكسور')
    html = client.get(url()).content.decode()
    assert 'value="refund_less_deposit"' in html and 'value="partial_refund"' in html
    assert 'value="pay_seller"' not in html and 'value="no_action"' not in html
    order = sent(w, status='delivered')
    api(w.buyer).post(f'/api/delivery-orders/{order.pk}/confirm-receipt/')
    complain(w, order)
    html = client.get(url()).content.decode()
    assert 'value="pay_seller"' in html and 'name="goods_back"' in html


def test_the_console_turns_a_complaint_down_without_asking_for_payers(w):
    company(w)
    refuse(w, sent(w, status='delivered'), reason='لم يعجبني')
    url = reverse('admin:core_dispute_resolve', args=[Dispute.objects.get().pk])
    answer = page(boss()).post(url, {'resolution_action': 'refund_less_deposit', 'resolution': 'المنتج سليم'})
    assert answer.status_code == 302 and Dispute.objects.get().resolution_action == 'refund_less_deposit'


def test_the_console_asks_only_for_the_trips_there_are(w):
    rich(w)
    company(w)
    client = page(boss())
    refuse(w, sent(w, status='delivered'), reason='مكسور')
    dispute = Dispute.objects.get()
    url = reverse('admin:core_dispute_resolve', args=[dispute.pk])
    html = client.get(url).content.decode()
    assert 'name="outbound_payer"' in html and 'name="return_payer"' in html and 'name="cash_taken"' not in html
    body = {'resolution_action': 'refund_buyer', 'resolution': 'وصل مكسوراً', 'outbound_payer': 'seller'}
    answer = client.post(url, body)
    assert answer.status_code == 200 and 'من يدفع أجرة الإرجاع' in told(answer)
    assert 'وصل مكسوراً' in answer.content.decode()   # what was written stays
    assert client.post(url, {**body, 'return_payer': 'buyer'}).status_code == 302
    dispute.refresh_from_db()
    assert (dispute.outbound_payer, dispute.return_payer) == ('seller', 'buyer')
    data = api(w.buyer).get(f'/api/disputes/{dispute.pk}/').data
    assert (data['outbound_payer'], data['return_payer']) == ('seller', 'buyer')


# ------------------------------------------------- رحلة مجمّعة رُفض بعضها

def merged(w, co, kinds=('full', 'full'), status='delivered'):
    rs = [paid(w, kind) for kind in kinds]
    with transaction.atomic():
        _batch, orders, _refunded = combine_deliveries(rs, co)
    return [at(o, status) for o in orders]


def test_refusing_the_order_that_carries_the_fee_leaves_it_on_the_accepted_one(w):
    """One trip, one fee: it succeeded for the other order, so it is paid."""
    before = total()
    co = company(w)
    first, second = merged(w, co)
    assert (first.delivery_fee, second.delivery_fee) == (FEE, 0)
    bring_back(co, refuse(w, first))
    assert fresh(second).delivery_fee == FEE
    at(second, 'confirmed')
    release_reservation_payment(Reservation.objects.get(pk=second.reservation_id))
    assert bal(co.account) == FEE
    assert bal(w.buyer) == START - P - FEE - 10000
    assert total() == before


def test_a_cash_trip_keeps_its_fee_on_the_accepted_order(w):
    co = company(w)
    first, second = merged(w, co, ('deposit', 'deposit'))
    refuse(w, first)
    second = fresh(second)
    assert second.cash_to_collect == P - 10000 + FEE
    assert second.cash_due_to_platform == P - 10000
    assert fresh(first).delivery_fee == 0


def test_a_trip_refused_whole_is_one_refused_trip_and_one_return(w):
    co = company(w)
    rich(w)
    for order in merged(w, co):
        leg = refuse(w, order, reason='مكسور')
        dispute = Dispute.objects.get(reservation=order.reservation_id)
        trips = trip_terms.ruled_trips(Reservation.objects.get(pk=order.reservation_id))
        # The first hands the fee over to the one still at the door.
        send_back(dispute, 'seller' if trips.outbound else '', 'seller' if trips.back else '')
        bring_back(co, leg)
    assert bal(co.account) == FEE + FEE and bal(w.buyer) == START


# ------------------------------------------------- أي شركة تحمل الطلب

def test_in_order_the_first_until_its_day_is_full(w):
    one, two = company(w, priority=1, daily_capacity=1), another(priority=2)
    assert [sent(w).company for _ in range(3)] == [one, two, two]


def test_when_every_day_is_full_orders_still_leave(w):
    one = company(w, daily_capacity=1)
    assert [sent(w).company for _ in range(2)] == [one, one]


def test_by_shares(w):
    one, two = company(w, share=2), another(share=1)
    method('share')
    got = [sent(w).company for _ in range(6)]
    assert (got.count(one), got.count(two)) == (4, 2)


def test_a_company_added_later_starts_level(w):
    one = company(w)
    method('share')
    for _ in range(3):
        sent(w)
    two = another()
    dispatch.restart_shares()
    got = [sent(w).company for _ in range(4)]
    assert (got.count(one), got.count(two)) == (2, 2)


def test_the_least_busy_gets_the_next(w):
    one, two = company(w), another(priority=2)
    method('load')
    first = sent(w)
    assert first.company == one
    assert sent(w).company == two
    at(first, 'confirmed')
    assert sent(w).company == one


def test_orders_paid_and_not_sent_yet_count(w):
    one, two = company(w), another(priority=2)
    method('load')
    assert paid(w).delivery_company == one
    assert paid(w).delivery_company == two


def test_only_a_company_that_serves_both_ends(w):
    local, wide = company(w, governorates=[BAGHDAD]), another(priority=2)
    Location.objects.filter(user=w.seller).update(state=BAGHDAD)
    assert dispatch.choose(BAGHDAD, BAGHDAD) == local
    assert dispatch.choose(BAGHDAD, BASRA) == wide
    DeliveryCompany.objects.filter(pk=wide.pk).update(governorates=[BASRA])
    # Nobody goes there: the first in order, rather than no courier at all.
    assert dispatch.choose(BAGHDAD, BASRA) == local
    assert 'أربيل' in dispatch.overview()['uncovered']


def test_the_price_shown_is_the_price_paid_and_its_company_comes(w):
    cheap, dear = company(w), another(intra_governorate_fee=9000, priority=2)
    method('load')
    quote = api(w.buyer).get(f'/api/reservations/delivery-quote/?item_id={w.item.pk}&location_id={w.loc.pk}').data['data']
    assert (D(quote['fee']), quote['company']) == (FEE, cheap.name)
    # Meanwhile the first company got busier than the other.
    DeliveryOrder.objects.create(reservation=res(w, buyer=w.buyer2), company=cheap, status='assigned')
    r = paid(w)
    assert r.delivery_fee == FEE and r.delivery_company == cheap
    assert create_outbound_delivery_order(r).company == cheap
    assert dispatch.choose('', '') == dear


def test_a_company_winding_down_finishes_what_it_has(w):
    one, two = company(w), another(priority=2)
    waiting, order = paid(w), sent(w, status='picked_up')
    DeliveryCompany.objects.filter(pk=one.pk).update(accepts_new=False)
    assert sent(w).company == two
    # Priced by the first, not sent yet: it goes to the other at the same fee.
    moved = create_outbound_delivery_order(waiting)
    assert (moved.company, moved.delivery_fee) == (two, FEE)
    assert does(one, order, 'mark-arrived').status_code == 200


def test_goods_go_back_with_the_company_that_brought_them(w):
    one = company(w, priority=2)
    order = sent(w, status='delivered')
    another(priority=1)
    assert refuse(w, order).company == one


# ------------------------------------------------- النقل بين الشركات

def move(orders, to, by=None, **k):
    return dispatch.transfer([o.pk for o in orders], to, by=by or staff('mover', 'عمليات التوصيل'),
                             **{'reason': 'ضغط', **k})


def test_moving_takes_the_new_companys_terms_and_leaves_the_buyers_fee(w, django_capture_on_commit_callbacks):
    company(w)
    two = another(platform_commission_percent=20, refused_bearer='seller', intra_governorate_fee=7000)
    order = sent(w, 'deposit')
    with patch('core.notifications.notify_push') as push, django_capture_on_commit_callbacks(execute=True):
        done = move([order], two)
    assert len(done['moved']) == 1 and done['underpaid'] == 1
    order = fresh(order)
    assert (order.company, order.delivery_fee, order.platform_commission_amount) == (two, FEE, 1000)
    assert order.cash_due_to_platform == P - 10000 + 1000
    assert order.trip_bearer == 'seller'
    assert Reservation.objects.get(pk=order.reservation_id).delivery_company == two
    log = DeliveryTransfer.objects.get()
    assert (log.from_company.name, log.to_company, log.moved_by.username, log.reason) == ('dc', two, 'mover', 'ضغط')
    assert {call.args[0].username for call in push.call_args_list} == {'dc', 'dc2'}


def test_the_old_company_loses_it_and_the_new_one_works_it(w):
    one, two = company(w), another(priority=2)
    order = sent(w)
    move([order], two)
    assert does(one, order, 'pick-up').status_code == 404
    assert does(two, order, 'pick-up').status_code == 200


def test_a_merged_trip_moves_whole(w):
    co, two = company(w), another(priority=2)
    first, second = merged(w, co, status='assigned')
    assert len(move([second], two)['moved']) == 2
    assert fresh(first).company == two and fresh(first).batch.company == two


def test_goods_already_collected_move_only_when_they_changed_hands(w):
    company(w)
    two = another(priority=2)
    order = sent(w, status='picked_up')
    by = staff('mover', 'عمليات التوصيل')
    assert move([order], two, by)['with_courier'] == 1 and fresh(order).company != two
    assert move([order], two, by, goods_moved=True)['moved']
    assert fresh(order).company == two and DeliveryTransfer.objects.get().with_goods


@pytest.mark.parametrize('status, key', [('delivered', 'at_door'), ('confirmed', 'closed'), ('cancelled', 'closed')])
def test_what_reached_the_buyer_or_ended_stays(w, status, key):
    company(w)
    two = another(priority=2)
    order = sent(w, status=status)
    done = move([order], two, goods_moved=True)
    assert done['moved'] == [] and done[key] == 1


def test_who_may_move_to_whom(w):
    company(w)
    two, stopped = another(priority=2), another('dc3', is_active=False)
    order = sent(w)
    by = staff('mover', 'عمليات التوصيل')
    for args in ({'to': two, 'by': staff('fin', 'الشؤون المالية')}, {'to': stopped, 'by': by},
                 {'to': two, 'by': by, 'reason': ' '}):
        with pytest.raises(dispatch.TransferRefused):
            move([order], **args)
    assert fresh(order).company != two


# ------------------------------------------------- صفحة الإدارة

def page(who):
    client = Client()
    client.force_login(who)
    return client


def told(response):
    return ' '.join(str(m) for m in response.context['messages'])


def test_the_page_saves_the_shares_and_checks_them(w):
    one, two = company(w), another()
    client, url = page(staff('ops', 'عمليات التوصيل')), reverse('admin-dispatch')
    body = {'do': 'share_out', 'method': 'share'}
    for co, share in ((one, 3), (two, 1)):
        body.update({f'priority_{co.pk}': 1, f'share_{co.pk}': share, f'daily_capacity_{co.pk}': '',
                     f'accepts_new_{co.pk}': '1'})
    started = DispatchSettings.current().balance_from
    assert client.post(url, body, follow=True).status_code == 200
    assert fresh(one).share == 3
    settings = DispatchSettings.current()
    assert settings.method == 'share' and settings.balance_from > started
    body[f'share_{two.pk}'] = '0'
    body[f'share_{one.pk}'] = '9'
    assert 'لم يُحفظ شيء' in told(client.post(url, body, follow=True))
    assert fresh(one).share == 3


def test_the_page_moves_orders_and_says_what_stayed(w):
    company(w)
    two = another(priority=2)
    here, gone = sent(w), sent(w, status='picked_up')
    client = page(staff('ops', 'عمليات التوصيل'))
    answer = client.post(reverse('admin-dispatch'), {
        'order': [here.pk, gone.pk], 'to': two.pk, 'reason': 'ضغط'}, follow=True)
    assert 'طلب واحد' in told(answer) and 'استلمت الشركة بضاعتها' in told(answer)
    assert fresh(here).company == two and fresh(gone).company != two


def test_finance_reads_the_page_and_changes_nothing(w):
    company(w)
    two, order = another(priority=2), sent(w)
    client = page(staff('fin', 'الشؤون المالية'))
    assert client.get(reverse('admin-dispatch')).status_code == 200
    assert client.post(reverse('admin-dispatch'), {'do': 'share_out', 'method': 'load'}).status_code == 403
    client.post(reverse('admin-dispatch'), {'order': [order.pk], 'to': two.pk, 'reason': 'x'})
    assert fresh(order).company != two
    assert page(staff('help', 'الدعم الفني')).get(reverse('admin-dispatch')).status_code in (200, 403)


def test_the_terms_of_refused_trips_are_the_owners_to_change(w):
    co = company(w)
    url = reverse('admin:core_deliverycompany_change', args=[co.pk])
    assert 'name="refused_bearer"' not in page(staff('ops', 'عمليات التوصيل')).get(url).content.decode()
    assert 'name="refused_bearer"' in page(boss()).get(url).content.decode()


def test_orders_with_a_stopped_company_are_called_out(w):
    from core.inbox import queues
    co = company(w)
    order = sent(w)
    DeliveryCompany.objects.filter(pk=co.pk).update(is_active=False)
    DeliveryOrder.objects.filter(pk=order.pk).update(assigned_at=timezone.now() - timedelta(hours=5))
    ops = staff('ops', 'عمليات التوصيل')
    rows = [r for r in queues.rows_for(ops) if r['queue'] == 'deliveries_stranded']
    assert len(rows) == 1 and rows[0]['overdue']
    assert 'موقوفة ومعها' in page(ops).get(reverse('admin-dispatch')).content.decode()


def test_the_portal_says_the_terms(w):
    co = company(w, return_percent=50, refused_bearer='buyer')
    terms = api(co.account).get('/api/delivery-company/me/').data['data']['company']['terms']
    assert terms.pop('seller')
    assert terms == {
        'refused': 'لكم أجرة التوصيل كاملة مما دفعه الزبون في التطبيق، ولا أجرة إن لم يدفع شيئاً',
        'returned': 'لكم أجرة الذهاب كاملة، وعن الإرجاع 50% من أجرة التوصيل حين تصل البضاعة إلى البائع'}


def new_company(**k):
    return {'name': 'الواحة', 'intra_governorate_fee': 5000, 'inter_governorate_fee': 8000,
            'platform_commission_percent': 5, 'max_combined_units': 6, 'priority': 1, 'share': 1, 'is_active': 'on',
            'accepts_new': 'on', 'governorates': [BAGHDAD, BASRA], 'refused_bearer': 'company', 'refused_percent': 100,
            'return_percent': 100, 'cash_limit': 1000000, 'settle_every_days': 3,
            'rates-TOTAL_FORMS': 0, 'rates-INITIAL_FORMS': 0, **k}


def test_a_company_is_added_with_its_login_in_one_step():
    client, url = page(boss()), reverse('admin:core_deliverycompany_add')
    refused = client.post(url, new_company(login_name='waha', login_password='12345678'))
    assert 'لا توجد أخطاء لتصحيحها' not in refused.content.decode()
    assert refused.status_code == 200 and not User.objects.filter(username='waha').exists()
    assert client.post(url, new_company(login_name='waha', login_password='Nakhla-Basra-77')).status_code == 302
    made = DeliveryCompany.objects.get()
    assert (made.account.username, made.governorates) == ('waha', [BAGHDAD, BASRA])
    assert made.account.check_password('Nakhla-Basra-77') and not made.account.is_staff
    taken = client.post(url, new_company(name='أخرى', login_name='WAHA', login_password='Nakhla-Basra-77'))
    assert taken.status_code == 200 and DeliveryCompany.objects.count() == 1


def test_the_log_says_what_changed_in_words(w):
    co = company(w)
    owner = boss()
    client = page(owner)
    url = reverse('admin-dispatch')
    client.post(url, {'do': 'share_out', 'method': 'priority', f'priority_{co.pk}': 1, f'share_{co.pk}': 1,
                      f'daily_capacity_{co.pk}': 40})
    client.post(reverse('admin:core_deliverycompany_add'),
                new_company(login_name='waha', login_password='Nakhla-Basra-77'))
    log = client.get(reverse('admin-money-log')).content.decode()
    assert 'أقصى رحلات في اليوم: فارغ ← 40' in log and 'تستلم طلبات جديدة: نعم ← لا' in log
    assert 'من موظفي اللوحة' not in log


def test_only_the_owner_makes_the_login():
    """The login's wallet is where the fees go."""
    client = page(staff('ops', 'عمليات التوصيل'))
    url = reverse('admin:core_deliverycompany_add')
    if client.get(url).status_code == 403:
        return
    client.post(url, new_company(login_name='waha', login_password='Nakhla-Basra-77'))
    assert not User.objects.filter(username='waha').exists()
