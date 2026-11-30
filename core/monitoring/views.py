"""صفحة المراقبة في لوحة الإدارة: /<ADMIN_URL_PATH>monitoring/

مغلّفة بـadmin_site.admin_view في balla/urls.py، فتمرّ بتسجيل دخول الإدارة
نفسه (والتحقق بخطوتين حين يُفعَّل). ثم صلاحية خاصة: الأرقام هنا تشمل دخل
المنصة وأخطاء الخادم، وليست لكل موظّف يراجع البلاغات. المدير يراها دائماً،
ومن سواه يُعطى صلاحية «Can view عدّاد يومي» في مجموعته.

الصحة والعمليات تُحسب في كل فتح؛ النمو يُخزَّن خمس دقائق لأنه أثقل
الأقسام ولا يتغيّر في دقيقة. والصفحة تعيد تحميل نفسها كل دقيقة.
"""
from django.contrib import admin
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.template.response import TemplateResponse
from django.utils import timezone

from . import app_health, health, ops
from .growth import growth_summary
from .tasks import _cached_certificates

GROWTH_CACHE_KEY = 'mon:page:growth'
GROWTH_TTL = 5 * 60
VIEW_PERMISSION = 'core.view_dailycounter'


def can_view(user):
    return user.is_active and (user.is_superuser or user.has_perm(VIEW_PERMISSION))


def sidebar_permission(request):
    """يُخفي رابط القائمة الجانبية عمّن لا يستطيع فتح الصفحة."""
    return can_view(request.user)


def monitoring_view(request):
    if not can_view(request.user):
        raise PermissionDenied

    checks = health.run_all(include_slow=False)
    checks.insert(3, health.check_worker_ping())
    checks += app_health.checks()
    checks += _cached_certificates(refresh=False)

    growth = cache.get(GROWTH_CACHE_KEY)
    if growth is None or request.GET.get('refresh') == '1':
        growth = growth_summary()
        cache.set(GROWTH_CACHE_KEY, growth, GROWTH_TTL)

    context = {
        **admin.site.each_context(request),
        'title': 'المراقبة',
        'generated_at': timezone.localtime(),
        'checks': checks,
        'overall': health.overall(checks),
        'live': _safe(health.live_stats),
        'app': app_health.app_health_summary(),
        'ops': ops.ops_summary(),
        'growth': growth,
    }
    return TemplateResponse(request, 'admin/monitoring.html', context)


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None
