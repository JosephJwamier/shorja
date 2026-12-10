"""بوابة شركة التوصيل: حسابها مع المنصة (/api/delivery-company/...).

حساب الشركة وحدها: الموظف والمستخدم العادي يُردّان بـ not_delivery_company،
والشركة الموقوفة بـ company_inactive. البوابة تقرأ me/ عند الدخول فتعرف من
يحقّ له استعمالها، فلا يرى موظفٌ دخلها بحسابه طلبات المنصة كلها.

الأرقام كلها من core/money/couriers.py، لا يُحسب شيء هنا.
"""
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response


def _money(value):
    return '%.2f' % value


def _local(value):
    return timezone.localtime(value).isoformat() if value else None


def _trip_terms(company):
    """What the company gets for a trip that brought no sale, in words: the
    terms new orders are given (services/trip_terms.py)."""
    def part(percent):
        return 'أجرة التوصيل كاملة' if percent == 100 else f'{Decimal(percent).normalize():f}% من أجرة التوصيل'
    if company.refused_bearer == company.BEARER_COMPANY or not company.refused_percent:
        refused = 'على شركتكم: لا أجرة لها'
    else:
        refused = 'لكم ' + part(company.refused_percent)
        if company.refused_bearer == company.BEARER_BUYER:
            refused += ' مما دفعه الزبون في التطبيق، ولا أجرة إن لم يدفع شيئاً'
        else:
            refused += ' من البائع'
    returned = 'لكم أجرة الذهاب كاملة'
    if company.return_percent:
        returned += '، وعن الإرجاع ' + part(company.return_percent) + ' حين تصل البضاعة إلى البائع'
    return {'refused': refused, 'returned': returned,
            'seller': 'ما كان من هذه الأجور على البائع يأخذه سائقكم منه نقداً حين يعيد إليه البضاعة. '
                      'وإن لم يدفع وصلكم من محفظته، أو من أول شحن أو بيعة له'}


def _entry_json(entry):
    return {
        'id': entry.pk, 'kind': entry.kind, 'kind_label': entry.get_kind_display(),
        # Written by the system: nothing for the company to confirm.
        'auto': entry.kind in entry.AUTO_KINDS,
        'amount': _money(entry.amount), 'method': entry.method,
        'method_label': entry.get_method_display() if entry.method else '',
        'reference': entry.reference, 'status': entry.status,
        'status_label': entry.get_status_display(), 'notes': entry.notes,
        'created_at': _local(entry.created_at), 'applied_at': _local(entry.applied_at),
        'orders_count': entry.delivery_orders.count(),
        'company_ack': entry.company_ack, 'company_ack_at': _local(entry.company_ack_at),
        'company_note': entry.company_note,
    }


def _order_json(order, when_field):
    when = getattr(order, when_field)
    return {
        'id': order.pk, 'item_summary': order.item_summary or '', 'to_name': order.to_name or '',
        'cash_due_to_platform': _money(order.cash_due_to_platform),
        'paid_part': _money(getattr(order, 'paid_part', 0)),
        'still_owed': _money(getattr(order, 'still_owed', order.cash_due_to_platform)),
        when_field: _local(when),
        'age_days': max((timezone.now() - when).days, 0) if when else 0,
    }


def _seller_name(user):
    store = getattr(user, 'store', None)
    return (store.name if store else '') or user.get_full_name() or user.username


class DeliveryCompanyAccountViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    def _company(self, request):
        """(company, None) or (None, the 403 to return)."""
        company = getattr(request.user, 'delivery_company', None)
        if company is None:
            return None, Response({
                'success': False, 'code': 'not_delivery_company',
                'message': 'هذه البوابة لحسابات شركات التوصيل فقط.'}, status=status.HTTP_403_FORBIDDEN)
        if not company.is_active:
            return None, Response({
                'success': False, 'code': 'company_inactive',
                'message': 'حساب شركتكم موقوف — راجعوا إدارة الشورجة.'}, status=status.HTTP_403_FORBIDDEN)
        return company, None

    @action(detail=False, methods=['get'])
    def me(self, request):
        from core.money import couriers
        company, denied = self._company(request)
        if denied:
            return denied
        owed = couriers.debt(company)
        wallet = couriers.wallet_available(company)
        in_hand = couriers.cash_in_hand(company)
        today = couriers.today_counts(company)
        return Response({'success': True, 'data': {
            'company': {
                'id': company.pk, 'name': company.name,
                'commission_percent': str(company.platform_commission_percent),
                'cash_limit': _money(company.cash_limit),
                'settle_every_days': company.settle_every_days,
                'terms': _trip_terms(company),
            },
            'debt': _money(owed), 'cash_in_hand': _money(in_hand),
            'wallet_available': _money(wallet), 'net': _money(couriers.net(wallet, owed, in_hand)),
            'oldest_days': couriers.oldest_days(company),
            'over_limit': owed > company.cash_limit,
            'aging': [{'label': b['label'], 'amount': _money(b['amount']), 'count': b['count']}
                      for b in couriers.aging(company)],
            'today': {**today, 'cash_collected': _money(today['cash_collected'])},
        }})

    @action(detail=False, methods=['get'])
    def unsettled(self, request):
        from core.money import couriers
        company, denied = self._company(request)
        if denied:
            return denied
        return Response({'success': True, 'data': {
            'orders': [_order_json(o, 'cash_collected_at') for o in couriers.owed_orders(company)],
            'in_hand': [_order_json(o, 'delivered_at') for o in couriers.in_hand_orders(company)],
        }})

    @action(detail=False, methods=['get'])
    def dues(self, request):
        """What sellers have not paid this company yet (core/money/dues.py)."""
        from core.money import dues
        company, denied = self._company(request)
        if denied:
            return denied
        rows = dues.of_company(company).select_related('order__reservation__item__owner').order_by('pk')
        return Response({'success': True, 'data': [{
            'id': d.pk, 'order': d.order_id, 'trip': d.trip, 'item': d.order.item_summary or '',
            'seller': _seller_name(d.user), 'phone': d.user.phone or '',
            'left': _money(d.left), 'created_at': _local(d.created_at),
            'with_seller': dues.with_seller(d.order),
        } for d in rows[:300]]})

    @action(detail=False, methods=['post'], url_path=r'dues/(?P<due_id>\d+)/collected')
    def due_collected(self, request, due_id=None):
        """The seller paid it in cash after the goods were handed over."""
        from core.money import dues
        company, denied = self._company(request)
        if denied:
            return denied
        due = dues.of_company(company).filter(pk=due_id).select_related('order').first()
        if due is None:
            return Response({'success': False, 'message': 'دُفعت هذه الأجرة أو أُغلقت.'},
                            status=status.HTTP_404_NOT_FOUND)
        if not dues.with_seller(due.order):
            return Response({
                'success': False,
                'message': 'البضاعة لم تصل البائع بعد: أكّدوا تسليمها، وقولوا هل دفع.'},
                status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            due = dues.lock(due.pk)
            left = due.left if due.settled_at is None else dues.ZERO
            if left <= 0 or not dues.same_amount(request.data.get('collected'), left):
                return Response({'success': False, 'message': dues.changed(left)},
                                status=status.HTTP_400_BAD_REQUEST)
            got = dues.paid_in_cash(dues.of_company(company).filter(pk=due.pk))
        return Response({'success': True, 'data': {'collected': _money(got)}})

    @action(detail=False, methods=['get'])
    def settlements(self, request):
        from core.models import CashSettlement
        company, denied = self._company(request)
        if denied:
            return denied
        entries = CashSettlement.objects.filter(company=company).exclude(
            status=CashSettlement.STATUS_REJECTED).order_by('-created_at')[:200]
        return Response({'success': True, 'data': [_entry_json(e) for e in entries]})

    @action(detail=False, methods=['post'], url_path=r'settlements/(?P<entry_id>\d+)/ack')
    def ack(self, request, entry_id=None):
        from core.models import CashSettlement
        from core.money import couriers
        company, denied = self._company(request)
        if denied:
            return denied
        entry = CashSettlement.objects.filter(pk=entry_id, company=company).first()
        if entry is None:
            return Response({'success': False, 'message': 'الحركة غير موجودة.'},
                            status=status.HTTP_404_NOT_FOUND)
        confirmed = request.data.get('confirmed')
        if isinstance(confirmed, str):
            confirmed = confirmed.lower() in ('1', 'true', 'yes')
        try:
            entry = couriers.acknowledge(entry, user=request.user, confirmed=bool(confirmed),
                                         note=request.data.get('note', ''))
        except couriers.CourierEntryRefused as refused:
            return Response({'success': False, 'code': 'refused', 'message': refused.message},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response({'success': True, 'data': _entry_json(entry)})

    @action(detail=False, methods=['get'])
    def statement(self, request):
        from core.money import couriers
        company, denied = self._company(request)
        if denied:
            return denied
        start, end = couriers.default_period()
        try:
            if request.query_params.get('from'):
                start = date.fromisoformat(request.query_params['from'])
            if request.query_params.get('to'):
                end = date.fromisoformat(request.query_params['to'])
        except ValueError:
            return Response({'success': False, 'message': 'التاريخ بصيغة YYYY-MM-DD.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if start > end or (end - start).days > 366:
            return Response({'success': False, 'message': 'المدة من يوم إلى سنة.'},
                            status=status.HTTP_400_BAD_REQUEST)
        data = couriers.statement(company, start, end)
        return Response({'success': True, 'data': {
            'opening': _money(data['opening']), 'closing': _money(data['closing']),
            'rows': [{'when': _local(r['when']), 'label': r['label'], 'ref': r['ref'],
                      'debit': _money(r['debit']), 'credit': _money(r['credit']),
                      'balance': _money(r['balance'])} for r in data['rows']],
        }})
