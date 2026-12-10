"""حساب شركة التوصيل مع المنصة وتسويته (core/money/couriers.py)، وبوابتها،
وصفحات الإدارة، وثغرات المال التي كشفها الفحص في 2026-12-10.

الأرقام هنا: طلب دفع عند الاستلام بـ 100,000، عربونه 20,000، أجرة التوصيل
10,000 وعمولة المنصة منها 10%. المندوب يأخذ 90,000 نقداً، يبقى منها للشركة
9,000، وللمنصة 81,000.
"""
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Group
from django.db.models import ProtectedError
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from core.delivery_utils import create_outbound_delivery_order, record_receipt
from core.models import (
    CashSettlement, DeliveryCompany, DeliveryOrder, Reservation, User, Wallet, get_or_create_wallet,
)
from core.money import couriers
from core.services.commission import platform_account
from core.services.withdrawals import not_withdrawable
from core.tests.test_delivery_commission import collect_cash, make_company, make_reservation, make_user
from core.wallet_utils import release_reservation_payment

pytestmark = pytest.mark.django_db
DUE = D('81000')
FINANCE, DELIVERY, SUPPORT = 'الشؤون المالية', 'عمليات التوصيل', 'الدعم الفني'


@pytest.fixture(autouse=True)
def no_seller_commission(settings):
    settings.PLATFORM_COMMISSION_PERCENT = '0'


@pytest.fixture(autouse=True)
def quiet():
    with patch('core.notifications.send_push_notification'):
        yield


def balance(user):
    """From the database: the accounts' objects in these tests outlive the
    moves the service makes on fresh copies of them."""
    return Wallet.objects.filter(user=user).values_list('balance', flat=True).first() or D(0)


def staff(name, group=FINANCE):
    user = User.objects.create_user(username=name, password='x', is_staff=True)
    user.groups.add(Group.objects.get(name=group))
    return User.objects.get(pk=user.pk)


def boss(name='owner'):
    return User.objects.create_superuser(username=name, password='x', email=f'{name}@example.com')


_n = iter(range(10000))


def cod_order(company, *, collected=True, days_ago=0):
    """A COD order: 81,000 of its cash is the platform's."""
    n = next(_n)
    seller, buyer = make_user(f's{n}'), make_user(f'b{n}')
    order = create_outbound_delivery_order(make_reservation(seller, buyer, deposit_only=True))
    assert order.company_id == company.pk
    if collected:
        collect_cash(order)
        DeliveryOrder.objects.filter(pk=order.pk).update(
            status='confirmed', cash_collected_at=timezone.now() - timedelta(days=days_ago))
        order.refresh_from_db()
    return order


# ---- ما على الشركة -----------------------------------------------------------

def test_the_debt_is_collected_cash_less_what_entries_took_off():
    company = make_company()
    cod_order(company)
    cod_order(company)
    assert couriers.debt(company) == 2 * DUE
    CashSettlement.objects.create(company=company, amount=D(50000))       # an old-style row
    CashSettlement.objects.create(company=company, amount=D(30000), status='pending')
    CashSettlement.objects.create(company=company, amount=D(1000), kind='adjust_up')
    assert couriers.debt(company) == 2 * DUE - 50000 + 1000
    assert company.outstanding_cash_liability() == couriers.debt(company)


def test_cash_the_buyer_has_not_confirmed_is_shown_but_is_not_debt():
    company = make_company()
    order = cod_order(company, collected=False)
    DeliveryOrder.objects.filter(pk=order.pk).update(status='delivered', delivered_at=timezone.now())
    assert couriers.debt(company) == 0
    assert couriers.cash_in_hand(company) == DUE


def test_the_books_count_the_same_debt():
    from core.money import books
    company = make_company()
    cod_order(company)
    CashSettlement.objects.create(company=company, amount=D(10000))
    assert books.courier_cash() == couriers.debt(company) == DUE - 10000


# ---- تسجيل النقد --------------------------------------------------------------

def test_cash_received_lowers_the_debt_and_clears_the_oldest_orders_it_covers():
    company, finance = make_company(), staff('fin')
    new, old = cod_order(company, days_ago=1), cod_order(company, days_ago=9)
    entry = couriers.record(company, 'cash', '90,000', by=finance, method='cash', reference='R-1')
    assert entry.status == 'applied' and entry.applied_at
    assert couriers.debt(company) == 2 * DUE - 90000
    old.refresh_from_db()
    new.refresh_from_db()
    assert old.cash_settlement_id == entry.pk     # 81,000 of the 90,000
    assert new.cash_settlement_id is None         # 9,000 is not enough for it
    couriers.record(company, 'cash', '72,000', by=finance, method='bank')
    new.refresh_from_db()
    assert couriers.debt(company) == 0 and new.cash_settlement_id is not None


