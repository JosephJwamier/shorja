"""قيود التصحيح: الطريقة الوحيدة لتغيير رصيد باليد (انظر WalletCorrection).

يكتب الموظف المالي القيد بمبلغ واتجاه ومصدر وسبب. ما دون الحدّ يُنفَّذ فوراً،
وما فوقه (CORRECTION_MANAGER_ABOVE، 100,000 د.ع) ينتظر المدير في «ما ينتظرك».
والمدير نفسه يُنفَّذ قيده فوراً بأي مبلغ.
"""
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import WalletCorrection


class CorrectionRefused(Exception):
    pass


def manager_above():
    return Decimal(str(getattr(settings, 'CORRECTION_MANAGER_ABOVE', 100_000)))


def can_write(user):
    return user.is_active and user.is_staff and user.has_perm('core.add_walletcorrection')


def can_decide(user):
    """Only the platform's owner approves the large ones."""
    return user.is_active and user.is_superuser


def parse_amount(raw):
    try:
        amount = Decimal(str(raw).replace(',', '').replace('٬', '').strip())
    except (InvalidOperation, ValueError):
        raise CorrectionRefused('اكتب المبلغ رقماً.')
    if amount <= 0 or amount != amount.quantize(Decimal('0.01')):
        raise CorrectionRefused('المبلغ يجب أن يكون أكبر من صفر.')
    return amount


def write(*, author, person, direction, amount, source, reason):
    """Records the entry and, within the author's limit, applies it at once."""
    reason = (reason or '').strip()
    if not reason:
        raise CorrectionRefused('السبب إلزامي.')
    if direction not in dict(WalletCorrection.DIRECTION_CHOICES):
        raise CorrectionRefused('اختر: إضافة أم خصم.')
    if source not in dict(WalletCorrection.SOURCE_CHOICES):
        raise CorrectionRefused('اختر مصدر المبلغ.')
    from core.services.commission import platform_account
    if person.pk == platform_account().pk:
        raise CorrectionRefused('حساب المنصة لا يُصحَّح بقيد؛ هو الطرف الآخر في كل قيد.')
    if person.pk == author.pk:
        raise CorrectionRefused('لا يكتب أحد قيد تصحيح على محفظته.')
    # One step: a debit refused for want of balance leaves no entry behind,
    # where it would wait for the manager as if someone had asked for it.
    with transaction.atomic():
        entry = WalletCorrection.objects.create(
            user=person, direction=direction, amount=amount, source=source,
            reason=reason, created_by=author)
        if amount <= manager_above() or can_decide(author):
            entry = apply(entry, by=author)
    return entry


def apply(entry, *, by, note=''):
    """Moves the money: the person's wallet one way, and the platform's the
    other way when the money comes from it. A debit the wallet cannot cover
    is refused, never left negative."""
    from core.models import Transaction, Wallet, get_or_create_wallet
    from core.services.commission import platform_account
    from core.wallet_utils import credit_earnings, debit_balance

    with transaction.atomic():
        entry = WalletCorrection.objects.select_for_update().get(pk=entry.pk)
        if entry.status == WalletCorrection.STATUS_APPLIED:
            return entry
        if entry.status == WalletCorrection.STATUS_REJECTED:
            raise CorrectionRefused('رُفض هذا القيد من قبل.')
        Wallet.objects.select_for_update().filter(user=entry.user).first()
        credit = entry.direction == WalletCorrection.DIRECTION_CREDIT
        try:
            if credit:
                txn = credit_earnings(entry.user, entry.amount, 'correction_in')
            else:
                txn = debit_balance(entry.user, entry.amount, 'correction_out')
        except ValueError:
            raise CorrectionRefused('الرصيد المتاح في المحفظة لا يكفي لهذا الخصم.')
        if entry.source == WalletCorrection.SOURCE_PLATFORM:
            # The platform's account may go below zero (it pays the coupons
            # the same way), so its side is a plain update with its own record.
            platform = platform_account()
            Transaction.objects.create(
                user=platform, transaction_type='correction_out' if credit else 'correction_in',
                amount=entry.amount, status='completed', completed_at=timezone.now())
            Wallet.objects.filter(pk=get_or_create_wallet(platform).pk).update(
                balance=F('balance') + (-entry.amount if credit else entry.amount))
        txn.completed_at = timezone.now()
        txn.save(update_fields=['completed_at'])
        entry.status = WalletCorrection.STATUS_APPLIED
        entry.decided_by, entry.decided_at = by, timezone.now()
        entry.decision_note = note
        entry.transaction = txn
        entry.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_note', 'transaction'])
    _tell(entry)
    return entry


def reject(entry, *, by, note):
    note = (note or '').strip()
    if not note:
        raise CorrectionRefused('سبب الرفض إلزامي.')
    with transaction.atomic():
        entry = WalletCorrection.objects.select_for_update().get(pk=entry.pk)
        if entry.status != WalletCorrection.STATUS_PENDING:
            raise CorrectionRefused('بُتّ في هذا القيد من قبل.')
        entry.status = WalletCorrection.STATUS_REJECTED
        entry.decided_by, entry.decided_at, entry.decision_note = by, timezone.now(), note
        entry.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_note'])
    return entry


def _tell(entry):
    """The person sees it in their wallet's story; a push says it happened.
    The reason is the team's, so the push does not repeat it."""
    from core.notifications import notify_push

    amount = '{:,.0f}'.format(entry.amount)
    if entry.direction == WalletCorrection.DIRECTION_CREDIT:
        title, body = 'أُضيف مبلغ إلى محفظتك', 'أضافت الإدارة %s د.ع إلى محفظتك (تصحيح من الإدارة).' % amount
    else:
        title, body = 'خُصم مبلغ من محفظتك', 'خصمت الإدارة %s د.ع من محفظتك (تصحيح من الإدارة).' % amount
    user = entry.user
    transaction.on_commit(lambda: notify_push(user, title, body, data={'type': 'general'}))
