"""ما تعرضه صفحة الشخص وصفحة المتجر.

كل قسم يُبنى لمن يستطيع فتح جدوله فقط، فتصير الصفحة نفسها صفحة الدعم وصفحة
المالية: الدعم يرى الطلبات والنزاعات، والمالية ترى الشحنات والسحوبات، والمدير
يرى كل شيء. قسمٌ لا يحقّ للناظر يكون None فلا يُرسم.

قسم واحد يراه كل من يفتح الصفحة: «أين مالي؟». هو سؤال الزبون الأول، وجوابه
أرقام لا تفاصيل حساب: الرصيد، وما يُسحب الآن، ولماذا لا يُسحب الباقي، وما
في الطريق. الأرقام من الخدمات نفسها التي يستعملها التطبيق (services/withdrawals
وservices/wallet_activity)، فما يقوله الموظف هو ما يراه الزبون في محفظته.
"""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Q
from django.urls import reverse
from django.utils import timezone

from core.admin_nav import can_open

ROWS = 10


def _opens(viewer, model):
    return can_open(viewer, model)


# ---------------------------------------------------------------- «أين مالي؟»

def money(person):
    """Balance, what may leave now and why the rest may not, and what is on its way."""
    from core.models import Wallet, WithdrawalRequest
    from core.money import dues
    from core.services.wallet_activity import escrow_summary
    from core.services.withdrawals import not_withdrawable, withdrawal_refusal

    wallet = Wallet.objects.filter(user=person).first()
    balance = wallet.balance if wallet else Decimal('0')
    held = wallet.held_balance if wallet else Decimal('0')
    available = balance - held
    locked, why = not_withdrawable(person) if wallet else (Decimal('0'), '')
    pending = WithdrawalRequest.objects.filter(user=person, status='pending')
    escrow = {key: Decimal(value) for key, value in escrow_summary(person).items()}
    return {
        'balance': balance,
        'held': held,
        'held_count': pending.count(),
        'available': available,
        'withdrawable': max(available - locked, Decimal('0')),
        'locked': min(locked, available),
        'locked_why': why,
        'refusal': withdrawal_refusal(person),
        'due': dues.owed(person),
        'paid_waiting': escrow['paid_waiting'],
        'earnings_waiting': escrow['earnings_waiting'],
        'commissions_waiting': escrow['commissions_waiting'],
    }


# ---------------------------------------------------------------- the person

def _reservation_rows(queryset, bought):
    """The other side of each order: the seller of what was bought, the buyer of what was sold."""
    return [{
        'pk': r.pk,
        'title': r.item.title,
        'other': r.item.owner if bought else r.buyer,
        'status': r.get_status_display(),
        'amount': r.total_price,
        'when': r.reserved_at,
        'link': reverse('admin:core_reservation_change', args=[r.pk]),
    } for r in queryset.select_related('item', 'item__owner', 'buyer').order_by('-reserved_at')[:ROWS]]


def _audit(viewer, person):
    """What staff did on this account, in sentences («من فعل ماذا»,
    core/money/audit.py): for whoever reads the audit log itself."""
    if not _opens(viewer, 'auditlog.logentry'):
        return None
    from core.money import audit

    entries = audit.staff_entries().filter(audit.about_person(person)).order_by('-timestamp')[:15]
    return audit.describe(entries)


