"""المال في لوحة الإدارة (core/money): المرحلة الرابعة من تطوير اللوحة، 2026-12-09.

ما يجب أن يصحّ:
- الدفاتر لا تتحرّك إلا بما عبر حافّة الحساب: شراء وتحرير للبائع وقيد من
  حساب المنصة لا تغيّر «ما يجب أن يكون في الحساب»، وشحن وسحب وقيد من خارج
  النظام تغيّره بقدرها بالضبط، وأي تعديل بلا أثر يظهر فرقاً.
- فرق البنك يبقى مفتوحاً حتى يُكتب تفسيره.
- لا يتغيّر رصيد باليد إلا بقيد له سبب واسم، وما فوق الحدّ ينتظر المدير.
- قائمة التحويل: تنبيه «شحن ثم سحب» يطلب سبباً، والطلب في القائمة المفتوحة
  لا يُلغى ولا يُبتّ فيه وحده، و«حُوِّل» تعتمد الكل أو لا شيء.
- السحب الكبير يحتاج شخصين متى وُجد شخصان.
- السجلّ يقول بالعربية من فعل ماذا.
"""
import io
import zipfile
from datetime import timedelta
from decimal import Decimal as D

import pytest
from auditlog.context import set_actor
from django.contrib.auth.models import Group
from django.db import transaction
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from core.admin_nav import navigation
from core.inbox import queues
from core.models import DepositRequest, Reservation, Transaction, User, WithdrawalRequest, get_or_create_wallet
from core.money import audit, books, corrections, monthly, risk, transfers
from core.money.models import MoneySnapshot, TransferBatch, WalletCorrection
from core.money.tasks import take_nightly_snapshot
from core.money.xlsx import XLSX_MIME
from core.services.commission import platform_account
from core.services.moderation import suspend_user
from core.services.wallet_activity import build_activity
from core.services.withdrawals import (
    WithdrawalInBatch, WithdrawalReviewError, approve_withdrawal, first_approve, reject_withdrawal,
    two_person_needed,
)
from core.tests.test_money_faults import res, w  # noqa: F401  (w is a fixture)
from core.wallet_utils import complete_reservation, release_reservation_payment

pytestmark = pytest.mark.django_db

FINANCE, SUPPORT = 'الشؤون المالية', 'الدعم الفني'
NIGHTLY, BANK = MoneySnapshot.KIND_NIGHTLY, MoneySnapshot.KIND_BANK


# ---------------------------------------------------------------- helpers

def staff(name, group=FINANCE, first=''):
    user = User.objects.create_user(username=name, password='pass12345', is_staff=True, first_name=first,
                                    date_joined=timezone.now() - timedelta(days=400))
    if group:
        user.groups.add(Group.objects.get(name=group))
    return User.objects.get(pk=user.pk)  # no cached permissions


def boss(name='money_boss'):
    return User.objects.create_superuser(username=name, password='x', email=f'{name}@example.com')


def customer(name='ali', *, days=60, cash=0, first='علي', last='حسن'):
    user = User.objects.create_user(username=name, password='pass12345', first_name=first, last_name=last,
                                    date_joined=timezone.now() - timedelta(days=days))
    if cash:
        get_or_create_wallet(user).credit(D(cash))
    return user


def pending(user, amount, *, account='0123456789', holder=None):
    """A request as the app makes it: the amount held, the account on it."""
    get_or_create_wallet(user).hold(D(amount))
    return WithdrawalRequest.objects.create(
        user=user, amount=D(amount), status='pending', account_number=account, card_last4=account[-4:],
        holder_name=f'{user.first_name} {user.last_name}' if holder is None else holder)


def topped_up(user, amount, *, fee=None, when=None):
    """A card top-up the gateway confirmed: the net in the wallet, the fee apart."""
    amount = D(amount)
    DepositRequest.objects.create(user=user, amount=amount, fee=amount / 100 if fee is None else D(fee),
                                  status='completed', completed_at=when or timezone.now())
    get_or_create_wallet(user).credit(amount)


