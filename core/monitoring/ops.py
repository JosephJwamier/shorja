"""هل يتعطّل عمل أحد؟

لا «كم ينتظر» فقط — هذا في الشارات الجانبية أصلاً — بل **ما تأخّر**: نزاعٌ
عمره يومان يعني أن مال أحدٍ محجوز يومين، وسحبٌ معلّق يوماً يعني تاجراً
ينتظر ماله. كل بند يذكر عدد المتأخّر، وعمر أقدمه، ورابطه في اللوحة.

الحدود بالساعات قابلة للتغيير من الإعدادات (MONITOR_SLA_HOURS) بلا كود.
"""
from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

# الحدود التي اتُّفق عليها في تقرير تطوير لوحة الإدارة (2026-12-08). هي
# نفسها ما يرتّب صندوق «ما ينتظرك» (core/inbox) وما ينبّه عليه تيليغرام:
# رقم واحد لكل طابور، لا رقمان يختلفان.
DEFAULT_SLA_HOURS = {
    'disputes': 48,
    'withdrawals': 24,
    # إيداعٌ معلّق يعني مالاً دفعه أحدٌ ولم يظهر في محفظته بعد.
    'deposits': 1,
    'installments': 48,
    'reports': 24,
    'deliveries_pickup': 24,
    'deliveries_transit': 72,
    # طلب مع شركة أوقفتها الإدارة: لا تراه ولا تستطيع إكماله حتى يُنقل.
    'deliveries_stranded': 1,
    # مهلة السماح بعد وعد البائع (ABROAD_LATE_GRACE_DAYS × 24). الوقت هنا
    # يُقاس من abroad_due_at لا من الدفع: لكل طلب من الخارج مدّته.
    'abroad_late': 7 * 24,
    # المال (core/money): قيد تصحيح فوق حدّ الموظف ينتظر المدير، وفرق
    # مطابقة مع البنك لم يُفسَّر بعد.
    'corrections': 24,
    'reconciliation': 24,
    # حسابات شركات التوصيل (core/money/couriers.py): حركة تنتظر من يقرّرها،
    # واعتراض شركة على حركة، ونقد جمعته ولم تسلّمه منذ ثلاثة أيام.
    'courier_entries': 24,
    'courier_disputes': 24,
    'courier_cash': 72,
}

