"""صفحات المال: التسوية اليومية، قائمة تحويل اليوم، قيود التصحيح، التقرير
الشهري، و«من فعل ماذا».

كلها مغلّفة بـadmin.site.admin_view في balla/urls.py. كل صفحة تتحقّق من
صلاحيتها، وكل زرّ يحرّك مالاً يمرّ من الخدمة (transfers، corrections،
services/withdrawals) لا من هنا.
"""
import logging
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, F, Min, Sum
from django.db.models.functions import Coalesce
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone

from core.admin_nav import can_open

from . import audit, books, corrections, dues, monthly, risk, transfers, withdraw_fees
from .models import MoneySnapshot, TransferBatch, TripDue, WalletCorrection, WithdrawalFee
from .xlsx import XLSX_MIME

logger = logging.getLogger(__name__)


def _page(request, template, title, context):
    return TemplateResponse(request, template, {**admin.site.each_context(request), 'title': title, **context})


def _require(request, perm):
    if not request.user.has_perm(perm):
        raise PermissionDenied


def _xlsx(content, filename):
    response = HttpResponse(content, content_type=XLSX_MIME)
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


# ---------------------------------------------------------------- reconciliation

def _parse_day(raw, today):
    try:
        day = date.fromisoformat(raw or '')
    except ValueError:
        return today
    return min(day, today)


def _bank_amount(raw):
    try:
        amount = Decimal(str(raw or '').replace(',', '').replace('٬', '').strip())
    except (InvalidOperation, ValueError):
        return None
    return amount if amount >= 0 else None


def day_view(request):
    """?day=YYYY-MM-DD. POST do=bank (actual) | do=explain (snapshot, text)."""
    _require(request, 'core.view_moneysnapshot')
    now = timezone.now()
    today = timezone.localdate(now)
    day = _parse_day(request.GET.get('day') or request.POST.get('day'), today)
    back = redirect(f"{reverse('admin-money-day')}?day={day.isoformat()}")

    if request.method == 'POST':
        _require(request, 'core.change_moneysnapshot')
        do = request.POST.get('do')
        if do == 'bank':
            amount = _bank_amount(request.POST.get('actual'))
            if day != today:
                messages.error(request, 'المطابقة مع البنك لليوم الحالي فقط: الرقم يُقارن بلحظة كتابته.')
            elif amount is None:
                messages.error(request, 'اكتب رصيد الحساب رقماً.')
            else:
                snap = books.take_snapshot(MoneySnapshot.KIND_BANK, actual=amount, entered_by=request.user)
                if snap.open_difference:
                    messages.warning(request, 'سُجّلت المطابقة، وفيها فرق %s د.ع يبقى مفتوحاً حتى يُفسَّر.'
                                     % '{:,.0f}'.format(snap.difference))
                else:
                    messages.success(request, 'سُجّلت المطابقة: الحساب يطابق الدفاتر.')
        elif do == 'explain':
            snap = get_object_or_404(MoneySnapshot, pk=request.POST.get('snapshot'), kind=MoneySnapshot.KIND_BANK)
            text = request.POST.get('explanation', '').strip()[:2000]
            if not text:
                messages.error(request, 'اكتب تفسير الفرق.')
            else:
                snap.explanation, snap.explained_by, snap.explained_at = text, request.user, now
                snap.refresh_open()
                snap.save(update_fields=['explanation', 'explained_by', 'explained_at', 'open_difference'])
                messages.success(request, 'حُفظ التفسير وأُغلق الفرق.')
        else:
            messages.error(request, 'إجراء غير معروف.')
        return back

    start, end = books.day_bounds(day)
    if day == today:
        pos, as_of = books.position(), now
    else:
        snap = books.nightly(day)
        pos = None if snap is None else {
            'wallets': snap.wallets, 'platform': snap.platform, 'escrow': snap.escrow,
            'escrow_parts': None, 'courier_cash': snap.courier_cash, 'expected': snap.expected}
        as_of = snap.taken_at if snap else None
    from core.monitoring.ops import wallet_anomalies

    context = {
        'day': day, 'today': today, 'is_today': day == today,
        'prev_day': day - timedelta(days=1), 'next_day': day + timedelta(days=1) if day < today else None,
        'pos': pos, 'as_of': as_of,
        'flows': books.flows(start, min(end, now)),
        'continuity': books.continuity(day, now),
        'checks': MoneySnapshot.objects.filter(kind=MoneySnapshot.KIND_BANK, day=day)
                  .select_related('entered_by', 'explained_by'),
        'open_elsewhere': MoneySnapshot.objects.filter(open_difference=True).exclude(day=day)[:10],
        'corrections': WalletCorrection.objects.filter(
            status=WalletCorrection.STATUS_APPLIED, decided_at__gte=start, decided_at__lt=end
        ).select_related('user', 'created_by'),
        'anomalies': wallet_anomalies(),
        'can_enter': request.user.has_perm('core.change_moneysnapshot'),
    }
    return _page(request, 'admin/money/day.html', 'التسوية اليومية', context)


