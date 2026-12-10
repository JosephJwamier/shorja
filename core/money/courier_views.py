"""صفحتا حسابات شركات التوصيل: الجدول العام، وصفحة كل شركة.

تُسجَّلان في balla/urls.py داخل admin.site.admin_view. الرؤية للمالية ولعمليات
التوصيل؛ وتسجيل أي حركة للمالية وحدها، والبتّ لمن تسمح له الخدمة
(couriers.can_decide): المدير للشطب، وموظف مالي ثانٍ للنقد الكبير.
كل حركة مال تمرّ من couriers، لا من هنا.
"""
from datetime import date

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect

from core.models import CashSettlement, DeliveryCompany

from . import couriers, dues
from .views import _page, _xlsx


def _can_view(request):
    if not couriers.can_view(request.user):
        raise PermissionDenied


def _parse_date(raw, fallback):
    try:
        return date.fromisoformat(raw or '')
    except ValueError:
        return fallback


def couriers_view(request):
    _can_view(request)
    rows = couriers.overview()
    return _page(request, 'admin/money/couriers.html', 'حسابات شركات التوصيل', {
        'rows': rows,
        # What one company paid early takes nothing off what another owes.
        'total_debt': sum((max(r['debt'], couriers.ZERO) for r in rows), couriers.ZERO),
        'total_wallet': sum((r['wallet'] for r in rows), couriers.ZERO),
        'total_in_hand': sum((r['cash_in_hand'] for r in rows), couriers.ZERO),
    })


def courier_view(request, pk):
    _can_view(request)
    company = get_object_or_404(DeliveryCompany.objects.select_related('account'), pk=pk)

    if request.method == 'POST':
        _handle_post(request, company)
        # To the top of the page: that is where the answer is written.
        return redirect('admin-money-courier', pk=company.pk)

    start, end = couriers.default_period()
    start, end = _parse_date(request.GET.get('from'), start), _parse_date(request.GET.get('to'), end)
    if start > end:
        start, end = end, start
    if request.GET.get('download'):
        return _xlsx(couriers.export(company, start, end), f'courier-{company.pk}-{start}-{end}.xlsx')

    entries = list(CashSettlement.objects.filter(company=company).select_related(
        'settled_by', 'decided_by').order_by('-created_at')[:60])
    for entry in entries:
        entry.can_decide = couriers.can_decide(request.user, entry)
    debt = couriers.debt(company)
    seller_dues = dues.total(dues.of_company(company))
    unsettled = couriers.owed_orders(company, debt)
    unsettled_total = sum((o.still_owed for o in unsettled), couriers.ZERO)
    in_hand = list(couriers.in_hand_orders(company))
    in_hand_total = sum((o.cash_due_to_platform for o in in_hand), couriers.ZERO)
    wallet = couriers.wallet_available(company)
    return _page(request, 'admin/money/courier.html', f'حساب {company.name}', {
        'company': company, 'debt': debt, 'wallet': wallet, 'net': couriers.net(wallet, debt, in_hand_total),
        'cash_in_hand': in_hand_total, 'oldest_days': couriers.oldest_days(company),
        'over_limit': debt > company.cash_limit, 'aging': couriers.aging(company, unsettled),
        'entries': entries, 'pending': [e for e in entries if e.status == CashSettlement.STATUS_PENDING],
        'can_record': couriers.can_record(request.user),
        'two_person_above': couriers.two_person_above(),
        'methods': CashSettlement.METHOD_CHOICES,
        'seller_dues': seller_dues, 'can_open_dues': request.user.has_perm('core.view_moneysnapshot'),
        'unsettled': unsettled[:200], 'unsettled_total': unsettled_total,
        'corrections_total': max(debt - unsettled_total, couriers.ZERO),
        'in_hand': in_hand[:200], 'in_hand_total': in_hand_total,
        'statement': couriers.statement(company, start, end), 'from': start, 'to': end,
    })


def _handle_post(request, company):
    do = request.POST.get('do')
    try:
        if do in dict(CashSettlement.KIND_CHOICES):
            entry = couriers.record(
                company, do, request.POST.get('amount'), by=request.user,
                method=request.POST.get('method', ''), reference=request.POST.get('reference', ''),
                note=request.POST.get('note', ''))
            amount = '{:,.0f}'.format(entry.amount)
            if entry.status == CashSettlement.STATUS_APPLIED:
                messages.success(request, '%s: %s د.ع. سُجّلت وأُبلغت الشركة.' % (entry.get_kind_display(), amount))
            else:
                messages.warning(request, '%s: %s د.ع. تنتظر موافقة %s.' % (
                    entry.get_kind_display(), amount,
                    'المدير' if entry.kind == CashSettlement.KIND_WRITE_OFF else 'موظف مالي آخر'))
        elif do == 'resolve':
            entry = get_object_or_404(CashSettlement, pk=request.POST.get('entry'), company=company)
            couriers.resolve_dispute(entry, by=request.user, note=request.POST.get('note', ''))
            messages.success(request, 'أُغلق الاعتراض. اكتب التصحيح إن لزم.')
        elif do in ('approve', 'reject'):
            entry = get_object_or_404(CashSettlement, pk=request.POST.get('entry'), company=company)
            couriers.decide(entry, by=request.user, approve=do == 'approve', note=request.POST.get('note', ''))
            messages.success(request, 'طُبّقت الحركة.' if do == 'approve' else 'رُفضت الحركة ولم يتغيّر الحساب.')
        else:
            messages.error(request, 'إجراء غير معروف.')
    except couriers.CourierEntryRefused as refused:
        messages.error(request, refused.message)