def test_a_large_receipt_waits_for_a_second_finance_person(settings):
    settings.WITHDRAWAL_TWO_PERSON_ABOVE = 50000
    company, first, second = make_company(), staff('fin1'), staff('fin2')
    cod_order(company)
    entry = couriers.record(company, 'cash', '81000', by=first, method='cash')
    assert entry.status == 'pending' and couriers.debt(company) == DUE
    assert not couriers.can_decide(first, entry)
    with pytest.raises(couriers.CourierEntryRefused):
        couriers.decide(entry, by=first, approve=True)
    couriers.decide(entry, by=second, approve=True)
    assert couriers.debt(company) == 0
    with pytest.raises(couriers.CourierEntryRefused):
        couriers.decide(entry, by=second, approve=True)


def test_only_finance_records_and_the_amount_must_be_real():
    company = make_company()
    cod_order(company)
    with pytest.raises(couriers.CourierEntryRefused):
        couriers.record(company, 'cash', '1000', by=staff('ops', DELIVERY), method='cash')
    finance = staff('fin')
    for amount, method in (('0', 'cash'), ('-5', 'cash'), ('abc', 'cash'), ('1000', '')):
        with pytest.raises(couriers.CourierEntryRefused):
            couriers.record(company, 'cash', amount, by=finance, method=method)
    assert CashSettlement.objects.count() == 0


# ---- المقاصّة والشطب والتصحيح --------------------------------------------------

def test_netting_takes_it_from_the_companys_own_wallet():
    company, finance = make_company(), staff('fin')
    cod_order(company)
    get_or_create_wallet(company.account).credit(D(30000))
    with pytest.raises(couriers.CourierEntryRefused):
        couriers.record(company, 'netting', '40000', by=finance)     # more than its wallet
    with pytest.raises(couriers.CourierEntryRefused):
        couriers.record(company, 'netting', '90000', by=finance)     # more than its debt
    couriers.record(company, 'netting', '30000', by=finance)
    assert balance(company.account) == 0
    assert couriers.debt(company) == DUE - 30000


def test_a_write_off_is_the_platforms_loss_and_the_owners_decision():
    company, finance = make_company(), staff('fin')
    cod_order(company)
    with pytest.raises(couriers.CourierEntryRefused):
        couriers.record(company, 'write_off', '1000', by=finance)     # no reason
    entry = couriers.record(company, 'write_off', '1000', by=finance, note='ضاع مع السائق')
    assert entry.status == 'pending' and couriers.debt(company) == DUE
    assert not couriers.can_decide(staff('fin2'), entry)
    before = balance(platform_account())
    couriers.decide(entry, by=boss(), approve=True)
    assert couriers.debt(company) == DUE - 1000
    assert balance(platform_account()) == before - 1000


def test_an_upward_correction_needs_a_reason():
    company, finance = make_company(), staff('fin')
    with pytest.raises(couriers.CourierEntryRefused):
        couriers.record(company, 'adjust_up', '500', by=finance)
    couriers.record(company, 'adjust_up', '500', by=finance, note='نقد لم يُسجَّل')
    assert couriers.debt(company) == 500 and balance(platform_account()) == 500


# ---- تأكيد الشركة وكشف الحساب --------------------------------------------------

def test_the_company_confirms_or_disputes_once():
    company, finance = make_company(), staff('fin')
    cod_order(company)
    entry = couriers.record(company, 'cash', '1000', by=finance, method='cash')
    with pytest.raises(couriers.CourierEntryRefused):
        couriers.acknowledge(entry, user=company.account, confirmed=False)     # no reason
    couriers.acknowledge(entry, user=company.account, confirmed=False, note='سلّمنا 2000')
    entry.refresh_from_db()
    assert (entry.company_ack, entry.company_note) == ('disputed', 'سلّمنا 2000')
    with pytest.raises(couriers.CourierEntryRefused):
        couriers.acknowledge(entry, user=company.account, confirmed=True)


