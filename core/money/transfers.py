"""«قائمة تحويل اليوم»: السحوبات تُحوَّل من البنك دفعةً واحدة.

1. الموظف يختار من السحوبات المعلّقة ما سيحوّله اليوم، ويكتب سبب موافقته
   على كل طلب عليه تنبيه «شحن ثم سحب». تدخل القائمة المفتوحة (واحدة فقط).
2. ينزّل القائمة ملفّ Excel للبنك: الاسم ورقم الحساب والمبلغ والمجموع. المبلغ هو
   الصافي: عمولة كي كارد خُصمت من صاحبه (core/money/withdraw_fees.py).
3. بعد أن يحوّل البنك، يكتب ما أخذته كي كارد عن القائمة كلها، ويعلّم الكل «حُوِّل»
   برقم العملية، فيُعتمد كل طلب بالخدمة
   نفسها التي تعتمده وحده (services/withdrawals.approve_withdrawal): يُخصم من
   المحفظة، ويصل صاحبه إشعار، ويُحذف رقم الحساب.

ما دام الطلب في قائمة مفتوحة فهو عند البنك: لا يلغيه صاحبه، ولا يُقبل أو
يُرفض وحده (WithdrawalInBatch). من يريد استثناءه يخرجه من القائمة أولاً.
"""
from django.db import transaction
from django.utils import timezone

from core.services.withdrawals import (
    WithdrawalReviewError, _lock_pending, approve_withdrawal, needs_second_person,
)

from . import risk, withdraw_fees
from .models import TransferBatch
from .xlsx import workbook


class BatchRefused(Exception):
    pass


def open_batch():
    return TransferBatch.objects.filter(status=TransferBatch.STATUS_OPEN).first()


def blockers(withdrawal, payer):
    """Why this row cannot be paid by `payer` now, in Arabic; [] when it can."""
    found = []
    if not withdrawal.user.is_active:
        found.append('حساب صاحبه موقوف: أخرجه من القائمة ولا تحوّله')
    if needs_second_person(withdrawal, payer):
        found.append('مبلغ كبير يحتاج شخصين: يعلّم القائمة محوَّلةً زميلٌ غير من وافق عليه أولاً')
    if not withdrawal.account_number:
        found.append('لا رقم حساب عليه')
    return found


def add(user, picks):
    """`picks`: [(withdrawal, note)]. Every pick is checked before any is added:
    a list half-built from a refused form is worse than none."""
    if not picks:
        raise BatchRefused('اختر طلباً واحداً على الأقل.')
    now = timezone.now()
    with transaction.atomic():
        batch = TransferBatch.objects.select_for_update().filter(status=TransferBatch.STATUS_OPEN).first()
        if batch is None:
            batch = TransferBatch.objects.create(created_by=user)
        locked = []
        for withdrawal, note in picks:
            try:
                current = _lock_pending(withdrawal)
            except WithdrawalReviewError as e:
                raise BatchRefused('سحب #%d: %s' % (withdrawal.pk, e)) from e
            note = (note or '').strip()
            if risk.flags(current, now) and not note:
                raise BatchRefused('سحب #%d عليه تنبيه «شحن ثم سحب»: اكتب سبب موافقتك عليه.' % current.pk)
            locked.append((current, note))
        for current, note in locked:
            current.batch = batch
            if note:
                current.risk_note = note
            fields = ['batch', 'risk_note']
            if current.first_approved_by_id is None:
                current.first_approved_by, current.first_approved_at = user, now
                fields += ['first_approved_by', 'first_approved_at']
            current.save(update_fields=fields)
    return batch


def remove(withdrawal):
    """Back to the pending queue; the approval given to it stays on record."""
    with transaction.atomic():
        current = type(withdrawal).objects.select_for_update().get(pk=withdrawal.pk)
        if current.status != 'pending' or not current.batch_id or current.batch.status != TransferBatch.STATUS_OPEN:
            raise BatchRefused('الطلب ليس في قائمة مفتوحة.')
        current.batch = None
        current.save(update_fields=['batch'])
    return current


def cancel(batch):
    with transaction.atomic():
        batch = TransferBatch.objects.select_for_update().get(pk=batch.pk)
        if batch.status != TransferBatch.STATUS_OPEN:
            raise BatchRefused('القائمة ليست مفتوحة.')
        batch.withdrawals.filter(status='pending').update(batch=None)
        batch.status = TransferBatch.STATUS_CANCELLED
        batch.save(update_fields=['status'])
    return batch


def charged(lines):
    """Qi Card's fees taken from the owners of these withdrawals."""
    return sum((w.fee for w in lines), withdraw_fees.ZERO)


def sent(lines):
    """What the bank is asked to send for them."""
    return sum((w.net for w in lines), withdraw_fees.ZERO)


def pay(batch, user, bank_reference, bank_fee=None):
    """The bank sent them all: approve each one, or none if any cannot be.
    `bank_fee`: what Qi Card took for the whole list."""
    bank_reference = (bank_reference or '').strip()
    if not bank_reference:
        raise BatchRefused('رقم عملية البنك إلزامي.')
    with transaction.atomic():
        batch = TransferBatch.objects.select_for_update().get(pk=batch.pk)
        if batch.status != TransferBatch.STATUS_OPEN:
            raise BatchRefused('القائمة ليست مفتوحة.')
        rows = list(batch.withdrawals.filter(status='pending').select_related('user'))
        if not rows:
            raise BatchRefused('القائمة فارغة.')
        for w in rows:
            problems = blockers(w, user)
            if problems:
                raise BatchRefused('سحب #%d: %s' % (w.pk, '، '.join(problems)))
        try:
            taken = withdraw_fees.taken_from(bank_fee, charged=charged(rows), sent=sent(rows))
        except withdraw_fees.FeeRefused as e:
            raise BatchRefused(str(e)) from e
        note = 'قائمة تحويل #%d · رقم عملية البنك %s' % (batch.pk, bank_reference)
        for w in rows:
            try:
                approve_withdrawal(w, reviewed_by=user, admin_notes=note, batch=batch)
            except WithdrawalReviewError as e:
                raise BatchRefused('سحب #%d: %s' % (w.pk, e)) from e
        withdraw_fees.settle(charged(rows), taken)
        batch.status, batch.bank_fee = TransferBatch.STATUS_PAID, taken
        batch.paid_by, batch.paid_at, batch.bank_reference = user, timezone.now(), bank_reference
        batch.save(update_fields=['status', 'paid_by', 'paid_at', 'bank_reference', 'bank_fee'])
    return batch


def rows(batch):
    return list(batch.withdrawals.filter(status='pending').select_related('user', 'first_approved_by')
                .order_by('created_at'))


def export(batch):
    """The bank's file: who, which account, how much, and the total."""
    lines = rows(batch)
    sheet = [['#', 'اسم صاحب الحساب', 'رقم الحساب أو البطاقة', 'المبلغ (د.ع)', 'مرجعنا']]
    for n, w in enumerate(lines, start=1):
        sheet.append([n, w.holder_name or '', w.account_number or '', w.net, 'سحب %d' % w.pk])
    sheet.append(['', 'المجموع', '', sent(lines), 'قائمة %d' % batch.pk])
    return workbook([('قائمة التحويل', sheet)])
