"""شاشة المراقبة: العدّادات، والتنبيه عند التغيّر، والمتأخّرات، والنمو، والصفحة."""
import time
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import DailyCounter, User, UserDailyActivity
from core.monitoring import alerts, health, metrics, ops
from core.monitoring.growth import active_users, funnel, weekly_retention
from core.monitoring.health import FAIL, OK, WARN, _result

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------- counters

def test_bump_adds_up_within_a_day_and_splits_across_days():
    metrics.bump('push.sent')
    metrics.bump('push.sent', 4)
    metrics.bump('push.sent', day=timezone.localdate() - timedelta(days=1))
    assert DailyCounter.objects.get(day=timezone.localdate(), key='push.sent').value == 5
    assert metrics.counter_total('push.sent', days=1) == 5
    assert metrics.counter_total('push.sent', days=2) == 6


def test_bump_once_counts_a_viewer_not_every_playlist_read():
    for _ in range(30):  # the player re-reads the playlist every two seconds
        metrics.bump_once('live.play.hls', 'live_abc:7')
    metrics.bump_once('live.play.hls', 'live_abc:8')
    assert metrics.counter_total('live.play.hls') == 2


def test_activity_is_one_row_per_user_per_day():
    user = User.objects.create_user(username='act', password='x')
    for _ in range(5):
        metrics.note_activity(user)
    assert UserDailyActivity.objects.filter(user=user).count() == 1


def test_an_api_request_marks_its_user_active():
    user = User.objects.create_user(username='api_active', password='x')
    client = APIClient()
    client.force_authenticate(user=user)
    client.get('/api/notifications/')
    assert UserDailyActivity.objects.filter(user=user, day=timezone.localdate()).exists()


def test_the_version_check_counts_launches_by_build():
    client = APIClient()
    client.get('/api/app/version/?platform=android&build=7')
    client.get('/api/app/version/?platform=android&build=7')
    client.get('/api/app/version/?platform=android')  # an older app sends nothing
    client.get('/api/app/version/?platform=android&build=99999999')  # nor junk keys
    assert metrics.counter_total('app.launch.android.7') == 2
    assert metrics.counter_total('app.launch.android.unknown') == 2


def test_backup_mark_turns_the_backup_check_green():
    assert health.check_backup()['status'] == WARN  # never reported
    call_command('monitor_mark', 'backup.ok', stdout=StringIO())
    assert health.check_backup()['status'] == OK


# ---------------------------------------------------------------- alerting

def test_a_problem_is_announced_once_then_its_recovery_once(settings):
    settings.MONITOR_REMIND_HOURS = 6
    disk_full = [_result('disk', 'القرص', FAIL, '95%')]
    disk_ok = [_result('disk', 'القرص', OK, '40%')]

    problems, recovered = alerts.changes_to_announce(disk_full)
    assert [r['key'] for r in problems] == ['disk'] and not recovered

    # Still full a minute later: no second message.
    problems, recovered = alerts.changes_to_announce(disk_full)
    assert not problems and not recovered

    problems, recovered = alerts.changes_to_announce(disk_ok)
    assert not problems and [r['key'] for r in recovered] == ['disk']

    # Healthy and staying healthy: silence.
    assert alerts.changes_to_announce(disk_ok) == ([], [])


def test_a_failure_still_standing_is_reminded_after_the_interval(settings):
    settings.MONITOR_REMIND_HOURS = 6
    down = [_result('redis', 'Redis', FAIL, 'لا يردّ')]
    start = time.time()
    alerts.changes_to_announce(down, now=start)
    assert alerts.changes_to_announce(down, now=start + 3600) == ([], [])
    problems, _ = alerts.changes_to_announce(down, now=start + 6 * 3600 + 1)
    assert [r['key'] for r in problems] == ['redis']


def test_switched_off_checks_never_alert():
    off = [_result('srs', 'خادم البث', health.OFF, 'غير مفعّل')]
    assert alerts.changes_to_announce(off) == ([], [])


def test_nothing_is_sent_without_telegram_settings(settings):
    settings.TELEGRAM_BOT_TOKEN = ''
    with patch('core.monitoring.alerts.requests.post') as post:
        assert alerts.send_telegram('x') is False
    post.assert_not_called()


