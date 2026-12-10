"""حساب شركة التوصيل مع المنصة: ما عليها من نقد، وما لها من أجور، وتسويتهما.

رقم واحد يحكم كل شيء: ما على الشركة (debt).
  نقد كل طلب دفع عند الاستلام وجُمع (cash_due_to_platform: ما يبقى بعد أجرها)
  ناقص كل قيد مُطبَّق يخفّضه: نقد سلّمته، مقاصّة من أجورها، شطب تتحمّله المنصة
  زائد كل تصحيح يزيده، وكل أجرة عادت من الشركة للزبون لأن قراراً وضعها على
  البائع، وحصة المنصة مما أخذته الشركة من البائع نقداً (add_to_debt).
القيود القديمة (تسوية نقدية بمبلغ طلباتها) تُقرأ قيود نقد مُطبَّقة، فلا يتغيّر رقم
اليوم يوم الرفع.

لماذا رصيد لا «طلبات سُوّيت»: الشركة تسلّم مبلغاً مدوّراً لا يطابق مجموع
طلبات بعينها. كان الموظف يختار طلبات حتى يطابق المجموع، والنقص لا مكان له.
الآن يُكتب ما وصل فعلاً، ويبقى الفرق ديناً ظاهراً، وتُربط الطلبات الأقدم بالقيد
للعرض فقط (DeliveryOrder.cash_settlement).

ودفاتر المنصة (core/money/books.py) تبقى متّسقة:
  النقد المسلَّم يدخل البنك: تدفّق داخل يوم تطبيقه.
  المقاصّة: محفظة الشركة تنقص ودينها ينقص بالقدر نفسه، فلا تدفّق.
  الشطب والتصحيح: محفظة المنصة تتحمّل الفرق، فلا تدفّق.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

ZERO = Decimal('0.00')
AGING = (('حتى يومين', 0, 2), ('3–7 أيام', 3, 7), ('8–14 يوماً', 8, 14), ('أكثر من 14 يوماً', 15, None))


class CourierEntryRefused(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


# ---------------------------------------------------------------------------
# The numbers
# ---------------------------------------------------------------------------

def _entries(company):
    from core.models import CashSettlement
    return CashSettlement.objects.filter(company=company)


def _signed_applied_total(entries):
    """What applied entries took off the debt (the UP_KINDS count against)."""
    from core.models import CashSettlement
    applied = entries.filter(status=CashSettlement.STATUS_APPLIED)
    down = applied.exclude(kind__in=CashSettlement.UP_KINDS).aggregate(t=Sum('amount'))['t'] or ZERO
    up = applied.filter(kind__in=CashSettlement.UP_KINDS).aggregate(t=Sum('amount'))['t'] or ZERO
    return down - up


def _collected(orders):
    return orders.filter(cash_collected=True).aggregate(t=Sum('cash_due_to_platform'))['t'] or ZERO


def debt(company):
    """What the company holds of the platform's money right now."""
    return _collected(company.delivery_orders.all()) - _signed_applied_total(_entries(company))


def total_debt():
    """Every company's debt together, and the cash of orders whose company is
    gone (PROTECT now keeps that from happening; old data may have it). The
    books subtract it: it is the platform's, but not in its bank."""
    from core.models import CashSettlement, DeliveryOrder
    return _collected(DeliveryOrder.objects.all()) - _signed_applied_total(CashSettlement.objects.all())


def _in_hand(company):
    return company.delivery_orders.filter(
        direction='outbound', status='delivered', cash_to_collect__gt=0, cash_collected=False)


def cash_in_hand(company):
    """Cash the courier took at the door that the buyer has not confirmed yet.
    Not debt until then: the buyer may still refuse it in the app."""
    return _in_hand(company).aggregate(t=Sum('cash_due_to_platform'))['t'] or ZERO


def cash_it_can_hand_over(company):
    """The most cash it can bring: its debt, and what its couriers took at the
    door that buyers have not confirmed. Anything above is a typing mistake,
    and recording it would make the platform owe the company."""
    return max(debt(company) + cash_in_hand(company), ZERO)