def balance(user):
    return get_or_create_wallet(user).balance


def logged_in(user):
    client = Client()
    client.force_login(user)
    return client


def fresh(obj):
    return type(obj).objects.get(pk=obj.pk)


# ---------------------------------------------------------------- the books

def test_the_books_move_by_exactly_what_crossed_the_edge(w):
    today = timezone.localdate()
    books.take_snapshot(NIGHTLY, today - timedelta(days=1))
    start = books.position()['expected']

    # In: a card top-up. The gateway's fee never reached us.
    topped_up(w.buyer2, 20000, fee=200)
    assert books.position()['expected'] == start + D(20000)

    # Inside: a purchase waits in escrow, then goes to the seller and the platform.
    r = res(w)
    with transaction.atomic():
        complete_reservation(r, 'full')
    r = Reservation.objects.get(pk=r.pk)
    assert books.escrow_parts()['orders'] == r.amount_charged
    assert books.position()['expected'] == start + D(20000)
    with transaction.atomic():
        release_reservation_payment(r)
    assert books.escrow_parts()['orders'] == 0
    assert books.position()['expected'] == start + D(20000)

    # Out: the seller's withdrawal, paid.
    approve_withdrawal(pending(w.seller, 50000), reviewed_by=None)

    # A correction from the platform's own account moves nothing; one from outside does.
    author = staff('m_books')
    corrections.write(author=author, person=w.buyer, direction='credit', amount=D(300),
                      source=WalletCorrection.SOURCE_PLATFORM, reason='تعويض تأخير التوصيل')
    corrections.write(author=author, person=w.buyer, direction='credit', amount=D(500),
                      source=WalletCorrection.SOURCE_OUTSIDE, reason='حوالة وصلت إلى البنك خارج التطبيق')

    check = books.continuity(today)
    assert check['live']
    assert check['net'] == D(20000) - D(50000) + D(500)
    assert check['drift'] == 0 and check['ok']
    assert books.position()['expected'] == start + check['net']


def test_money_moved_without_a_record_shows_as_drift():
    today = timezone.localdate()
    books.take_snapshot(NIGHTLY, today - timedelta(days=1))
    get_or_create_wallet(customer()).credit(D(7000))  # a balance edited by hand
    check = books.continuity(today)
    assert check['drift'] == D(7000) and not check['ok']


def test_no_check_before_the_first_night():
    assert books.continuity(timezone.localdate()) is None


def test_a_nightly_snapshot_replaces_itself_and_bank_checks_add_up():
    day = timezone.localdate() - timedelta(days=1)
    books.take_snapshot(NIGHTLY, day)
    customer(cash=1000)
    books.take_snapshot(NIGHTLY, day)
    assert MoneySnapshot.objects.filter(kind=NIGHTLY, day=day).count() == 1
    assert books.nightly(day).expected == books.position()['expected']

    books.take_snapshot(BANK, actual=D(0))
    books.take_snapshot(BANK, actual=D(0))
    assert MoneySnapshot.objects.filter(kind=BANK).count() == 2


def test_the_nightly_task_records_yesterday_once():
    customer(cash=5000)
    take_nightly_snapshot()
    take_nightly_snapshot()
    yesterday = timezone.localdate() - timedelta(days=1)
    assert list(MoneySnapshot.objects.values_list('kind', 'day')) == [(NIGHTLY, yesterday)]


# ---------------------------------------------------------------- the day's page

def test_a_bank_difference_stays_open_until_explained():
    customer(cash=10000)
    client = logged_in(staff('m_bank'))
    url = reverse('admin-money-day')
    expected = books.position()['expected']

    client.post(url, {'do': 'bank', 'actual': '{:,.0f}'.format(expected - 2500)})
    snap = MoneySnapshot.objects.get(kind=BANK)
    assert snap.difference == D(-2500) and snap.open_difference
    assert snap.entered_by.username == 'm_bank'

    client.post(url, {'do': 'explain', 'snapshot': snap.pk, 'explanation': '  '})
    assert fresh(snap).open_difference

    client.post(url, {'do': 'explain', 'snapshot': snap.pk, 'explanation': 'عمولة البنك الشهرية'})
    snap = fresh(snap)
    assert not snap.open_difference and snap.explained_by.username == 'm_bank'