def person_context(viewer, person):
    from core.models import (
        Dispute, PaymentIntent, Report, Reservation, UserStore, WithdrawalRequest,
    )

    store = UserStore.objects.filter(user=person).first()
    withdrawals = WithdrawalRequest.objects.filter(user=person).order_by('-created_at')
    disputes = Dispute.objects.filter(Q(complainant=person) | Q(defendant=person)).order_by('-created_at')

    ctx = {
        'person': person,
        'store': store,
        'money': money(person),
        'history': [line for line in (person.admin_notes or '').splitlines() if line.strip()],
        'notes': list(person.staff_notes.select_related('author')[:30]),
        'orders_bought': None, 'orders_sold': None, 'disputes': None, 'reports_filed': None,
        'reports_against': None, 'topups': None, 'withdrawals': None,
    }
    if _opens(viewer, 'core.reservation'):
        ctx['orders_bought'] = _reservation_rows(Reservation.objects.filter(buyer=person), bought=True)
        ctx['orders_sold'] = _reservation_rows(Reservation.objects.filter(item__owner=person), bought=False)
    if _opens(viewer, 'core.dispute'):
        ctx['disputes'] = [{
            'pk': d.pk, 'title': d.title, 'status': d.get_status_display(), 'when': d.created_at,
            'role': 'رفعه' if d.complainant_id == person.pk else 'مرفوع عليه',
            'link': reverse('admin:core_dispute_change', args=[d.pk]),
        } for d in disputes[:ROWS]]
    if _opens(viewer, 'core.report'):
        against = Q(reported_user=person) | Q(reported_item__owner=person)
        if store:
            against |= Q(reported_store=store)
        def rows(queryset):
            return [{'pk': r.pk, 'reason': r.get_reason_display(), 'status': r.get_status_display(),
                     'when': r.created_at, 'link': reverse('admin:core_report_change', args=[r.pk])}
                    for r in queryset.order_by('-created_at')[:ROWS]]
        ctx['reports_filed'] = rows(Report.objects.filter(reporter=person))
        ctx['reports_against'] = rows(Report.objects.filter(against))
    if _opens(viewer, 'core.paymentintent'):
        ctx['topups'] = [{
            'reference': p.reference, 'amount': p.amount, 'fee': p.fee, 'state': p.get_state_display(),
            'when': p.created_at, 'link': reverse('admin:core_paymentintent_change', args=[p.pk]),
        } for p in PaymentIntent.objects.filter(user=person).order_by('-created_at')[:ROWS]]
    if _opens(viewer, 'core.withdrawalrequest'):
        ctx['withdrawals'] = [{
            'pk': w.pk, 'amount': w.amount, 'status': w.get_status_display(), 'when': w.created_at,
            'pending': w.status == 'pending',
            'link': reverse('admin:core_withdrawalrequest_change', args=[w.pk]),
        } for w in withdrawals[:ROWS]]
    ctx['audit'] = _audit(viewer, person)
    ctx['audit_link'] = (reverse('admin-money-log') + f'?person={person.pk}') if ctx['audit'] is not None else ''
    from core.money.corrections import can_write
    ctx['correction_link'] = (reverse('admin-money-corrections') + f'?person={person.pk}'
                              if can_write(viewer) and viewer.pk != person.pk else '')
    ctx['due_link'] = (reverse('admin-money-dues') + f'?person={person.pk}'
                       if viewer.has_perm('core.view_moneysnapshot') else '')
    ctx['links'] = _person_links(viewer, person)
    ctx['can_act'] = can_act_on(viewer, person)
    return ctx


def _person_links(viewer, person):
    """Each table the viewer may open, filtered to this person."""
    out = []
    def add(model, title, url_name, query):
        if _opens(viewer, model):
            out.append({'title': title, 'link': reverse(url_name) + query})
    add('core.reservation', 'كل حجوزاته', 'admin:core_reservation_changelist', f'?buyer__id__exact={person.pk}')
    add('core.transaction', 'كل حركاته المالية', 'admin:core_transaction_changelist', f'?user__id__exact={person.pk}')
    add('core.chat', 'محادثاته', 'admin:core_chat_changelist', f'?q={person.username}')
    add('core.item', 'منتجاته', 'admin:core_item_changelist', f'?owner__id__exact={person.pk}')
    return out


def can_act_on(viewer, person):
    """Suspend, reactivate, notify: whoever may change users, on accounts they
    may reach. A staff account is the owner's alone, as in UserAdmin."""
    if not viewer.has_perm('core.change_user'):
        return False
    return viewer.is_superuser or not (person.is_staff or person.is_superuser)


# ---------------------------------------------------------------- the store

BADGE_MEANING = {
    'wholesale': 'يقبض ثمن صفقات الجملة فور إتمامها، بلا انتظار الضمان. قرار مالي: للمالية والمدير.',
    'founder': 'من الخمسين الأوائل.',
    'pioneer': 'من المتجر 51 إلى 250.',
    'certified': 'خرّيج مدرسة البائعين.',
    'verified': 'يتبع توثيق صاحب المتجر تلقائياً.',
}