# ---------------------------------------------------------------- transfers

def transfers_view(request):
    """The open list and the pending withdrawals that may join it.

    GET ?download=1: the open list as the bank's Excel file.
    POST do=add (pick=<id>…, note_<id>) | remove (withdrawal) | cancel | pay (bank_reference, bank_fee)
    | fee (fixed, percent): what Qi Card takes from the withdrawals asked for from now on."""
    from core.models import WithdrawalRequest
    from core.services.withdrawals import withdrawal_refusal

    _require(request, 'core.change_withdrawalrequest')
    batch = transfers.open_batch()

    if request.GET.get('download') and batch is not None:
        # Account numbers leave the server here and nowhere else: say who took them.
        logger.info('transfer list %s downloaded by user %s', batch.pk, request.user.pk)
        return _xlsx(transfers.export(batch), f'transfer-list-{batch.pk}.xlsx')

    if request.method == 'POST':
        do = request.POST.get('do')
        try:
            if do == 'add':
                ids = [int(i) for i in request.POST.getlist('pick') if i.isdigit()]
                found = {w.pk: w for w in WithdrawalRequest.objects.filter(pk__in=ids).select_related('user')}
                picks = [(found[i], request.POST.get(f'note_{i}', '')) for i in ids if i in found]
                batch = transfers.add(request.user, picks)
                messages.success(request, 'أُضيف %d إلى قائمة التحويل #%d.' % (len(picks), batch.pk))
            elif do == 'remove':
                withdrawal = get_object_or_404(WithdrawalRequest, pk=request.POST.get('withdrawal'))
                transfers.remove(withdrawal)
                messages.success(request, 'أُخرج سحب #%d من القائمة وعاد إلى المعلّقة.' % withdrawal.pk)
            elif do == 'cancel' and batch is not None:
                transfers.cancel(batch)
                messages.success(request, 'أُلغيت القائمة وعادت طلباتها إلى المعلّقة.')
            elif do == 'pay' and batch is not None:
                transfers.pay(batch, request.user, request.POST.get('bank_reference'), request.POST.get('bank_fee'))
                messages.success(request, 'عُلّمت القائمة #%d محوَّلة، ووصل كل صاحب طلب إشعاره.' % batch.pk)
            elif do == 'fee':
                rates = withdraw_fees.change(request.POST.get('fixed'), request.POST.get('percent'))
                messages.success(request, 'عمولة كي كارد على السحب صارت: %s. تسري على ما يُطلب من الآن.' % rates)
            else:
                messages.error(request, 'إجراء غير معروف.')
        except (transfers.BatchRefused, withdraw_fees.FeeRefused) as e:
            messages.error(request, str(e))
        return redirect('admin-money-transfers')

    in_batch = []
    if batch is not None:
        for w in transfers.rows(batch):
            in_batch.append({'w': w, 'flags': risk.flags(w), 'blockers': transfers.blockers(w, request.user)})
    waiting = []
    for w in (WithdrawalRequest.objects.filter(status='pending').exclude(batch__status=TransferBatch.STATUS_OPEN)
              .select_related('user').order_by('created_at')):
        waiting.append({'w': w, 'flags': risk.flags(w), 'refusal': withdrawal_refusal(w.user)})
    recent = (TransferBatch.objects.exclude(status=TransferBatch.STATUS_OPEN)
              .annotate(n=Count('withdrawals'), fees=Coalesce(Sum('withdrawals__fee'), Decimal('0')),
                        total=Coalesce(Sum('withdrawals__amount'), Decimal('0')) - F('fees'))
              .select_related('created_by', 'paid_by')[:10])
    example = Decimal('100000')
    example_fee = withdraw_fees.quote(example)
    context = {
        'batch': batch, 'in_batch': in_batch,
        'batch_total': transfers.sent([r['w'] for r in in_batch]),
        'batch_fees': transfers.charged([r['w'] for r in in_batch]),
        'rates': WithdrawalFee.current(), 'example': example, 'example_fee': example_fee,
        'example_net': example - example_fee,
        'blocked': any(r['blockers'] for r in in_batch),
        'waiting': waiting, 'recent': recent,
        'card_money_locked': risk.card_money_locked(),
    }
    return _page(request, 'admin/money/transfers.html', 'قائمة تحويل اليوم', context)


