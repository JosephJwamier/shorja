"""زرّ «خذها» وصفحة التقارير.

كلاهما مغلّف بـadmin.site.admin_view في balla/urls.py: تسجيل دخول الإدارة
نفسه، وحماية CSRF على الطلبات المرسلة.
"""
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseBadRequest, HttpResponseNotAllowed
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from core.monitoring.views import can_view
from core.services.analytics import get_dashboard_data

from . import queues


def claim_view(request):
    """POST key=<table:id>, do=take|release.

    take: the row is yours for two hours, and you land on its decision
    screen. release: you let it go (the superuser may free anyone's) and
    go back to the list."""
    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    key = request.POST.get('key', '')
    try:
        model, pk = queues.parse_key(key)
    except ValueError:
        return HttpResponseBadRequest('unknown row')
    owning = queues.queue_for_model(model)
    if not any(queue.visible_to(request.user) for queue in owning):
        raise PermissionDenied

    home = reverse('admin:index')
    if request.POST.get('do') == 'release':
        if queues.release(request.user, key):
            messages.success(request, 'تركتَها؛ صارت متاحة لغيرك.')
        return redirect(home)

    try:
        claim = queues.take(request.user, key)
    except queues.ClaimRefused as refusal:
        messages.error(request, str(refusal))
        return redirect(home)
    until = timezone.localtime(claim.expires_at)
    messages.success(request, f'أخذتَها حتى {until:%H:%M}؛ يرى غيرك في «ما ينتظرك» أنك تعمل عليها.')
    # Its decision screen: the table's page, or the money pages' own.
    obj = owning[0].model_class.objects.filter(pk=pk).first()
    target = owning[0].link_for(obj) if obj is not None else home
    nxt = request.POST.get('next', '')
    if nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}):
        target = nxt
    return redirect(target)


def reports_view(request):
    """«نبض المنصة»: the charts and totals that were the home page until the
    inbox took its place. They include the platform's income, so the page
    goes to whoever may open the monitoring page, as that one does."""
    if not can_view(request.user):
        raise PermissionDenied
    context = {
        **admin.site.each_context(request),
        'title': 'نبض المنصة',
        'dashboard': get_dashboard_data(),
    }
    return TemplateResponse(request, 'admin/reports.html', context)
