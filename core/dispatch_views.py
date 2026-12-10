"""صفحة «توزيع التوصيل»: كيف تُوزَّع الطلبات الجديدة على الشركات، ونقل ما أُسند
منها من شركة إلى أخرى.

تُسجَّل في balla/urls.py داخل admin.site.admin_view. الرؤية لمن يرى طلبات
التوصيل؛ والنقل لمن يعدّلها، والتوزيع لمن يعدّل شركات التوصيل. الاختيار والنقل
كلاهما في services/dispatch.py، لا هنا.
"""
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import urlencode

from core.admin_nav import can_open
from core.models import DeliveryCompany, DeliveryOrder, DeliveryTransfer, DispatchSettings
from core.money.views import _page
from core.services import dispatch
from core.templatetags.admin_money import orders_ar

ROWS = 300
STATUSES = (('assigned', 'لم تستلمها الشركة بعد'), ('picked_up', 'استلمت بضاعتها'))


def can_share_out(user):
    return user.is_active and user.is_staff and user.has_perm('core.change_deliverycompany')


def dispatch_view(request):
    if not (can_open(request.user, 'core.deliveryorder') or can_open(request.user, 'core.deliverycompany')):
        raise PermissionDenied

    if request.method == 'POST':
        if request.POST.get('do') == 'share_out':
            _share_out(request)
            return redirect('admin-dispatch')
        _transfer(request)
        keep = {k: request.POST[k] for k in ('company', 'status') if request.POST.get(k)}
        return redirect(reverse('admin-dispatch') + ('?' + urlencode(keep) if keep else ''))

    overview = dispatch.overview()
    chosen = [int(i) for i in request.GET.get('ids', '').split(',') if i.isdigit()]
    trips, total = _open_trips(request.GET.get('company', ''), request.GET.get('status', ''), chosen)
    return _page(request, 'admin/delivery/dispatch.html', 'توزيع التوصيل', {
        **overview,
        'methods': DispatchSettings.METHOD_CHOICES,
        'stranded': [r for r in overview['rows'] if r['stranded']],
        'targets': [r['company'] for r in overview['rows'] if r['company'].is_active],
        'trips': trips, 'orders_total': total, 'rows_limit': ROWS, 'chosen': chosen,
        'ended': len(chosen) - total if chosen else 0,
        'company_filter': request.GET.get('company', ''), 'status_filter': request.GET.get('status', ''),
        'statuses': STATUSES,
        'recent': DeliveryTransfer.objects.select_related(
            'order', 'from_company', 'to_company', 'moved_by')[:20],
        'can_add': request.user.has_perm('core.add_deliverycompany'),
        'can_share_out': can_share_out(request.user), 'can_transfer': dispatch.can_transfer(request.user),
    })


def _open_trips(company, status, chosen):
    """(trips, how many orders match). A trip is what moves: an order, or all
    the orders combined into one trip."""
    orders = DeliveryOrder.objects.filter(status__in=dispatch.OPEN)
    if chosen:
        orders = orders.filter(pk__in=chosen)
    if company.isdigit():
        orders = orders.filter(company_id=int(company))
    if status in dispatch.OPEN:
        orders = orders.filter(status=status)
    total = orders.count()
    trips = {}
    for order in (orders.select_related('company', 'reservation__delivery_location')
                  .order_by('assigned_at', 'pk')[:ROWS]):
        key = f'b{order.batch_id}' if order.batch_id else f'o{order.pk}'
        trip = trips.setdefault(key, {'first': order, 'orders': [], 'fee': 0, 'cash': 0})
        trip['orders'].append(order)
        trip['fee'] += order.delivery_fee
        trip['cash'] += order.cash_to_collect
        location = order.reservation.delivery_location
        if order.direction == 'outbound':
            trip['to_governorate'] = location.state if location else ''
    return list(trips.values()), total