def wallet_available(company):
    """What the platform owes the company: its share of prepaid fees, in its
    account's wallet."""
    from core.models import get_or_create_wallet
    if company.account_id is None:
        return ZERO
    return get_or_create_wallet(company.account).available_balance


def net(wallet, owed, in_hand):
    """What would be left between the two sides: positive is the company's.

    Cash handed over before its buyer confirmed makes the debt negative, but it
    is the platform's the moment they do, so it is not counted as the company's."""
    early = min(max(-owed, ZERO), in_hand)
    return wallet - owed - early


def _unlinked(company):
    return company.delivery_orders.filter(
        cash_collected=True, cash_settlement__isnull=True, cash_due_to_platform__gt=0)


def unsettled_orders(company):
    """Collected cash no entry has covered yet, oldest first: what the debt is made of."""
    return _unlinked(company).select_related('reservation').order_by('cash_collected_at', 'pk')


def owed_orders(company, owed=None):
    """unsettled_orders, each with what is still owed on it.

    A company hands over round sums, so part of one may be left after the
    orders it covers. That part is taken off the oldest here: each order gets
    ``paid_part`` and ``still_owed``, and the list adds up to the debt. Only an
    entry of the UP_KINDS, which is no order's cash, makes the debt larger."""
    orders = list(unsettled_orders(company))
    owed = debt(company) if owed is None else owed
    paid = max(sum((o.cash_due_to_platform for o in orders), ZERO) - owed, ZERO)
    for order in orders:
        order.paid_part = min(paid, order.cash_due_to_platform)
        order.still_owed = order.cash_due_to_platform - order.paid_part
        paid -= order.paid_part
    return orders


def in_hand_orders(company):
    return _in_hand(company).select_related('reservation').order_by('delivered_at', 'pk')


def _age_days(when, now):
    return max((now - when).days, 0) if when else 0


def aging(company, orders=None):
    now = timezone.now()
    buckets = [{'label': label, 'days_from': lo, 'days_to': hi, 'amount': ZERO, 'count': 0}
               for label, lo, hi in AGING]
    for order in owed_orders(company) if orders is None else orders:
        days = _age_days(order.cash_collected_at, now)
        for b in buckets:
            if days >= b['days_from'] and (b['days_to'] is None or days <= b['days_to']):
                b['amount'] += order.still_owed
                b['count'] += 1
                break
    return buckets


def oldest_days(company):
    first = _unlinked(company).order_by('cash_collected_at').values_list('cash_collected_at', flat=True).first()
    return _age_days(first, timezone.now()) if first else None


def overview():
    """One line per company for the staff overview, those owing most first."""
    from core.models import CashSettlement, DeliveryCompany
    rows = []
    for company in DeliveryCompany.objects.select_related('account').order_by('name'):
        owed = debt(company)
        wallet = wallet_available(company)
        in_hand = cash_in_hand(company)
        oldest = oldest_days(company)
        entries = _entries(company)
        rows.append({
            'company': company, 'debt': owed, 'cash_in_hand': in_hand,
            'wallet': wallet, 'net': net(wallet, owed, in_hand), 'oldest_days': oldest,
            'over_limit': owed > company.cash_limit,
            'late': oldest is not None and oldest > company.settle_every_days,
            'pending_count': entries.filter(status=CashSettlement.STATUS_PENDING).count(),
            'disputed_count': entries.filter(company_ack=CashSettlement.ACK_DISPUTED).count(),
        })
    rows.sort(key=lambda r: (-r['debt'], r['company'].name))
    return rows


