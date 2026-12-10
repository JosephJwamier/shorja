"""عمولة كي كارد على السحب يدفعها صاحبه (core/money/withdraw_fees.py)، 2026-12-10.

كانت المنصة تدفعها من حسابها بلا أثر: يُخصم من المحفظة 100,000 ويخرج من البنك
100,000 وعمولة. الآن يُحوَّل الصافي، وما أخذته كي كارد فعلاً يُقابَل بما خُصم.

الأرقام: العمولة 1,000 ثابتة و0.5% من المبلغ، فسحب 100,000 عمولته 1,500.
"""
import io
import zipfile
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Transaction, TransferBatch, User, WithdrawalFee, WithdrawalRequest, get_or_create_wallet
from core.money import books, monthly, transfers, withdraw_fees
from core.money.withdraw_fees import FeeRefused
from core.services.commission import platform_account
from core.services.wallet_activity import build_activity
from core.services.withdrawals import (
    WithdrawalReviewError, approve_withdrawal, cancel_withdrawal, reject_withdrawal,
)
from core.tests.test_admin_money import SUPPORT, balance, boss, customer, fresh, logged_in, staff

pytestmark = pytest.mark.django_db
NIGHTLY = 'nightly'


@pytest.fixture(autouse=True)
def quiet():
    cache.clear()
    with patch('core.notifications.send_push_notification'):
        yield
    cache.clear()


@pytest.fixture
def charged():
    return withdraw_fees.change('1,000', '0.5')


def merchant(name='tajer', cash=500000):
    user = customer(name, cash=cash)
    User.objects.filter(pk=user.pk).update(phone='+96477%08d' % user.pk, phone_verified=True)
    return User.objects.get(pk=user.pk)


def ask(user, amount=100000, **more):
    client = APIClient()
    client.force_authenticate(user=user)
    return client.post('/api/wallet/withdraw/', {
        'amount': str(amount), 'account_number': '6330123456789012', 'holder_name': 'علي حسن', **more}, format='json')


def asked(user, amount=100000, **more):
    answer = ask(user, amount, **more)
    assert answer.status_code == 201, answer.data
    return WithdrawalRequest.objects.get(pk=answer.data['data']['id'])


def listed(payer, *rows):
    return transfers.add(payer, [(w, 'معروف') for w in rows])


def platform():
    return balance(platform_account())


# ---------------------------------------------------------------- what it is

@pytest.mark.parametrize('fixed, percent, amount, fee', [
    ('1500', '0', 100000, 1500), ('0', '1.5', 100000, 1500), ('500', '1', 12350, 624),
    ('0', '0.35', 5000, 18), ('0', '0', 100000, 0), ('', '', 100000, 0),
    ('1,500', '0', 100000, 1500), ('0', '0,5', 100000, 500), ('٠', '٠٫٥', 100000, 500)])
def test_a_fixed_amount_a_percent_or_both_in_whole_dinars(fixed, percent, amount, fee):
    withdraw_fees.change(fixed, percent)
    assert withdraw_fees.quote(D(amount)) == fee


@pytest.mark.parametrize('fixed, percent', [
    ('-1', '0'), ('0', '-1'), ('كثير', '0'), ('0', '100'), ('5000', '0'), ('4000', '20'), ('NaN', '0'), ('0', '0.12345')])
def test_a_fee_that_leaves_nothing_of_the_least_withdrawal_is_refused(charged, fixed, percent):
    with pytest.raises(FeeRefused):
        withdraw_fees.change(fixed, percent)
    assert withdraw_fees.quote(D(100000)) == 1500


# ---------------------------------------------------------------- asking for it

def test_the_merchant_is_shown_it_and_it_is_fixed_on_the_request(charged):
    user = merchant()
    client = APIClient()
    client.force_authenticate(user=user)
    rates = client.get('/api/wallet/me/').data['data']['withdrawal_fee']
    assert (D(rates['fixed']), D(rates['percent'])) == (1000, D('0.5'))
    answer = ask(user, fee='1500')
    assert (D(answer.data['data']['fee']), D(answer.data['data']['net'])) == (1500, 98500)
    assert '98,500' in answer.data['message']
    assert get_or_create_wallet(user).held_balance == 100000   # the whole of it
    withdraw_fees.change('9', '0')
    assert WithdrawalRequest.objects.get().fee == 1500