def test_a_matching_bank_balance_closes_itself():
    customer(cash=10000)
    logged_in(staff('m_bank2')).post(reverse('admin-money-day'),
                                     {'do': 'bank', 'actual': str(books.position()['expected'])})
    snap = MoneySnapshot.objects.get(kind=BANK)
    assert snap.difference == 0 and not snap.open_difference


def test_the_bank_balance_is_compared_with_today_only():
    yesterday = timezone.localdate() - timedelta(days=1)
    logged_in(staff('m_bank3')).post(reverse('admin-money-day'),
                                     {'do': 'bank', 'actual': '1000', 'day': yesterday.isoformat()})
    assert not MoneySnapshot.objects.exists()


def test_the_day_page_opens_for_finance_and_the_boss_not_support():
    yesterday = timezone.localdate() - timedelta(days=1)
    books.take_snapshot(NIGHTLY, yesterday)
    url = reverse('admin-money-day')
    for user in (boss(), staff('m_day')):
        client = logged_in(user)
        assert client.get(url).status_code == 200
        assert client.get(f'{url}?day={yesterday.isoformat()}').status_code == 200
    assert logged_in(staff('m_day_sup', SUPPORT)).get(url).status_code == 403


# ---------------------------------------------------------------- corrections

def test_a_small_correction_applies_at_once_with_its_reason_and_name():
    person, author = customer(), staff('m_corr')
    entry = corrections.write(author=author, person=person, direction='credit', amount=D(25000),
                              source=WalletCorrection.SOURCE_PLATFORM, reason='تعويض عن طلب تأخّر')
    assert entry.status == WalletCorrection.STATUS_APPLIED and entry.decided_by == author
    assert balance(person) == D(25000)
    assert balance(platform_account()) == D(-25000)
    assert (entry.transaction.user, entry.transaction.transaction_type) == (person, 'correction_in')
    assert Transaction.objects.filter(user=platform_account(), transaction_type='correction_out',
                                      amount=D(25000)).exists()


def test_a_large_correction_waits_for_the_boss():
    person, author, owner = customer(), staff('m_corr2'), boss()
    entry = corrections.write(author=author, person=person, direction='credit', amount=D(150000),
                              source=WalletCorrection.SOURCE_OUTSIDE, reason='حوالة بنكية مباشرة')
    assert entry.status == WalletCorrection.STATUS_PENDING and balance(person) == 0

    queue = next(q for q in queues.queues() if q.key == 'corrections')
    assert queue.visible_to(owner) and not queue.visible_to(author)

    url = reverse('admin-money-corrections')
    assert logged_in(author).post(url, {'do': 'apply', 'entry': entry.pk}).status_code == 403
    assert balance(person) == 0
    logged_in(owner).post(url, {'do': 'apply', 'entry': entry.pk})
    assert fresh(entry).status == WalletCorrection.STATUS_APPLIED and balance(person) == D(150000)


def test_the_boss_may_reject_a_correction_with_a_reason_only():
    person, owner = customer(), boss()
    entry = corrections.write(author=staff('m_corr3'), person=person, direction='credit', amount=D(200000),
                              source=WalletCorrection.SOURCE_OUTSIDE, reason='لا أعرف')
    with pytest.raises(corrections.CorrectionRefused):
        corrections.reject(entry, by=owner, note='')
    corrections.reject(entry, by=owner, note='لا حوالة بهذا المبلغ في كشف البنك')
    assert fresh(entry).status == WalletCorrection.STATUS_REJECTED and balance(person) == 0
    with pytest.raises(corrections.CorrectionRefused):
        corrections.apply(entry, by=owner)