def statement(company, start, end):
    """The company's account between two dates, with a running balance.
    debit raises what it owes (an order's cash collected, a correction up);
    credit lowers it (cash handed over, netting, a write-off)."""
    from core.models import CashSettlement
    start_dt = start if isinstance(start, datetime) else timezone.make_aware(datetime.combine(start, time.min))
    end_dt = end if isinstance(end, datetime) else timezone.make_aware(datetime.combine(end, time.max))
    orders = company.delivery_orders.filter(cash_collected=True)
    entries = _entries(company).filter(status=CashSettlement.STATUS_APPLIED)

    def when(entry):
        return entry.applied_at or entry.created_at

    before_orders = _collected(orders.filter(cash_collected_at__lt=start_dt))
    before_entries = [e for e in entries if when(e) < start_dt]
    opening = before_orders - sum((e.signed_amount for e in before_entries), ZERO)

    lines = []
    for order in orders.filter(cash_collected_at__gte=start_dt, cash_collected_at__lte=end_dt):
        lines.append({'when': order.cash_collected_at, 'kind': 'order',
                      'label': 'نقد طلب #%d: %s' % (order.pk, order.item_summary or ''),
                      'ref': 'order:%d' % order.pk, 'debit': order.cash_due_to_platform, 'credit': ZERO})
    for entry in entries:
        if start_dt <= when(entry) <= end_dt:
            label = entry.get_kind_display()
            if entry.reference:
                label += ' (%s)' % entry.reference
            up = entry.kind in CashSettlement.UP_KINDS
            lines.append({'when': when(entry), 'kind': entry.kind, 'label': label,
                          'ref': 'entry:%d' % entry.pk,
                          'debit': entry.amount if up else ZERO, 'credit': ZERO if up else entry.amount})
    lines.sort(key=lambda line: (line['when'], line['ref']))
    balance = opening
    for line in lines:
        balance += line['debit'] - line['credit']
        line['balance'] = balance
    return {'opening': opening, 'closing': balance, 'rows': lines}


def today_counts(company):
    now = timezone.localtime()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    orders = company.delivery_orders
    return {
        'picked_up': orders.filter(picked_up_at__gte=start).count(),
        'delivered': orders.filter(delivered_at__gte=start).count(),
        # A failed leg keeps no time of its own; its return leg is created at
        # that moment and starts picked up.
        'failed': orders.filter(direction='return', assigned_at__gte=start, status__in=(
            'picked_up', 'delivered')).count(),
        'cash_collected': orders.filter(cash_collected_at__gte=start).aggregate(
            t=Sum('cash_due_to_platform'))['t'] or ZERO,
    }


# ---------------------------------------------------------------------------
# Who may do what
# ---------------------------------------------------------------------------

def can_view(user):
    return user.is_active and user.is_staff and (
        user.has_perm('core.view_cashsettlement') or user.has_perm('core.view_deliverycompany'))


def can_record(user):
    """Money decisions are finance's: recording what came in, netting, corrections."""
    return user.is_active and user.is_staff and user.has_perm('core.add_cashsettlement')


def _deciders():
    from core.models import User
    return User.objects.filter(is_active=True, is_staff=True).filter(
        Q(is_superuser=True) | Q(groups__permissions__codename='add_cashsettlement')
        | Q(user_permissions__codename='add_cashsettlement')).distinct()


def two_person_above():
    return Decimal(str(getattr(settings, 'WITHDRAWAL_TWO_PERSON_ABOVE', 2_000_000)))


def can_decide(user, entry):
    """A write-off is the platform's loss: the owner decides it. A large cash
    receipt waits for a second finance person, never the one who recorded it."""
    from core.models import CashSettlement
    if not user.is_active or entry.status != CashSettlement.STATUS_PENDING:
        return False
    if entry.kind == CashSettlement.KIND_WRITE_OFF:
        return user.is_superuser
    return can_record(user) and user.pk != entry.settled_by_id


def parse_amount(raw):
    try:
        amount = Decimal(str(raw).replace(',', '').replace('٬', '').strip())
    except (InvalidOperation, ValueError):
        raise CourierEntryRefused('اكتب المبلغ رقماً.')
    if amount <= 0 or amount != amount.quantize(Decimal('0.01')):
        raise CourierEntryRefused('المبلغ يجب أن يكون أكبر من صفر.')
    return amount


# ---------------------------------------------------------------------------
# Writing entries
# ---------------------------------------------------------------------------

