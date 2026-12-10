"""ما الذي ينتظر قراراً، ومن يراه، ومتى يتأخّر.

الطوابير ومرشّحاتها ومُهَلها من core/monitoring/ops.py (CHECKS وsla_hours)،
وهذا الملف يضيف ما تحتاجه صفحةٌ يعمل منها إنسان: سطراً يقول ما الأمر، ورابط
شاشة القرار، ومن أخذه.

نوعان من الطوابير:
- طوابير قرار (نزاع، سحب، شحن، تقسيط، بلاغ): كل صفٍّ فيها عملٌ لأحد، فتظهر
  كلها من لحظة وصولها، والمتأخّر منها بالأحمر.
- طوابير مراقبة (توصيل لم يُستلم، توصيل في الطريق، طلب من الخارج لم يصل):
  صفوفها تسير وحدها في العادة، فلا تظهر إلا حين تتجاوز مُهلتها. لو ظهر كل
  طلب توصيل يمشي على ما يرام لغرق ما يحتاج قراراً بينها.
"""
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.apps import apps
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from core.admin_nav import can_open
from core.monitoring import ops

COUNTS_CACHE_KEY = 'admin_inbox_counts_v1'
COUNTS_TTL = 30
STRIP_CACHE_KEY = 'admin_inbox_strip_v1'
STRIP_TTL = 60
ROWS_PER_QUEUE = 50


def claim_hours():
    return getattr(settings, 'INBOX_CLAIM_HOURS', 2)


def _money(amount):
    return '{:,.0f} د.ع'.format(amount or 0)


def _report_target(report):
    if report.reported_item_id:
        return f'المنتج «{report.reported_item.title}»'
    if report.reported_store_id:
        return f'المتجر «{report.reported_store.name}»'
    if report.reported_reel_id:
        return f'الريل رقم {report.reported_reel_id}'
    return f'المستخدم {report.reported_user}'


def _company(order):
    return order.company.name if order.company_id else 'شركة التوصيل'


@dataclass(frozen=True)
class Shape:
    """ما يضيفه الصندوق على بند من ops.CHECKS."""
    describe: object          # الصف ← سطرٌ يقول ما الأمر
    related: tuple = ()       # select_related لما يقرؤه `describe`
    watch: bool = False       # طابور مراقبة: يظهر المتأخّر وحده
    icon: str = 'inbox'
    person: object = None     # الصف ← صاحبه، لرابط صفحته (core/people)
    link: object = None       # الصف ← شاشة قراره، حين لا تكون صفحة الجدول
    visible: object = None    # المستخدم ← هل يرى الطابور، حين لا تكفي صلاحية الجدول


