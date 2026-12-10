"""
ReSell Trust - Delivery hand-off helpers

The platform does not manage the delivery company's drivers or internal
dispatch. A DeliveryOrder hands off the pickup/dropoff info needed and the
company reports back coarse status (picked up / delivered) through its one
linked account. These helpers build that hand-off and execute the
return-triggered refund used by refused deliveries and won disputes.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import (
    DeliveryBatch, DeliveryCompany, DeliveryOrder, Item, Location, Transaction,
)
from .notifications import (
    notify_delivery_assigned,
    notify_refusal_settled,
    notify_return_pickup_assigned,
    notify_return_refund_released,
)
from .services import dispatch, trip_terms
from .wallet_utils import (
    cancel_pending_commission, claw_back_release, credit_earnings, refund_to_buyer,
)


def get_active_delivery_company():
    """Whether any company takes orders now, and the first of them. Which one
    carries a given order is services.dispatch's to say."""
    return next(iter(dispatch.companies()), None)


def _party_location(user):
    """Where this user ships from: their store's declared location if they
    set one, else their primary personal address."""
    store_location = getattr(getattr(user, 'store', None), 'default_location', None)
    if store_location is not None and store_location.is_active:
        return store_location
    return (
        Location.objects.filter(user=user, is_active=True)
        .order_by('-is_primary', '-created_at')
        .first()
    )


def resolve_pickup(item):
    """(location, custodian, contact) for collecting `item`.

    Ownership and custody are different questions, and delivery needs both.
    A wholesale transfer moves ownership with a click while the goods stay
    in the original seller's warehouse (see ItemTransfer: "The stock
    physically stays in the owner's warehouse"). Asking only "who owns
    this?" — as every caller here used to — sends the driver to the
    reseller's own address while the goods sit in another governorate, and
    prices the trip from the wrong city too.

    While a transfer is still running, the goods are at the original
    seller's store and that seller is the custodian (الخازن); the reseller
    remains the party the platform and the driver deal with. Once the term
    ends, custody follows ownership and the reseller's own address applies —
    which is also what happens for an item that was never transferred.

    `custodian` is None whenever the owner is holding their own goods.
    """
    contact = item.current_holder or item.owner
    # Shipped from abroad: the goods land at the seller's receiving point in
    # Iraq (an agent or a warehouse), never at the store's own address — the
    # driver goes there, and the fee is priced from its governorate.
    if item.ships_from_abroad:
        receiving = item.abroad_receiving_location
        if receiving is not None and receiving.is_active:
            return receiving, None, contact
    transfer = (
        item.acquired_via_transfer
        .filter(status='active')
        .select_related('from_user')
        .order_by('-approved_at')
        .first()
    )
    # Held money means the goods were not handed over, term or no term.
    if transfer is not None and (transfer.held_quantity or not transfer.term_has_ended()):
        custodian = transfer.from_user
        location = _party_location(custodian)
        if location is not None:
            return location, custodian, contact
        # A custodian with no address on file is worse than useless to a
        # driver — fall through to the owner rather than dispatch to nothing.
    return _party_location(contact), None, contact


def pickup_governorate(item):
    """The governorate the goods actually ship FROM — what the delivery
    tariff must be priced against."""
    location, _, _ = resolve_pickup(item)
    return location.state if location else ''


def compute_delivery_fee(reservation):
    """
    What its delivery company (dispatch.company_for, kept on the reservation)
    charges for this reservation's delivery, based on whether the seller and
    the buyer's delivery address fall in the same governorate. Charged to the buyer in full at
    ReservationViewSet.complete (via complete_reservation), regardless of
    payment_type — see Reservation.delivery_fee. Returns 0 if there's no
    active company or no delivery address to compare against. Defaults to
    the (more conservative) inter-governorate rate if the seller has no
    location on file to compare — better to not under-charge the buyer
    relative to what the company will actually invoice for.
    """
    if not reservation.delivery_location_id:
        return Decimal('0.00')
    company = dispatch.company_for(reservation)
    if company is None:
        return Decimal('0.00')

    from_gov = pickup_governorate(reservation.item)
    to_gov = reservation.delivery_location.state
    return quote_delivery_fee(company, from_gov, to_gov, reservation.item.package_size)


