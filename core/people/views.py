"""صفحة الشخص، صفحة المتجر، البحث، وأزرار الإجراء عليها.

كلها مغلّفة بـadmin.site.admin_view في balla/urls.py (دخول الإدارة وحماية
CSRF). كل زرّ يتحقق من الصلاحية نفسها التي يتحقق منها إجراء القائمة المقابل،
ويستدعي الخدمة نفسها، ويطلب سبباً حيث يطلبه ذاك.
"""
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse

from core.admin_nav import can_open

from . import profile, search


def _page(request, template, title, context):
    return TemplateResponse(request, template, {**admin.site.each_context(request), 'title': title, **context})


# ---------------------------------------------------------------- search

def search_view(request):
    """?q=… — straight to the page when there is one answer, a list when more."""
    term = request.GET.get('q', '').strip()
    hits = search.find(request.user, term)
    if len(hits) == 1:
        return redirect(hits[0]['link'])
    return _page(request, 'admin/people/search.html', 'ابحث', {'q': term, 'hits': hits})


# ---------------------------------------------------------------- the person

def person_view(request, pk):
    from core.models import User

    if not can_open(request.user, 'core.user'):
        raise PermissionDenied
    person = get_object_or_404(User, pk=pk)
    return _page(request, 'admin/people/person.html', person.get_full_name() or person.username,
                 profile.person_context(request.user, person))


def person_act(request, pk):
    """POST do=note|suspend|reactivate|notify."""
    from core.models import User
    from core.notifications import notify_push
    from core.services.moderation import reactivate_user, suspend_user

    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    if not can_open(request.user, 'core.user'):
        raise PermissionDenied
    person = get_object_or_404(User, pk=pk)
    back = redirect('admin-person', pk=person.pk)
    do = request.POST.get('do')

    if do == 'note':
        text = request.POST.get('text', '').strip()[:1000]
        if text:
            person.staff_notes.create(author=request.user, text=text)
            messages.success(request, 'حُفظت الملاحظة؛ يراها الفريق وحده.')
        return back

    if not profile.can_act_on(request.user, person):
        raise PermissionDenied
    if do == 'suspend':
        reason = request.POST.get('reason', '').strip()
        if person.pk == request.user.pk:
            messages.error(request, 'لا توقف حسابك أنت.')
        elif not reason:
            messages.error(request, 'سبب الإيقاف إلزامي.')
        else:
            suspend_user(person, reason=reason, actor=request.user)
            messages.success(request, 'أُوقف الحساب، وكُتب السبب في سجله.')
    elif do == 'reactivate':
        reactivate_user(person, actor=request.user)
        messages.success(request, 'أُعيد تفعيل الحساب.')
    elif do == 'notify':
        title = request.POST.get('title', '').strip()
        body = request.POST.get('body', '').strip()
        if not title or not body:
            messages.error(request, 'العنوان والنص إلزاميان.')
        else:
            notify_push(person, title, body, data={'type': 'general'})
            messages.success(request, 'أُرسل الإشعار.')
    return back


# ---------------------------------------------------------------- the store

def store_view(request, pk):
    from core.models import UserStore

    if not can_open(request.user, 'core.userstore'):
        raise PermissionDenied
    store = get_object_or_404(UserStore.objects.select_related('user'), pk=pk)
    return _page(request, 'admin/people/store.html', store.name, profile.store_context(request.user, store))


def store_badge(request, pk):
    """POST kind=…, do=grant|revoke, reason=… — a badge changes with a reason,
    which stays on the badge's row (StoreBadge.note)."""
    from core.models import StoreBadge, UserStore
    from core.services.store_badges import BadgeError, grant_badge, revoke_badge

    if request.method != 'POST':
        return HttpResponseNotAllowed(['POST'])
    store = get_object_or_404(UserStore, pk=pk)
    kind = request.POST.get('kind', '')
    if kind not in StoreBadge.ADMIN_ONLY or not profile.badge_permission(request.user, kind):
        raise PermissionDenied
    back = redirect('admin-store', pk=store.pk)
    reason = request.POST.get('reason', '').strip()[:150]
    if not reason:
        messages.error(request, 'اكتب سبب تغيير الشارة.')
        return back
    name = dict(StoreBadge.KIND_CHOICES)[kind]
    if request.POST.get('do') == 'revoke':
        if revoke_badge(store, kind, by=request.user, note=reason):
            messages.success(request, f'سُحبت شارة «{name}».')
        return back
    try:
        grant_badge(store, kind, by=request.user, note=reason)
    except BadgeError as refusal:
        messages.error(request, str(refusal))
        return back
    messages.success(request, f'مُنحت شارة «{name}».')
    return back