def test_the_statement_carries_a_running_balance():
    company, finance = make_company(), staff('fin')
    cod_order(company, days_ago=40)
    cod_order(company)
    couriers.record(company, 'cash', '50000', by=finance, method='cash')
    today = timezone.localdate()
    s = couriers.statement(company, today - timedelta(days=30), today)
    assert s['opening'] == DUE                        # the order of 40 days ago
    assert s['closing'] == 2 * DUE - 50000 == couriers.debt(company)
    assert [r['balance'] for r in s['rows']][-1] == s['closing']


def test_aging_puts_old_cash_in_its_bucket():
    company = make_company()
    cod_order(company, days_ago=1)
    cod_order(company, days_ago=20)
    amounts = {b['label']: b['amount'] for b in couriers.aging(company)}
    assert amounts['حتى يومين'] == DUE and amounts['أكثر من 14 يوماً'] == DUE
    assert couriers.oldest_days(company) == 20


def test_part_of_an_order_paid_shows_as_still_owed_and_the_list_adds_up_to_the_debt():
    company, fin = make_company(), staff('fin')
    for days in (9, 5, 1):
        cod_order(company, days_ago=days)
    couriers.record(company, 'cash', DUE + 30000, by=fin, method='cash')   # the first order, and part of the second
    second, third = couriers.owed_orders(company)
    assert (second.paid_part, second.still_owed) == (D(30000), DUE - 30000)
    assert (third.paid_part, third.still_owed) == (D(0), DUE)
    assert sum(b['amount'] for b in couriers.aging(company)) == couriers.debt(company) == 2 * DUE - 30000
    # A correction upwards belongs to no order: the debt is larger, no order is.
    couriers.record(company, 'adjust_up', 31000, by=fin, note='عدّ ناقص')
    assert sum(o.still_owed for o in couriers.owed_orders(company)) == 2 * DUE
    assert couriers.debt(company) == 2 * DUE + 1000

    client = Client()
    client.force_login(fin)
    page = client.get(reverse('admin-money-courier', args=[company.pk])).content.decode()
    assert 'وعليها فوقها 1,000' in page


def test_a_receipt_above_all_the_cash_it_holds_is_a_typing_mistake(settings):
    settings.WITHDRAWAL_TWO_PERSON_ABOVE = 100000
    company, first, second = make_company(), staff('fin'), staff('fin2')
    cod_order(company)
    cod_order(company, collected=False)
    DeliveryOrder.objects.filter(cash_collected=False).update(status='delivered', delivered_at=timezone.now())
    with pytest.raises(couriers.CourierEntryRefused):
        couriers.record(company, 'cash', 2 * DUE + 1, by=first, method='cash')
    assert not CashSettlement.objects.exists()
    # Two waiting for the second person: what fits once does not fit twice.
    one = couriers.record(company, 'cash', 2 * DUE, by=first, method='cash')
    two = couriers.record(company, 'cash', 2 * DUE, by=first, method='cash')
    couriers.decide(one, by=second, approve=True)
    with pytest.raises(couriers.CourierEntryRefused):
        couriers.decide(two, by=second, approve=True)
    two.refresh_from_db()
    assert two.status == 'pending' and two.decided_by is None
    assert couriers.debt(company) == -DUE


def test_cash_handed_over_before_the_buyer_confirms_is_not_late_afterwards(django_capture_on_commit_callbacks):
    company, fin = make_company(), staff('fin')
    order = cod_order(company, collected=False)
    DeliveryOrder.objects.filter(pk=order.pk).update(status='delivered', delivered_at=timezone.now())
    order.refresh_from_db()
    entry = couriers.record(company, 'cash', DUE, by=fin, method='cash')
    assert couriers.debt(company) == -DUE
    [row] = couriers.overview()
    assert row['net'] == 0                       # early cash is not the company's
    with django_capture_on_commit_callbacks(execute=True):
        record_receipt(order)
    order.refresh_from_db()
    company.refresh_from_db()
    assert couriers.debt(company) == 0
    assert order.cash_settlement_id == entry.pk and company.cash_since is None
    assert couriers.oldest_days(company) is None


def test_the_sidebar_draws_no_badge_for_nothing():
    """Unfold's own template draws an empty coloured box for a count of none."""
    from django.template.loader import render_to_string
    from django.utils.functional import lazy
    draw = lambda text: render_to_string('unfold/helpers/app_list_badge.html', {
        'item': {'badge': 'a.b', 'badge_callback': lazy(lambda: text)(), 'badge_variant': 'warning'}}).strip()
    assert draw('') == ''
    assert '>' in draw('3') and '3' in draw('3')


