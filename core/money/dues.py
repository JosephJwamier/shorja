"""أجور توصيل على بائعين لشركات التوصيل: يأخذها السائق منهم نقداً.

المنصة لا تدفع عن أحد، وما على البائع يأخذه السائق منه نقداً حين يعيد إليه
البضاعة (قاعدتا المالك، 2026-12-10). تنشأ الأجرة من مكان واحد
(services/trip_terms._on_seller): قرارُ نزاع، أو شرطُ شركة التوصيل، وضع أجرة رحلة
على البائع. ولا تُمسّ محفظته ما دامت البضاعة في الطريق إليه، وإلا أخذ السائق
نقداً ما أُخذ من المحفظة. ثم:
  دفع للسائق، أو للشركة بعدها: paid_in_cash
  لم يدفع: تُؤخذ من محفظته (collect)، وما لا تكفيه يبقى عليه، الأقدم أولاً، حتى
           يدخلها مالٌ من شحنٍ أو من بيعة (collect_later)
  أو يُسقطها موظف المالية بسبب (waive)، فلا تأخذها الشركة

ولا يُسحب من المحفظة ما يقابل ما عليه (services/withdrawals.not_withdrawable).

المشتري لا تنشأ عليه: ما يُفرض عليه يُقتطع مما دفعه، ولا يُطلب منه غيره.
"""
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import F, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import TripDue

ZERO = Decimal('0.00')


class DueRefused(Exception):
    pass


def open_dues(user=None):
    dues = TripDue.objects.filter(settled_at__isnull=True)
    return dues if user is None else dues.filter(user=user)


def total(dues):
    """What is still to be paid on them."""
    return dues.aggregate(t=Coalesce(Sum(F('amount') - F('paid')), ZERO))['t']


def owed(user):
    return total(open_dues(user))


def add(user, amount, order):
    """`user` owes `amount` of `order`'s fee to its company. Returns the due, or
    None for nothing. Call inside transaction.atomic()."""
    from core.notifications import notify_due_opened

    if amount <= 0:
        return None
    due = TripDue.objects.create(user=user, order=order, amount=amount)
    # Ruled on after the goods were home: no courier is left to pay, so it is
    # as if they had not paid one.
    home = with_seller(order)
    transaction.on_commit(lambda: notify_due_opened(due, home), robust=True)
    if home:
        collect_later(user)
    return due


def with_seller(order):
    """No courier is on the way to them with this order's goods any more."""
    from core.services.trip_terms import return_leg
    back = return_leg(order.reservation)
    return back is None or back.status == 'delivered'


# ------------------------------------------------- out of their wallet

def collect_later(user):
    """Money just entered `user`'s wallet: once it is saved, what they owe
    comes out of it. Afterwards, so nothing that credits a wallet and goes on
    to use that money finds less than it put there."""
    transaction.on_commit(lambda: collect(user), robust=True)


def collect(user):
    """Takes what the wallet can give, oldest first, for goods already home:
    the rest is the courier's to take in cash. Returns how much."""
    from core.notifications import notify_due_collected

    taken = ZERO
    for pk in list(open_dues(user).order_by('pk').values_list('pk', flat=True)):
        part = _take(pk)
        if part is None:
            continue
        if part <= 0:
            break
        taken += part
    if taken > 0:
        notify_due_collected(user, taken, owed(user))
    return taken


def _take(pk):
    """One due, from the wallet. None if it was closed, or the courier is
    still to ask for it."""
    from core.models import Wallet, get_or_create_wallet
    from core.services import trip_terms
    from core.wallet_utils import debit_balance

    with transaction.atomic():
        due = lock(pk)
        if due.settled_at is not None or not with_seller(due.order):
            return None
        wallet = Wallet.objects.select_for_update().get(pk=get_or_create_wallet(due.user).pk)
        part = min(due.left, max(wallet.available_balance, ZERO))
        if part > 0:
            debit_balance(due.user, part, 'courier_trip',
                          item=due.order.reservation.item, reservation=due.order.reservation)
            trip_terms.receive(due.order, part)
            _pay(due, part)
    return part