def record(company, kind, amount, *, by, method='', reference='', note=''):
    """Writes an entry and, when no one else must decide it, applies it."""
    from core.models import CashSettlement
    if not can_record(by):
        raise CourierEntryRefused('تسجيل حركات حساب شركة التوصيل لقسم المالية.')
    if kind not in dict(CashSettlement.KIND_CHOICES) or kind in CashSettlement.AUTO_KINDS:
        raise CourierEntryRefused('اختر نوع الحركة.')
    amount = parse_amount(amount)
    note, reference = (note or '').strip(), (reference or '').strip()[:100]
    if kind in (CashSettlement.KIND_WRITE_OFF, CashSettlement.KIND_ADJUST_UP) and not note:
        raise CourierEntryRefused('السبب إلزامي في الشطب والتصحيح.')
    if kind == CashSettlement.KIND_CASH and method not in ('cash', 'bank'):
        raise CourierEntryRefused('اختر: نقداً أم حوالة بنكية.')
    if kind != CashSettlement.KIND_CASH:
        method = ''
    _refuse_too_much(company, kind, amount)
    if kind == CashSettlement.KIND_NETTING and amount > wallet_available(company):
        raise CourierEntryRefused('ما في محفظة الشركة لا يكفي (%s د.ع).' % '{:,.0f}'.format(
            wallet_available(company)))

    pending = (kind == CashSettlement.KIND_WRITE_OFF and not by.is_superuser) or (
        kind == CashSettlement.KIND_CASH and amount > two_person_above() and _deciders().count() >= 2)
    with transaction.atomic():
        # Written waiting, then applied: _apply is the one place money moves,
        # and it moves nothing for an entry already applied.
        entry = CashSettlement.objects.create(
            company=company, kind=kind, amount=amount, method=method, reference=reference,
            notes=note, settled_by=by, status=CashSettlement.STATUS_PENDING)
        if not pending:
            entry = _apply(entry, by=by)
    return entry


def add_to_debt(company, kind, amount, order):
    """An entry the system writes (AUTO_KINDS): the company holds `amount` more
    of the platform's money. Applied at once, and nothing else is locked: it
    only raises the debt. Call inside transaction.atomic()."""
    from core.models import CashSettlement
    if amount <= 0:
        return None
    entry = CashSettlement.objects.create(
        company=company, kind=kind, amount=amount, reference='طلب #%d' % order.pk,
        status=CashSettlement.STATUS_APPLIED)
    if kind == CashSettlement.KIND_FEE_BACK:
        _tell_company(company, entry)
    return entry


def _refuse_too_much(company, kind, amount):
    from core.models import CashSettlement
    if kind == CashSettlement.KIND_CASH:
        most = cash_it_can_hand_over(company)
        if amount > most:
            raise CourierEntryRefused(
                'المبلغ أكبر من كل النقد الذي مع الشركة (%s د.ع، ومنه ما لم يؤكّده الزبائن بعد). '
                'راجع الرقم.' % '{:,.0f}'.format(most))
    elif kind in (CashSettlement.KIND_NETTING, CashSettlement.KIND_WRITE_OFF):
        owed = max(debt(company), ZERO)
        if amount > owed:
            raise CourierEntryRefused('المبلغ أكبر مما على الشركة (%s د.ع).' % '{:,.0f}'.format(owed))


def decide(entry, *, by, approve, note=''):
    from core.models import CashSettlement
    if not can_decide(by, entry):
        raise CourierEntryRefused('لا تستطيع البتّ في هذه الحركة.')
    note = (note or '').strip()
    if not approve and not note:
        raise CourierEntryRefused('سبب الرفض إلزامي.')
    with transaction.atomic():
        locked = CashSettlement.objects.select_for_update().get(pk=entry.pk)
        if locked.status != CashSettlement.STATUS_PENDING:
            raise CourierEntryRefused('بُتّ في هذه الحركة من قبل.')
        locked.decided_by, locked.decided_at, locked.decision_note = by, timezone.now(), note
        if not approve:
            locked.status = CashSettlement.STATUS_REJECTED
            locked.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_note'])
            return locked
        locked.save(update_fields=['decided_by', 'decided_at', 'decision_note'])
        return _apply(locked, by=by)