def test_the_boss_correction_of_any_size_applies_at_once():
    person = customer()
    entry = corrections.write(author=boss(), person=person, direction='credit', amount=D(900000),
                              source=WalletCorrection.SOURCE_OUTSIDE, reason='تسوية حساب قديم')
    assert entry.status == WalletCorrection.STATUS_APPLIED and balance(person) == D(900000)


@pytest.mark.parametrize('case', ['no_reason', 'self', 'platform'])
def test_a_correction_without_a_reason_or_on_the_wrong_wallet_is_refused(case):
    author = staff('m_corr4')
    person = {'no_reason': customer(), 'self': author, 'platform': platform_account()}[case]
    with pytest.raises(corrections.CorrectionRefused):
        corrections.write(author=author, person=person, direction='credit', amount=D(1000),
                          source=WalletCorrection.SOURCE_OUTSIDE,
                          reason='' if case == 'no_reason' else 'سبب')
    assert not WalletCorrection.objects.exists()


def test_a_debit_the_wallet_cannot_cover_leaves_nothing_behind():
    person = customer(cash=1000)
    with pytest.raises(corrections.CorrectionRefused):
        corrections.write(author=staff('m_corr5'), person=person, direction='debit', amount=D(5000),
                          source=WalletCorrection.SOURCE_OUTSIDE, reason='مبلغ أُضيف بالخطأ')
    assert balance(person) == D(1000)
    assert not WalletCorrection.objects.exists()  # nothing left waiting for the manager


def test_a_correction_is_in_the_customers_money_story():
    person = customer()
    corrections.write(author=staff('m_corr6'), person=person, direction='credit', amount=D(4000),
                      source=WalletCorrection.SOURCE_PLATFORM, reason='تعويض')
    entry = build_activity(person)['entries'][0]
    assert (entry['kind'], entry['title'], entry['direction']) == ('correction', 'تصحيح من الإدارة', 'in')


def test_the_corrections_page_writes_by_phone_or_username_and_is_closed_to_support():
    person = customer('karim')
    client = logged_in(staff('m_corr7'))
    url = reverse('admin-money-corrections')
    assert client.get(url).status_code == 200
    client.post(url, {'do': 'write', 'person': 'karim', 'direction': 'credit', 'amount': '12,500',
                      'source': WalletCorrection.SOURCE_PLATFORM, 'reason': 'فرق سعر'})
    assert balance(person) == D(12500)
    assert logged_in(staff('m_corr_sup', SUPPORT)).get(url).status_code == 403


# ---------------------------------------------------------------- the transfer list

def test_a_flagged_withdrawal_needs_a_reason_to_join_the_list():
    newcomer = customer('newbie', days=1, cash=50000)
    withdrawal = pending(newcomer, 50000)
    payer = staff('m_tr')
    with pytest.raises(transfers.BatchRefused):
        transfers.add(payer, [(withdrawal, '')])
    assert not TransferBatch.objects.exists()

    batch = transfers.add(payer, [(withdrawal, 'اتصلت به وتأكدت من هويته')])
    withdrawal = fresh(withdrawal)
    assert withdrawal.batch == batch and withdrawal.first_approved_by == payer
    assert withdrawal.risk_note == 'اتصلت به وتأكدت من هويته'


def test_a_withdrawal_in_an_open_list_is_not_cancelled_or_decided_alone():
    person, payer = customer(cash=40000), staff('m_tr2')
    withdrawal = pending(person, 40000)
    transfers.add(payer, [(withdrawal, '')])

    api = APIClient()
    api.force_authenticate(user=person)
    response = api.post(f'/api/wallet/withdrawals/{withdrawal.pk}/cancel/')
    assert response.status_code == 400 and response.data['message'] == WithdrawalInBatch.for_owner
    with pytest.raises(WithdrawalInBatch):
        approve_withdrawal(fresh(withdrawal), reviewed_by=payer)
    with pytest.raises(WithdrawalInBatch):
        reject_withdrawal(fresh(withdrawal), reviewed_by=payer, admin_notes='لا')
    assert fresh(withdrawal).status == 'pending'
    assert get_or_create_wallet(person).held_balance == D(40000)