def test_a_fee_they_were_not_shown_is_not_taken(charged):
    user = merchant()
    answer = ask(user, fee='1000')
    assert (answer.status_code, answer.data['code']) == (400, 'fee_changed')
    assert D(answer.data['withdrawal_fee']['percent']) == D('0.5') and '1,500' in answer.data['message']
    assert not WithdrawalRequest.objects.exists() and get_or_create_wallet(user).held_balance == 0
    assert ask(user, fee='1501').status_code == 201   # a dinar of the app's rounding


def test_an_app_that_sends_no_fee_is_told_it(charged):
    answer = ask(merchant())
    assert answer.status_code == 201 and '1,500' in answer.data['message']


def test_a_request_from_before_the_fee_keeps_its_whole_amount():
    waiting = asked(merchant())
    withdraw_fees.change('1000', '0.5')
    approve_withdrawal(waiting, reviewed_by=boss())
    assert Transaction.objects.get(transaction_type='payout').amount == 100000
    assert not Transaction.objects.filter(transaction_type='withdrawal_fee').exists()


@pytest.mark.parametrize('undo', [cancel_withdrawal, lambda w: reject_withdrawal(w, reviewed_by=None, admin_notes='x')])
def test_a_request_not_paid_costs_nothing(charged, undo):
    user = merchant()
    undo(asked(user))
    wallet = get_or_create_wallet(user)
    assert (wallet.balance, wallet.held_balance) == (500000, 0)


# ---------------------------------------------------------------- sending it

def test_paid_alone_the_net_is_sent_and_the_platform_loses_nothing(charged):
    user, before = merchant(), platform()
    with patch('core.notifications.notify_push') as push, patch('django.db.transaction.on_commit', lambda f, **k: f()):
        approve_withdrawal(asked(user), reviewed_by=boss())
    assert balance(user) == 400000 and platform() == before
    kinds = dict(Transaction.objects.filter(user=user).values_list('transaction_type', 'amount'))
    assert kinds == {'payout': 98500, 'withdrawal_fee': 1500}
    told = [c.args[2] for c in push.call_args_list if c.args[0] == user][-1]
    assert '98,500' in told and '1,500' in told
    titles = [e['title'] for e in build_activity(user)['entries']]
    assert 'عمولة كي كارد على السحب' in titles


def test_the_banks_file_carries_the_net(charged):
    payer = staff('wf_file')
    listed(payer, asked(merchant()), asked(merchant('thani'), 50000))
    page = logged_in(payer).get(reverse('admin-money-transfers') + '?download=1')
    with zipfile.ZipFile(io.BytesIO(page.content)) as book:
        sheet = book.read('xl/worksheets/sheet1.xml').decode('utf-8')
    assert '98500' in sheet and '48750' in sheet and '147250' in sheet and '>100000' not in sheet


@pytest.mark.parametrize('took, moved', [(None, 0), ('2750', 0), ('4000', -1250), ('2000', 750), ('0', 2750)])
def test_what_qi_card_took_for_the_list_is_set_against_what_was_charged(charged, took, moved):
    """1,500 and 1,250 were charged."""
    payer, before = staff('wf_list'), platform()
    batch = listed(payer, asked(merchant()), asked(merchant('thani'), 50000))
    transfers.pay(batch, payer, 'TRX-1', took)
    assert platform() - before == moved
    batch = fresh(batch)
    assert (batch.status, batch.bank_fee) == (TransferBatch.STATUS_PAID, 2750 if took is None else D(took))
    assert Transaction.objects.filter(transaction_type__in=('transfer_loss', 'transfer_gain')).count() == bool(moved)


@pytest.mark.parametrize('took', ['', 'ألف', '-5', '147250', '1.234'])
def test_a_mistyped_fee_pays_nothing(charged, took):
    payer = staff('wf_typo')
    batch = listed(payer, asked(merchant()), asked(merchant('thani'), 50000))
    with pytest.raises(transfers.BatchRefused):
        transfers.pay(batch, payer, 'TRX-1', took)
    assert fresh(batch).status == TransferBatch.STATUS_OPEN
    assert not WithdrawalRequest.objects.filter(status='approved').exists()