def _apply(entry, *, by):
    """Moves what must move, links the orders it covers, tells the company.
    Call inside transaction.atomic()."""
    from core.models import CashSettlement, DeliveryCompany, Transaction, Wallet, get_or_create_wallet
    from core.services.commission import platform_account
    from core.wallet_utils import debit_balance

    # One entry at a time per company: two at once would both read the same
    # debt and wallet.
    company = DeliveryCompany.objects.select_for_update().get(pk=entry.company_id)
    entry = CashSettlement.objects.select_for_update().get(pk=entry.pk)
    if entry.status == CashSettlement.STATUS_APPLIED:
        return entry
    now = timezone.now()
    # Again under the lock: another entry may have been applied since.
    _refuse_too_much(company, entry.kind, entry.amount)
    if entry.kind == CashSettlement.KIND_NETTING:
        if company.account_id is None:
            raise CourierEntryRefused('لا حساب للشركة لتُقاصّ منه.')
        try:
            debit_balance(company.account, entry.amount, 'courier_netting')
        except ValueError:
            raise CourierEntryRefused('ما في محفظة الشركة لا يكفي لهذه المقاصّة.')
    elif entry.kind in (CashSettlement.KIND_WRITE_OFF, CashSettlement.KIND_ADJUST_UP):
        # The platform's account carries the difference, and may go below zero
        # as it does for coupons and corrections.
        platform = platform_account()
        loss = entry.kind == CashSettlement.KIND_WRITE_OFF
        Transaction.objects.create(
            user=platform, transaction_type='courier_write_off' if loss else 'courier_adjust',
            amount=entry.amount, status='completed', completed_at=now)
        Wallet.objects.filter(pk=get_or_create_wallet(platform).pk).update(
            balance=F('balance') + (-entry.amount if loss else entry.amount))
    entry.status = CashSettlement.STATUS_APPLIED
    entry.applied_at = now
    entry.save(update_fields=['status', 'applied_at'])
    _link_orders(company, entry)
    refresh_cash_since(company)
    _tell_company(company, entry)
    return entry


def _link_orders(company, entry):
    """Links the oldest uncovered orders the credit left can pay for, so the
    staff and the company see which orders a payment cleared."""
    from core.models import CashSettlement, DeliveryOrder
    if entry.kind in CashSettlement.UP_KINDS:
        return
    linked = company.delivery_orders.filter(
        cash_collected=True, cash_settlement__isnull=False).aggregate(t=Sum('cash_due_to_platform'))['t'] or ZERO
    left = _signed_applied_total(_entries(company)) - linked
    ids = []
    for pk, due in _unlinked(company).order_by('cash_collected_at', 'pk').values_list(
            'pk', 'cash_due_to_platform'):
        if due > left:
            break
        left -= due
        ids.append(pk)
    if ids:
        # One save per row would be several queries more; the entry itself is
        # what the audit log follows.
        DeliveryOrder.objects.filter(pk__in=ids).update(cash_settlement=entry)


def cover_collected(company_id):
    """After a buyer confirms: the company may have handed this cash over
    already, with the rest of what its couriers carried. Then the order is
    covered from the start, not late cash the inbox asks about."""
    from core.models import CashSettlement, DeliveryCompany
    with transaction.atomic():
        company = DeliveryCompany.objects.select_for_update().filter(pk=company_id).first()
        if company is None:
            return
        last = _entries(company).filter(status=CashSettlement.STATUS_APPLIED).exclude(
            kind__in=CashSettlement.UP_KINDS).order_by('-applied_at', '-pk').first()
        if last is not None:
            _link_orders(company, last)
        refresh_cash_since(company)


def refresh_cash_since(company):
    """Since when the company has held cash nothing covers (the inbox's clock)."""
    from core.models import DeliveryCompany
    oldest = _unlinked(company).order_by('cash_collected_at').values_list('cash_collected_at', flat=True).first()
    DeliveryCompany.objects.filter(pk=company.pk).update(cash_since=oldest)


def resolve_dispute(entry, *, by, note):
    """Finance settled the company's objection (with a correction, or by
    agreeing with it): the reason is kept, and the entry leaves the inbox."""
    from core.models import CashSettlement
    note = (note or '').strip()
    if not can_record(by):
        raise CourierEntryRefused('معالجة الاعتراض لقسم المالية.')
    if not note:
        raise CourierEntryRefused('اكتب كيف عولج الاعتراض.')
    with transaction.atomic():
        locked = CashSettlement.objects.select_for_update().get(pk=entry.pk)
        if locked.company_ack != CashSettlement.ACK_DISPUTED:
            raise CourierEntryRefused('لا اعتراض مفتوح على هذه الحركة.')
        locked.company_ack = CashSettlement.ACK_RESOLVED
        locked.decision_note = ' — '.join(x for x in (locked.decision_note, f'عولج الاعتراض: {note}') if x)
        locked.save(update_fields=['company_ack', 'decision_note'])
    return locked