def _share_out(request):
    if not can_share_out(request.user):
        raise PermissionDenied
    method = request.POST.get('method')
    if method not in dict(DispatchSettings.METHOD_CHOICES):
        messages.error(request, 'اختر طريقة التوزيع.')
        return
    try:
        with transaction.atomic():
            recount = False
            for company in DeliveryCompany.objects.select_for_update().filter(is_active=True).order_by('pk'):
                if f'share_{company.pk}' not in request.POST:
                    continue  # added by someone else while this page was open
                changed = _read_row(request.POST, company)
                if changed:
                    company.full_clean(exclude=[
                        f.name for f in company._meta.fields if f.name not in changed])
                    company.save(update_fields=changed)
                recount = recount or bool({'share', 'accepts_new'} & set(changed))
            settings = DispatchSettings.current()
            if settings.method != method:
                settings.method = method
                settings.save(update_fields=['method', 'updated_at'])
                recount = True
            if recount:
                dispatch.restart_shares()
    except ValidationError as error:
        messages.error(request, 'لم يُحفظ شيء: ' + '، '.join(error.messages))
        return
    if not dispatch.companies():
        messages.warning(request, 'حُفظ. لا شركة تستلم طلبات جديدة الآن، فلن يُرسل البائعون شيئاً للتوصيل.')
    else:
        messages.success(request, 'حُفظ التوزيع، ويسري على الطلبات الجديدة.')


def _read_row(post, company):
    """Sets what changed on `company` from its row, and returns the names."""
    changed = []
    for field, blank in (('priority', False), ('share', False), ('daily_capacity', True)):
        raw = post.get(f'{field}_{company.pk}', '').strip()
        title = company._meta.get_field(field).verbose_name
        if not raw and not blank:
            raise ValidationError(f'{company.name}: اكتب «{title}».')
        if raw and not raw.isdecimal():
            raise ValidationError(f'{company.name}: «{title}» عدد صحيح.')
        value = int(raw) if raw else None
        if value != getattr(company, field):
            setattr(company, field, value)
            changed.append(field)
    accepts = post.get(f'accepts_new_{company.pk}') == '1'
    if accepts != company.accepts_new:
        company.accepts_new = accepts
        changed.append('accepts_new')
    return changed


def _transfer(request):
    ids = [int(i) for i in request.POST.getlist('order') if i.isdigit()]
    target = request.POST.get('to', '')
    company = DeliveryCompany.objects.filter(pk=target).first() if target.isdigit() else None
    if not ids:
        messages.error(request, 'اختر الطلبات التي تنقلها.')
        return
    if company is None:
        messages.error(request, 'اختر الشركة التي تُنقل إليها.')
        return
    try:
        done = dispatch.transfer(ids, company, by=request.user, reason=request.POST.get('reason', ''),
                                 goods_moved=request.POST.get('goods_moved') == '1')
    except dispatch.TransferRefused as refused:
        messages.error(request, refused.message)
        return
    if done['moved']:
        messages.success(request, f'نُقل إلى «{company.name}»: {orders_ar(len(done["moved"]))}. أُبلغت الشركتان.')
    for key, why in (
            ('with_courier', 'استلمت الشركة بضاعتها. إن سلّمتها للشركة الجديدة فعلّم ذلك وانقلها من جديد'),
            ('at_door', 'وصلت إلى الزبون'),
            ('closed', 'انتهت أو أُلغيت'),
            ('same', 'عند هذه الشركة أصلاً')):
        if done[key]:
            messages.warning(request, f'لم يُنقل {orders_ar(done[key])}: {why}.')
    if done['outside']:
        messages.warning(request, f'{orders_ar(done["outside"])} مما نُقل خارج المحافظات التي تخدمها «{company.name}».')
    if done['underpaid']:
        messages.warning(request, f'{orders_ar(done["underpaid"])} مما نُقل أجرته أقل من تعرفة «{company.name}»: '
                                  'تأخذ ما دفعه الزبون.')