def quote_delivery_fee(company, from_governorate, to_governorate, package_size):
    """The company's price for one route and size.

    Most specific active DeliveryRate row wins; a blank field on a row is a
    wildcard. Fallback order is therefore: exact (from, to, size) → (from,
    to, *) → (*, to, size) … → (*, *, *) → the company's two flat fees,
    which keep working for a company that never filled the table. An
    unknown seller governorate matches only wildcard rows and, at the very
    end, the conservative inter-governorate flat fee.
    """
    candidates = [
        r for r in company.rates.filter(is_active=True)
        if (not r.from_governorate or r.from_governorate == from_governorate)
        and (not r.to_governorate or r.to_governorate == to_governorate)
        and (not r.package_size or r.package_size == package_size)
    ]
    if candidates:
        best = max(candidates, key=lambda r: (r.specificity, -float(r.fee)))
        return best.fee
    if from_governorate and from_governorate == to_governorate:
        return company.intra_governorate_fee
    return company.inter_governorate_fee


def create_outbound_delivery_order(reservation, company=None):
    """Hand a paid reservation's fulfilment off to `company`, or to the one
    dispatch chose for it."""
    item = reservation.item
    pickup, custodian, seller = resolve_pickup(item)
    if company is None:
        company = dispatch.company_to_send(reservation)
    else:
        dispatch.remember(reservation, company)

    dropoff = reservation.delivery_location

    cash_to_collect = Decimal('0.00')
    if reservation.is_deposit_only:
        # Deposit-only defers the delivery fee to COD too — see
        # wallet_utils.complete_reservation, which only charges it in-app
        # for a full payment.
        cash_to_collect = reservation.total_price - reservation.deposit_amount + reservation.delivery_fee

    # The platform's cut of this trip's fee, frozen now so a later
    # renegotiation with the company never re-prices a dispatched trip.
    from .services.commission import delivery_commission_for
    commission_percent, commission_amount = delivery_commission_for(
        company, reservation.delivery_fee)

    # On COD the company nets its own earnings straight out of the cash it
    # collects — it keeps (fee - commission) and hands the platform the
    # rest. cash_to_collect stays the gross the buyer pays; this is what
    # the platform's books actually chase.
    cash_due_to_platform = Decimal('0.00')
    if cash_to_collect > 0:
        cash_due_to_platform = cash_to_collect - reservation.delivery_fee + commission_amount

    bearer, bearer_percent = trip_terms.terms_for(company, 'outbound')
    order = DeliveryOrder.objects.create(
        reservation=reservation,
        direction='outbound',
        company=company,
        trip_bearer=bearer,
        trip_bearer_percent=bearer_percent,
        status='assigned',
        from_name=(pickup.contact_person if pickup else seller.username),
        from_phone=(pickup.contact_phone if pickup else seller.phone) or '',
        from_address=(pickup.get_full_address() if pickup else ''),
        from_lat=(pickup.latitude if pickup else None),
        from_lng=(pickup.longitude if pickup else None),
        from_governorate=(pickup.state if pickup else ''),
        to_name=(dropoff.contact_person if dropoff else reservation.buyer.username),
        to_phone=(dropoff.contact_phone if dropoff else reservation.buyer.phone) or '',
        to_address=(dropoff.get_full_address() if dropoff else ''),
        to_lat=(dropoff.latitude if dropoff else None),
        to_lng=(dropoff.longitude if dropoff else None),
        item_summary=item.title,
        quantity=reservation.quantity,
        # The driver is going to the custodian's warehouse but the platform's
        # counterparty is the reseller, so from_name/from_phone stay the
        # reseller's. Without this line the driver would arrive at a gate
        # whose keeper is not the person on the order.
        special_notes=(f'البضاعة مخزّنة لدى: {custodian.username}'
                       + (f' — {custodian.phone}' if custodian.phone else '')
                       if custodian else ''),
        cash_to_collect=cash_to_collect,
        cash_due_to_platform=cash_due_to_platform,
        delivery_fee=reservation.delivery_fee,
        platform_commission_percent=commission_percent,
        platform_commission_amount=commission_amount,
    )
    notify_delivery_assigned(order)
    return order


