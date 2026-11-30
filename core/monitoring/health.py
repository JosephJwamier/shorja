"""هل كل شيء يعمل الآن؟

كل فحص يعيد قاموساً بالشكل نفسه:
    {'key', 'title', 'status': ok|warn|fail|off, 'value', 'detail'}
و`off` لما ليس مفعّلاً أصلاً (بث بلا خادم بعد): ليس عطلاً، فلا ينبّه.

لا فحص يرمي استثناءً إلى من ناداه: فحصٌ انهار هو بذاته نتيجة `fail`
بنصّ الخطأ. صفحة المراقبة لا يجوز أن تسقط لأن Redis سقط، فهي الصفحة التي
ستفتحها حينها.

القرص والذاكرة والحمل تُقرأ من /proc وshutil: داخل الحاوية تعكس الخادم
نفسه (القرص المركّب واحد، و/proc/meminfo و/proc/loadavg غير معزولين)،
فلا حاجة لأداة مراقبة على المضيف.
"""
import os
import shutil
import socket
import ssl
import time
from datetime import datetime, timezone as dt_timezone
from urllib.parse import urlparse

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.utils import timezone

OK, WARN, FAIL, OFF = 'ok', 'warn', 'fail', 'off'

HEARTBEAT_KEY = 'mon:heartbeat'


def _setting(name, default):
    return getattr(settings, name, default)


def _result(key, title, status, value='', detail=''):
    return {'key': key, 'title': title, 'status': status,
            'value': str(value), 'detail': str(detail)}


def _level(value, warn_at, fail_at):
    if value >= fail_at:
        return FAIL
    if value >= warn_at:
        return WARN
    return OK


