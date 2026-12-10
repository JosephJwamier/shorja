"""أجور توصيل على بائعين يأخذها السائق منهم نقداً (core/money/dues.py)، 2026-12-10.

القاعدة: المنصة لا تدفع عن أحد. ما وُضع على البائع يدفعه نقداً للسائق حين يعيد
إليه البضاعة، ولا تُمسّ محفظته قبل ذلك. وإن لم يدفع أُخذ من محفظته، وما لا تكفيه
من أول شحن أو بيعة. وأجرة ذهاب سبق أن أخذتها الشركة تعود منها للزبون حتى تأخذها
هي من البائع.

الأرقام: أجرة كل رحلة 5,000، عمولة المنصة منها 10%، وقرار «الرحلتان على البائع»
ومحفظته فارغة يترك عليه أجرتين مجموعهما 10,000. الاستقطاع يقع بعد حفظ العملية
(on_commit)، فما يُدخل مالاً هنا يمرّ بـ django_capture_on_commit_callbacks.
"""
from decimal import Decimal as D
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.db import transaction
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.admin_nav import navigation
from core.models import (
    CashSettlement, DeliveryOrder, Dispute, Reservation, Transaction, TripDue, get_or_create_wallet,
)
from core.money import books, couriers, dues, monthly
from core.services.account_deletion import deletion_blocker
from core.services.commission import platform_account
from core.services.wallet_activity import build_activity
from core.services.withdrawals import not_withdrawable, withdrawable_balance
from core.tests.test_abuse_holes import company
from core.tests.test_delivery_dispatch import (
    FEE, START, boss, bring_back, complain, does, page, refuse, send_back, sent, staff, told,
)
from core.tests.test_money_faults import P, api, bal, w  # noqa: F401
from core.tests.test_topup_fee import configured, open_topup, settle  # noqa: F401  (configured is a fixture)
from core.wallet_utils import credit_earnings, release_reservation_payment

pytestmark = pytest.mark.django_db
FINANCE, SUPPORT = 'الشؤون المالية', 'الدعم الفني'


@pytest.fixture(autouse=True)
def quiet():
    cache.clear()
    with patch('core.notifications.send_push_notification'):
        yield
    cache.clear()


@pytest.fixture
def coming_back(w):  # noqa: F811
    """Refused with a complaint the admin upheld, both trips on the seller, who
    has nothing. The courier has the goods, on the way to them."""
    w.co = company(w, platform_commission_percent=10)
    w.leg = refuse(w, sent(w, status='delivered'), reason='مكسور')
    send_back(Dispute.objects.get(), 'seller', 'seller')
    assert does(w.co, w.leg, 'pick-up').status_code == 200
    return w


@pytest.fixture
def owing(coming_back):
    """The goods are home, and the seller did not pay the courier."""
    assert does(coming_back.co, coming_back.leg, 'mark-arrived', seller_paid=False).status_code == 200
    return coming_back


def earn(user, amount, kind='payout'):
    with transaction.atomic():
        credit_earnings(user, D(amount), kind)


def expected():
    return books.position()['expected']


# ---------------------------------------------------------------- nobody pays it for them

def test_the_platform_pays_nothing_and_the_company_waits(owing):
    assert (bal(platform_account()), bal(owing.co.account)) == (0, 0)
    assert (bal(owing.seller), dues.owed(owing.seller)) == (0, 2 * FEE)
    assert bal(owing.buyer) == START   # their refund waits for nobody
    assert [d.trip for d in dues.open_dues().order_by('pk')] == ['أجرة التوصيل إلى الزبون', 'أجرة الإرجاع إلى البائع']


def test_who_does_not_pay_the_courier_pays_from_their_wallet_then_owes_the_rest(w):
    get_or_create_wallet(w.seller).credit(D(7000))
    co = company(w)
    leg = refuse(w, sent(w, status='delivered'), reason='مكسور')
    send_back(Dispute.objects.get(), 'seller', 'seller')
    bring_back(co, leg)
    assert (bal(w.seller), dues.owed(w.seller), bal(co.account)) == (0, 3000, 7000)