# ---- السحب وهي مدينة ------------------------------------------------------------

def test_a_company_cannot_withdraw_what_it_owes():
    company = make_company()
    cod_order(company)
    assert not_withdrawable(company.account)[0] == DUE
    assert not_withdrawable(make_user('plain'))[0] == 0


# ---- البوابة --------------------------------------------------------------------

def portal(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


def test_the_portal_is_for_active_companies_only():
    company = make_company()
    assert portal(company.account).get('/api/delivery-company/me/').status_code == 200
    for other in (make_user('someone'), staff('ops', DELIVERY)):
        x = portal(other).get('/api/delivery-company/me/')
        assert (x.status_code, x.data['code']) == (403, 'not_delivery_company')
    DeliveryCompany.objects.filter(pk=company.pk).update(is_active=False)
    x = portal(User.objects.get(pk=company.account_id)).get('/api/delivery-company/me/')
    assert (x.status_code, x.data['code']) == (403, 'company_inactive')


def test_an_inactive_company_works_no_orders():
    company = make_company()
    order = cod_order(company, collected=False)
    DeliveryCompany.objects.filter(pk=company.pk).update(is_active=False)
    client = portal(User.objects.get(pk=company.account_id))
    assert client.post(f'/api/delivery-orders/{order.pk}/pick-up/').status_code in (403, 404)
    order.refresh_from_db()
    assert order.status == 'assigned'


def test_the_company_reads_its_account_and_answers_a_settlement():
    company, finance = make_company(), staff('fin')
    cod_order(company)
    entry = couriers.record(company, 'cash', '1000', by=finance, method='cash')
    client = portal(company.account)
    me = client.get('/api/delivery-company/me/').data['data']
    assert D(me['debt']) == DUE - 1000 and D(me['net']) == 1000 - DUE
    assert len(client.get('/api/delivery-company/unsettled/').data['data']['orders']) == 1
    assert client.get('/api/delivery-company/settlements/').data['data'][0]['id'] == entry.pk
    statement = client.get('/api/delivery-company/statement/').data['data']
    assert D(statement['closing']) == DUE - 1000
    x = client.post(f'/api/delivery-company/settlements/{entry.pk}/ack/', {'confirmed': True}, format='json')
    assert x.status_code == 200 and x.data['data']['company_ack'] == 'confirmed'


# ---- صفحات الإدارة ---------------------------------------------------------------

def test_staff_pages_by_role_and_finance_records_cash():
    company = make_company()
    cod_order(company)
    page = reverse('admin-money-courier', args=[company.pk])
    for user, expected in ((staff('fin'), 200), (staff('ops', DELIVERY), 200), (staff('sup', SUPPORT), 403)):
        client = Client()
        client.force_login(user)
        assert client.get(reverse('admin-money-couriers')).status_code == expected
        assert client.get(page).status_code == expected
    client = Client()
    client.force_login(User.objects.get(username='fin'))
    client.post(page, {'do': 'cash', 'amount': '81,000', 'method': 'cash'})
    assert couriers.debt(company) == 0
    assert client.get(page, {'download': '1'}).status_code == 200


# ---- ثغرات المال ------------------------------------------------------------------

def test_releasing_cod_without_the_cash_pays_no_fee_that_was_never_paid():
    """The fee was never charged: crediting it made money from nothing."""
    company = make_company()
    order = cod_order(company, collected=False)
    reservation = order.reservation
    release_reservation_payment(reservation)
    assert balance(company.account) == 0 and balance(platform_account()) == 0
    assert balance(reservation.item.owner) == D(20000)     # the deposit, whole


def test_a_refunded_order_cannot_be_marked_received_later():
    """A late «تم الاستلام» on a refunded order booked cash nobody took."""
    company = make_company()
    order = cod_order(company, collected=False)
    DeliveryOrder.objects.filter(pk=order.pk).update(status='delivered', delivered_at=timezone.now())
    Reservation.objects.filter(pk=order.reservation_id).update(status='refunded')
    buyer = order.reservation.buyer
    x = portal(buyer).post(f'/api/delivery-orders/{order.pk}/confirm-receipt/')
    order.refresh_from_db()
    assert x.status_code == 400 and not order.cash_collected


def test_a_company_with_history_is_not_deleted():
    company = make_company()
    CashSettlement.objects.create(company=company, amount=D(1000))
    with pytest.raises(ProtectedError):
        company.delete()