def test_paying_the_list_approves_every_row_and_forgets_the_accounts():
    a, b, payer = customer('pa', cash=30000), customer('pb', cash=45000), staff('m_tr3')
    rows = [pending(a, 30000, account='1111222233'), pending(b, 45000, account='4444555566')]
    batch = transfers.add(payer, [(wd, '') for wd in rows])

    with pytest.raises(transfers.BatchRefused):
        transfers.pay(batch, payer, '   ')
    transfers.pay(batch, payer, 'TRX-778899')

    batch = fresh(batch)
    assert (batch.status, batch.bank_reference, batch.paid_by) == (TransferBatch.STATUS_PAID, 'TRX-778899', payer)
    for withdrawal in rows:
        withdrawal = fresh(withdrawal)
        assert withdrawal.status == 'approved' and withdrawal.account_number == ''
        assert withdrawal.reviewed_by == payer and 'TRX-778899' in withdrawal.admin_notes
    assert balance(a) == 0 and balance(b) == 0


def test_a_list_with_a_suspended_owner_is_refused_whole():
    a, b, payer = customer('sa', cash=30000), customer('sb', cash=20000), staff('m_tr4')
    rows = [pending(a, 30000), pending(b, 20000)]
    batch = transfers.add(payer, [(wd, '') for wd in rows])
    User.objects.filter(pk=a.pk).update(is_active=False)
    with pytest.raises(transfers.BatchRefused):
        transfers.pay(batch, payer, 'TRX-1')
    assert [fresh(wd).status for wd in rows] == ['pending', 'pending']
    assert balance(a) == D(30000) and balance(b) == D(20000)
    assert fresh(batch).status == TransferBatch.STATUS_OPEN


def test_the_bank_file_has_each_account_with_its_zero_and_the_total():
    a, b, payer = customer('fa', cash=30000), customer('fb', cash=45000), staff('m_tr5')
    transfers.add(payer, [(pending(a, 30000, account='0011222233'), ''), (pending(b, 45000), '')])

    response = logged_in(payer).get(reverse('admin-money-transfers') + '?download=1')
    assert response.status_code == 200 and response['Content-Type'] == XLSX_MIME
    with zipfile.ZipFile(io.BytesIO(response.content)) as book:
        sheet = book.read('xl/worksheets/sheet1.xml').decode('utf-8')
    assert '0011222233' in sheet  # as text: the bank needs the leading zeros
    assert 'علي حسن' in sheet and '75000' in sheet


def test_removing_and_cancelling_give_the_rows_back():
    a, b, payer = customer('ra', cash=30000), customer('rb', cash=20000), staff('m_tr6')
    wa, wb = pending(a, 30000), pending(b, 20000)
    batch = transfers.add(payer, [(wa, ''), (wb, '')])

    transfers.remove(wa)
    assert fresh(wa).batch is None and fresh(wa).status == 'pending'
    transfers.cancel(batch)
    assert fresh(batch).status == TransferBatch.STATUS_CANCELLED and fresh(wb).batch is None

    api = APIClient()
    api.force_authenticate(user=b)
    assert api.post(f'/api/wallet/withdrawals/{wb.pk}/cancel/').status_code == 200


def test_the_transfers_page_is_finances():
    url = reverse('admin-money-transfers')
    assert logged_in(staff('m_tr7')).get(url).status_code == 200
    assert logged_in(staff('m_tr_sup', SUPPORT)).get(url).status_code == 403


# ---------------------------------------------------------------- two people

def test_the_two_person_rule_sleeps_with_one_approver():
    solo = staff('m_solo')
    withdrawal = pending(customer(cash=3_000_000), 3_000_000)
    assert not two_person_needed(withdrawal)
    approve_withdrawal(withdrawal, reviewed_by=solo)
    assert fresh(withdrawal).status == 'approved'