@pytest.mark.parametrize('paid_out', [False, True])
@pytest.mark.parametrize('kind, had', [('deposit', 4500), ('full', 4500)])
def test_a_fee_the_company_already_had_goes_back_to_the_buyer_from_it(w, kind, had, paid_out):
    """Received and confirmed, so its share was out of the cash, or out of the
    released sale. The platform does not stand in for the seller here either."""
    co = company(w, platform_commission_percent=10)
    order = sent(w, kind, 'delivered')
    assert api(w.buyer).post(f'/api/delivery-orders/{order.pk}/confirm-receipt/').status_code == 200
    if paid_out:
        with transaction.atomic():
            release_reservation_payment(Reservation.objects.get(pk=order.reservation_id))
    before, owed = expected(), couriers.debt(co)
    send_back(complain(w, order), 'seller', 'seller')
    bring_back(co, DeliveryOrder.objects.get(direction='return'))
    assert bal(w.buyer) == START + order.cash_to_collect
    assert (bal(platform_account()), bal(w.seller), dues.owed(w.seller)) == (0, 0, 2 * FEE)
    had_it = kind == 'deposit' or paid_out
    assert couriers.debt(co) - owed == (had if had_it else 0)
    assert CashSettlement.objects.filter(kind='fee_back').count() == had_it
    assert expected() == before


# ---------------------------------------------------------------- in cash, to the courier

def test_the_courier_is_told_what_to_take_and_must_say_if_they_did(coming_back):
    w, leg = coming_back, coming_back.leg
    data = api(w.co.account).get(f'/api/delivery-orders/{leg.pk}/').data
    assert D(data['collect_from_seller']) == 2 * FEE
    assert D(api(w.buyer).get(f'/api/delivery-orders/{leg.pk}/').data['collect_from_seller']) == 0
    answer = does(w.co, leg, 'mark-arrived')
    assert (answer.status_code, answer.data['code']) == (400, 'seller_owes')
    assert DeliveryOrder.objects.get(pk=leg.pk).status == 'picked_up'


def test_paid_in_cash_the_company_keeps_its_part_and_owes_the_cut(coming_back):
    w, before = coming_back, expected()
    assert does(w.co, w.leg, 'mark-arrived', seller_paid=True, collected='10000.00').status_code == 200
    assert dues.owed(w.seller) == 0 and bal(w.seller) == 0
    # 9,000 of the cash is the company's; the platform's 1,000 is now on it.
    assert couriers.debt(w.co) == 1000 and bal(platform_account()) == 1000
    assert bal(w.co.account) == 0
    assert DeliveryOrder.objects.get(pk=w.leg.pk).trip_paid == 4500
    assert set(TripDue.objects.values_list('cash', flat=True)) == {FEE}
    assert expected() == before


def test_the_wallet_is_left_alone_while_the_goods_are_on_the_way(coming_back, django_capture_on_commit_callbacks):
    """Or the courier would take in cash what the wallet had paid."""
    w = coming_back
    with django_capture_on_commit_callbacks(execute=True):
        earn(w.seller, 30000)
    assert (bal(w.seller), dues.owed(w.seller)) == (30000, 2 * FEE)
    with django_capture_on_commit_callbacks(execute=True):
        assert does(w.co, w.leg, 'mark-arrived', seller_paid=True, collected='10000.00').status_code == 200
    assert (bal(w.seller), dues.owed(w.seller)) == (30000, 0)
    assert not Transaction.objects.filter(transaction_type='courier_trip').exists()


def test_not_paying_the_courier_takes_it_from_the_wallet_at_once(coming_back, django_capture_on_commit_callbacks):
    w = coming_back
    get_or_create_wallet(w.seller).credit(D(30000))
    with django_capture_on_commit_callbacks(execute=True):
        assert does(w.co, w.leg, 'mark-arrived', seller_paid=False).status_code == 200
    assert (bal(w.seller), dues.owed(w.seller)) == (20000, 0)
    assert (bal(w.co.account), bal(platform_account())) == (9000, 1000)


