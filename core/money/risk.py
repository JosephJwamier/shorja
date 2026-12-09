"""تنبيه «شحن ثم سحب»: ما يجب أن يراه من يراجع السحب قبل أن يوافق.

منذ 2026-12-08 صار المال المشحون بالبطاقة قابلاً للسحب
(CARD_TOPUPS_WITHDRAWABLE). هذا يفتح باباً معروفاً: بطاقة مسروقة تُشحن بها
محفظة، ثم يُسحب المال إلى حساب آخر. الحارس الوحيد هو الموظف، فيرى الخطر
أمامه. التنبيه لا يمنع السحب، بل يطلب سبباً مكتوباً للموافقة (risk_note).
وإن ظهرت حالات فعلية، فإعادة CARD_TOPUPS_WITHDRAWABLE إلى 0 تعيد القفل القديم.
"""
import re
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

WINDOW = timedelta(days=7)
_DIACRITICS = re.compile('[ً-ْـ]')  # tashkeel and tatweel
_FOLD = str.maketrans({'أ': 'ا', 'إ': 'ا', 'آ': 'ا', 'ٱ': 'ا', 'ة': 'ه', 'ى': 'ي', 'ؤ': 'و', 'ئ': 'ي'})


def _words(text):
    """«عبدُالله  أحمد» → {'عبدالله', 'احمد'}: one spelling for what people type many ways."""
    text = _DIACRITICS.sub('', (text or '').lower()).translate(_FOLD)
    text = re.sub(r'\bعبد\s+', 'عبد', text)
    return {w for w in re.split(r'[^\w]+', text) if len(w) > 1}


def names_differ(user, holder_name):
    """The receiving account's holder shares no word with the person's name.
    Silent when either name is missing: nothing to compare is not a mismatch."""
    mine = _words(f'{user.first_name} {user.last_name}')
    theirs = _words(holder_name)
    return bool(mine and theirs and not mine & theirs)


def topups_in_window(user, now):
    from core.models import DepositRequest

    return DepositRequest.objects.filter(
        user=user, status='completed', completed_at__gte=now - WINDOW,
    ).aggregate(t=Coalesce(Sum('amount'), Decimal('0.00')))['t']


def bought_in_window(user, now):
    from core.models import Transaction

    return Transaction.objects.filter(
        user=user, transaction_type='purchase', status='completed', created_at__gte=now - WINDOW,
    ).exists()


def flags(withdrawal, now=None):
    """The warnings for this request, in Arabic; an empty list when none."""
    now = now or timezone.now()
    user = withdrawal.user
    found = []
    topped = topups_in_window(user, now)
    if topped * 2 > withdrawal.amount and not bought_in_window(user, now):
        found.append('شحن بالبطاقة %s د.ع خلال آخر %d أيام، أي أكثر من نصف المبلغ، ولم يشترِ شيئاً'
                     % ('{:,.0f}'.format(min(topped, withdrawal.amount)), WINDOW.days))
    age = now - user.date_joined
    if age < WINDOW:
        days = age.days
        found.append('عمر الحساب أقل من أسبوع (%s)' % ('أقل من يوم' if days == 0 else
                                                     'يوم واحد' if days == 1 else 'يومان' if days == 2
                                                     else '%d أيام' % days))
    if names_differ(user, withdrawal.holder_name):
        found.append('اسم صاحب الحساب المستلم «%s» لا يطابق اسم المستخدم «%s»'
                     % (withdrawal.holder_name, f'{user.first_name} {user.last_name}'.strip()))
    return found


def card_money_locked():
    """True when the old lock is back on: card money cannot be withdrawn at all."""
    return not settings.CARD_TOPUPS_WITHDRAWABLE
