"""تسجيل ما يحدث، بأرخص ما يمكن، وبلا أن يُسقط أي طلب.

كل دالة هنا تبتلع أخطاءها: عدّادٌ فشل لا يجوز أن يحوّل حجزاً ناجحاً إلى
500. المراقبة تراقب، ولا تشارك في العمل.
"""
import logging
import time
from datetime import timedelta

from django.core.cache import cache
from django.db.models import F
from django.utils import timezone

logger = logging.getLogger(__name__)


def today():
    """اليوم بتوقيت بغداد، لا UTC: منتصف ليل UTC هو الثالثة فجراً هنا."""
    return timezone.localdate()


# ---------------------------------------------------------------- daily counters

def bump(key, n=1, day=None):
    """يزيد العدّاد اليومي `key` بمقدار n."""
    from .models import DailyCounter
    day = day or today()
    try:
        updated = DailyCounter.objects.filter(day=day, key=key).update(
            value=F('value') + n, updated_at=timezone.now())
        if not updated:
            obj, created = DailyCounter.objects.get_or_create(
                day=day, key=key, defaults={'value': n})
            if not created:
                DailyCounter.objects.filter(pk=obj.pk).update(
                    value=F('value') + n, updated_at=timezone.now())
    except Exception as exc:  # pragma: no cover - never fail the caller
        logger.warning('monitoring bump %s failed: %s', key, exc)


def counter_total(key, days=1, prefix=False):
    """مجموع العدّاد على آخر `days` يوماً (اليوم منها)."""
    from django.db.models import Sum
    from .models import DailyCounter
    since = today() - timedelta(days=days - 1)
    qs = DailyCounter.objects.filter(day__gte=since)
    qs = qs.filter(key__startswith=key) if prefix else qs.filter(key=key)
    return qs.aggregate(total=Sum('value'))['total'] or 0


def last_seen(key):
    """آخر مرة زِيد فيها العدّاد، أو None."""
    from .models import DailyCounter
    row = DailyCounter.objects.filter(key=key).order_by('-updated_at').first()
    return row.updated_at if row else None


def bump_once(key, identity, ttl_seconds=6 * 3600):
    """يزيد `key` مرة واحدة لكل `identity` خلال المدة.

    مشغّل HLS يطلب القائمة كل ثانيتين: عدّ الطلبات يعدّ الثواني لا
    المشاهدين. هذا يعدّ المشاهد مرة.
    """
    try:
        if cache.add(f'mon:once:{key}:{identity}', 1, ttl_seconds):
            bump(key)
    except Exception as exc:  # pragma: no cover
        logger.warning('monitoring bump_once %s failed: %s', key, exc)


# ---------------------------------------------------------------- user activity

def note_activity(user):
    """يسجّل أن المستخدم نشط اليوم. كتابة واحدة في القاعدة لكل مستخدم في اليوم."""
    if not getattr(user, 'is_authenticated', False):
        return
    day = today()
    try:
        if not cache.add(f'mon:act:{user.pk}:{day.isoformat()}', 1, 26 * 3600):
            return
        from .models import UserDailyActivity
        UserDailyActivity.objects.get_or_create(user_id=user.pk, day=day)
    except Exception as exc:  # pragma: no cover
        logger.warning('monitoring activity failed: %s', exc)


# ---------------------------------------------------------------- request timing
#
# في Redis مباشرة، بـHINCRBY على مفتاح لكل دقيقة: ثلاث زيادات في رحلة واحدة،
# لا قراءة ثم كتابة. وتنتهي المفاتيح وحدها بعد ساعتين.

REQ_KEY = 'mon:req:{minute}'
REQ_TTL_SECONDS = 2 * 3600


def _redis():
    """اتصال Redis الخام، أو None حين لا يكون التخزين المؤقت Redis (الاختبارات)."""
    try:
        from django_redis import get_redis_connection
        return get_redis_connection('default')
    except Exception:
        return None


def _minute(ts=None):
    return int((ts or time.time()) // 60)


def record_request(route, status_code, duration_ms):
    conn = _redis()
    if conn is None:
        return
    key = REQ_KEY.format(minute=_minute())
    try:
        pipe = conn.pipeline(transaction=False)
        pipe.hincrby(key, f'{route}|n', 1)
        pipe.hincrby(key, f'{route}|ms', int(duration_ms))
        if status_code >= 500:
            pipe.hincrby(key, f'{route}|e', 1)
        pipe.expire(key, REQ_TTL_SECONDS)
        pipe.execute()
    except Exception as exc:  # pragma: no cover
        logger.warning('monitoring request timing failed: %s', exc)


def request_summary(minutes=60):
    """لكل مسار في آخر `minutes` دقيقة: عدد الطلبات، والأخطاء، ومتوسط الزمن.

    يعيد {'total', 'errors', 'error_rate', 'avg_ms', 'routes': [...]}،
    والمسارات مرتّبة من الأبطأ.
    """
    conn = _redis()
    empty = {'total': 0, 'errors': 0, 'error_rate': 0.0, 'avg_ms': 0,
             'routes': [], 'available': conn is not None}
    if conn is None:
        return empty
    now = _minute()
    routes = {}
    try:
        pipe = conn.pipeline(transaction=False)
        for m in range(now - minutes + 1, now + 1):
            pipe.hgetall(REQ_KEY.format(minute=m))
        for bucket in pipe.execute():
            for raw_field, raw_value in (bucket or {}).items():
                field = raw_field.decode() if isinstance(raw_field, bytes) else raw_field
                route, _, kind = field.rpartition('|')
                row = routes.setdefault(route, {'n': 0, 'ms': 0, 'e': 0})
                row[kind] = row.get(kind, 0) + int(raw_value)
    except Exception as exc:  # pragma: no cover
        logger.warning('monitoring request summary failed: %s', exc)
        return empty

    rows = []
    for route, r in routes.items():
        if not r['n']:
            continue
        rows.append({'route': route, 'count': r['n'], 'errors': r['e'],
                     'avg_ms': round(r['ms'] / r['n'])})
    rows.sort(key=lambda r: r['avg_ms'], reverse=True)
    total = sum(r['count'] for r in rows)
    errors = sum(r['errors'] for r in rows)
    total_ms = sum(r['avg_ms'] * r['count'] for r in rows)
    return {
        'total': total,
        'errors': errors,
        'error_rate': round(errors * 100 / total, 2) if total else 0.0,
        'avg_ms': round(total_ms / total) if total else 0,
        'routes': rows,
        'available': True,
    }