def test_goods_home_before_the_ruling_leave_no_courier_to_pay(w, django_capture_on_commit_callbacks):
    co = company(w)
    order = sent(w, status='picked_up')
    assert does(co, order, 'mark-failed', reason='الزبون غائب').status_code == 200
    assert does(co, DeliveryOrder.objects.get(direction='return'), 'mark-arrived').status_code == 200
    get_or_create_wallet(w.seller).credit(D(30000))
    with django_capture_on_commit_callbacks(execute=True):
        send_back(Dispute.objects.get(), 'seller', 'seller')
    assert (bal(w.seller), bal(co.account)) == (20000, 2 * FEE)


def test_an_old_amount_is_refused(coming_back):
    """One trip was forgiven while the courier was on the way: they take what
    is left, and no more."""
    w, owner = coming_back, boss()
    first, second = dues.open_dues().order_by('pk')
    dues.waive(first, by=owner, note='خطأ الشركة')
    answer = does(w.co, w.leg, 'mark-arrived', seller_paid=True, collected='10000.00')
    assert answer.status_code == 400 and 'بقي عليه 5,000' in answer.data['message']
    dues.waive(second, by=owner, note='خطأ الشركة')
    answer = does(w.co, w.leg, 'mark-arrived', seller_paid=True, collected='5000.00')
    assert answer.status_code == 400 and 'لا تأخذوا منه شيئاً' in answer.data['message']
    assert does(w.co, w.leg, 'mark-arrived').status_code == 200


def test_paid_later_from_the_companys_page(owing):
    client = api(owing.co.account)
    rows = client.get('/api/delivery-company/dues/').data['data']
    assert [D(r['left']) for r in rows] == [FEE, FEE] and all(r['with_seller'] for r in rows)
    url = f"/api/delivery-company/dues/{rows[0]['id']}/collected/"
    assert client.post(url, {'collected': '4000.00'}, format='json').status_code == 400
    assert client.post(url, {'collected': '5000.00'}, format='json').status_code == 200
    assert client.post(url, {'collected': '5000.00'}, format='json').status_code == 404
    assert dues.owed(owing.seller) == FEE and couriers.debt(owing.co) == 500


def test_it_is_taken_when_the_goods_arrive_not_before(coming_back):
    client = api(coming_back.co.account)
    row = client.get('/api/delivery-company/dues/').data['data'][0]
    assert not row['with_seller']
    assert client.post(f"/api/delivery-company/dues/{row['id']}/collected/").status_code == 400


def test_another_company_sees_nothing_of_it(owing):
    from core.tests.test_delivery_dispatch import another
    client = api(another().account)
    assert client.get('/api/delivery-company/dues/').data['data'] == []
    due = TripDue.objects.first()
    assert client.post(f'/api/delivery-company/dues/{due.pk}/collected/').status_code == 404


def test_staff_cannot_write_the_systems_entries(owing):
    for kind in CashSettlement.AUTO_KINDS:
        with pytest.raises(couriers.CourierEntryRefused):
            couriers.record(owing.co, kind, '500', by=boss(kind), note='x')


# ---------------------------------------------------------------- out of their wallet

def test_a_top_up_pays_it_first(owing, django_capture_on_commit_callbacks):
    _response, intent = open_topup(owing.seller, 200000)
    with django_capture_on_commit_callbacks(execute=True):
        settle(intent)
    assert bal(owing.seller) == 198000 - 2 * FEE
    assert dues.owed(owing.seller) == 0
    assert (bal(owing.co.account), bal(platform_account())) == (9000, 1000)


def test_a_sale_pays_it_when_its_money_is_released(owing, django_capture_on_commit_callbacks):
    order = sent(owing, status='confirmed')
    assert dues.owed(owing.seller) == 2 * FEE   # a sale on its way pays nothing yet
    with django_capture_on_commit_callbacks(execute=True), transaction.atomic():
        release_reservation_payment(Reservation.objects.get(pk=order.reservation_id))
    assert bal(owing.seller) == P - 3000 - 2 * FEE
    assert dues.owed(owing.seller) == 0