def pack_into_delivery_groups(reservations, max_units):
    """
    Greedily bins reservations into the fewest groups that each stay within
    max_units of combined Item.package_units (first-fit-decreasing) — so a
    seller's oversized batch still ships, just as more than one trip,
    instead of being rejected outright. Callers have already checked these
    reservations share the same seller/buyer/delivery address.
    """
    sized = sorted(reservations, key=lambda r: r.item.package_units, reverse=True)

    groups = []  # list of {'reservations': [...], 'units': int}
    for reservation in sized:
        units = reservation.item.package_units
        for group in groups:
            if group['units'] + units <= max_units:
                group['reservations'].append(reservation)
                group['units'] += units
                break
        else:
            groups.append({'reservations': [reservation], 'units': units})

    return [group['reservations'] for group in groups]


def combine_deliveries(reservations, company):
    """
    Bundle a group of same-seller/same-buyer/same-address reservations
    (already validated by the caller — completed, not yet sent to delivery,
    combined package_units within company.max_combined_units) into one
    DeliveryBatch. Still creates one DeliveryOrder per reservation exactly
    like create_outbound_delivery_order — per-item status/refusal/dispute
    tracking is untouched — but only the first reservation keeps its
    charged delivery_fee; the platform only actually owes the company one
    fee for the trip. The rest are waived: refunded from the buyer's wallet
    if the fee was already charged in-app, or simply left off their COD
    collection if deposit-only (both handled by zeroing
    Reservation.delivery_fee before create_outbound_delivery_order runs, so
    its existing cash_to_collect/delivery_fee computation just falls out
    correctly with no separate case needed here).

    Returns (batch, delivery_orders, total_refunded). Caller wraps in
    transaction.atomic().
    """
    fee_carrier = reservations[0]
    batch = DeliveryBatch.objects.create(
        buyer=fee_carrier.buyer,
        delivery_location=fee_carrier.delivery_location,
        company=company,
        combined_fee=fee_carrier.delivery_fee,
    )

    orders = []
    total_refunded = Decimal('0.00')
    for reservation in reservations:
        if reservation is not fee_carrier and reservation.delivery_fee > 0:
            waived_fee = reservation.delivery_fee
            if not reservation.is_deposit_only:
                refund_to_buyer(
                    reservation, waived_fee,
                    reason='أجرة توصيل مكرّرة — حجز #%d' % reservation.pk,
                )
                total_refunded += waived_fee
            reservation.delivery_fee = Decimal('0.00')
            reservation.save(update_fields=['delivery_fee'])

        order = create_outbound_delivery_order(reservation, company)
        order.batch = batch
        order.save(update_fields=['batch'])
        orders.append(order)

    return batch, orders, total_refunded