SHAPES = {
    'disputes': Shape(
        lambda d: f'«{d.title}» — رفعه {d.complainant} على {d.defendant}',
        ('complainant', 'defendant'), icon='balance', person=lambda d: d.complainant),
    'withdrawals': Shape(
        lambda w: f'سحب {_money(w.amount)} — {w.user}', ('user',), icon='payments', person=lambda w: w.user),
    'deposits': Shape(
        lambda d: f'شحن محفظة {_money(d.amount)} — {d.user}', ('user',), icon='add_card', person=lambda d: d.user),
    'installments': Shape(
        lambda p: f'تقسيط {_money(p.principal)} على {p.months} أشهر — {p.buyer}',
        ('buyer',), icon='credit_card', person=lambda p: p.buyer),
    'reports': Shape(
        lambda r: f'بلاغ «{r.get_reason_display()}» على {_report_target(r)}',
        ('reported_item', 'reported_store', 'reported_user'), icon='flag', person=lambda r: r.reported_user),
    'deliveries_pickup': Shape(
        lambda o: f'{o.item_summary}: لم تستلمه {_company(o)} من {o.from_name}',
        ('company', 'reservation__buyer'), watch=True, icon='package_2', person=lambda o: o.reservation.buyer),
    'deliveries_transit': Shape(
        lambda o: f'{o.item_summary}: عند {_company(o)} في الطريق إلى {o.to_name}',
        ('company', 'reservation__buyer'), watch=True, icon='local_shipping',
        person=lambda o: o.reservation.buyer),
    'deliveries_stranded': Shape(
        lambda o: f'{o.item_summary}: عند {_company(o)} وهي موقوفة. انقله إلى شركة أخرى',
        ('company',), icon='alt_route', link=lambda o: reverse('admin-dispatch') + f'?ids={o.pk}#move',
        visible=lambda user: user.is_active and user.has_perm('core.change_deliveryorder')),
    'abroad_late': Shape(
        lambda r: f'«{r.item.title}» لم يصل من الخارج — المشتري {r.buyer}',
        ('item', 'buyer'), watch=True, icon='flight_land', person=lambda r: r.buyer),
    # Only the owner of the platform decides a correction above the limit.
    'corrections': Shape(
        lambda c: f'قيد تصحيح: {c.get_direction_display()} {_money(c.amount)} — {c.user} · كتبه {c.created_by}',
        ('user', 'created_by'), icon='edit_note', person=lambda c: c.user,
        link=lambda c: reverse('admin-money-corrections') + f'#c{c.pk}',
        visible=lambda user: user.is_active and user.is_superuser),
    'reconciliation': Shape(
        lambda s: f'فرق {_money(s.difference)} بين البنك والدفاتر يوم {s.day:%Y-%m-%d}',
        icon='account_balance',
        link=lambda s: reverse('admin-money-day') + f'?day={s.day:%Y-%m-%d}'),
    # The delivery companies' accounts (core/money/couriers.py): finance's.
    'courier_entries': Shape(
        lambda e: f'{e.get_kind_display()} {_money(e.amount)} — {e.company}، سجّلها {e.settled_by}',
        ('company', 'settled_by'), icon='local_shipping', link=lambda e: _courier_page(e),
        visible=lambda user: user.is_active and user.has_perm('core.add_cashsettlement')),
    'courier_disputes': Shape(
        lambda e: f'{e.company} تعترض على {e.get_kind_display()} {_money(e.amount)}: {e.company_note}',
        ('company',), icon='report', link=lambda e: _courier_page(e),
        visible=lambda user: user.is_active and user.has_perm('core.add_cashsettlement')),
    'courier_cash': Shape(
        lambda c: f'{c.name}: عليها {_money(c.outstanding_cash_liability())} نقداً لم تسلّمه',
        watch=True, icon='payments',
        link=lambda c: reverse('admin-money-courier', args=[c.pk]),
        visible=lambda user: user.is_active and user.has_perm('core.view_cashsettlement')),
}


def _courier_page(entry):
    return reverse('admin-money-courier', args=[entry.company_id]) + '#entries'


@dataclass(frozen=True)
class Queue:
    key: str
    title: str
    model: str        # 'dispute'
    filters: dict
    time_field: str
    list_link: str    # كل صفوف هذا الطابور في جدوله
    shape: Shape

    @property
    def model_class(self):
        return apps.get_model('core', self.model)

    def sla(self):
        return timedelta(hours=ops.sla_hours(self.key))

    def waiting(self, now):
        qs = self.model_class.objects.filter(**self.filters)
        if self.shape.watch:
            qs = qs.filter(**{f'{self.time_field}__lt': now - self.sla()})
        return qs

    def visible_to(self, user):
        if self.shape.visible is not None:
            return bool(self.shape.visible(user))
        return can_open(user, f'core.{self.model}')

    def link_for(self, obj):
        if self.shape.link is not None:
            return self.shape.link(obj)
        return reverse(f'admin:core_{self.model}_change', args=[obj.pk])


def queues():
    found = []
    for key, title, model_name, filters, time_field, url_name, query in ops.CHECKS:
        found.append(Queue(key, title, model_name.lower(), filters, time_field,
                           ops._link(url_name, query), SHAPES[key]))
    return found


def queue_for_model(model):
    """Every queue whose rows come from this table (two read DeliveryOrder)."""
    return [q for q in queues() if q.model == model]


# ---------------------------------------------------------------- counting

def counts(now=None):
    """{queue key: rows waiting}. Cached briefly: the sidebar asks on every
    admin page, and eight COUNTs a page is more than a badge is worth."""
    cached = cache.get(COUNTS_CACHE_KEY)
    if cached is not None:
        return cached
    now = now or timezone.now()
    result = {}
    for queue in queues():
        try:
            result[queue.key] = queue.waiting(now).count()
        except Exception:
            continue  # a table not migrated yet must not break every page
    cache.set(COUNTS_CACHE_KEY, result, COUNTS_TTL)
    return result


def total_for(user):
    known = counts()
    return sum(known.get(q.key, 0) for q in queues() if q.visible_to(user))


def sidebar_badge(request):
    """The number beside «كل ما ينتظرك»: what this staff member's roles can act on."""
    try:
        total = total_for(request.user)
    except Exception:
        return ''
    return str(total) if total else ''


# ---------------------------------------------------------------- rows