# (المفتاح، العنوان، النموذج، المرشّح، حقل الوقت، اسم الرابط، استعلام الرابط)
CHECKS = [
    ('disputes', 'نزاعات بلا قرار', 'Dispute',
     {'status__in': ('open', 'investigating')}, 'created_at',
     'admin:core_dispute_changelist', ''),
    ('withdrawals', 'طلبات سحب معلّقة', 'WithdrawalRequest',
     {'status': 'pending'}, 'created_at',
     'admin:core_withdrawalrequest_changelist', '?status__exact=pending'),
    ('deposits', 'طلبات إيداع معلّقة', 'DepositRequest',
     {'status': 'pending'}, 'created_at',
     'admin:core_depositrequest_changelist', '?status__exact=pending'),
    ('installments', 'طلبات تقسيط بلا اتصال', 'InstallmentPlan',
     {'state': 'requested'}, 'created_at',
     'admin:core_installmentplan_changelist', '?state__exact=requested'),
    ('reports', 'بلاغات بلا مراجعة', 'Report',
     {'status__in': ('pending', 'reviewing')}, 'created_at',
     'admin:core_report_changelist', ''),
    ('deliveries_pickup', 'توصيل لم يُستلم من البائع', 'DeliveryOrder',
     {'status': 'assigned'}, 'assigned_at',
     'admin:core_deliveryorder_changelist', '?status__exact=assigned'),
    ('deliveries_transit', 'توصيل عالق في الطريق', 'DeliveryOrder',
     {'status': 'picked_up'}, 'picked_up_at',
     'admin:core_deliveryorder_changelist', '?status__exact=picked_up'),
    ('deliveries_stranded', 'توصيل مع شركة موقوفة', 'DeliveryOrder',
     {'status__in': ('assigned', 'picked_up'), 'company__is_active': False}, 'assigned_at',
     'admin-dispatch', ''),
    # «ينتظر» = كل طلب من الخارج لم يصل العراق بعد، و«متأخّر» = ما تجاوز
    # وعد بائعه بمهلة السماح، أي صار مشتريه يستطيع الاسترداد.
    ('abroad_late', 'طلبات من الخارج تجاوزت موعدها', 'Reservation',
     {'status': 'completed', 'ships_from_abroad': True, 'abroad_arrived_at__isnull': True},
     'abroad_due_at',
     'admin:core_reservation_changelist', '?ships_from_abroad__exact=1&status__exact=completed'),
    ('corrections', 'قيود تصحيح تنتظر المدير', 'WalletCorrection',
     {'status': 'pending'}, 'created_at', 'admin-money-corrections', ''),
    ('reconciliation', 'فروق مع البنك بلا تفسير', 'MoneySnapshot',
     {'open_difference': True}, 'taken_at', 'admin-money-day', ''),
    ('courier_entries', 'حركات حساب توصيل تنتظر قراراً', 'CashSettlement',
     {'status': 'pending'}, 'created_at', 'admin-money-couriers', ''),
    ('courier_disputes', 'اعتراضات شركات التوصيل', 'CashSettlement',
     {'company_ack': 'disputed'}, 'company_ack_at', 'admin-money-couriers', ''),
    ('courier_cash', 'شركات توصيل لم تسلّم نقدها', 'DeliveryCompany',
     {'cash_since__isnull': False}, 'cash_since', 'admin-money-couriers', ''),
]


def sla_hours(key):
    overrides = getattr(settings, 'MONITOR_SLA_HOURS', {}) or {}
    if key == 'abroad_late' and key not in overrides:
        # يتبع مهلة السماح نفسها التي يفتح بعدها الاسترداد، لا رقماً ثانياً.
        return getattr(settings, 'ABROAD_LATE_GRACE_DAYS', 7) * 24
    return overrides.get(key, DEFAULT_SLA_HOURS[key])


def _link(name, query):
    try:
        return reverse(name) + query
    except NoReverseMatch:
        return ''


def overdue_items(now=None):
    """كل بند: {'key','title','waiting','overdue','oldest_hours','sla_hours','link'}."""
    now = now or timezone.now()
    rows = []
    for key, title, model_name, filters, time_field, url_name, query in CHECKS:
        model = apps.get_model('core', model_name)
        hours = sla_hours(key)
        waiting_qs = model.objects.filter(**filters)
        try:
            waiting = waiting_qs.count()
            cutoff = now - timedelta(hours=hours)
            overdue = waiting_qs.filter(**{f'{time_field}__lt': cutoff}).count()
            oldest = waiting_qs.order_by(time_field).values_list(time_field, flat=True).first()
        except Exception:
            continue  # جدول لم يُرحَّل بعد: لا يُسقط الصفحة
        rows.append({
            'key': key,
            'title': title,
            'waiting': waiting,
            'overdue': overdue,
            # max(0, …): موعد طلبٍ من الخارج قد يكون في المستقبل بعد.
            'oldest_hours': max(0, round((now - oldest).total_seconds() / 3600)) if oldest else 0,
            'sla_hours': hours,
            'link': _link(url_name, query),
        })
    return rows


def wallet_anomalies():
    from ..services.analytics import _wallet_anomaly_count
    try:
        return _wallet_anomaly_count()
    except Exception:
        return 0


def ops_summary():
    rows = overdue_items()
    return {
        'items': rows,
        'overdue_total': sum(r['overdue'] for r in rows),
        'wallet_anomalies': wallet_anomalies(),
    }