def merge_key(reservation, pickup_cache=None):
    """أيّ رحلة توصيل يركبها هذا الطلب، أو None إن لم يكن ينتظر رحلة.

    طلبات المشتري نفسه من البائع نفسه، إلى العنوان نفسه، تُستلم من المكان
    نفسه — تخرج معاً: سائق واحد وأجرة واحدة. والمفتاح يقول هذا بالضبط،
    فطلبان بمفتاح واحد رحلة واحدة. مكان الاستلام جزء منه لأن بضاعة البائع
    الواحد قد تكون في مخزنين (عند خازن بعد تحويل جملة، أو في نقطة استلام
    طلبات الخارج): رحلة واحدة لا تمرّ على مكانين بأجرة واحدة.

    لا مفتاح إلا للطلب المدفوع الذي لم يخرج بعد — لا شيء غيره يلحق برحلة.
    ويتجاهل ship_separately عمداً: الطلب المفصول يبقى يعرف رحلته، فيعرض
    التطبيق «إعادة الدمج» عليه حين يكون له رفاق.

    `pickup_cache` (قاموس بمعرّف المنتج) يوفّر حساب مكان الاستلام حين يسأل
    طلب واحد عن طلبات كثيرة للمنتج نفسه.
    """
    if (reservation.status != 'completed' or not reservation.delivery_location_id
            or reservation.handed_over_at or reservation.abroad_dispatch_refusal()):
        return None
    if any(o.direction == 'outbound' for o in reservation.delivery_orders.all()):
        return None
    item = reservation.item
    if pickup_cache is not None and item.pk in pickup_cache:
        pickup = pickup_cache[item.pk]
    else:
        pickup = resolve_pickup(item)[0]
        if pickup_cache is not None:
            pickup_cache[item.pk] = pickup
    if pickup is None:
        return None
    seller_id = item.current_holder_id or item.owner_id
    return f'{seller_id}-{reservation.buyer_id}-{reservation.delivery_location_id}-{pickup.pk}'


def merge_siblings(reservation):
    """الطلبات التي تخرج مع `reservation` في رحلة واحدة، وهو أولها.

    [reservation] وحده إن لم يكن له مفتاح أو فصله البائع. بلا قفل:
    send_to_delivery يقفلها كلها ثم ينظر فيها مرة ثانية.
    """
    from .models import Reservation

    if reservation.ship_separately:
        return [reservation]
    cache = {}
    key = merge_key(reservation, cache)
    if key is None:
        return [reservation]
    seller_id = reservation.item.current_holder_id or reservation.item.owner_id
    candidates = (
        Reservation.objects
        .filter(status='completed', buyer_id=reservation.buyer_id,
                delivery_location_id=reservation.delivery_location_id,
                ship_separately=False, handed_over_at__isnull=True)
        .filter(Q(item__current_holder_id=seller_id)
                | Q(item__current_holder__isnull=True, item__owner_id=seller_id))
        .exclude(pk=reservation.pk)
        .exclude(delivery_orders__direction='outbound')
        .select_related('item', 'buyer', 'delivery_location')
        .prefetch_related('delivery_orders')
        .order_by('pk')
    )
    return [reservation] + [r for r in candidates if merge_key(r, cache) == key]


def presume_receipt(reservation):
    """The goods reached the buyer's door, the buyer neither refused nor
    disputed them, and the sale is being settled without their tap: record the
    receipt they never confirmed, and with it the cash the courier took.

    Releasing on 'delivered' alone paid the seller the deposit only: the cash
    counts once the order says it was collected, and after release nothing
    ever looked at it again. Returns the order if cash was recorded.
    Call inside transaction.atomic(), before the release."""
    order = DeliveryOrder.objects.select_for_update().filter(
        reservation=reservation, direction='outbound', status='delivered').first()
    if order is None:
        return None
    return order if record_receipt(order) else None


def close_open_outbound(reservation, reason):
    """The order's money went back to the buyer: the trip still on its way to
    them is over. Left open, the courier could still deliver it and the
    inbox counted it late forever. Returns how many legs were closed."""
    return DeliveryOrder.objects.filter(
        reservation=reservation, direction='outbound', status__in=('assigned', 'picked_up'),
    ).update(status='cancelled', failure_reason=reason)


def close_arrived(reservation, reason):
    """A ruling sent the goods back from a buyer who never confirmed them: the
    order marked arrived waits for nobody's tap any more. Left as it was, its
    unpaid cash counted as in the courier's hand forever."""
    return DeliveryOrder.objects.filter(
        reservation=reservation, direction='outbound', status='delivered',
    ).update(status='confirmed', confirmed_at=timezone.now(), failure_reason=reason)