def test_a_mistyped_fee_on_one_alone_pays_nothing(charged):
    user = merchant()
    request = asked(user)
    with pytest.raises(WithdrawalReviewError):
        approve_withdrawal(request, reviewed_by=boss(), bank_fee='98500')
    assert balance(user) == 500000 and fresh(request).status == 'pending'


# ---------------------------------------------------------------- the books

@pytest.mark.parametrize('took', ['1500', '1800', '900'])
def test_the_books_fall_by_exactly_what_left_the_bank(charged, took):
    today = timezone.localdate()
    user = merchant()
    books.take_snapshot(NIGHTLY, today - timedelta(days=1))
    before = books.position()['expected']
    approve_withdrawal(asked(user), reviewed_by=boss(), bank_fee=took)
    left = 98500 + D(took)
    assert before - books.position()['expected'] == left
    start, end = books.day_bounds(today)
    out = {r['key']: r['amount'] for r in books.flows(start, end)['out']}
    assert (out['withdrawals'], out['withdrawal_fees']) == (98500, D(took))
    assert books.continuity(today)['ok']
    assert books.platform_earned(start, end)['transfer_loss'] == D(took) - 1500


def test_the_month_shows_the_fee_and_the_difference(charged):
    approve_withdrawal(asked(merchant()), reviewed_by=boss(), bank_fee='1800')
    report = monthly.report(timezone.localdate().replace(day=1))
    rows = {row[0]: row[2] for _title, lines in report['sections'] for row in lines}
    assert rows['سحوبات حُوِّلت'] == 98500 and rows['عمولة كي كارد على السحوبات'] == 1800
    assert [v for k, v in rows.items() if k.startswith('فرق عمولة السحب')] == [-300]


# ---------------------------------------------------------------- the page

def test_finance_changes_it_from_the_transfers_page_and_the_log_says_so():
    client, url = logged_in(staff('wf_fin')), reverse('admin-money-transfers')
    assert 'تتحمّله المنصة' in client.get(url).content.decode()   # not written yet
    page = client.post(url, {'do': 'fee', 'fixed': '1,000', 'percent': '0.5'}, follow=True)
    html = page.content.decode()
    assert '1,000 د.ع + 0.5%' in html and '98,500' in html
    assert client.post(url, {'do': 'fee', 'fixed': '9999', 'percent': '0'}, follow=True).status_code == 200
    assert WithdrawalFee.current().fixed == 1000
    log = logged_in(boss()).get(reverse('admin-money-log')).content.decode()
    assert 'عمولة كي كارد على السحب' in log and '0 د.ع ← 1,000 د.ع' in log


def test_support_cannot_change_it(charged):
    answer = logged_in(staff('wf_sup', SUPPORT)).post(
        reverse('admin-money-transfers'), {'do': 'fee', 'fixed': '0', 'percent': '0'})
    assert answer.status_code == 403 and withdraw_fees.quote(D(100000)) == 1500


def test_the_list_is_paid_from_the_page_with_what_qi_card_took(charged):
    payer = staff('wf_page')
    client, url = logged_in(payer), reverse('admin-money-transfers')
    listed(payer, asked(merchant()))
    html = client.get(url).content.decode()
    assert 'name="bank_fee"' in html and 'value="1,500"' in html and '98,500' in html
    client.post(url, {'do': 'pay', 'bank_reference': 'TRX-9', 'bank_fee': '1700'})
    batch = TransferBatch.objects.get()
    assert (batch.status, batch.bank_fee) == (TransferBatch.STATUS_PAID, 1700)
    assert 'خُصم من أصحابها 1,500' in client.get(url).content.decode()


def test_one_alone_is_paid_from_its_page_with_what_qi_card_took(charged):
    client, request = logged_in(staff('wf_one')), asked(merchant())
    url = reverse('admin:core_withdrawalrequest_review', args=[request.pk])
    html = client.get(url).content.decode()
    assert '98,500' in html and 'value="1,500"' in html
    client.post(url, {'decision': 'approve', 'admin_notes': 'تم', 'bank_fee': '1600'})
    request = fresh(request)
    assert (request.status, request.bank_fee) == ('approved', 1600)