def lock(pk):
    """The trip first, then what is owed for it, as everywhere."""
    from core.models import DeliveryOrder

    order_id = TripDue.objects.values_list('order_id', flat=True).get(pk=pk)
    order = DeliveryOrder.objects.select_for_update().get(pk=order_id)
    due = TripDue.objects.select_for_update().get(pk=pk)
    due.order = order
    return due


def _pay(due, part, cash=False):
    due.paid += part
    if cash:
        due.cash += part
    if due.left <= 0:
        due.settled_at = timezone.now()
    due.save(update_fields=['paid', 'cash', 'settled_at'])


# ------------------------------------------------- in cash, to the courier

def at_handover(order):
    """What the courier bringing the goods back (`order`, a return leg) should
    take from the seller: both trips of this order, if they are its company's."""
    return open_dues().filter(order__reservation=order.reservation_id, order__company=order.company_id)


def of_company(company):
    return open_dues().filter(order__company=company)


def same_amount(raw, amount):
    """The cash the company says it took is what is owed now. None: it did not
    say."""
    try:
        return raw is None or Decimal(str(raw)) == amount
    except InvalidOperation:
        return False


def changed(amount):
    if amount <= 0:
        return 'لم يبقَ على البائع شيء، فلا تأخذوا منه شيئاً. إن أخذتموه فأعيدوه إليه.'
    return 'تغيّر ما على البائع: بقي عليه %s د.ع فقط، فلا تأخذوا منه أكثر.' % '{:,.0f}'.format(amount)


def paid_in_cash(dues):
    """Their owner gave the company the cash. Its part stays with it, and the
    platform's cut is added to what it must hand over, as on an order paid at
    the door. Returns how much. Call inside transaction.atomic()."""
    from core.models import CashSettlement
    from core.money import couriers
    from core.notifications import notify_due_paid_in_cash
    from core.services import trip_terms
    from core.services.commission import platform_account
    from core.wallet_utils import credit_earnings

    got, user = ZERO, None
    for pk in list(dues.order_by('order_id', 'pk').values_list('pk', flat=True)):
        due = lock(pk)
        if due.settled_at is not None:
            continue
        order, part, user = due.order, due.left, due.user
        share = trip_terms.after_cut(order, part)
        credit_earnings(platform_account(), part - share, 'commission',
                        item=order.reservation.item, reservation=order.reservation)
        couriers.add_to_debt(order.company, CashSettlement.KIND_SELLER_CUT, part - share, order)
        order.trip_paid = (order.trip_paid or ZERO) + share
        order.save(update_fields=['trip_paid'])
        _pay(due, part, cash=True)
        got += part
    if got > 0:
        transaction.on_commit(lambda: notify_due_paid_in_cash(user, got), robust=True)
    return got


# ------------------------------------------------- forgiving it

def waive(due, *, by, note):
    """Closes a due unpaid: put on the wrong side, or not worth chasing. The
    company does not get it, so no money moves."""
    from .corrections import can_decide, can_write, manager_above

    note = (note or '').strip()
    if not note:
        raise DueRefused('اكتب سبب الإسقاط.')
    if not can_write(by):
        raise DueRefused('إسقاط أجرة مستحقة لمن يكتب قيود التصحيح فقط.')
    with transaction.atomic():
        due = TripDue.objects.select_for_update().get(pk=due.pk)
        if due.settled_at is not None:
            raise DueRefused('أُغلقت هذه الأجرة من قبل.')
        if due.user_id == by.pk:
            raise DueRefused('لا يُسقط أحد أجرة عن نفسه.')
        if due.left > manager_above() and not can_decide(by):
            raise DueRefused('ما فوق {:,.0f} د.ع يُسقطه المدير.'.format(manager_above()))
        due.waived = due.left
        due.settled_at, due.waived_by, due.waived_note = timezone.now(), by, note[:500]
        due.save(update_fields=['waived', 'settled_at', 'waived_by', 'waived_note'])
    return due
