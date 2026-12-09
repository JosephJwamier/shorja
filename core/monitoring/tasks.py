"""مهمّتان دوريّتان (CELERY_BEAT_SCHEDULE في settings.py):

  monitor_tick        كل دقيقة: يكتب النبض، ويفحص، وينبّه عند التغيّر.
  send_daily_report   كل صباح: تقرير الأمس على تيليجرام.

ومن يراقب المراقِب؟ إن توقّف العامل أو beat فلن تعمل monitor_tick لتقول
ذلك. لهذا `manage.py monitor_watchdog` يعمل من cron المضيف، خارج Celery،
ويقرأ عمر النبض — انظر deploy/README.md.
"""
import html
import logging
import time
from datetime import timedelta
from decimal import Decimal

from celery import shared_task
from django.core.cache import cache
from django.db.models import Count, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from . import alerts, app_health, health, ops

logger = logging.getLogger(__name__)

CERTS_KEY = 'mon:certs'
CERTS_TTL = 2 * 3600
TICK_LOCK = 'mon:tick:lock'
# ما وجده آخر فحص معطّلاً، لتعرضه صفحة البداية في اللوحة (core/inbox) بلا أن
# تعيد الفحوص بنفسها. ثلاث دقائق: إن غاب المفتاح فالعامل لم يفحص منذ ثلاث
# دقائق، وهذا وحده ما يجب أن تقوله الصفحة.
LAST_PROBLEMS_KEY = 'mon:last_problems'
LAST_PROBLEMS_TTL = 3 * 60


def _cached_certificates(refresh):
    """الشهادات تُفحص مرة في الساعة: كل فحص اتصال TLS قد يأخذ ثوانٍ."""
    results = cache.get(CERTS_KEY)
    if results is None or refresh:
        results = health.check_certificates()
        cache.set(CERTS_KEY, results, CERTS_TTL)
    return results


def ops_results():
    """البنود المتأخرة بشكل نتائج الفحص، لتمرّ في آلية التنبيه نفسها."""
    summary = ops.ops_summary()
    results = []
    for row in summary['items']:
        status = health.WARN if row['overdue'] else health.OK
        results.append(health._result(
            f"ops:{row['key']}", row['title'],
            status, f"{row['overdue']} متأخر" if row['overdue'] else 'لا تأخير',
            f"أقدمها منذ {row['oldest_hours']} ساعة (الحدّ {row['sla_hours']})" if row['overdue'] else ''))
    anomalies = summary['wallet_anomalies']
    results.append(health._result(
        'ops:wallets', 'محافظ بأرصدة غير طبيعية',
        health.FAIL if anomalies else health.OK, str(anomalies),
        'رصيد سالب أو محجوز أكبر من الرصيد — خطأ برمجي أو تعديل يدوي' if anomalies else ''))
    return results


@shared_task(ignore_result=True)
def monitor_tick():
    # قفلٌ قصير: دقيقةٌ بطيئة (شهادات + SRS لا يردّ) لا تتراكب على التالية.
    if not cache.add(TICK_LOCK, 1, 55):
        return 'skipped: previous tick still running'
    try:
        cache.set(health.HEARTBEAT_KEY, time.time(), 3600)
        minute = timezone.localtime().minute
        results = health.run_all(include_slow=False)
        results += app_health.checks()
        results += _cached_certificates(refresh=(minute == 0))
        # المتأخّرات كل ربع ساعة: لا تتغيّر في دقيقة، واستعلاماتها أثقل.
        if minute % 15 == 0:
            results += ops_results()
        # المتأخّرات لا تُحفظ هنا: صفحة البداية تعرضها صفوفاً بنفسها.
        cache.set(LAST_PROBLEMS_KEY, [
            r for r in results
            if r['status'] in (health.WARN, health.FAIL) and not r['key'].startswith('ops:')
        ], LAST_PROBLEMS_TTL)
        alerts.announce(results)
        return health.overall(results)
    finally:
        cache.delete(TICK_LOCK)


# ------------------------------------------------------------------ daily report

def _money(value):
    return f'{Decimal(value or 0):,.0f} د.ع'


def _arrow(current, previous):
    if not previous:
        return ''
    change = (float(current) - float(previous)) * 100 / float(previous)
    sign = '▲' if change >= 0 else '▼'
    return f' ({sign}{abs(change):.0f}%)'


def build_daily_report(day=None):
    """نصّ تقرير الصباح عن `day` (الأمس افتراضياً)."""
    from ..models import LiveSession, Reservation
    from ..services.analytics import SOLD_STATUSES, _real_users
    from .growth import _day_start
    from .models import UserDailyActivity

    day = day or (timezone.localdate() - timedelta(days=1))
    start, end = _day_start(day), _day_start(day + timedelta(days=1))
    p_start = _day_start(day - timedelta(days=1))

    def sales(a, b):
        return Reservation.objects.filter(
            status__in=SOLD_STATUSES, completed_at__gte=a, completed_at__lt=b,
        ).aggregate(gmv=Coalesce(Sum('total_price'), Decimal('0.00')), orders=Count('id'))

    s, p = sales(start, end), sales(p_start, start)
    signups = _real_users().filter(created_at__gte=start, created_at__lt=end).count()
    p_signups = _real_users().filter(created_at__gte=p_start, created_at__lt=start).count()
    active = UserDailyActivity.objects.filter(day=day).count()
    lives = LiveSession.objects.filter(started_at__gte=start, started_at__lt=end)
    live_count = lives.count()
    live_sales = Reservation.objects.filter(live_session__in=lives, status__in=SOLD_STATUSES).count()

    lines = [
        f'☀️ <b>تقرير شورجة — {day:%Y-%m-%d}</b>',
        '',
        f'💰 المبيعات: <b>{_money(s["gmv"])}</b>{_arrow(s["gmv"], p["gmv"])}',
        f'🧾 الطلبات: {s["orders"]}{_arrow(s["orders"], p["orders"])}',
        f'👤 مستخدمون جدد: {signups}{_arrow(signups, p_signups)}',
        f'📱 نشطون: {active}',
        f'🔴 بثوث: {live_count} · مبيعات خلالها: {live_sales}',
    ]

    overdue = [r for r in ops.overdue_items() if r['overdue']]
    if overdue:
        lines += ['', '⏰ <b>متأخّر</b>']
        lines += [f"• {html.escape(r['title'])}: {r['overdue']} (أقدمها {r['oldest_hours']} ساعة)"
                  for r in overdue]

    problems = [r for r in health.run_all(include_slow=False) + app_health.checks()
                if r['status'] in (health.WARN, health.FAIL)]
    lines.append('')
    if problems:
        lines.append('⚠️ <b>النظام</b>')
        lines += [alerts._line(r) for r in problems]
    else:
        lines.append('✅ النظام سليم')
    return '\n'.join(lines)


@shared_task(ignore_result=True)
def send_daily_report():
    return alerts.send_telegram(build_daily_report())