def _count_ar(n, one, two, few, many):
    """Arabic counting: ساعة، ساعتين، 3–10 ساعات، 11 فما فوق ساعة."""
    if n == 1:
        return one
    if n == 2:
        return two
    return f'{n} {few}' if 3 <= n <= 10 else f'{n} {many}'


def _left(due, now):
    """«متأخّر 5 ساعات» / «يبقى ساعتين» — hours, or days from two days on."""
    hours = abs((due - now).total_seconds()) / 3600
    if hours >= 48:
        amount = _count_ar(round(hours / 24), 'يوم', 'يومين', 'أيام', 'يوماً')
    else:
        amount = _count_ar(max(1, round(hours)), 'ساعة', 'ساعتين', 'ساعات', 'ساعة')
    return f'متأخّر {amount}' if due <= now else f'يبقى {amount}'


def rows_for(user, now=None):
    """Every row this user may act on, the overdue first, then by deadline.

    Each row: key, queue, queue_title, icon, summary, since, due, overdue,
    left, link (its decision screen), person_link (whose it is, or ''),
    claim (or None), mine."""
    from .models import InboxClaim

    now = now or timezone.now()
    claims = {c.key: c for c in InboxClaim.objects.filter(expires_at__gt=now).select_related('claimed_by')}
    opens_people = can_open(user, 'core.user')
    rows = []
    for queue in queues():
        if not queue.visible_to(user):
            continue
        sla = queue.sla()
        try:
            found = list(queue.waiting(now).select_related(*queue.shape.related)
                         .order_by(queue.time_field)[:ROWS_PER_QUEUE])
        except Exception:
            continue
        for obj in found:
            since = getattr(obj, queue.time_field)
            due = since + sla if since else None
            key = f'{queue.model}:{obj.pk}'
            claim = claims.get(key)
            person = queue.shape.person(obj) if (opens_people and queue.shape.person) else None
            rows.append({
                'key': key,
                'queue': queue.key,
                'queue_title': queue.title,
                'icon': queue.shape.icon,
                'summary': queue.shape.describe(obj),
                'since': since,
                'due': due,
                'overdue': bool(due and due <= now),
                'left': _left(due, now) if due else '',
                'link': queue.link_for(obj),
                'person_link': reverse('admin-person', args=[person.pk]) if person else '',
                'claim': claim,
                'mine': bool(claim and claim.claimed_by_id == user.pk),
            })
    far = now + timedelta(days=3650)
    rows.sort(key=lambda r: (not r['overdue'], r['due'] or far))
    return rows


def summary_for(user, rows):
    """One line per queue the user sees: how many wait, how many are late,
    and the link to the whole list (the page shows the oldest 50 per queue)."""
    known = counts()
    out = []
    for queue in queues():
        if not queue.visible_to(user):
            continue
        late = sum(1 for r in rows if r['queue'] == queue.key and r['overdue'])
        out.append({
            'key': queue.key, 'title': queue.title, 'icon': queue.shape.icon,
            'waiting': known.get(queue.key, 0), 'overdue': late,
            'sla_hours': ops.sla_hours(queue.key), 'link': queue.list_link,
        })
    return out


# ---------------------------------------------------------------- «خذها»

class ClaimRefused(Exception):
    pass


def parse_key(key):
    """'withdrawalrequest:12' → (Queue's model, 12), or ValueError."""
    model, _, pk = (key or '').partition(':')
    if not queue_for_model(model) or not pk.isdigit():
        raise ValueError(key)
    return model, int(pk)


def take(user, key, now=None):
    """Claims the row for `claim_hours()`. Taking back one's own claim renews
    it; one held by someone else is refused until it runs out."""
    from .models import InboxClaim

    now = now or timezone.now()
    until = now + timedelta(hours=claim_hours())
    with transaction.atomic():
        claim, created = InboxClaim.objects.select_for_update().get_or_create(
            key=key, defaults={'claimed_by': user, 'claimed_at': now, 'expires_at': until})
        if not created:
            if claim.expires_at > now and claim.claimed_by_id != user.pk:
                local = timezone.localtime(claim.expires_at)
                raise ClaimRefused(f'أخذها {claim.claimed_by} حتى {local:%H:%M}.')
            claim.claimed_by, claim.claimed_at, claim.expires_at = user, now, until
            claim.save(update_fields=['claimed_by', 'claimed_at', 'expires_at'])
    # Claims that ran out a day ago are history nobody reads.
    InboxClaim.objects.filter(expires_at__lt=now - timedelta(days=1)).delete()
    return claim