def _tell_company(company, entry):
    from core.notifications import notify_push
    if company.account_id is None:
        return
    amount = '{:,.0f}'.format(entry.amount)
    title = {
        'cash': 'سُجّل استلام نقد منكم',
        'netting': 'قوصِص مبلغ من أجوركم',
        'write_off': 'شُطب مبلغ مما عليكم',
        'adjust_up': 'أُضيف مبلغ إلى ما عليكم',
        'fee_back': 'عادت أجرة توصيل للزبون، وتأخذونها من البائع',
    }[entry.kind]
    body = '%s د.ع. راجعوه وأكّدوه أو اعترضوا من صفحة «الحساب» في بوابة التوصيل.' % amount
    if entry.kind == 'fee_back':
        body = ('قرّرت الإدارة أن أجرة %s على البائع، فعادت للزبون وأُضيفت إلى ما عليكم %s د.ع. '
                'يأخذها سائقكم من البائع نقداً حين يعيد إليه البضاعة.' % (entry.reference, amount))
    account = company.account
    transaction.on_commit(lambda: notify_push(account, title, body, data={
        'type': 'general', 'courier_entry_id': str(entry.pk)}))


def acknowledge(entry, *, user, confirmed, note=''):
    """The company confirms an applied entry, or disputes it with a note (the
    staff inbox shows disputed ones)."""
    from core.models import CashSettlement
    note = (note or '').strip()
    with transaction.atomic():
        locked = CashSettlement.objects.select_for_update().select_related('company').get(pk=entry.pk)
        if locked.company.account_id != user.pk:
            raise CourierEntryRefused('هذه الحركة ليست لشركتكم.')
        if locked.status != CashSettlement.STATUS_APPLIED:
            raise CourierEntryRefused('تُؤكَّد الحركة بعد تطبيقها.')
        if locked.company_ack:
            raise CourierEntryRefused('سبق أن أجبتم على هذه الحركة.')
        if not confirmed and not note:
            raise CourierEntryRefused('اكتبوا سبب الاعتراض.')
        locked.company_ack = CashSettlement.ACK_CONFIRMED if confirmed else CashSettlement.ACK_DISPUTED
        locked.company_ack_at = timezone.now()
        locked.company_note = note
        locked.save(update_fields=['company_ack', 'company_ack_at', 'company_note'])
    return locked


# ---------------------------------------------------------------------------
# Excel
# ---------------------------------------------------------------------------

def export(company, start, end):
    from .xlsx import workbook
    data = statement(company, start, end)
    rows = [['التاريخ', 'البيان', 'عليها (+)', 'سلّمت أو خُصم (−)', 'الرصيد']]
    rows.append(['', 'رصيد أول المدة', '', '', data['opening']])
    for line in data['rows']:
        rows.append([timezone.localtime(line['when']).strftime('%Y-%m-%d %H:%M'), line['label'],
                     line['debit'] or '', line['credit'] or '', line['balance']])
    rows.append(['', 'رصيد آخر المدة', '', '', data['closing']])
    unsettled = [['رقم الطلب', 'المنتج', 'للمنصة', 'دُفع منه', 'الباقي', 'جُمع في', 'العمر (يوم)']]
    now = timezone.now()
    for order in owed_orders(company):
        unsettled.append([order.pk, order.item_summary or '', order.cash_due_to_platform,
                          order.paid_part or '', order.still_owed,
                          timezone.localtime(order.cash_collected_at).strftime('%Y-%m-%d')
                          if order.cash_collected_at else '', _age_days(order.cash_collected_at, now)])
    return workbook([('كشف الحساب', rows), ('نقد لم يُسلَّم', unsettled)])


def default_period():
    today = timezone.localdate()
    return today - timedelta(days=30), today
