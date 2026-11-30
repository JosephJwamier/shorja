"""يقيس كل طلب على الواجهة: كم أخذ، وهل فشل، ومن صاحبه.

يُوضع أول القائمة في MIDDLEWARE ليقيس الطلب كاملاً، بما فيه الوسائط
الأخرى. ولا يقيس إلا /api/: لوحة الإدارة والملفات الثابتة ليست ما يشعر به
المستخدم.

المسار يُسجَّل بنمطه (`api/items/<int:pk>/`) لا بعنوانه الفعلي
(`api/items/481/`): وإلا صار كل منتج سطراً، وضاع البطيء بين آلاف الأسطر.
"""
import time

from .metrics import note_activity, record_request

API_PREFIX = '/api/'


def _route_of(request):
    match = getattr(request, 'resolver_match', None)
    if match is None:
        return 'unmatched'
    route = getattr(match, 'route', None) or match.view_name or 'unknown'
    return route[:120]


class MonitoringMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.path.startswith(API_PREFIX):
            return self.get_response(request)

        started = time.monotonic()
        response = self.get_response(request)
        duration_ms = (time.monotonic() - started) * 1000

        record_request(_route_of(request), response.status_code, duration_ms)
        # مصادقة JWT تجري داخل العرض لا في وسيط، وDRF يكتب المستخدم الذي
        # وجده على الطلب الأصلي — فبعد الردّ فقط يُعرف صاحبه.
        user = getattr(request, 'user', None)
        if user is not None and response.status_code < 500:
            note_activity(user)
        return response
