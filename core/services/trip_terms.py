"""من يدفع أجرة رحلة توصيل لم تنتهِ ببيعة. حالتان، ولكلٍّ قاعدتها.

المنصة لا تدفع عن أحد، في الحالتين.

الرفض بلا سبب (ومعه شكوى رُدّت، وطلب تعذّر تسليمه ولم يكن للزبون عذر)
    العربون للبائع كاملاً، ويعود للزبون ما دفعه فوقه، وشركة التوصيل تتحمّل أجرتها.
    هذا هو الأصل، ويُغيَّر لكل شركة (DeliveryCompany.refused_bearer): الزبون
    مما دفعه في التطبيق، أو البائع. ويُجمَّد على الرحلة حين تُسند (terms_for).
    ولا أجرة لإعادة البضاعة هنا: عادت في السيارة نفسها.

نزاع حُسم بإعادة البضاعة إلى البائع
    الإدارة تختار كم يعود للزبون من ماله: كلّه، أو كلّه إلا العربون، أو جزء منه
    (Dispute.resolution_action)، وما لم يعد إليه فللبائع (seller_keeps).
    والإدارة تختار في كل نزاع من يدفع أجرة الذهاب ومن يدفع أجرة الإرجاع
    (Dispute.outbound_payer وreturn_payer):
      الزبون  تُقتطع مما يعود إليه، أي مما دفعه في التطبيق أو للشركة عند الباب.
              لا تُمسّ محفظته، ولا يُقبل قرار يأخذ منه أكثر (services/disputes).
      البائع  يدفعها نقداً لسائق الشركة حين يعيد إليه البضاعة، ولا يُؤخذ شيء من
              محفظته هنا (core/money/dues.py).
    وأجرة الذهاب التي سبق أن أخذتها الشركة، من نقد الزبون أو من البيعة، تبقى لها
    إن كانت على الزبون. وإن وُضعت على البائع عادت منها إلى الزبون (_give_back)
    حتى تأخذها من البائع، فلا تردّها المنصة من مالها.
    أجرة الإرجاع التي على الزبون تُقتطع لحظة ردّ المال وتُحجز (trip_held)، وتصل
    الشركة حين تصل البضاعة إلى البائع.

كل رحلة تُسوّى مرّة واحدة: trip_paid فارغ ما لم تُسوَّ، ثم فيه ما أخذته الشركة،
ويزيد بما يُحصَّل من البائع بعدها (receive).
المال يتحرّك بين المحافظ والمحجوز ونقد الشركات وحدها، فلا تدفّق في دفاتر المنصة
(core/money/books).
"""
from collections import namedtuple
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import F, Q

from ..models import DeliveryCompany, DeliveryOrder, Transaction, Wallet, get_or_create_wallet

ZERO = Decimal('0.00')
UNDELIVERED = ('refused', 'failed')
BUYER, SELLER = DeliveryCompany.BEARER_BUYER, DeliveryCompany.BEARER_SELLER


def terms_for(company, direction):
    """(who bears it, percent of the fee) to freeze on a new leg. Who pays for
    a trip back is the ruling's to say, so only its percent is known now."""
    if company is None:
        return DeliveryCompany.BEARER_COMPANY, Decimal('100.00')
    if direction == 'return':
        return DeliveryCompany.BEARER_COMPANY, company.return_percent
    return company.refused_bearer, company.refused_percent


def _part(amount, percent):
    return (Decimal(amount) * Decimal(percent) / 100).quantize(Decimal('0.01'), ROUND_HALF_UP)


def outbound_leg(reservation):
    return reservation.delivery_orders.filter(direction='outbound').first()


def return_leg(reservation):
    return reservation.delivery_orders.filter(direction='return').exclude(status='cancelled').first()


def came_back(order):
    return order is not None and order.status in UNDELIVERED


def travelled(order):
    """The courier took the goods from the seller, wherever they are now."""
    return order is not None and (
        order.picked_up_at is not None or order.status not in ('assigned', 'cancelled'))


# ------------------------------------------------- a refusal with no complaint

def kept_on_refusal(order):
    """What the company takes of the buyer's money for a trip they refused:
    out of the prepaid fee, or out of the deposit. Never more than they paid in
    the app, so nothing when they paid nothing. Zero unless the buyer bears it."""
    if order is None or order.direction != 'outbound' or order.trip_bearer != BUYER:
        return ZERO
    reservation = order.reservation
    paid = reservation.deposit_amount if reservation.is_deposit_only else reservation.delivery_fee
    return min(_part(order.delivery_fee, order.trip_bearer_percent), paid)


def settle(order, kept=ZERO):
    """Pays the company for a trip the buyer refused or it could not deliver,
    by the terms frozen on it. `kept` is what the caller held back of the
    buyer's money for it (kept_on_refusal). Does nothing for a trip that was
    delivered, or already settled. Call inside transaction.atomic(), once the
    buyer's money is decided."""
    if order is None:
        return
    order = DeliveryOrder.objects.select_for_update().get(pk=order.pk)
    if order.trip_paid is not None or not came_back(order):
        return
    if order.trip_bearer == SELLER:
        _on_seller(order, _part(order.delivery_fee, order.trip_bearer_percent))
    order.trip_paid = _pay_out(order, kept if order.trip_bearer == BUYER else ZERO)
    order.save(update_fields=['trip_paid'])


