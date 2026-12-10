"""
Dispute resolution — the only place a Dispute's resolution_action is
allowed to move money. Both the DRF endpoint (DisputeViewSet.resolve) and
the admin resolution console (core/admin.py DisputeAdmin) call
resolve_dispute() so there is exactly one implementation of what "refund
the buyer" or "pay the seller" actually does — extracted from what used to
be inline in the view (Phase 3) so the admin console can't drift from the
API's behavior.
"""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from ..delivery_utils import (
    close_arrived, close_open_outbound, create_return_delivery_order, execute_return_refund, presume_receipt,
)
from ..models import Dispute, Reservation
from ..uploads import validate_image
from ..wallet_utils import (
    cancel_pending_commission, claw_back_release, delivery_fee_in_pot,
    refund_to_buyer, release_promotions, release_reservation_payment, undo_sold_count,
)
from . import trip_terms


class DisputeResolutionError(Exception):
    """A resolution_action that doesn't make sense for this dispute's
    current state (e.g. paying a seller who was never actually paid, or a
    partial refund larger than what the buyer was charged). Distinct from
    ValueError, which here means the money movement itself failed
    (insufficient balance) — see wallet_utils.debit_balance."""


MAX_REPLIES_EACH = 10
MAX_IMAGES_EACH = 5


def add_reply(dispute, author, text, images):
    """One side's reply. `dispute` is locked. Raises ValidationError."""
    from ..models import DisputeImage, DisputeReply
    from ..notifications import bidi_isolate, notify_push

    if dispute.status not in ('open', 'investigating'):
        raise ValidationError('حُسم هذا النزاع')
    if not text and not images:
        raise ValidationError('اكتب ردّك أو أرفق صورة')
    if len(text) > 3000:
        raise ValidationError('الرد 3000 حرف كحد أقصى')
    if DisputeReply.objects.filter(dispute=dispute, author=author).count() >= MAX_REPLIES_EACH:
        raise ValidationError('بلغت الحد الأقصى من الردود على هذا النزاع')
    sent = DisputeImage.objects.filter(reply__dispute=dispute, reply__author=author).count()
    if sent + len(images) > MAX_IMAGES_EACH:
        raise ValidationError('%d صور كحد أقصى لكل طرف' % MAX_IMAGES_EACH)
    for image in images:
        validate_image(image)
    reply = DisputeReply.objects.create(dispute=dispute, author=author, text=text)
    for image in images:
        DisputeImage.objects.create(reply=reply, image=image)
    other = dispute.defendant if author.pk == dispute.complainant_id else dispute.complainant
    transaction.on_commit(lambda: notify_push(
        other, 'رد جديد على النزاع',
        'أضاف الطرف الآخر رداً على نزاع "%s".' % bidi_isolate(dispute.title),
        data={'type': 'dispute_created', 'dispute_id': str(dispute.pk)}))
    return reply


def _rule_on_trips(dispute, reservation, outbound_payer, return_payer, cash_taken):
    """The goods go back and the buyer's money with them: who pays the company
    for bringing them and for taking them back is the admin's to say, each
    time. Writes it on the (unsaved) dispute. Never more on the buyer than the
    ruling gives back to them: they pay out of what they paid, and nobody pays
    for them."""
    trips = trip_terms.ruled_trips(reservation)
    payers = dict(Dispute.PAYER_CHOICES)
    for fee, payer, trip in ((trips.outbound, outbound_payer, 'أجرة التوصيل إلى الزبون'),
                             (trips.back, return_payer, 'أجرة الإرجاع إلى البائع')):
        if fee > 0 and payer not in payers:
            raise DisputeResolutionError('اختر من يدفع %s (%s د.ع): الزبون أم البائع' % (
                trip, '{:,.0f}'.format(fee)))
    if trips.cash > 0:
        if cash_taken is None:
            raise DisputeResolutionError(
                'الشركة سجّلت وصول الطلب ولم يؤكّد الزبون استلامه: حدّد هل دفع لها %s د.ع عند الباب' % (
                    '{:,.0f}'.format(trips.cash)))
        if cash_taken:
            presume_receipt(reservation)
    dispute.outbound_payer = outbound_payer if trips.outbound > 0 else ''
    dispute.return_payer = return_payer if trips.back > 0 else ''

    paid = trips.paid + (trips.cash if cash_taken else 0)
    amount = '{:,.0f}'.format
    if dispute.resolution_action == 'partial_refund' and dispute.refund_amount > paid:
        raise DisputeResolutionError('المبلغ أكبر مما دفعه الزبون (%s د.ع)' % amount(paid))
    on_buyer = sum(fee for fee, payer in ((trips.outbound, dispute.outbound_payer), (trips.back, dispute.return_payer))
                   if payer == trip_terms.BUYER)
    most = trip_terms.buyer_can_bear(reservation, dispute, paid)
    if on_buyer > most:
        raise DisputeResolutionError(
            'لا يُؤخذ من الزبون أكثر مما يعود إليه من ماله (%s د.ع)، وقد وضعت عليه أجرة %s د.ع: '
            'اجعل إحدى الرحلتين أو كلتيهما على البائع' % (amount(most), amount(on_buyer)))


