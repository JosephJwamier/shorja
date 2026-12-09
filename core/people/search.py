"""البحث الموحّد: كلمة واحدة، والصفحة الصحيحة.

يقبل:
  رقم هاتف بأي شكل (07701234567، ‎+964 770…)  ← صاحبه ومتجره
  اسماً أو اسم مستخدم أو بريداً               ← الأشخاص والمتاجر
  رقماً قصيراً (12 أو ‎#12)                     ← الحجز والسحب والنزاع بهذا الرقم
  مرجع دفعة يبدأ بـ PI-                         ← دفعة البوابة

ولا يُظهر لأحد ما لا يستطيع فتحه: موظف التوصيل لا يجد طلب سحب ولو كتب رقمه.

يستعمله مربّع البحث في رأس كل صفحة (أمر Unfold: Ctrl+K، عبر command_search)
وصفحة البحث نفسها (views.search_view) التي تذهب مباشرة إلى النتيجة إن كانت
واحدة.
"""
from django.db.models import Q
from django.urls import reverse

from core.admin_nav import can_open
from core.phone_utils import to_e164

LIMIT = 8
ID_DIGITS = 9  # أطول من هذا رقمُ هاتف لا رقمُ صف


def _money(amount):
    return '{:,.0f} د.ع'.format(amount or 0)


def _hit(title, description, link, icon):
    return {'title': title, 'description': description, 'link': link, 'icon': icon}


def person_link(user):
    return reverse('admin-person', args=[user.pk])


def store_link(store):
    return reverse('admin-store', args=[store.pk])


def _people(viewer, users):
    if not can_open(viewer, 'core.user'):
        return []
    hits = []
    for user in users[:LIMIT]:
        name = user.get_full_name()
        bits = [b for b in (name, user.phone or '', 'موقوف' if not user.is_active else '') if b]
        hits.append(_hit(f'{user.username}', ' · '.join(bits) or 'مستخدم', person_link(user), 'person'))
    return hits


def _stores(viewer, stores):
    if not can_open(viewer, 'core.userstore'):
        return []
    return [_hit(store.name, f'متجر {store.user.username}', store_link(store), 'storefront')
            for store in stores.select_related('user')[:LIMIT]]


def _by_number(viewer, number):
    from core.models import Dispute, Reservation, WithdrawalRequest

    hits = []
    if can_open(viewer, 'core.reservation'):
        for r in Reservation.objects.filter(pk=number).select_related('item', 'buyer'):
            hits.append(_hit(f'حجز #{r.pk}', f'{r.item.title} — {r.buyer} — {r.get_status_display()} — {_money(r.total_price)}',
                             reverse('admin:core_reservation_change', args=[r.pk]), 'shopping_cart'))
    if can_open(viewer, 'core.withdrawalrequest'):
        for w in WithdrawalRequest.objects.filter(pk=number).select_related('user'):
            hits.append(_hit(f'طلب سحب #{w.pk}', f'{_money(w.amount)} — {w.user} — {w.get_status_display()}',
                             reverse('admin:core_withdrawalrequest_change', args=[w.pk]), 'payments'))
    if can_open(viewer, 'core.dispute'):
        for d in Dispute.objects.filter(pk=number):
            hits.append(_hit(f'نزاع #{d.pk}', f'{d.title} — {d.get_status_display()}',
                             reverse('admin:core_dispute_change', args=[d.pk]), 'balance'))
    return hits


def _payment(viewer, reference):
    from core.models import PaymentIntent

    if not can_open(viewer, 'core.paymentintent'):
        return []
    found = PaymentIntent.objects.filter(reference__istartswith=reference).select_related('user')[:LIMIT]
    return [_hit(p.reference, f'{_money(p.amount)} — {p.user} — {p.get_state_display()}',
                 reverse('admin:core_paymentintent_change', args=[p.pk]), 'receipt') for p in found]


def find(viewer, term):
    """Every page `term` points to that `viewer` may open, best match first."""
    from core.models import User, UserStore

    term = (term or '').strip()
    compact = term.lstrip('#').replace(' ', '').replace('-', '')
    # One letter would match half the names; one digit is still a number:
    # the first orders, withdrawals and disputes are #1 to #9.
    if len(term) < 2 and not compact.isdigit():
        return []
    if term.lower().startswith('pi-'):
        return _payment(viewer, term) if len(term) >= 6 else []

    hits = []
    phone = to_e164(term)
    if phone:
        hits += _people(viewer, User.objects.filter(phone=phone))
        hits += _stores(viewer, UserStore.objects.filter(
            Q(user__phone=phone) | Q(phone_number__endswith=phone[-9:]) | Q(whatsapp_number__endswith=phone[-9:])))
        return hits
    if compact.isdigit():
        return _by_number(viewer, int(compact)) if len(compact) <= ID_DIGITS else []

    hits += _people(viewer, User.objects.filter(
        Q(username__icontains=term) | Q(first_name__icontains=term) | Q(last_name__icontains=term)
        | Q(email__iexact=term)).order_by('-is_active', 'username'))
    hits += _stores(viewer, UserStore.objects.filter(name__icontains=term).order_by('name'))
    return hits


def command_search(request, term):
    """UNFOLD['COMMAND']['search_callback']: the same hits in the Ctrl+K box."""
    from unfold.dataclasses import SearchResult

    return [SearchResult(title=h['title'], description=h['description'], link=h['link'], icon=h['icon'])
            for h in find(request.user, term)]