def test_the_oldest_is_paid_first_and_in_part(owing, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        earn(owing.seller, 3000)
    first, second = TripDue.objects.order_by('pk')
    assert (first.paid, second.paid) == (3000, 0) and first.settled_at is None
    assert bal(owing.co.account) == 2700
    with django_capture_on_commit_callbacks(execute=True):
        earn(owing.seller, 4000)
    first, second = TripDue.objects.order_by('pk')
    assert (first.left, second.left) == (0, 3000)
    assert first.settled_at is not None and second.settled_at is None
    assert bal(owing.seller) == 0


def test_a_refund_is_left_alone_but_cannot_be_withdrawn(owing, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        earn(owing.seller, 30000, 'refund')
    assert (bal(owing.seller), dues.owed(owing.seller)) == (30000, 2 * FEE)
    amount, why = not_withdrawable(owing.seller)
    assert amount >= 2 * FEE and 'أجرة توصيل عليك' in why
    assert withdrawable_balance(owing.seller) <= 30000 - 2 * FEE


def test_money_held_for_something_else_is_not_taken(owing, django_capture_on_commit_callbacks):
    """A withdrawal already asked for, a bid's deposit: only what is free."""
    get_or_create_wallet(owing.seller).credit(D(20000))
    get_or_create_wallet(owing.seller).hold(D(20000))
    with django_capture_on_commit_callbacks(execute=True):
        earn(owing.seller, 4000)
    assert bal(owing.seller) == 20000 and dues.owed(owing.seller) == 2 * FEE - 4000


def test_who_owes_nothing_pays_nothing(w, django_capture_on_commit_callbacks):  # noqa: F811
    with django_capture_on_commit_callbacks(execute=True):
        earn(w.seller, 4000)
    assert bal(w.seller) == 4000
    assert not Transaction.objects.filter(transaction_type='courier_trip').exists()


def test_the_account_stays_until_it_is_paid(owing):
    """Or they open another with the same number, owing nothing."""
    Reservation.objects.update(status='refunded')
    Dispute.objects.update(status='resolved')
    assert 'عليك 10,000' in deletion_blocker(owing.seller)


def test_they_are_told_at_each_step(w, django_capture_on_commit_callbacks):  # noqa: F811
    co = company(w)
    leg = refuse(w, sent(w, status='delivered'), reason='مكسور')
    with patch('core.notifications.notify_push') as push, django_capture_on_commit_callbacks(execute=True):
        send_back(Dispute.objects.get(), 'seller', 'seller')
        bring_back(co, leg)
    titles = [c.args[1] for c in push.call_args_list if c.args[0] == w.seller]
    assert titles.count('عليك أجرة توصيل 5,000 د.ع') == 2
    assert 'بقيت عليك أجرة توصيل' in titles   # the courier said they did not pay
    with patch('core.notifications.notify_push') as push, django_capture_on_commit_callbacks(execute=True):
        earn(w.seller, 6000)
        dues.paid_in_cash(dues.open_dues(w.seller).filter(order=leg))
    said = {c.args[1]: c.args[2] for c in push.call_args_list}
    assert '5,000' in said['سُجّل دفعك لأجرة التوصيل']
    assert 'لم يبقَ عليك شيء' in said['دُفعت أجرة توصيل عليك']


# ---------------------------------------------------------------- forgiving it

def test_forgiving_needs_a_reason_and_the_company_does_not_get_it(owing):
    due = dues.open_dues().first()
    with pytest.raises(dues.DueRefused):
        dues.waive(due, by=boss(), note='  ')
    dues.waive(due, by=boss('second'), note='خطأ الشركة')
    due.refresh_from_db()
    assert (due.waived, due.left, due.waived_note) == (FEE, 0, 'خطأ الشركة')
    assert dues.owed(owing.seller) == FEE
    assert (bal(platform_account()), bal(owing.co.account)) == (0, 0)
    with pytest.raises(dues.DueRefused, match='من قبل'):
        dues.waive(due, by=boss('third'), note='مرة أخرى')


def test_who_may_forgive(owing):
    due = dues.open_dues().first()
    with pytest.raises(dues.DueRefused):
        dues.waive(due, by=staff('help', SUPPORT), note='x')
    owner = boss()
    TripDue.objects.filter(pk=due.pk).update(user=owner)
    with pytest.raises(dues.DueRefused, match='عن نفسه'):
        dues.waive(due, by=owner, note='x')
    TripDue.objects.filter(pk=due.pk).update(user=owing.seller, amount=D(90000000))
    with pytest.raises(dues.DueRefused, match='المدير'):
        dues.waive(due, by=staff('fin', FINANCE), note='x')
    assert dues.waive(due, by=owner, note='x').waived == 90000000


# ---------------------------------------------------------------- where it is seen

def test_the_page_totals_it_by_person_and_company_and_forgives(owing):
    client, url = page(staff('fin', FINANCE)), reverse('admin-money-dues')
    answer = client.get(url)
    assert answer.status_code == 200
    assert (answer.context['open_total'], answer.context['people_count']) == (2 * FEE, 1)
    assert [(c['order__company'], c['left']) for c in answer.context['companies']] == [(owing.co.pk, 2 * FEE)]
    assert owing.seller.username in answer.content.decode()
    due = dues.open_dues().first()
    done = client.post(url, {'due': due.pk, 'note': 'خطأ الشركة'}, follow=True)
    assert 'أُسقط 5,000' in told(done) and done.context['open_total'] == FEE
    closed = client.get(url + '?state=closed&person=%d' % owing.seller.pk)
    assert 'خطأ الشركة' in closed.content.decode()
    for nobody in ('?person=%d' % owing.buyer.pk, '?company=0'):
        assert client.get(url + nobody).status_code == 200
    assert client.get(url + '?person=%d' % owing.buyer.pk).context['page'].paginator.count == 0


def test_support_does_not_open_it(owing):
    assert page(staff('help', SUPPORT)).get(reverse('admin-money-dues')).status_code == 403


def test_the_menu_counts_the_open_ones(owing):
    request = RequestFactory().get('/')
    request.user = staff('fin', FINANCE)
    links = {i['link']: i for g in navigation(request) for i in g['items']}
    assert reverse('admin-money-dues') in links
    from core.admin_site import open_dues
    assert str(open_dues(request)) == '2'


def test_a_persons_page_and_the_companys_carry_the_mark(owing):
    html = page(boss()).get(reverse('admin-person', args=[owing.seller.pk])).content.decode()
    assert 'عليه أجور توصيل' in html and reverse('admin-money-dues') + f'?person={owing.seller.pk}' in html
    html = page(boss('other')).get(reverse('admin-person', args=[owing.buyer.pk])).content.decode()
    assert 'عليه أجور توصيل' not in html
    html = page(boss('third')).get(reverse('admin-money-courier', args=[owing.co.pk])).content.decode()
    assert reverse('admin-money-dues') + f'?company={owing.co.pk}' in html


def test_the_platforms_income_carries_none_of_it(owing):
    month = monthly.report(timezone.localdate().replace(day=1))
    income = dict((title, rows) for title, rows in month['sections'])['دخل المنصة']
    assert {row[0]: row[2] for row in income}['صافي دخل المنصة'] == 0


def test_inside_the_order_only_the_seller_reads_what_to_pay_the_courier(coming_back):
    w, pk = coming_back, coming_back.leg.reservation_id
    leg = lambda who: api(who).get(f'/api/reservations/{pk}/').data
    leg_of = lambda who: (lambda d: d.get('data', d))(leg(who))['delivery_order']
    assert D(leg_of(w.seller)['collect_from_seller']) == 2 * FEE
    assert D(leg_of(w.buyer)['collect_from_seller']) == 0
    assert leg_of(w.buyer)['company_name'] == w.co.name


def test_a_notice_about_the_wallet_opens_the_wallet(owing, django_capture_on_commit_callbacks):
    with patch('core.notifications.notify_push') as push, django_capture_on_commit_callbacks(execute=True):
        earn(owing.seller, 4000)
    assert [c.kwargs['data'].get('screen') for c in push.call_args_list] == ['wallet']


def test_the_app_shows_it(owing, django_capture_on_commit_callbacks):
    assert D(api(owing.seller).get('/api/wallet/me/').data['data']['trip_due']) == 2 * FEE
    assert D(build_activity(owing.seller)['trip_due']) == 2 * FEE
    with django_capture_on_commit_callbacks(execute=True):
        earn(owing.seller, 4000)
    assert 'أجرة رحلة توصيل' in [e['title'] for e in build_activity(owing.seller)['entries']]
