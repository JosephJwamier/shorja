"""التقرير الشهري: صفحة واحدة لكل شهر، تُنزَّل للمحاسب.

المبيعات، وما كسبته المنصة، ورسوم البوابة، والمال الداخل والخارج، وتمويل كي
كارد وتحصيلاته، والاستردادات، وقيود التصحيح. كل رقم من صفوف الخادم نفسها
التي تقرؤها التسوية اليومية (books.flows)، فلا يختلف الشهر عن مجموع أيامه.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, F, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from . import books
from .xlsx import workbook

ZERO = Decimal('0.00')
MONTHS_AR = ['كانون الثاني', 'شباط', 'آذار', 'نيسان', 'أيار', 'حزيران', 'تموز', 'آب',
             'أيلول', 'تشرين الأول', 'تشرين الثاني', 'كانون الأول']


def month_name(first):
    return f'{MONTHS_AR[first.month - 1]} {first.year}'


def parse_month(raw):
    """'2026-12' → date(2026, 12, 1); this month when missing or wrong."""
    try:
        year, month = (int(x) for x in (raw or '').split('-'))
        return date(year, month, 1)
    except (TypeError, ValueError):
        today = timezone.localdate()
        return today.replace(day=1)


def next_month(first):
    return (first.replace(day=28) + timedelta(days=4)).replace(day=1)


def bounds(first):
    start, _ = books.day_bounds(first)
    end, _ = books.day_bounds(next_month(first))
    return start, end


def report(first):
    from core.models import InstallmentCollection, Reservation, Transaction
    from core.services.analytics import SOLD_STATUSES
    from .models import WalletCorrection

    start, end = bounds(first)
    sales = Reservation.objects.filter(status__in=SOLD_STATUSES, completed_at__gte=start, completed_at__lt=end
                                       ).aggregate(n=Count('id'), total=Coalesce(Sum('total_price'), ZERO))
    moved = books.flows(start, end)
    earned = moved['earned']
    refunds = Transaction.objects.filter(
        transaction_type='refund', status='completed', created_at__gte=start, created_at__lt=end,
        reservation__isnull=False, reservation__buyer=F('user'))
    collections = InstallmentCollection.objects.filter(collected_at__gte=start, collected_at__lt=end)
    corrections = WalletCorrection.objects.filter(
        status=WalletCorrection.STATUS_APPLIED, decided_at__gte=start, decided_at__lt=end)

    def total(qs, field='amount'):
        return qs.aggregate(t=Coalesce(Sum(field), ZERO))['t']

    by_key = {r['key']: r for r in moved['in'] + moved['out']}
    sections = [
        ('المبيعات', [
            ('طلبات بيعت', sales['n'], None),
            ('قيمة المبيعات', None, sales['total']),
            ('استردادات للمشترين', refunds.count(), total(refunds)),
        ]),
        ('دخل المنصة', [
            ('عمولات المبيعات', None, earned['commission']),
            ('رسوم التقسيط', None, earned['installment_fee']),
            ('كوبونات دفعتها المنصة', None, -earned['coupons']),
            ('نقد شركات توصيل شطبته المنصة', None, -earned['courier_loss']),
            ('فرق عمولة السحب (ما خُصم من الناس ناقص ما أخذته كي كارد)', None, -earned['transfer_loss']),
            ('صافي دخل المنصة', None, earned['net']),
        ]),
        ('المال الداخل', [
            ('شحن بالبطاقة: ما دفعه الزبائن', by_key['topups']['count'],
             by_key['topups']['amount'] + moved['gateway_fee']),
            ('رسوم البوابة (تذهب للبوابة لا للمنصة)', None, moved['gateway_fee']),
            ('شحن بالبطاقة: الصافي في المحافظ', None, by_key['topups']['amount']),
            ('تمويل كي كارد', by_key['financing']['count'], by_key['financing']['amount']),
            ('أقساط حُصّلت لحساب المنصة', collections.count(), total(collections)),
            ('نقد سلّمته شركات التوصيل', by_key['courier_cash']['count'], by_key['courier_cash']['amount']),
        ]),
        ('المال الخارج', [
            ('سحوبات حُوِّلت', by_key['withdrawals']['count'], by_key['withdrawals']['amount']),
            ('عمولة كي كارد على السحوبات', by_key['withdrawal_fees']['count'], by_key['withdrawal_fees']['amount']),
            ('دفعات بطاقة أعادتها البوابة', moved['bank_only']['reversed_count'],
             moved['bank_only']['reversed_amount']),
        ]),
        ('قيود التصحيح', [
            ('إضافة إلى محافظ', corrections.filter(direction='credit').count(),
             total(corrections.filter(direction='credit'))),
            ('خصم من محافظ', corrections.filter(direction='debit').count(),
             total(corrections.filter(direction='debit'))),
        ]),
    ]
    return {'first': first, 'name': month_name(first), 'sections': sections,
            'net': moved['net'], 'start': start, 'end': end}


def export(data):
    rows = [['القسم', 'البند', 'العدد', 'المبلغ (د.ع)']]
    for title, lines in data['sections']:
        for label, count, amount in lines:
            rows.append([title, label, '' if count is None else count, '' if amount is None else amount])
    days = [['اليوم', 'الداخل', 'الخارج', 'الصافي']]
    day = data['first']
    today = timezone.localdate()
    while day < next_month(data['first']) and day <= today:
        start, end = books.day_bounds(day)
        moved = books.flows(start, end)
        days.append([day.isoformat(), moved['total_in'], moved['total_out'], moved['net']])
        day += timedelta(days=1)
    return workbook([('الشهر', rows), ('الأيام', days)])