def record_receipt(order):
    """Marks a locked 'delivered' order received. True if cash changed hands."""
    now = timezone.now()
    order.status = 'confirmed'
    order.confirmed_at = now
    fields = ['status', 'confirmed_at']
    if order.cash_to_collect > 0:
        order.cash_collected = True
        order.cash_collected_at = now
        fields += ['cash_collected', 'cash_collected_at']
    order.save(update_fields=fields)
    if order.cash_collected and order.company_id:
        # The company now owes it: start its clock if nothing older runs.
        DeliveryCompany.objects.filter(pk=order.company_id, cash_since__isnull=True).update(cash_since=now)
        # After the commit: an entry locks the company and then its orders, and
        # here the order is already locked.
        company_id = order.company_id
        transaction.on_commit(lambda: _cover_collected(company_id), robust=True)
    return order.cash_collected


def _cover_collected(company_id):
    from .money import couriers
    couriers.cover_collected(company_id)


def hand_over_batch_fee(reservation, order, at_door=False):
    """`reservation` is being cancelled out of a combined trip whose one fee it
    carries. The trip still runs for the others, so one of them takes the fee
    over; otherwise the courier drives for nothing.

    `at_door`: it was refused or could not be delivered, instead of cancelled.
    The trip may have succeeded for the others, so one of them may be at the
    buyer's already; and this leg keeps no fee, so nobody pays it again as a
    failed trip (services.trip_terms). Cash the courier already took for one
    of them cannot grow by a fee the buyer had paid in the app.

    Prepaid to prepaid, the fee the buyer already paid moves with it (and is
    left out of the refund). To a cash order it is collected at the door, and a
    prepaid carrier's own fee is refunded with the rest. A cash carrier is never
    moved onto a prepaid order: nobody ever paid that fee.
    Call inside transaction.atomic(), before the refund is computed."""
    from .services.commission import delivery_commission_for
    from .services.installments.service import live_plan_for

    if order is None or not order.batch_id or reservation.delivery_fee <= 0:
        return
    running = Q(status__in=['assigned', 'picked_up'])
    if at_door:
        running |= Q(status='delivered') | Q(status='confirmed', reservation__is_deposit_only=False)
    others = list(DeliveryOrder.objects.select_for_update().select_related('reservation').filter(
        running, batch_id=order.batch_id, direction='outbound',
        reservation__status='completed').exclude(reservation=reservation).order_by('pk'))
    cash = [o for o in others if o.reservation.is_deposit_only
            and (o.status != 'delivered' or reservation.is_deposit_only)]
    prepaid = [o for o in others if not o.reservation.is_deposit_only
               and not o.reservation.payment_released_to_seller
               and live_plan_for(o.reservation) is None]
    financed = live_plan_for(reservation) is not None
    moved = not reservation.is_deposit_only and not financed and bool(prepaid)
    heir = prepaid[0] if moved else (cash[0] if cash else None)
    if heir is None:
        return

    fee = reservation.delivery_fee
    percent, commission = delivery_commission_for(heir.company, fee)
    heir.delivery_fee = fee
    heir.platform_commission_percent = percent
    heir.platform_commission_amount = commission
    if not moved:
        heir.cash_to_collect += fee
        heir.cash_due_to_platform = heir.cash_to_collect - fee + commission
    heir.save(update_fields=['delivery_fee', 'platform_commission_percent',
                             'platform_commission_amount', 'cash_to_collect',
                             'cash_due_to_platform'])
    heir.reservation.delivery_fee = fee
    heir.reservation.save(update_fields=['delivery_fee'])
    if at_door:
        order.delivery_fee = order.platform_commission_amount = Decimal('0.00')
        if order.cash_to_collect > 0:
            order.cash_to_collect -= fee
            order.cash_due_to_platform = order.cash_to_collect
        order.save(update_fields=['delivery_fee', 'platform_commission_amount',
                                  'cash_to_collect', 'cash_due_to_platform'])
    if moved or (at_door and reservation.is_deposit_only):
        reservation.delivery_fee = Decimal('0.00')
        reservation.save(update_fields=['delivery_fee'])


