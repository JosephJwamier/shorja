"""عمولة كي كارد على السحب: يدفعها صاحب السحب من مبلغه.

السحب يُحوَّل إلى حساب كي كارد، وكي كارد تأخذ عمولة على كل تحويل. كانت المنصة
تدفعها من حسابها ولا أثر لها في الدفاتر. الآن (قرار المالك، 2026-12-10):
  تُحسب لحظة الطلب (quote) وتُثبَّت عليه (WithdrawalRequest.fee)، فتغييرها لا
  يمسّ طلباً أُرسل قبله. يُخصم المبلغ كاملاً من المحفظة، ويُحوَّل الصافي.
  تغيّرها الإدارة من صفحة «قائمة تحويل اليوم» (change): مبلغ ثابت، أو نسبة، أو
  الاثنان معاً.

وما أخذته كي كارد فعلاً يُكتب حين يُعلَّم السحب محوَّلاً. إن اختلف عمّا خُصم من
الناس فالفرق على حساب المنصة أو له (settle)، ويظهر في اليوم والشهر: هكذا يُعرف أن
كي كارد غيّرت عمولتها قبل أن يتراكم.

الدفاتر (core/money/books): المحفظة تنقص المبلغ كاملاً، والبنك يخرج منه الصافي وما
أخذته كي كارد، والفرق بينهما على المنصة، فيبقى المجموع واحداً.
"""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction
from django.db.models import F

from .models import WithdrawalFee

ZERO = Decimal('0.00')


class FeeRefused(Exception):
    pass


def _fee(amount, fixed, percent):
    return (fixed + Decimal(amount) * percent / 100).quantize(Decimal('1'), ROUND_HALF_UP)


def quote(amount):
    """What a withdrawal of `amount` asked for now pays, in whole dinars."""
    rates = WithdrawalFee.current()
    return _fee(amount, rates.fixed, rates.percent)


def _number(raw, what, comma=''):
    """`comma`: what one in it means. Nothing in an amount (1,000); the decimal
    point in a percent, where «0,5» read as 5 would be ten times the fee."""
    try:
        text = str(raw or '').strip().replace('٬', '').replace('٫', '.').replace(',', comma)
        value = Decimal(text or '0')
    except (InvalidOperation, ValueError):
        raise FeeRefused(f'اكتب {what} رقماً.')
    if not value.is_finite() or value < 0:
        raise FeeRefused(f'{what} لا يكون أقل من صفر.')
    return value


def change(fixed, percent):
    """Sets the fee for the requests that come after. Returns the rates."""
    fixed, percent = _number(fixed, 'المبلغ الثابت'), _number(percent, 'النسبة', comma='.')
    if percent != percent.quantize(Decimal('0.001')) or fixed != fixed.quantize(Decimal('0.01')):
        raise FeeRefused('النسبة بثلاث مراتب عشرية كحد أقصى، والمبلغ بمرتبتين.')
    least = Decimal(settings.WITHDRAWAL_MIN)
    if percent >= 100 or _fee(least, fixed, percent) >= least:
        raise FeeRefused('بهذه العمولة لا يبقى شيء من أقل سحب (%s د.ع). راجع الرقمين.' % '{:,.0f}'.format(least))
    with transaction.atomic():
        rates = WithdrawalFee.objects.select_for_update().get(pk=WithdrawalFee.current().pk)
        rates.fixed, rates.percent = fixed, percent
        rates.save()
    return rates


def taken_from(raw, *, charged, sent):
    """What staff wrote that Qi Card took for `sent` dinars, as a number. None
    (nobody asked them) is what was charged."""
    if raw is None:
        return charged
    if not str(raw).strip():
        raise FeeRefused('اكتب ما أخذته كي كارد عمولةً، أو 0 إن لم تأخذ شيئاً.')
    taken = _number(raw, 'ما أخذته كي كارد')
    if taken != taken.quantize(Decimal('0.01')):
        raise FeeRefused('ما أخذته كي كارد بمرتبتين عشريتين كحد أقصى.')
    if taken >= sent:
        raise FeeRefused('العمولة (%s د.ع) ليست أقل من المبلغ المحوَّل نفسه. راجع الرقم.' % '{:,.0f}'.format(taken))
    return taken


def settle(charged, taken):
    """Qi Card took more than people were charged: the platform's loss. Less:
    its gain. Call inside transaction.atomic()."""
    from core.models import Transaction, Wallet, get_or_create_wallet
    from core.services.commission import platform_account

    over = taken - charged
    if over == 0:
        return
    platform = platform_account()
    Transaction.objects.create(
        user=platform, transaction_type='transfer_loss' if over > 0 else 'transfer_gain',
        amount=abs(over), status='completed')
    # May go below zero, as for the coupons it grants.
    Wallet.objects.filter(pk=get_or_create_wallet(platform).pk).update(balance=F('balance') - over)