# ------------------------------------------------- a complaint upheld

Ruled = namedtuple('Ruled', 'outbound back paid cash')


def return_company(reservation):
    """Who brings the goods back if the money goes back. None when they never
    left the seller, or no company works."""
    from . import dispatch
    if not travelled(outbound_leg(reservation)) and not (
            reservation.handed_over_at and reservation.amount_charged > 0):
        return None
    return dispatch.company_to_return(reservation)


def _return_fee(reservation, company, percent):
    """The outbound fee at the company's percent. Items of one combined trip
    that came back together came in one car: one fee."""
    from ..delivery_utils import pickup_governorate, quote_delivery_fee
    outbound = outbound_leg(reservation)
    if not travelled(outbound):
        # Handed over in person: no trip out to take the price from.
        location = reservation.delivery_location
        fee = quote_delivery_fee(company, location.state if location else '',
                                 pickup_governorate(reservation.item), reservation.item.package_size)
    elif outbound.batch_id:
        fee = outbound.batch.combined_fee
        if came_back(outbound) and DeliveryOrder.objects.filter(
                Q(trip_held__gt=0) | Q(trip_paid__gt=0) | Q(dues__isnull=False), direction='return',
                reservation__in=DeliveryOrder.objects.filter(
                    batch_id=outbound.batch_id, direction='outbound', status__in=UNDELIVERED,
                ).values('reservation_id')).exclude(reservation=reservation).exists():
            fee = ZERO
    else:
        fee = outbound.delivery_fee
    return _part(fee, percent)


def ruled_trips(reservation):
    """What ruling for the buyer costs in trips, for whoever rules:
    `outbound` and `back`, each trip's fee (zero: no trip, or nothing to pay);
    `paid`, all the buyer has paid, at the door too; and `cash`, the cash an
    order marked arrived asked for and nobody confirmed (did they pay it?)."""
    outbound, back = outbound_leg(reservation), return_leg(reservation)
    company = back.company if back is not None else return_company(reservation)
    back_fee = ZERO
    if company is not None:
        back_fee = _return_fee(reservation, company, back.trip_bearer_percent if back else company.return_percent)
    paid, cash = reservation.amount_charged, ZERO
    if outbound is not None and outbound.cash_to_collect > 0:
        if outbound.cash_collected:
            paid = reservation.deposit_amount + outbound.cash_to_collect
        elif outbound.status == 'delivered':
            cash = outbound.cash_to_collect
    return Ruled(outbound.delivery_fee if travelled(outbound) else ZERO, back_fee, paid, cash)


def without_reason(reservation, dispute):
    """The complaint of who refused the order at the door was turned down:
    settled as a refusal with none."""
    return dispute.resolution_action == 'refund_less_deposit' and came_back(outbound_leg(reservation))


def seller_keeps(reservation, dispute, paid):
    """What the ruling leaves the seller of the `paid` money while the goods
    come back to them."""
    if dispute.resolution_action == 'refund_less_deposit':
        return min(reservation.deposit_amount, paid)
    if dispute.resolution_action == 'partial_refund':
        return max(paid - dispute.refund_amount, ZERO)
    return ZERO


def buyer_can_bear(reservation, dispute, paid):
    """The most trips a ruling may put on the buyer: what it gives them back.
    Only what they paid, in the app or at the door, is ever taken from them."""
    return max(paid - seller_keeps(reservation, dispute, paid), ZERO)


def refund_by_ruling(reservation, dispute, reason=''):
    """Gives the buyer back what the ruling says of their money, less the trips
    it puts on them, leaves the seller the rest, and pays the company for both
    trips as far as whoever bears them has paid. Returns (refunded, the buyer's
    trips). A ruling from before there were payers leaves both trips unpaid, as
    it said then. Call inside transaction.atomic(), the reservation locked,
    once."""
    from ..wallet_utils import (
        claw_back_release, delivery_fee_in_pot, forfeit_deposit, refund_to_buyer,
    )

    released = reservation.payment_released_to_seller
    paid = clawed = reservation.amount_charged
    trips = []  # (who, leg, fee)
    at_door = from_sale = False

    outbound = outbound_leg(reservation)
    if travelled(outbound) and dispute.outbound_payer and outbound.delivery_fee > 0:
        outbound = DeliveryOrder.objects.select_for_update().get(pk=outbound.pk)
        at_door = outbound.cash_collected and outbound.cash_to_collect > 0
        in_pot = delivery_fee_in_pot(reservation)
        from_sale = released and in_pot > 0
        clawed -= in_pot
        if at_door:
            paid += outbound.delivery_fee - outbound.platform_commission_amount
        trips.append((dispute.outbound_payer, outbound, outbound.delivery_fee))

    back = return_leg(reservation)
    if back is not None and back.company_id and dispute.return_payer:
        back = DeliveryOrder.objects.select_for_update().get(pk=back.pk)
        trips.append((dispute.return_payer, back, _return_fee(reservation, back.company, back.trip_bearer_percent)))

    keeps = seller_keeps(reservation, dispute, paid)
    if keeps > 0:
        # First, so it can pay for their trips and for the claw-back.
        forfeit_deposit(reservation, keeps)
    if released and clawed > 0:
        claw_back_release(reservation, clawed)

    # The buyer's trips come out of the refund itself, never out of their
    # wallet. The ruling was refused if they did not fit; a trip back moved to
    # a dearer company since gets what there is.
    borne = min(sum((fee for who, _leg, fee in trips if who == BUYER), ZERO), paid - keeps)
    refunded, left = paid - keeps - borne, borne
    refund_to_buyer(reservation, refunded, reason=reason)
    for who, leg, fee in trips:
        if who == BUYER:
            got = min(left, fee)
            left -= got
        else:
            got = ZERO
            _on_seller(leg, fee)
        leg.trip_bearer = who
        if leg.direction == 'return':
            leg.trip_held = got
        else:
            leg.trip_paid = _pay_way_out(leg, got, at_door=at_door, from_sale=from_sale, released=released)
        leg.save(update_fields=['trip_bearer', 'trip_held', 'trip_paid'])

    if back is not None and back.status == 'delivered':
        settle_return(back)
    return refunded, borne