def create_return_delivery_order(reservation, dispute=None, collected=False):
    """
    Spawn the reverse leg (buyer -> seller) for a refused delivery or a
    dispute resolved in the buyer's favour. The refund itself only fires
    once the company confirms it took the item back — see
    execute_return_refund, called from the return leg's pick-up action.

    `collected`: the courier never handed the goods over, so they are with it
    already and the buyer has nothing to give back.
    """
    item = reservation.item
    # A return goes back to the warehouse the goods came out of — the
    # custodian's while a transfer is running, the owner's otherwise.
    dropoff, custodian, seller = resolve_pickup(item)
    company = dispatch.company_to_return(reservation)

    pickup = reservation.delivery_location  # the buyer's address is now the pickup point

    bearer, bearer_percent = trip_terms.terms_for(company, 'return')
    order = DeliveryOrder.objects.create(
        reservation=reservation,
        direction='return',
        company=company,
        trip_bearer=bearer,
        trip_bearer_percent=bearer_percent,
        platform_commission_percent=company.platform_commission_percent if company else Decimal('0.00'),
        dispute=dispute,
        status='picked_up' if collected else 'assigned',
        picked_up_at=timezone.now() if collected else None,
        from_name=(pickup.contact_person if pickup else reservation.buyer.username),
        from_phone=(pickup.contact_phone if pickup else reservation.buyer.phone) or '',
        from_address=(pickup.get_full_address() if pickup else ''),
        from_lat=(pickup.latitude if pickup else None),
        from_lng=(pickup.longitude if pickup else None),
        from_governorate=(pickup.state if pickup else ''),
        to_name=(dropoff.contact_person if dropoff else seller.username),
        to_phone=(dropoff.contact_phone if dropoff else seller.phone) or '',
        to_address=(dropoff.get_full_address() if dropoff else ''),
        to_lat=(dropoff.latitude if dropoff else None),
        to_lng=(dropoff.longitude if dropoff else None),
        item_summary=item.title,
        quantity=reservation.quantity,
    )
    if collected:
        notify_delivery_assigned(order)
    else:
        notify_return_pickup_assigned(order)
    return order


