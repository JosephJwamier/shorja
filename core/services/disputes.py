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
    create_return_delivery_order, get_active_delivery_company, presume_receipt,
)
from ..models import Dispute, Reservation
from ..uploads import validate_image
from ..wallet_utils import (
    cancel_pending_commission, claw_back_release, delivery_fee_in_pot,
    refund_to_buyer, release_promotions, release_reservation_payment, undo_sold_count,
)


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


def resolve_dispute(dispute, *, resolution_action, resolution='', admin_notes='',
                     partial_refund_amount=None):
    """
    Apply an admin's decision on a dispute: update its status/resolution
    fields and, for reservation-linked disputes, move money and settle the
    underlying reservation to match.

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

        # Reject actions that don't make sense before touching anything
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
            if partial_refund_amount > reservation.amount_charged - delivery_fee_in_pot(reservation):
                raise DisputeResolutionError('partial_refund_amount cannot exceed the amount charged')

        # The goods stay with the buyer under all three, so a delivered order
        # nobody confirmed is a received one, cash included.
        if reservation and resolution_action in ('pay_seller', 'no_action', 'partial_refund'):
            presume_receipt(reservation)

        dispute.status = 'resolved'
        dispute.resolution = resolution
        dispute.resolution_action = resolution_action
        dispute.admin_notes = admin_notes
        dispute.resolved_at = timezone.now()
        dispute.save()

        # Handle refund if approved
        if resolution_action == 'refund_buyer' and reservation:
            # amount_charged is 0 for a reservation that never reached
            # 'confirmed'/'completed' — nothing was ever taken from the
            # buyer, so there's nothing to move and no stock was held.
            refund_amount = reservation.amount_charged
            active_company = get_active_delivery_company()

            if refund_amount > 0 and active_company:
                # A return leg may already exist for this dispute — e.g. it
                # came from DeliveryOrderViewSet.refuse_receipt, which opens
                # a dispute AND schedules the return in the same call when
                # the buyer states a reason. Don't hand off a second one.
                return_order = reservation.delivery_orders.filter(
                    direction='return', dispute=dispute
                ).first()
                if return_order is None:
                    # The buyer may already hold the item physically (this is
                    # exactly the "damaged after receipt" case) — don't move
                    # any money yet. Hand a return leg to the delivery
                    # company; the refund fires from
                    # DeliveryOrderViewSet.pick_up once they confirm they
                    # took the item back from the buyer.
                    create_return_delivery_order(reservation, dispute=dispute)
                    # reservation stays 'disputed' until the return lands.
                elif return_order.status in ('picked_up', 'delivered'):
                    # The company already has the item back — this decision,
                    # just saved above, is the last piece needed. Execute
                    # the refund now instead of waiting on a pickup that
                    # already happened.
                    from ..delivery_utils import execute_return_refund
                    execute_return_refund(return_order)
                # else: still waiting on the company to confirm pickup — it
                # will refund then, now that resolution_action is saved as
                # 'refund_buyer' (see delivery_utils.execute_return_refund).
            else:
                if refund_amount > 0:
                    if reservation.payment_released_to_seller:
                        # Seller already holds the funds — claw them back
                        # first (raises ValueError if their balance can't
                        # cover it, which rolls back this whole resolution).
                        claw_back_release(reservation, refund_amount)
                    refund_to_buyer(
                        reservation, refund_amount,
                        reason='استرداد بعد نزاع #%d' % dispute.pk,
                    )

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
            # is not restored (unlike refund_buyer above).
            reservation.status = 'refunded'
            reservation.save(update_fields=['status'])

        refunded = (partial_refund_amount if resolution_action == 'partial_refund'
                    else reservation.amount_charged if reservation and resolution_action == 'refund_buyer'
                    else None)
        from ..notifications import notify_dispute_resolved

        def tell():
            try:
                notify_dispute_resolved(dispute, reservation, refunded)
            except Exception:
                import logging
                logging.getLogger(__name__).exception('dispute %s: result notice failed', dispute.pk)
        transaction.on_commit(tell)

    return dispute