def test_a_large_withdrawal_needs_two_different_people():
    first, second = staff('m_one'), staff('m_two')
    withdrawal = pending(customer(cash=3_000_000), 3_000_000)
    assert two_person_needed(withdrawal)

    with pytest.raises(WithdrawalReviewError):
        approve_withdrawal(fresh(withdrawal), reviewed_by=first)
    first_approve(withdrawal, by=first)
    with pytest.raises(WithdrawalReviewError):
        approve_withdrawal(fresh(withdrawal), reviewed_by=first)
    approve_withdrawal(fresh(withdrawal), reviewed_by=second)
    assert fresh(withdrawal).status == 'approved'


def test_a_large_list_is_marked_paid_by_someone_other_than_who_built_it():
    first, second = staff('m_one2'), staff('m_two2')
    withdrawal = pending(customer(cash=3_000_000), 3_000_000)
    batch = transfers.add(first, [(withdrawal, '')])
    with pytest.raises(transfers.BatchRefused):
        transfers.pay(batch, first, 'TRX-2')
    transfers.pay(batch, second, 'TRX-2')
    assert fresh(withdrawal).status == 'approved'


def test_the_review_page_gives_a_first_approval_and_refuses_the_same_person_twice():
    first, second = staff('m_one3'), staff('m_two3')
    withdrawal = pending(customer(cash=3_000_000), 3_000_000)
    url = reverse('admin:core_withdrawalrequest_review', args=[withdrawal.pk])

    logged_in(first).post(url, {'decision': 'first', 'admin_notes': ''})
    assert fresh(withdrawal).first_approved_by == first
    logged_in(first).post(url, {'decision': 'approve', 'admin_notes': ''})
    assert fresh(withdrawal).status == 'pending'
    assert logged_in(second).post(url, {'decision': 'approve', 'admin_notes': ''}).status_code == 302
    assert fresh(withdrawal).status == 'approved'


# ---------------------------------------------------------------- «شحن ثم سحب»

def test_card_money_out_within_a_week_without_buying_is_flagged():
    person = customer('carder')
    topped_up(person, 80000)
    assert any('شحن بالبطاقة' in f for f in risk.flags(pending(person, 80000)))


def test_card_money_spent_on_a_purchase_is_not_flagged():
    person = customer('buyer')
    topped_up(person, 80000)
    Transaction.objects.create(user=person, transaction_type='purchase', amount=D(10000), status='completed')
    assert risk.flags(pending(person, 70000)) == []


def test_old_or_small_card_money_is_not_flagged():
    person = customer('saver', cash=100000)
    topped_up(person, 80000, when=timezone.now() - timedelta(days=10))
    topped_up(person, 20000)
    assert risk.flags(pending(person, 100000)) == []  # 20,000 in the week is under half


def test_a_young_account_is_flagged():
    flags = risk.flags(pending(customer('young', days=2, cash=5000), 5000))
    assert flags == ['عمر الحساب أقل من أسبوع (يومان)']


@pytest.mark.parametrize('holder,flagged', [
    ('عبدُ الله احمد كريم', False),   # spelled another way, one more name
    ('Sara Ali', True),
    ('', False),                       # nothing to compare
])
def test_the_holder_name_is_compared_the_way_people_write_it(holder, flagged):
    person = customer('abd', first='عبدالله', last='أحمد', cash=5000)
    found = risk.flags(pending(person, 5000, holder=holder))
    assert bool(found) is flagged


def test_the_review_page_wants_a_reason_to_approve_a_flagged_withdrawal():
    withdrawal = pending(customer('newbie2', days=1, cash=20000), 20000)
    client = logged_in(staff('m_risk'))
    url = reverse('admin:core_withdrawalrequest_review', args=[withdrawal.pk])

    assert client.post(url, {'decision': 'approve', 'admin_notes': ''}).status_code == 200
    assert fresh(withdrawal).status == 'pending'
    assert client.post(url, {'decision': 'approve', 'admin_notes': 'هويته مطابقة'}).status_code == 302
    withdrawal = fresh(withdrawal)
    assert withdrawal.status == 'approved' and withdrawal.risk_note == 'هويته مطابقة'