# ---------------------------------------------------------------- corrections

def _find_person(raw):
    from core.models import User
    from core.phone_utils import to_e164

    raw = (raw or '').strip()
    if not raw:
        return None
    if raw.isdigit() and len(raw) <= 9:
        found = User.objects.filter(pk=int(raw)).first()
        if found:
            return found
    phone = to_e164(raw)
    if phone:
        found = User.objects.filter(phone=phone).first()
        if found:
            return found
    return User.objects.filter(username__iexact=raw).first()


def corrections_view(request):
    """?person=<id> fills the form. POST do=write | apply | reject."""
    if not can_open(request.user, 'core.walletcorrection'):
        raise PermissionDenied
    from core.models import User

    if request.method == 'POST':
        do = request.POST.get('do')
        try:
            if do == 'write':
                if not corrections.can_write(request.user):
                    raise PermissionDenied
                person = _find_person(request.POST.get('person'))
                if person is None:
                    raise corrections.CorrectionRefused('لم أجد صاحب المحفظة: اكتب رقم هاتفه أو اسم المستخدم.')
                entry = corrections.write(
                    author=request.user, person=person,
                    direction=request.POST.get('direction'),
                    amount=corrections.parse_amount(request.POST.get('amount')),
                    source=request.POST.get('source'), reason=request.POST.get('reason'))
                if entry.status == WalletCorrection.STATUS_APPLIED:
                    messages.success(request, 'نُفّذ القيد: %s.' % entry)
                else:
                    messages.warning(request, 'كُتب القيد، وهو فوق %s د.ع فينتظر موافقة المدير.'
                                     % '{:,.0f}'.format(corrections.manager_above()))
            elif do in ('apply', 'reject'):
                if not corrections.can_decide(request.user):
                    raise PermissionDenied
                entry = get_object_or_404(WalletCorrection, pk=request.POST.get('entry'))
                if do == 'apply':
                    corrections.apply(entry, by=request.user, note=request.POST.get('note', '').strip())
                    messages.success(request, 'نُفّذ القيد.')
                else:
                    corrections.reject(entry, by=request.user, note=request.POST.get('note'))
                    messages.success(request, 'رُفض القيد ولم يتحرّك شيء.')
            else:
                messages.error(request, 'إجراء غير معروف.')
        except corrections.CorrectionRefused as e:
            messages.error(request, str(e))
        return redirect('admin-money-corrections')

    prefill = None
    if (request.GET.get('person') or '').isdigit():
        prefill = User.objects.filter(pk=int(request.GET['person'])).first()
    entries = WalletCorrection.objects.select_related('user', 'created_by', 'decided_by')
    context = {
        'pending': entries.filter(status=WalletCorrection.STATUS_PENDING).order_by('created_at'),
        'recent': entries.exclude(status=WalletCorrection.STATUS_PENDING)[:30],
        'prefill': prefill,
        'can_write': corrections.can_write(request.user),
        'can_decide': corrections.can_decide(request.user),
        'limit': corrections.manager_above(),
        'directions': WalletCorrection.DIRECTION_CHOICES,
        'sources': WalletCorrection.SOURCE_CHOICES,
    }
    return _page(request, 'admin/money/corrections.html', 'قيود التصحيح', context)


# ---------------------------------------------------------------- what people owe