def resolve_dispute(dispute, *, resolution_action, resolution='', admin_notes='',
                    partial_refund_amount=None, goods_back=False, outbound_payer='', return_payer='',
                    cash_taken=None):
    """
    Apply an admin's decision on a dispute: update its status/resolution
    fields and, for reservation-linked disputes, move money and settle the
    underlying reservation to match.

    How much the buyer gets back of their money is the admin's to say:
      refund_buyer          all of it
      refund_less_deposit   all but the deposit, which is the seller's
      partial_refund        `partial_refund_amount`, and the rest the seller's
      pay_seller, no_action none of it: the sale stands
    The first two send the goods back to the seller, and so does the third if
    `goods_back`. An order the buyer never took has its goods on their way
    back already: the first three always send them back, and the last two do
    not fit it (the seller had the goods and their price).

    When the goods go back the delivery company is paid for both trips:
    `outbound_payer` and `return_payer` ('buyer' or 'seller') say by whom, and
    must be given for each trip there is (trip_terms.ruled_trips). The buyer's
    come out of what goes back to them, so they must fit in it; the seller's
    out of their wallet, and what it lacks stays on them for the company. Except
    refund_less_deposit on an order refused at the door: that is a refusal
    without a reason, and the company's own terms settle its trip.
    `cash_taken`: whether the buyer paid at the door for a cash order marked
    arrived that they never confirmed.

    Raises DisputeResolutionError for a resolution_action that doesn't fit
    the reservation's current state (nothing is written in that case).
    Raises ValueError if the money movement itself fails, e.g. the seller's
    balance can't cover a clawback — the transaction rolls back, so the
    dispute is left exactly as it was before this call.
    """
    with transaction.atomic():
        # Decided under the lock: two admins, or one double click, would each
        # otherwise see an open dispute and each move the money.
        locked = Dispute.objects.select_for_update().get(pk=dispute.pk)
        if locked.status in ('resolved', 'closed'):
            raise DisputeResolutionError('حُسم هذا النزاع مسبقاً')
        reservation = None
        if locked.reservation_id:
            reservation = Reservation.objects.select_for_update().select_related(
                'item').get(pk=locked.reservation_id)
            dispute.reservation = reservation
            if reservation.status in ('refunded', 'cancelled'):
                raise DisputeResolutionError('سُوّي مال هذا الحجز مسبقاً')

        untaken = reservation is not None and trip_terms.came_back(trip_terms.outbound_leg(reservation))
        if resolution_action != 'partial_refund':
            goods_back = resolution_action in ('refund_buyer', 'refund_less_deposit')
        goods_back = reservation is not None and (goods_back or (
            untaken and resolution_action == 'partial_refund'))

        # Reject actions that don't make sense before touching anything
        if untaken and not goods_back:
            raise DisputeResolutionError(
                'الزبون لم يستلم الطلب والبضاعة عائدة إلى البائع، فلا يأخذ ثمنها أيضاً: '
                'اختر كم يعود للزبون من ماله')
        if resolution_action == 'pay_seller' and reservation and not reservation.completed_at:
            raise DisputeResolutionError(
                'لا يمكن الدفع للبائع — الزبون لم يُتمّ دفع الحجز بعد'
            )

        if resolution_action == 'partial_refund' and reservation:
            if partial_refund_amount is None:
                raise DisputeResolutionError('partial_refund_amount is required for partial_refund')
            if partial_refund_amount <= 0:
                raise DisputeResolutionError('مبلغ الاسترداد الجزئي يجب أن يكون أكبر من صفر')
            # The courier's fee was earned by the trip: only the goods' part
            # can be given back while the buyer keeps the goods.
            if not goods_back and (
                    partial_refund_amount > reservation.amount_charged - delivery_fee_in_pot(reservation)):
                raise DisputeResolutionError('partial_refund_amount cannot exceed the amount charged')

        # A cash order still with the courier has not been paid yet: settling
        # it for the seller released the deposit, then the courier delivered,
        # took the cash, and the seller never got it.
        if (reservation and reservation.is_deposit_only and not goods_back
                and reservation.delivery_orders.filter(
                    direction='outbound', status__in=('assigned', 'picked_up')).exists()):
            raise DisputeResolutionError(
                'الطلب ما زال مع شركة التوصيل ولم يُدفع ثمنه نقداً بعد — انتظر تسليمه أو تعذّره، '
                'أو احسم بإرجاع المال للزبون')

        # The goods stay with the buyer, so a delivered order nobody confirmed
        # is a received one, cash included.
        if reservation and not goods_back:
            presume_receipt(reservation)

        dispute.resolution_action = resolution_action
        dispute.goods_back = goods_back
        dispute.refund_amount = partial_refund_amount if resolution_action == 'partial_refund' else None
        dispute.outbound_payer = dispute.return_payer = ''
        if goods_back and not (untaken and resolution_action == 'refund_less_deposit'):
            _rule_on_trips(dispute, reservation, outbound_payer, return_payer, cash_taken)

        dispute.status = 'resolved'
        dispute.resolution = resolution
        dispute.admin_notes = admin_notes
        dispute.resolved_at = timezone.now()
        dispute.save()

        refunded = partial_refund_amount if resolution_action == 'partial_refund' and not goods_back else None
        if goods_back:
            # Where the goods are, before the trip out is closed: they may be
            # on the courier's way, or never have left the seller, and then
            # there is nothing to bring back.
            company = trip_terms.return_company(reservation)
            outbound = trip_terms.outbound_leg(reservation)
            on_the_way = outbound is not None and outbound.status == 'picked_up'
            close_open_outbound(reservation, 'حُسم النزاع بإعادة البضاعة إلى البائع')
            close_arrived(reservation, 'حُسم النزاع بإعادة البضاعة إلى البائع')
            # A return leg may already exist — e.g. it came from
            # DeliveryOrderViewSet.refuse_receipt, which opens a dispute AND
            # schedules the return in the same call when the buyer states a
            # reason. Don't hand off a second one.
            return_order = trip_terms.return_leg(reservation)
            if return_order is not None:
                if return_order.dispute_id != dispute.pk:
                    return_order.dispute = dispute
                    return_order.save(update_fields=['dispute'])
            elif company is not None:
                return_order = create_return_delivery_order(
                    reservation, dispute=dispute, collected=on_the_way)

            if return_order is not None:
                # No money moves while the buyer may still hold the item: the
                # refund fires from DeliveryOrderViewSet.pick_up once the
                # company confirms it took the item back, now that the
                # decision is saved (delivery_utils.execute_return_refund),
                # and the reservation stays 'disputed' until then. If the
                # company has the item already, that is now.
                if return_order.status in ('picked_up', 'delivered'):
                    refunded = execute_return_refund(return_order)
            else:
                # Raises ValueError if the seller, already paid, cannot cover
                # what must come back: the whole resolution rolls back.
                refunded, _trips = trip_terms.refund_by_ruling(
                    reservation, dispute, 'استرداد بعد نزاع #%d' % dispute.pk)

                # Stock was taken when the order was completed, even if
                # nothing was paid for it — restore it now. Handed over in
                # person, the piece is with the buyer and no courier brings it
                # back: the seller returns it to stock once it is in hand.
                if reservation.completed_at:
                    from ..models import ItemVariant
                    stock_variant = reservation.stock_variant
                    if reservation.handed_over_at:
                        from ..notifications import notify_goods_still_with_buyer
                        transaction.on_commit(lambda: notify_goods_still_with_buyer(reservation))
                    elif stock_variant is not None:
                        stock_variant = ItemVariant.objects.select_for_update().get(
                            pk=stock_variant.pk
                        )
                        stock_variant.return_stock(reservation.quantity)
                    from ledger.services import void_app_sale
                    void_app_sale(reservation, 'استرداد بعد نزاع')
                    undo_sold_count(reservation)
                cancel_pending_commission(reservation)

                reservation.status = 'refunded'
                reservation.save(update_fields=['status'])
                # The sale is undone: its coupon is the buyer's again.
                release_promotions(reservation)

        elif resolution_action == 'pay_seller' and reservation:
            if not reservation.payment_released_to_seller:
                release_reservation_payment(reservation)
            # Dispute resolved in the seller's favor — the sale is settled.
            reservation.status = 'confirmed'
            reservation.save(update_fields=['status'])

        elif resolution_action == 'no_action' and reservation:
            # Dispute dismissed — the sale stands as-is and the
            # seller gets paid normally, same as if no dispute had
            # ever been filed.
            if not reservation.payment_released_to_seller:
                release_reservation_payment(reservation)
            reservation.status = 'confirmed'
            reservation.save(update_fields=['status'])

        elif resolution_action == 'partial_refund' and reservation:
            if reservation.payment_released_to_seller:
                # Seller already holds the funds — claw back the
                # partial amount first.
                claw_back_release(reservation, partial_refund_amount)
                refund_to_buyer(
                    reservation, partial_refund_amount,
                    reason='استرداد جزئي بعد نزاع #%d' % dispute.pk,
                )
            else:
                refund_to_buyer(
                    reservation, partial_refund_amount,
                    reason='استرداد جزئي بعد نزاع #%d' % dispute.pk,
                )
                remainder = reservation.amount_charged - partial_refund_amount
                release_reservation_payment(reservation, amount=remainder)

            # The seller's book shows what the sale finally brought in.
            from ledger.services import reduce_app_sale
            reduce_app_sale(reservation, partial_refund_amount,
                            'استرداد جزئي بعد نزاع #%d' % dispute.pk)

            # Buyer keeps the item — this isn't a return, so stock
            # is not restored (unlike goods_back above).
            reservation.status = 'refunded'
            reservation.save(update_fields=['status'])

        from ..notifications import notify_dispute_resolved

        def tell():
            try:
                notify_dispute_resolved(dispute, reservation, refunded)
            except Exception:
                import logging
                logging.getLogger(__name__).exception('dispute %s: result notice failed', dispute.pk)
        transaction.on_commit(tell)

    return dispute