# ---------------------------------------------------------------- «من فعل ماذا»

def test_the_log_tells_who_did_what_in_arabic():
    payer, person = staff('m_log', first='سارة'), customer(cash=50000)
    withdrawal = pending(person, 20000)
    with set_actor(payer):
        approve_withdrawal(withdrawal, reviewed_by=payer, admin_notes='حُوّل من حساب الرافدين')
        corrections.write(author=payer, person=person, direction='credit', amount=D(5000),
                          source=WalletCorrection.SOURCE_PLATFORM, reason='تعويض تأخير')
    owner = boss()
    with set_actor(owner):
        suspend_user(person, reason='بطاقة مسروقة', actor=owner)

    rows = audit.describe(audit.staff_entries().filter(audit.about_person(person)))
    said = {r['text']: r['reason'] for r in rows}
    assert said['وافق سارة على سحب 20,000 د.ع لـ علي حسن وحوّله'] == 'حُوّل من حساب الرافدين'
    assert said['كتب سارة قيد تصحيح (إضافة 5,000 د.ع إلى محفظة علي حسن)'] == 'تعويض تأخير'
    assert any(text.startswith('أوقف money_boss حساب علي حسن') and 'بطاقة مسروقة' in reason
               for text, reason in said.items())


def test_the_log_page_filters_and_is_closed_to_finance():
    payer, person = staff('m_log2', first='سارة'), customer(cash=10000)
    with set_actor(payer):
        corrections.write(author=payer, person=person, direction='credit', amount=D(1000),
                          source=WalletCorrection.SOURCE_PLATFORM, reason='تعويض')
    url = reverse('admin-money-log')
    client = logged_in(boss())
    html = client.get(f'{url}?actor={payer.pk}&kind=money').content.decode()
    assert 'كتب سارة قيد تصحيح' in html
    html = client.get(f'{url}?kind=orders').content.decode()
    assert 'كتب سارة قيد تصحيح' not in html
    assert logged_in(staff('m_log3')).get(url).status_code == 403


# ---------------------------------------------------------------- the month

def test_the_month_adds_up_and_downloads():
    topped_up(customer(), 50000, fee=500)
    data = monthly.report(timezone.localdate().replace(day=1))
    money_in = {label: amount for label, _count, amount in dict(data['sections'])['المال الداخل']}
    assert money_in['شحن بالبطاقة: ما دفعه الزبائن'] == D(50500)
    assert money_in['رسوم البوابة (تذهب للبوابة لا للمنصة)'] == D(500)
    assert money_in['شحن بالبطاقة: الصافي في المحافظ'] == D(50000)

    client = logged_in(staff('m_month'))
    url = reverse('admin-money-month')
    assert client.get(url).status_code == 200
    response = client.get(url + '?download=1')
    assert response['Content-Type'] == XLSX_MIME
    assert zipfile.ZipFile(io.BytesIO(response.content)).testzip() is None


# ---------------------------------------------------------------- the sidebar

def _links(user):
    request = RequestFactory().get('/')
    request.user = user
    return [item['link'] for group in navigation(request) for item in group['items']]


def test_finance_sees_the_money_pages_and_support_does_not():
    pages = [reverse(n) for n in ('admin-money-day', 'admin-money-transfers',
                                  'admin-money-corrections', 'admin-money-month', 'admin-money-dues')]
    finance = _links(staff('m_nav'))
    assert all(page in finance for page in pages)
    assert reverse('admin-money-log') not in finance
    support = _links(staff('m_nav_sup', SUPPORT))
    assert not any(page in support for page in pages)
    assert reverse('admin-money-log') in _links(boss())