def test_one_message_carries_every_change(settings):
    settings.TELEGRAM_BOT_TOKEN = 'token'
    settings.TELEGRAM_ALERT_CHAT_ID = '42'
    with patch('core.monitoring.alerts.requests.post') as post:
        post.return_value.status_code = 200
        alerts.announce([_result('disk', 'القرص', FAIL, '95%'),
                         _result('redis', 'Redis', WARN, '300 ms')])
    assert post.call_count == 1
    text = post.call_args.kwargs['json']['text']
    assert 'القرص' in text and 'Redis' in text


# ---------------------------------------------------------------- watchdog

def test_the_watchdog_shouts_when_the_heartbeat_stops_and_again_when_it_returns():
    cache.set(health.HEARTBEAT_KEY, time.time() - 3600, 3600)
    with patch('core.management.commands.monitor_watchdog.send_telegram') as send:
        call_command('monitor_watchdog', stdout=StringIO())
        call_command('monitor_watchdog', stdout=StringIO())  # within the hour: quiet
        assert send.call_count == 1
        cache.set(health.HEARTBEAT_KEY, time.time(), 3600)
        call_command('monitor_watchdog', stdout=StringIO())
        assert send.call_count == 2
        assert 'عادت' in send.call_args.args[0]


def test_the_tick_writes_the_heartbeat():
    from core.monitoring.tasks import monitor_tick
    with patch('core.monitoring.tasks.alerts.announce'), \
            patch('core.monitoring.tasks.health.check_certificates', return_value=[]):
        monitor_tick()
    assert health.check_heartbeat()['status'] == OK


# ---------------------------------------------------------------- operations

def test_only_what_waited_past_its_limit_is_overdue():
    from core.models import WithdrawalRequest
    seller = User.objects.create_user(username='waiting_seller', password='x')
    fresh = WithdrawalRequest.objects.create(user=seller, amount=Decimal('10'), status='pending')
    stale = WithdrawalRequest.objects.create(user=seller, amount=Decimal('20'), status='pending')
    WithdrawalRequest.objects.filter(pk=stale.pk).update(created_at=timezone.now() - timedelta(hours=30))
    row = next(r for r in ops.overdue_items() if r['key'] == 'withdrawals')
    assert row['waiting'] == 2 and row['overdue'] == 1 and row['oldest_hours'] >= 30
    assert fresh.pk


# ---------------------------------------------------------------- growth

def test_active_users_count_people_not_requests():
    a = User.objects.create_user(username='dau_a', password='x')
    b = User.objects.create_user(username='dau_b', password='x')
    today = timezone.localdate()
    UserDailyActivity.objects.create(user=a, day=today)
    UserDailyActivity.objects.create(user=a, day=today - timedelta(days=3))
    UserDailyActivity.objects.create(user=b, day=today - timedelta(days=20))
    active = active_users()
    assert (active['dau'], active['wau'], active['mau']) == (1, 1, 2)


def test_retention_is_blank_before_tracking_began_not_zero():
    User.objects.create_user(username='early', password='x')
    cohorts = weekly_retention()['cohorts']
    assert all(cell is None for row in cohorts for cell in row['cells'])


def test_the_funnel_starts_from_this_months_signups():
    User.objects.create_user(username='funnel_new', password='x')
    steps = funnel()['steps']
    assert steps[0]['count'] >= 1 and steps[0]['of_previous'] is None


# ---------------------------------------------------------------- the page

def test_the_page_is_for_superusers_and_those_granted_it():
    admin_user = User.objects.create_superuser(username='boss', password='x', email='boss@example.com')
    staff = User.objects.create_user(username='clerk', password='x', is_staff=True)
    url = reverse('admin-monitoring')
    client = APIClient()

    client.force_login(staff)
    assert client.get(url).status_code == 403

    client.force_login(admin_user)
    with patch('core.monitoring.health.check_worker_ping',
               return_value=_result('worker', 'عامل Celery', OK, '1 عامل')):
        response = client.get(url)
    assert response.status_code == 200
    assert 'صحة الخادم' in response.content.decode()