def _pay_way_out(order, got, *, at_door, from_sale, released):
    """The company's share of `got`, what whoever bears the trip out has paid
    for it. Where its fee is now decides how it moves:
      prepaid, or never paid   nobody earned it yet: the company is paid here
      cash at the door         the company kept its share of the buyer's cash,
                               and the platform's cut waits with the sale
      released already         the sale paid them both
    The buyer has all they paid back, so of a fee already earned, what was not
    paid again goes back from whoever has it."""
    fee, cut = order.delivery_fee, order.platform_commission_amount
    # The frozen cut, not its percent again: they may differ by a fraction.
    share = fee - cut if got == fee else after_cut(order, got)
    if not (at_door or from_sale):
        _credit(order, share, got - share)
        return share
    if not released:
        _credit(order, ZERO, got - share)
    elif cut > got - share:
        _from_platform(order, cut - (got - share))
    _give_back(order, fee - cut - share, at_door)
    return share


def settle_return(order):
    """The goods are back with the seller: the company gets the fee held for
    bringing them. Nothing is held when no ruling put it on anyone."""
    order = DeliveryOrder.objects.select_for_update().get(pk=order.pk)
    if order.direction != 'return' or order.trip_paid is not None or order.trip_held is None:
        return
    order.trip_paid = _pay_out(order, order.trip_held)
    order.save(update_fields=['trip_paid'])


def receive(order, amount):
    """`amount` of this trip came out of the seller's wallet, as they did not
    pay the courier (core/money/dues.py). `order` is locked."""
    order.trip_paid = (order.trip_paid or ZERO) + _pay_out(order, amount)
    order.save(update_fields=['trip_paid'])


# ------------------------------------------------- moving it

def _links(order):
    return {'item': order.reservation.item, 'reservation': order.reservation}


def after_cut(order, gross):
    """The company's part of `gross`: the platform's cut applies as on a
    delivered trip."""
    return gross - _part(gross, order.platform_commission_percent)


def _pay_out(order, gross):
    if gross <= 0:
        return ZERO
    share = after_cut(order, gross)
    _credit(order, share, gross - share)
    return share


def _credit(order, share, cut):
    from ..wallet_utils import credit_earnings
    from .commission import platform_account

    # A company with no account: the platform holds its money for it.
    account = order.company.account if order.company_id else None
    credit_earnings(account or platform_account(), share, 'delivery_fee', **_links(order))
    credit_earnings(platform_account(), cut, 'commission', **_links(order))


def _on_seller(order, amount):
    """The seller pays this trip, in cash to the courier who brings them the
    goods (core/money/dues.py). Nothing is taken from their wallet here."""
    from core.money import dues
    dues.add(order.reservation.item.owner, amount, order)


def _give_back(order, amount, at_door):
    """The company's share of a fee it already had, which goes back to the buyer
    when the trip falls on the seller: it owes that to the platform now, and its
    courier takes it from the seller. Out of its account rather than its wallet,
    which it may have emptied."""
    from core.money import couriers
    from ..models import CashSettlement

    if amount <= 0:
        return
    if order.company_id and (at_door or order.company.account_id):
        couriers.add_to_debt(order.company, CashSettlement.KIND_FEE_BACK, amount, order)
    else:
        # A company with no account: its share was credited to the platform.
        _from_platform(order, amount)


def _from_platform(order, amount):
    """The platform gives back what it had of a fee the buyer got back. May
    take its balance below zero, as the coupons it grants do."""
    from .commission import platform_account

    platform = platform_account()
    Transaction.objects.create(
        user=platform, transaction_type='refund', amount=amount, status='completed', **_links(order))
    Wallet.objects.filter(pk=get_or_create_wallet(platform).pk).update(balance=F('balance') - amount)
