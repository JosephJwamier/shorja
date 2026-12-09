"""«ما ينتظرك» (core/inbox): the admin's home page since phase 2 of the
redesign, 2026-12-09.

One list of everything waiting for a staff decision, the overdue first; each
role sees only what it may open; «خذها» holds a row for two hours; above it
four numbers, the monitor's alerts and the last staff decisions. The charts
that were the home page moved to «نبض المنصة» (test_admin_dashboard.py).
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.inbox import queues
from core.inbox.models import InboxClaim
from core.models import (
    Category, DeliveryOrder, DepositRequest, Item, Report, Reservation, User,
    WithdrawalRequest, get_or_create_wallet,
)
from core.monitoring import ops

pytestmark = pytest.mark.django_db

FINANCE, SUPPORT, CONTENT, DELIVERY = 'الشؤون المالية', 'الدعم الفني', 'إدارة المحتوى', 'عمليات التوصيل'


# ---------------------------------------------------------------- helpers

def staff(name, group=None):
    user = User.objects.create_user(username=name, password='pass12345', is_staff=True)
    if group:
        user.groups.add(Group.objects.get(name=group))
    return User.objects.get(pk=user.pk)  # no cached permissions


def boss(name='inbox_boss'):
    return User.objects.create_superuser(username=name, password='x', email=f'{name}@example.com')


def person(name):
    return User.objects.create_user(username=name, password='pass12345')


def aged(obj, field, hours):
    type(obj).objects.filter(pk=obj.pk).update(**{field: timezone.now() - timedelta(hours=hours)})


def withdrawal(name='inbox_seller', amount='250000', hours=0):
    w = WithdrawalRequest.objects.create(user=person(name), amount=Decimal(amount), status='pending')
    if hours:
        aged(w, 'created_at', hours)
    return w


def deposit(name='inbox_payer', amount='50000', hours=0):
    d = DepositRequest.objects.create(user=person(name), amount=Decimal(amount), status='pending')
    if hours:
        aged(d, 'created_at', hours)
    return d


def report(name='inbox_reporter'):
    return Report.objects.create(reporter=person(name), reported_user=person(f'{name}_bad'), reason='scam')


def item(owner):
    category, _ = Category.objects.get_or_create(name='cat', slug='cat')
    return Item.objects.create(owner=owner, title='هاتف', description='d', category=category,
                               condition='used', quantity=3, status='active')


def delivery(hours=0):
    seller, buyer = person('inbox_ship_seller'), person('inbox_ship_buyer')
    reservation = Reservation.objects.create(
        item=item(seller), buyer=buyer, quantity=1, deposit_amount=Decimal('100'),
        total_price=Decimal('100'), expires_at=timezone.now() + timedelta(days=1))
    order = DeliveryOrder.objects.create(
        reservation=reservation, direction='outbound', status='assigned',
        from_name='البائع', from_phone='0000', from_address='a',
        to_name='المشتري', to_phone='1111', to_address='b', item_summary='هاتف')
    if hours:
        aged(order, 'assigned_at', hours)
    return order


def home(user):
    client = Client()
    client.force_login(user)
    return client.get(reverse('admin:index')).content.decode()


def post_claim(user, key, do='take'):
    client = Client()
    client.force_login(user)
    return client.post(reverse('admin-inbox-claim'), {'key': key, 'do': do})


def queues_seen(user):
    return {row['queue'] for row in queues.rows_for(user)}


# ---------------------------------------------------------------- the page

def test_the_home_page_is_the_inbox():
    withdrawal()
    html = home(boss())
    assert 'ما ينتظرك' in html
    assert 'سحب 250,000 د.ع' in html
    assert 'خذها' in html
    assert 'registrations-chart' not in html  # the charts moved to «نبض المنصة»


def test_the_overdue_come_first_in_red():
    fresh = withdrawal()
    late = deposit(hours=2)  # a deposit's limit is one hour
    rows = queues.rows_for(boss())
    assert rows[0]['key'] == f'depositrequest:{late.pk}'
    assert rows[0]['overdue'] and rows[0]['left'].startswith('متأخّر')
    fresh_row = next(r for r in rows if r['key'] == f'withdrawalrequest:{fresh.pk}')
    assert not fresh_row['overdue'] and fresh_row['left'].startswith('يبقى')
    assert '<tr class="ib-row-late">' in home(boss('inbox_boss2'))


@pytest.mark.parametrize('hours, text', [
    (-1, 'متأخّر ساعة'), (-2, 'متأخّر ساعتين'), (-5, 'متأخّر 5 ساعات'), (-20, 'متأخّر 20 ساعة'),
    (3, 'يبقى 3 ساعات'), (-72, 'متأخّر 3 أيام'), (-24 * 12, 'متأخّر 12 يوماً'),
])
def test_the_deadline_reads_in_arabic(hours, text):
    now = timezone.now()
    assert queues._left(now + timedelta(hours=hours), now) == text


def test_each_row_opens_its_decision_screen():
    w = withdrawal()
    row = next(r for r in queues.rows_for(boss()) if r['queue'] == 'withdrawals')
    assert row['link'] == reverse('admin:core_withdrawalrequest_change', args=[w.pk])


def test_each_role_sees_only_its_queues():
    withdrawal()
    report()
    assert queues_seen(staff('ib_fin', FINANCE)) == {'withdrawals'}
    assert queues_seen(staff('ib_sup', SUPPORT)) == {'reports'}
    assert queues_seen(staff('ib_con', CONTENT)) == {'reports'}
    assert queues_seen(staff('ib_del', DELIVERY)) == set()
    assert queues_seen(staff('ib_none')) == set()


def test_a_delivery_shows_only_once_it_is_late():
    """Deliveries move on their own; listing each one on the way would bury
    what needs a decision."""
    order = delivery()
    user = staff('ib_del2', DELIVERY)
    assert 'deliveries_pickup' not in queues_seen(user)
    aged(order, 'assigned_at', ops.sla_hours('deliveries_pickup') + 6)
    rows = [r for r in queues.rows_for(user) if r['queue'] == 'deliveries_pickup']
    assert len(rows) == 1 and rows[0]['overdue']


def test_the_limits_are_the_ones_agreed_and_can_be_changed(settings):
    assert {key: ops.sla_hours(key) for key in (
        'deposits', 'withdrawals', 'reports', 'disputes', 'installments',
        'deliveries_pickup', 'deliveries_transit')} == {
        'deposits': 1, 'withdrawals': 24, 'reports': 24, 'disputes': 48, 'installments': 48,
        'deliveries_pickup': 24, 'deliveries_transit': 72}
    settings.MONITOR_SLA_HOURS = {'deposits': 3}
    assert ops.sla_hours('deposits') == 3


# ---------------------------------------------------------------- «خذها»

def test_take_holds_the_row_two_hours_and_opens_it():
    w = withdrawal()
    user = staff('ib_take', FINANCE)
    response = post_claim(user, f'withdrawalrequest:{w.pk}')
    assert response.status_code == 302
    assert response['Location'] == reverse('admin:core_withdrawalrequest_change', args=[w.pk])
    claim = InboxClaim.objects.get(key=f'withdrawalrequest:{w.pk}')
    assert claim.claimed_by == user
    left = claim.expires_at - timezone.now()
    assert timedelta(hours=1, minutes=59) < left <= timedelta(hours=2)


def test_someone_elses_row_cannot_be_taken_until_it_runs_out():
    w = withdrawal()
    key = f'withdrawalrequest:{w.pk}'
    first, second = staff('ib_first', FINANCE), staff('ib_second', FINANCE)
    post_claim(first, key)
    response = post_claim(second, key)
    assert response['Location'] == reverse('admin:index')
    assert InboxClaim.objects.get(key=key).claimed_by == first

    InboxClaim.objects.filter(key=key).update(expires_at=timezone.now() - timedelta(minutes=1))
    post_claim(second, key)
    assert InboxClaim.objects.get(key=key).claimed_by == second


def test_the_page_shows_who_holds_a_row():
    w = withdrawal()
    post_claim(staff('ib_holder', FINANCE), f'withdrawalrequest:{w.pk}')
    html = home(staff('ib_other', FINANCE))
    assert 'ib_holder' in html
    assert 'اطّلع' in html


def test_only_the_holder_or_the_superuser_lets_go():
    w = withdrawal()
    key = f'withdrawalrequest:{w.pk}'
    post_claim(staff('ib_keep', FINANCE), key)
    post_claim(staff('ib_grab', FINANCE), key, do='release')
    assert InboxClaim.objects.filter(key=key).exists()
    post_claim(boss(), key, do='release')
    assert not InboxClaim.objects.filter(key=key).exists()


def test_a_role_cannot_take_what_it_cannot_open():
    w = withdrawal()
    assert post_claim(staff('ib_del3', DELIVERY), f'withdrawalrequest:{w.pk}').status_code == 403
    assert not InboxClaim.objects.exists()


def test_only_inbox_rows_can_be_taken_and_only_by_post():
    user = boss()
    assert post_claim(user, f'user:{user.pk}').status_code == 400
    assert post_claim(user, 'withdrawalrequest:abc').status_code == 400
    client = Client()
    client.force_login(user)
    assert client.get(reverse('admin-inbox-claim')).status_code == 405


# ---------------------------------------------------------------- the sidebar

def test_the_sidebar_total_counts_what_the_user_can_act_on():
    withdrawal()
    report()

    def badge(user):
        cache.delete(queues.COUNTS_CACHE_KEY)
        request = RequestFactory().get('/')
        request.user = user
        return queues.sidebar_badge(request)

    assert badge(boss()) == '2'
    assert badge(staff('ib_badge_fin', FINANCE)) == '1'
    assert badge(staff('ib_badge_none')) == ''


# ---------------------------------------------------------------- the rest of the page

def test_the_strip_shows_money_only_to_finance():
    withdrawal(amount='70000')
    support = queues.strip_for(staff('ib_strip_sup', SUPPORT))
    assert support['shows_orders'] and not support['shows_money']
    finance = queues.strip_for(staff('ib_strip_fin', FINANCE))
    assert finance['shows_money'] and finance['payouts_total'] == Decimal('70000')
    assert queues.strip_for(staff('ib_strip_con', CONTENT)) is None


def test_the_money_held_counts_a_paid_order_not_yet_released():
    from core.wallet_utils import complete_reservation
    seller, buyer = person('ib_held_seller'), person('ib_held_buyer')
    get_or_create_wallet(buyer).credit(Decimal('1000.00'))
    reservation = Reservation.objects.create(
        item=item(seller), buyer=buyer, quantity=1, deposit_amount=Decimal('100.00'),
        total_price=Decimal('100.00'), expires_at=timezone.now() + timedelta(days=1))
    complete_reservation(reservation, payment_type='full')
    assert queues.strip_for(boss())['held'] == Decimal('100.00')


def test_the_alerts_are_what_the_last_tick_found():
    from core.monitoring import tasks
    user = boss()
    problem = {'status': 'warn', 'title': 'القرص', 'value': '91%', 'detail': ''}
    cache.set(tasks.LAST_PROBLEMS_KEY, [problem], 60)
    assert queues.health_problems(user) == [problem]
    cache.delete(tasks.LAST_PROBLEMS_KEY)
    assert queues.health_problems(user)[0]['title'] == 'المراقِب لم يعمل منذ دقائق'
    assert queues.health_problems(staff('ib_health_sup', SUPPORT)) is None


def test_the_tick_leaves_its_problems_for_the_home_page():
    from core.monitoring import tasks
    with patch('core.monitoring.tasks.alerts.announce'), \
            patch('core.monitoring.tasks.health.check_certificates', return_value=[]):
        tasks.monitor_tick()
    found = cache.get(tasks.LAST_PROBLEMS_KEY)
    assert isinstance(found, list)
    assert not any(r['key'].startswith('ops:') for r in found)


def test_the_last_decisions_read_in_arabic():
    from auditlog.context import set_actor
    user = boss()
    w = withdrawal()
    with set_actor(user):
        w.status = 'approved'
        w.save()
    decisions = queues.recent_decisions(user)
    assert decisions[0]['who'] == user
    assert decisions[0]['change'] == 'بانتظار الموافقة ← وافقت الإدارة وحُوِّل'
    assert queues.recent_decisions(staff('ib_log_sup', SUPPORT)) is None


# ---------------------------------------------------------------- the reports page

def test_the_charts_are_on_the_reports_page_for_whoever_reads_the_income():
    client = Client()
    client.force_login(staff('ib_rep_none'))
    assert client.get(reverse('admin-reports')).status_code == 403
    client.force_login(boss())
    response = client.get(reverse('admin-reports'))
    assert response.status_code == 200
    assert 'id="registrations-chart"' in response.content.decode()