def release(user, key):
    """The holder lets go; the superuser may free anyone's."""
    from .models import InboxClaim

    claims = InboxClaim.objects.filter(key=key)
    if not user.is_superuser:
        claims = claims.filter(claimed_by=user)
    return claims.delete()[0] > 0


# ---------------------------------------------------------------- the strip

def _today_start(now):
    return timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)


def _held_money():
    """Paid in the app and not yet in a seller's wallet: open orders, the
    wholesale deals waiting for the warranty, and auction deposits. The same
    figure the daily reconciliation counts (core/money/books.escrow_parts)."""
    from core.money.books import escrow_parts

    return escrow_parts()['total']


def _compute_strip(now):
    from django.db.models import Count, Sum
    from django.db.models.functions import Coalesce

    from core.models import Reservation, WithdrawalRequest
    from core.services.analytics import SOLD_STATUSES

    today = Reservation.objects.filter(
        status__in=SOLD_STATUSES, completed_at__gte=_today_start(now),
    ).aggregate(orders=Count('id'), sales=Coalesce(Sum('total_price'), Decimal('0')))
    payouts = WithdrawalRequest.objects.filter(status='pending').aggregate(
        count=Count('id'), total=Coalesce(Sum('amount'), Decimal('0')))
    return {
        'orders_today': today['orders'],
        'sales_today': today['sales'],
        'held': _held_money(),
        'payouts_count': payouts['count'],
        'payouts_total': payouts['total'],
    }


def strip_for(user, now=None):
    """The four numbers above the list. Orders and sales for whoever reads
    orders; the money held and owed to sellers for whoever reads withdrawals."""
    shows_orders = can_open(user, 'core.reservation')
    shows_money = can_open(user, 'core.withdrawalrequest')
    if not (shows_orders or shows_money):
        return None
    data = cache.get(STRIP_CACHE_KEY)
    if data is None:
        try:
            data = _compute_strip(now or timezone.now())
        except Exception:
            return None
        cache.set(STRIP_CACHE_KEY, data, STRIP_TTL)
    return {**data, 'shows_orders': shows_orders, 'shows_money': shows_money}


# ---------------------------------------------------------------- the rest of the home page

def health_problems(user):
    """What the monitor flagged on its last tick, for whoever may open the
    monitoring page. Read from the cache monitor_tick fills each minute, so
    the home page never waits on a slow check; no entry at all means the
    worker has not ticked lately, which is itself the problem to show."""
    from core.monitoring import tasks
    from core.monitoring.views import can_view

    if not can_view(user):
        return None
    last = cache.get(tasks.LAST_PROBLEMS_KEY)
    if last is None:
        problems = [{'status': 'fail', 'title': 'المراقِب لم يعمل منذ دقائق', 'value': '',
                     'detail': 'العامل (Celery) متوقف أو مشغول؛ افتح صفحة المراقبة.'}]
    else:
        problems = list(last)
    # One COUNT, and the worst thing the panel can show: money that does not add up.
    anomalies = ops.wallet_anomalies()
    if anomalies:
        problems.insert(0, {'status': 'fail', 'title': 'محافظ بأرصدة غير طبيعية', 'value': str(anomalies),
                            'detail': 'رصيد سالب أو محجوز أكبر من الرصيد — خطأ برمجي أو تعديل يدوي'})
    return problems


def recent_decisions(user, limit=10):
    """The last staff decisions, from the audit log, for whoever may read it."""
    if not can_open(user, 'auditlog.logentry'):
        return None
    from auditlog.models import LogEntry

    entries = (LogEntry.objects.filter(actor__is_staff=True)
               .select_related('actor', 'content_type').order_by('-timestamp')[:limit])
    out = []
    for entry in entries:
        model = entry.content_type.model_class()
        out.append({
            'when': entry.timestamp,
            'who': entry.actor,
            'what': entry.object_repr,
            'table': model._meta.verbose_name if model else '',
            'change': _status_change(model, entry.changes_dict or {}),
        })
    return out


def _status_change(model, changes):
    """«بانتظار الموافقة ← وافقت الإدارة» when the entry moved a status. The
    audit log keeps the stored codes; the labels come from the field's choices."""
    for name in ('status', 'state'):
        pair = changes.get(name)
        if not pair or len(pair) != 2 or model is None:
            continue
        try:
            labels = dict(model._meta.get_field(name).flatchoices)
        except Exception:
            labels = {}
        old, new = (labels.get(value, value) for value in pair)
        return f'{old} ← {new}'
    return ''