def dues_view(request):
    """?person=<id> &company=<id> &state=closed &page=N. POST due, note: forgives it."""
    _require(request, 'core.view_moneysnapshot')
    from core.models import DeliveryCompany, User

    if request.method == 'POST':
        due = get_object_or_404(TripDue, pk=request.POST.get('due'))
        try:
            due = dues.waive(due, by=request.user, note=request.POST.get('note'))
            messages.success(request, 'أُسقط {:,.0f} د.ع عن {}.'.format(due.waived, due.user))
        except dues.DueRefused as e:
            messages.error(request, str(e))
        return redirect(request.get_full_path())

    def picked(model, name):
        raw = request.GET.get(name) or ''
        return model.objects.filter(pk=int(raw)).first() if raw.isdigit() else None
    person, company = picked(User, 'person'), picked(DeliveryCompany, 'company')
    closed = request.GET.get('state') == 'closed'
    rows = TripDue.objects.filter(settled_at__isnull=not closed)
    if person:
        rows = rows.filter(user=person)
    if company:
        rows = rows.filter(order__company=company)
    everyone = TripDue.objects.aggregate(**{
        k: Coalesce(Sum(k), Decimal('0')) for k in ('paid', 'cash', 'waived')})

    def by(*fields):
        return dues.open_dues().order_by().values(*fields).annotate(
            left=Sum(F('amount') - F('paid')), n=Count('pk'), oldest=Min('created_at')).order_by('-left')
    people = by('user', 'user__username')
    only = (f'person={person.pk}&' if person else '') + (f'company={company.pk}&' if company else '')
    context = {
        'open_total': dues.total(dues.open_dues()), 'people_count': len(people), 'people': people[:50],
        'companies': by('order__company', 'order__company__name'),
        'collected': everyone['paid'], 'cash': everyone['cash'], 'waived': everyone['waived'],
        'page': Paginator(rows.select_related('user', 'order__company', 'order__reservation__item', 'waived_by'), 50)
                .get_page(request.GET.get('page')),
        'closed': closed, 'person': person, 'company': company,
        'only': only, 'query': only + ('state=closed&' if closed else ''),
        'can_waive': corrections.can_write(request.user),
    }
    return _page(request, 'admin/money/dues.html', 'أجور توصيل على البائعين', context)


# ---------------------------------------------------------------- the month

def month_view(request):
    """?month=YYYY-MM; ?download=1 for the accountant's Excel file."""
    _require(request, 'core.view_moneysnapshot')
    first = monthly.parse_month(request.GET.get('month'))
    this_month = timezone.localdate().replace(day=1)
    first = min(first, this_month)
    data = monthly.report(first)
    if request.GET.get('download'):
        return _xlsx(monthly.export(data), f'shorjeh-{first:%Y-%m}.xlsx')
    previous = (first - timedelta(days=1)).replace(day=1)
    following = monthly.next_month(first)
    context = {
        'data': data,
        'prev_month': previous.strftime('%Y-%m'),
        'next_month': following.strftime('%Y-%m') if following <= this_month else None,
        'month_value': first.strftime('%Y-%m'),
    }
    return _page(request, 'admin/money/month.html', f'التقرير الشهري — {data["name"]}', context)


# ---------------------------------------------------------------- who did what

def log_view(request):
    """«من فعل ماذا». ?actor=<id> &person=<id> &kind=money|people|orders &page=N."""
    if not can_open(request.user, 'auditlog.logentry'):
        raise PermissionDenied
    from core.models import User

    entries = audit.staff_entries()
    actor = person = None
    if (request.GET.get('actor') or '').isdigit():
        actor = User.objects.filter(pk=int(request.GET['actor'])).first()
        if actor:
            entries = entries.filter(actor=actor)
    if (request.GET.get('person') or '').isdigit():
        person = User.objects.filter(pk=int(request.GET['person'])).first()
        if person:
            entries = entries.filter(audit.about_person(person))
    kind = request.GET.get('kind', '')
    if kind in audit.CATEGORIES:
        entries = entries.filter(audit.in_category(kind))
    page = Paginator(entries.order_by('-timestamp'), 50).get_page(request.GET.get('page'))
    staff = User.objects.filter(is_staff=True).order_by('username')
    query = '&'.join(f'{k}={v}' for k, v in (('actor', actor.pk if actor else ''),
                                             ('person', person.pk if person else ''),
                                             ('kind', kind if kind in audit.CATEGORIES else '')) if v)
    context = {
        'rows': audit.describe(page.object_list), 'page': page, 'query': query,
        'actor': actor, 'person': person, 'kind': kind, 'staff': staff,
        'kinds': [(k, title) for k, (title, _models) in audit.CATEGORIES.items()],
    }
    return _page(request, 'admin/money/log.html', 'من فعل ماذا', context)
