"""هل يعمل التطبيق جيداً عند الناس؟

الخادم قد يكون «يعمل» وكل طلب فيه يأخذ أربع ثوانٍ، أو كل إشعار يفشل بصمت
(كما حدث حين تعطّل مفتاح Firebase أسابيع ولم ينتبه أحد). هذه أرقام من
جهة المستخدم:

  - سرعة الواجهة ونسبة أخطائها في آخر ساعة، والمسارات الأبطأ.
  - على أي نسخة من التطبيق الناس (من سؤال /app/version/ عند كل إقلاع).
  - الإشعارات: كم أُرسل وكم فشل.
  - البث: كم مشاهداً اضطرّ إلى HLS، وكم مرة انقطع بائع.
"""
import re

from django.conf import settings

from .health import FAIL, OFF, OK, WARN, _result
from .metrics import counter_total, request_summary

# app.launch.<platform>.<build>
LAUNCH_PREFIX = 'app.launch.'


def api_check(minutes=10):
    """نتيجة بشكل فحوص الصحة، لتدخل في التنبيهات: ارتفاعٌ مفاجئ في 5xx أو بطء."""
    summary = request_summary(minutes)
    if not summary['available']:
        return _result('api', 'الواجهة (API)', OFF, '—', 'Redis غير متاح للقياس')
    total, rate, avg = summary['total'], summary['error_rate'], summary['avg_ms']
    min_requests = getattr(settings, 'MONITOR_API_MIN_REQUESTS', 30)
    if total < min_requests:
        # عيّنة صغيرة: خطأ واحد من خمسة طلبات ليس «20% أخطاء».
        return _result('api', 'الواجهة (API)', OK, f'{total} طلب', f'آخر {minutes} دقائق — حركة قليلة')
    status = OK
    if rate >= getattr(settings, 'MONITOR_API_ERROR_FAIL_PCT', 5):
        status = FAIL
    elif rate >= 1 or avg >= getattr(settings, 'MONITOR_API_SLOW_MS', 1500):
        status = WARN
    return _result('api', 'الواجهة (API)', status, f'{rate}% أخطاء · {avg} ms',
                   f'{total} طلب في آخر {minutes} دقائق')


def app_builds(days=7):
    """تشغيلات التطبيق لكل (منصّة، بنية) في آخر `days` يوماً، الأحدث أولاً.

    تشغيلات لا أجهزة: السؤال يُرسل قبل تسجيل الدخول فلا هوية فيه. يكفي
    لمعرفة متى صار رفع APP_MIN_BUILD_ANDROID آمناً — حين لا يكاد يبقى أحد
    على ما دونه.
    """
    from django.db.models import Sum
    from datetime import timedelta
    from .metrics import today
    from .models import DailyCounter
    rows = (DailyCounter.objects
            .filter(key__startswith=LAUNCH_PREFIX, day__gte=today() - timedelta(days=days - 1))
            .values('key').annotate(total=Sum('value')))
    out = []
    grand = 0
    for row in rows:
        match = re.fullmatch(r'app\.launch\.(\w+)\.(\d+|unknown)', row['key'])
        if not match:
            continue
        out.append({'platform': match.group(1), 'build': match.group(2), 'launches': row['total']})
        grand += row['total']
    for row in out:
        row['share'] = round(row['launches'] * 100 / grand, 1) if grand else 0
    out.sort(key=lambda r: (r['platform'], -int(r['build']) if r['build'].isdigit() else 1))
    return {'rows': out, 'total': grand,
            'min_build_android': getattr(settings, 'APP_MIN_BUILD_ANDROID', 0),
            'min_build_ios': getattr(settings, 'APP_MIN_BUILD_IOS', 0)}


def push_stats():
    def window(days):
        sent = counter_total('push.sent', days)
        failed = counter_total('push.failed', days)
        dead = counter_total('push.unregistered', days)
        attempts = sent + failed + dead
        return {'sent': sent, 'failed': failed, 'unregistered': dead,
                'failure_rate': round(failed * 100 / attempts, 1) if attempts else 0.0}
    return {'today': window(1), 'week': window(7)}


def push_check():
    """إشعارات تفشل كلها = Firebase معطّل. ذلك ما حدث قبلاً ولم يره أحد."""
    stats = push_stats()['today']
    attempts = stats['sent'] + stats['failed']
    if attempts < 10:
        return _result('push', 'الإشعارات', OK, f'{stats["sent"]} أُرسل', 'حركة قليلة اليوم')
    rate = stats['failure_rate']
    status = FAIL if rate >= 50 else WARN if rate >= 10 else OK
    return _result('push', 'الإشعارات', status, f'{rate}% فشل',
                   f'{stats["sent"]} نجح · {stats["failed"]} فشل اليوم')


def live_media_stats():
    def window(days):
        webrtc = counter_total('live.play.webrtc', days)
        hls = counter_total('live.play.hls', days)
        return {
            'webrtc_plays': webrtc,
            'hls_viewers': hls,
            # نسبة تقريبية: كل مشاهد على HLS بدأ بمحاولة WebRTC.
            'hls_share': round(hls * 100 / webrtc, 1) if webrtc else 0.0,
            'publisher_drops': counter_total('live.publisher_left', days),
            'sessions_abandoned': counter_total('live.session_abandoned', days),
        }
    return {'today': window(1), 'week': window(7)}


def app_health_summary():
    return {
        'api': request_summary(60),
        'builds': app_builds(),
        'push': push_stats(),
        'live': live_media_stats(),
        'sentry_configured': bool(getattr(settings, 'SENTRY_DSN', '')),
        'sentry_url': getattr(settings, 'MONITOR_SENTRY_URL', ''),
        'crashlytics_url': getattr(settings, 'MONITOR_CRASHLYTICS_URL', ''),
    }


def checks():
    """فحوص هذا الجانب التي تدخل في التنبيهات."""
    return [api_check(), push_check()]