def _guard(key, title):
    """يحوّل أي استثناء داخل الفحص إلى نتيجة fail بدل أن يصعد."""
    def wrap(fn):
        def run(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                return _result(key, title, FAIL, 'خطأ', f'{type(exc).__name__}: {exc}'[:300])
        run.__name__ = fn.__name__
        return run
    return wrap


# ------------------------------------------------------------------ services

@_guard('database', 'قاعدة البيانات')
def check_database():
    started = time.monotonic()
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1')
        cursor.fetchone()
    ms = round((time.monotonic() - started) * 1000)
    return _result('database', 'قاعدة البيانات', _level(ms, 200, 1000), f'{ms} ms', 'MySQL يردّ')


@_guard('redis', 'Redis')
def check_redis():
    started = time.monotonic()
    cache.set('mon:probe', 1, 30)
    if cache.get('mon:probe') != 1:
        return _result('redis', 'Redis', FAIL, 'لا يحفظ', 'كتابة ثم قراءة لم تُرجع القيمة')
    ms = round((time.monotonic() - started) * 1000)
    return _result('redis', 'Redis', _level(ms, 100, 500), f'{ms} ms', 'التخزين المؤقت وقنوات البث')


@_guard('heartbeat', 'المهام الدورية (Celery)')
def check_heartbeat():
    """beat يجدول مهمة المراقبة كل دقيقة، والعامل ينفّذها فيكتب الوقت.

    فوقتٌ حديث يثبت الاثنين معاً. ووقتٌ قديم يعني أن أحدهما توقّف — وكل
    المهام الدورية معه: إنهاء البثوث المهجورة، وإلغاء الحجوزات المنتهية،
    وتحرير الأموال. وهذا ما لا يراه أحد، فلا خطأ يظهر لأي مستخدم.
    """
    stamp = cache.get(HEARTBEAT_KEY)
    if stamp is None:
        return _result('heartbeat', 'المهام الدورية (Celery)', WARN, 'لا نبض بعد',
                       'لم تُنفَّذ مهمة المراقبة منذ آخر تفريغ لـRedis')
    age = int(time.time() - float(stamp))
    status = _level(age, 180, 600)
    return _result('heartbeat', 'المهام الدورية (Celery)', status, f'قبل {age} ث',
                   'beat والعامل يعملان' if status == OK else 'beat أو العامل متوقّف')


@_guard('queue', 'طابور المهام')
def check_queue():
    import redis
    broker = redis.from_url(_setting('CELERY_BROKER_URL', 'redis://localhost:6379/0'),
                            socket_timeout=2)
    depth = broker.llen('celery')
    return _result('queue', 'طابور المهام', _level(depth, 100, 1000), f'{depth} مهمة',
                   'مهام تنتظر عاملاً')


@_guard('worker', 'عامل Celery')
def check_worker_ping():
    """سؤال مباشر للعامل. يكلّف ثانية، فيُستعمل في الصفحة لا في المهمة —
    المهمة تعمل داخل العامل أصلاً، فنجاحها هو الجواب."""
    from balla.celery import app
    replies = app.control.ping(timeout=1.0) or []
    if not replies:
        return _result('worker', 'عامل Celery', FAIL, 'لا يردّ', 'لا عامل متصل بالطابور')
    return _result('worker', 'عامل Celery', OK, f'{len(replies)} عامل', 'يردّ على ping')


# ------------------------------------------------------------------ the machine

@_guard('disk', 'القرص')
def check_disk():
    """امتلاء القرص يوقف MySQL، والمتجر كله معه — لا البث وحده."""
    usage = shutil.disk_usage('/')
    pct = round(usage.used * 100 / usage.total, 1)
    free_gb = round(usage.free / 1024 ** 3, 1)
    status = _level(pct, _setting('MONITOR_DISK_WARN_PCT', 80), _setting('MONITOR_DISK_FAIL_PCT', 90))
    return _result('disk', 'القرص', status, f'{pct}%', f'متبقٍّ {free_gb} GB')


def _meminfo():
    values = {}
    with open('/proc/meminfo') as fh:
        for line in fh:
            name, _, rest = line.partition(':')
            values[name] = int(rest.split()[0])  # kB
    return values


@_guard('memory', 'الذاكرة')
def check_memory():
    if not os.path.exists('/proc/meminfo'):
        return _result('memory', 'الذاكرة', OFF, '—', 'غير متاح على هذا النظام')
    info = _meminfo()
    total = info.get('MemTotal', 0)
    available = info.get('MemAvailable', 0)
    pct = round((total - available) * 100 / total, 1) if total else 0
    return _result('memory', 'الذاكرة', _level(pct, 85, 95), f'{pct}%',
                   f'متاح {round(available / 1024 ** 2, 1)} GB من {round(total / 1024 ** 2, 1)} GB')


@_guard('cpu', 'المعالج')
def check_load():
    if not hasattr(os, 'getloadavg'):
        return _result('cpu', 'المعالج', OFF, '—', 'غير متاح على هذا النظام')
    _, load5, _ = os.getloadavg()
    cores = os.cpu_count() or 1
    ratio = load5 / cores
    return _result('cpu', 'المعالج', _level(ratio, 1.5, 3.0), f'{round(ratio * 100)}%',
                   f'متوسط الحمل {load5:.2f} على {cores} نواة (5 دقائق)')


# ------------------------------------------------------------------ live video

def _srs_api():
    if _setting('LIVE_MEDIA_PROVIDER', '') != 'srs':
        return ''
    return (_setting('SRS_API_ORIGIN', '') or '').rstrip('/')


def live_stats():
    """البثوث والمشاهدون وما يخرج من خادم البث الآن، من واجهة SRS نفسها.

    None حين لا خادم بث. `send_mbps` مجموع ما يرسله SRS للمشاهدين —
    حدّه الحقيقي سرعة منفذ الخادم، لا المعالج.
    """
    import requests
    origin = _srs_api()
    if not origin:
        return None
    response = requests.get(origin + '/api/v1/streams/', params={'count': 1000}, timeout=2)
    response.raise_for_status()
    streams = response.json().get('streams') or []
    send_kbps = sum(int((s.get('kbps') or {}).get('send_30s') or 0) for s in streams)
    viewers = sum(max(int(s.get('clients') or 0) - 1, 0) for s in streams)
    return {
        'streams': sum(1 for s in streams if (s.get('publish') or {}).get('active')),
        'viewers': viewers,
        'send_mbps': round(send_kbps / 1000, 1),
    }


@_guard('srs', 'خادم البث')
def check_srs():
    stats = live_stats()
    if stats is None:
        return _result('srs', 'خادم البث', OFF, 'غير مفعّل', 'LIVE_MEDIA_PROVIDER ليس srs')
    capacity = _setting('LIVE_UPLINK_MBPS', 1000)
    pct = round(stats['send_mbps'] * 100 / capacity, 1) if capacity else 0
    status = _level(pct, 70, 90)
    return _result('srs', 'خادم البث', status, f"{stats['streams']} بث · {stats['viewers']} مشاهد",
                   f"يُرسل {stats['send_mbps']} Mbit/s ({pct}% من {capacity})")


@_guard('turn', 'مرحّل TURN')
def check_turn():
    host = _setting('TURN_HOST', '')
    if not host:
        return _result('turn', 'مرحّل TURN', OFF, 'غير مفعّل', 'TURN_HOST فارغ')
    port = int(_setting('TURN_PORT', 3478))
    with socket.create_connection((host, port), timeout=3):
        pass
    return _result('turn', 'مرحّل TURN', OK, 'يقبل الاتصال', f'{host}:{port}')


# ------------------------------------------------------------------ backups and certificates

@_guard('backup', 'النسخ الاحتياطي')
def check_backup():
    """backup.sh يعلن نجاحه بـ`manage.py monitor_mark backup.ok` في آخره."""
    from .metrics import last_seen
    when = last_seen('backup.ok')
    if when is None:
        return _result('backup', 'النسخ الاحتياطي', WARN, 'لم يُسجَّل بعد',
                       'لم يُعلن backup.sh نجاحه أبداً')
    hours = (timezone.now() - when).total_seconds() / 3600
    status = _level(hours, 26, 50)
    return _result('backup', 'النسخ الاحتياطي', status, f'قبل {round(hours)} ساعة',
                   f'آخر نجاح {timezone.localtime(when):%Y-%m-%d %H:%M}')


def tls_hosts():
    """النطاقات التي تُفحص شهاداتها: من MONITOR_TLS_HOSTS، وإلا ما يُستنتج."""
    configured = _setting('MONITOR_TLS_HOSTS', '')
    if configured:
        return [h.strip() for h in configured.split(',') if h.strip()]
    hosts = []
    for host in _setting('ALLOWED_HOSTS', []):
        host = host.lstrip('.')
        if host and '.' in host and not host.replace('.', '').isdigit() and host != 'localhost':
            hosts.append(host)
    live = urlparse(_setting('SRS_PUBLIC_BASE_URL', '') or '').hostname
    if live:
        hosts.append(live)
    return list(dict.fromkeys(hosts))


def _cert_days_left(host):
    context = ssl.create_default_context()
    with socket.create_connection((host, 443), timeout=4) as sock:
        with context.wrap_socket(sock, server_hostname=host) as tls:
            cert = tls.getpeercert()
    expires = datetime.strptime(cert['notAfter'], '%b %d %H:%M:%S %Y %Z').replace(tzinfo=dt_timezone.utc)
    return (expires - datetime.now(dt_timezone.utc)).days


def check_certificates():
    results = []
    for host in tls_hosts():
        key = f'tls:{host}'
        title = f'شهادة {host}'
        try:
            days = _cert_days_left(host)
        except Exception as exc:
            results.append(_result(key, title, FAIL, 'تعذّر الفحص', str(exc)[:200]))
            continue
        status = FAIL if days < 5 else WARN if days < 14 else OK
        results.append(_result(key, title, status, f'{days} يوماً', 'المتبقي حتى انتهاء الصلاحية'))
    return results


# ------------------------------------------------------------------ everything

def run_all(include_slow=False):
    """كل الفحوص. `include_slow` يضيف ping العامل وفحص الشهادات (ثوانٍ)."""
    results = [
        check_database(), check_redis(), check_heartbeat(), check_queue(),
        check_disk(), check_memory(), check_load(),
        check_srs(), check_turn(), check_backup(),
    ]
    if include_slow:
        results.insert(3, check_worker_ping())
        results.extend(check_certificates())
    return results


def overall(results):
    statuses = {r['status'] for r in results}
    if FAIL in statuses:
        return FAIL
    if WARN in statuses:
        return WARN
    return OK