def execute_return_refund(delivery_order):
    """
    Called when a return leg reaches 'picked_up' — the company now has
    physical custody of the item back from the buyer. What happens to the
    money from here depends entirely on whether this return is tied to a
    Dispute (delivery_order.dispute_id):

    - Tied to a dispute (buyer stated a reason when refusing, or this is a
      dispute that sent the goods back — see DisputeViewSet.resolve): an
      admin already decided the outcome, or will via that same resolve
      flow. What the ruling says of the buyer's money goes back, less the
      trips it put on them: services.trip_terms.refund_by_ruling.

    - Not tied to a dispute (plain refusal at the door, no reason given), or
      the complaint was turned down: the buyer forfeits their commitment, the
      deposit. It is the seller's, the rest of the money goes back to the
      buyer, and the delivery company bears its trip. Under other terms
      (DeliveryCompany.refused_bearer) the trip may be paid first out of what
      the buyer paid: trip_terms.kept_on_refusal.

    Returns what went back to the buyer, or None if it decided nothing.
    Caller is responsible for wrapping this in transaction.atomic().
    """
    reservation = delivery_order.reservation
    dispute = delivery_order.dispute

    if dispute is not None and not (dispute.status == 'resolved' and dispute.sends_goods_back):
        # Physical custody is confirmed, but there's no refund decision to
        # act on yet: the dispute is still open/investigating, or it was ruled
        # some other way and resolve_dispute settled the money itself.
        # Nothing more to do here — see resolve_dispute, which re-checks this
        # same return order once the ruling is made.
        return

    if reservation.status == 'refunded':
        # A dispute over an order nothing was charged for is settled on the
        # spot (resolve_dispute); the goods arriving later change nothing, and
        # would be counted back into stock a second time.
        return

    reason = 'إرجاع المنتج — حجز #%d' % reservation.pk
    if dispute is not None and not trip_terms.without_reason(reservation, dispute):
        refund_amount, trips = trip_terms.refund_by_ruling(reservation, dispute, reason)
    else:
        refund_amount, trips = _settle_plain_refusal(reservation, reason), Decimal('0.00')

    # Goods left when the order was completed, whatever was paid for them: on a
    # zero-deposit order nothing was, and its pieces never came back.
    if reservation.completed_at:
        from .models import ItemVariant
        stock_variant = reservation.stock_variant
        if stock_variant is not None:
            stock_variant = ItemVariant.objects.select_for_update().get(pk=stock_variant.pk)
            stock_variant.return_stock(reservation.quantity)
        from ledger.services import void_app_sale
        void_app_sale(reservation, 'أُعيد الطلب')
        from .wallet_utils import undo_sold_count
        undo_sold_count(reservation)
        item = Item.objects.select_for_update().get(id=reservation.item_id)
        # An auction's listing already ended when it was won — release the
        # item back to draft rather than 'active' (there's no live listing
        # selling it anymore, unlike a fixed-price/live-session item).
        if item.status != 'archived':
            item.status = 'draft' if reservation.auction_id else 'active'
            item.save(update_fields=['status'])

    cancel_pending_commission(reservation)
    reservation.status = 'refunded'
    reservation.save(update_fields=['status'])
    # The goods came back and the money with them: the coupon too.
    from .wallet_utils import release_promotions
    release_promotions(reservation)

    notify_return_refund_released(reservation, refund_amount, trips)
    return refund_amount


def refusal_split(reservation):
    """(to the buyer, to the seller, to the company) of what the buyer paid in
    the app, when they refused the order without a reason."""
    charged = reservation.amount_charged
    deposit = min(reservation.deposit_amount, charged)
    fee = min(trip_terms.kept_on_refusal(trip_terms.outbound_leg(reservation)), charged)
    if reservation.is_deposit_only:
        return charged - deposit, deposit - fee, fee
    fee = min(fee, charged - deposit)
    return charged - deposit - fee, deposit, fee


def _settle_plain_refusal(reservation, reason):
    """execute_return_refund's money for a refusal with no complaint, or one
    turned down. Returns what went back to the buyer."""
    outbound = trip_terms.outbound_leg(reservation)
    refund_amount, to_seller, fee = refusal_split(reservation)
    forfeited = to_seller + fee

    if refund_amount > 0:
        if reservation.payment_released_to_seller:
            claw_back_release(reservation, refund_amount)
        refund_to_buyer(reservation, refund_amount, reason=reason)

    if forfeited > 0:
        Transaction.objects.create(
            user=reservation.buyer,
            transaction_type='penalty',
            amount=forfeited,
            status='completed',
            item=reservation.item,
            reservation=reservation,
            auction=reservation.auction,
        )
        credit_earnings(
            user=reservation.item.owner,
            amount=to_seller,
            transaction_type='payout',
            item=reservation.item,
            reservation=reservation,
        )
        reservation.payment_released_to_seller = True
        reservation.payment_released_at = timezone.now()
        reservation.save(update_fields=['payment_released_to_seller', 'payment_released_at'])
        transaction.on_commit(lambda: notify_refusal_settled(
            reservation, to_seller, fee if reservation.is_deposit_only else Decimal('0.00')), robust=True)

    trip_terms.settle(outbound, kept=fee)
    return refund_amount