def badge_permission(viewer, kind):
    """Who may give or take this badge: the store table's own actions decide
    the same way (UserStoreAdmin.has_wholesale_permission and permissions=['change'])."""
    from core.models import StoreBadge

    if kind == StoreBadge.KIND_WHOLESALE:
        return viewer.has_perm('core.change_withdrawalrequest')
    return kind in StoreBadge.ADMIN_ONLY and viewer.has_perm('core.change_userstore')


def _trust(store):
    """Disputes per paid sale, days from payment to the buyer's door, and
    reports in the last 90 days, on the store, its items or its owner."""
    from core.models import DeliveryOrder, Dispute, Report, Reservation

    owner = store.user
    paid = Reservation.objects.filter(item__owner=owner, completed_at__isnull=False).count()
    disputed = Dispute.objects.filter(reservation__item__owner=owner).count()
    # Averaged here, not in SQL: a datetime difference averages differently
    # on MySQL and SQLite, and the last 200 deliveries say enough.
    pairs = DeliveryOrder.objects.filter(
        reservation__item__owner=owner, direction='outbound', delivered_at__isnull=False,
        reservation__completed_at__isnull=False,
    ).order_by('-delivered_at').values_list('delivered_at', 'reservation__completed_at')[:200]
    spans = [(done - paid_at).total_seconds() for done, paid_at in pairs if done >= paid_at]
    delivered = timedelta(seconds=sum(spans) / len(spans)) if spans else None
    since = timezone.now() - timedelta(days=90)
    reports = Report.objects.filter(
        Q(reported_store=store) | Q(reported_item__owner=owner) | Q(reported_user=owner),
        created_at__gte=since).count()
    return {
        'paid': paid,
        'disputed': disputed,
        'dispute_rate': round(disputed * 100 / paid, 1) if paid else None,
        'delivery_days': round(delivered.total_seconds() / 86400, 1) if delivered else None,
        'reports_90': reports,
    }


def store_context(viewer, store):
    from core.models import Item, Reservation, StoreBadge

    owner = store.user
    active = {b.kind: b for b in store.badges.filter(revoked_at__isnull=True).select_related('granted_by')}
    names = dict(StoreBadge.KIND_CHOICES)
    badges = [{
        'kind': kind, 'name': names[kind], 'meaning': BADGE_MEANING.get(kind, ''),
        'active': active.get(kind),
        'can_change': badge_permission(viewer, kind),
    } for kind in StoreBadge.ADMIN_ONLY]
    if StoreBadge.KIND_VERIFIED in active:
        badges.append({'kind': 'verified', 'name': names['verified'], 'meaning': BADGE_MEANING['verified'],
                       'active': active['verified'], 'can_change': False})

    counts = dict(Item.objects.filter(owner=owner).values_list('status').annotate(n=Count('id')))
    item_link = reverse('admin:core_item_changelist') + f'?owner__id__exact={owner.pk}' \
        if _opens(viewer, 'core.item') else ''
    products = [{'status': label, 'count': counts.get(code, 0),
                 'link': f'{item_link}&status__exact={code}' if item_link else ''}
                for code, label in Item.STATUS_CHOICES if code != 'draft' or counts.get(code)]

    ctx = {
        'store': store, 'owner': owner,
        'badges': badges, 'products': products,
        'trust': _trust(store),
        'orders': None, 'abroad_late': None,
        'owner_link': reverse('admin-person', args=[owner.pk]) if _opens(viewer, 'core.user') else '',
        'edit_link': reverse('admin:core_userstore_change', args=[store.pk]),
    }
    if _opens(viewer, 'core.reservation'):
        sold = Reservation.objects.filter(item__owner=owner)
        ctx['orders'] = _reservation_rows(sold, bought=False)
        late = sold.filter(status='completed', ships_from_abroad=True, abroad_arrived_at__isnull=True,
                           abroad_due_at__lt=timezone.now()).select_related('item', 'buyer').order_by('abroad_due_at')
        ctx['abroad_late'] = [{
            'pk': r.pk, 'title': r.item.title, 'buyer': r.buyer, 'due': r.abroad_due_at,
            'tracking': r.abroad_tracking_number, 'link': reverse('admin:core_reservation_change', args=[r.pk]),
        } for r in late[:ROWS]]
    return ctx
