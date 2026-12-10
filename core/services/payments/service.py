"""Opening a payment, and settling one once the gateway confirms it.

The whole feature funnels through two functions here, so there is exactly one
place where money is created and exactly one rule about when it may be.

That rule: **money moves on `sync_intent`, never on a webhook body.** A webhook
only tells us to call `sync_intent`. See alqaseh.py for why — its signature
field is documented but its algorithm is not, so nothing in the payload can be
trusted. Re-asking the gateway over an authenticated channel costs one HTTP
call and removes the entire class of forged-callback fraud, including for
providers added later that might have no signature at all.
"""
import logging
import uuid
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core.models import (
    DepositRequest, PaymentIntent, Transaction, get_or_create_wallet,
)

from .base import ProviderError
from .registry import get_provider

logger = logging.getLogger(__name__)


def _absolute(request, path):
    """Builds a URL the *gateway* can reach, which is not the same as one the
    app can reach.

    `build_absolute_uri` reflects whatever host the client used — in
    development that is `10.0.2.2:8000`, the Android emulator's alias for the
    host machine. Handing that to Al Qaseh as a webhook target means the
    callback is fired into a private address and silently never arrives.

    So a public base URL wins when configured (a tunnel in development, the
    real domain in production), and reflection is only the fallback for a
    server that is already publicly addressable.
    """
    from django.conf import settings as django_settings

    base = (getattr(django_settings, "PAYMENT_PUBLIC_BASE_URL", "") or "").rstrip("/")
    if base:
        return "%s%s" % (base, path)
    return request.build_absolute_uri(path)


def topup_fee(amount):
    """What the gateway keeps of a wallet top-up of `amount`, in whole dinars.

    TOPUP_FEE_PERCENT of the amount; nothing below TOPUP_FEE_FREE_BELOW; and
    above TOPUP_FEE_FLAT_FROM the fee stops growing (it is that amount's fee).
    """
    amount = Decimal(amount)
    if amount < Decimal(settings.TOPUP_FEE_FREE_BELOW):
        return Decimal('0')
    base = min(amount, Decimal(settings.TOPUP_FEE_FLAT_FROM))
    fee = base * Decimal(settings.TOPUP_FEE_PERCENT) / 100
    return fee.quantize(Decimal('1'), rounding=ROUND_HALF_UP)


def create_intent(*, user, provider_name, amount, request,
                  purpose=PaymentIntent.PURPOSE_WALLET_TOPUP, description=""):
    """Opens a payment at the gateway and returns the saved [PaymentIntent].

    The row is written before the gateway is called: if the call fails or the
    response is lost in transit, we still hold a record with the reference the
    gateway may have seen, and support can reconcile it. Creating the row
    afterwards would lose exactly the payments most worth investigating.
    """
    provider = get_provider(provider_name)
    if not provider.is_configured:
        raise ProviderError("payment provider %r is not configured" % provider_name)

    currency = provider.currencies[0]
    intent = PaymentIntent.objects.create(
        user=user,
        provider=provider.name,
        purpose=purpose,
        amount=amount,
        fee=topup_fee(amount) if purpose == PaymentIntent.PURPOSE_WALLET_TOPUP else 0,
        currency=currency,
        description=description or "شحن المحفظة",
        reference="PI-%s" % uuid.uuid4().hex[:20],
    )

    try:
        created = provider.create_payment(
            intent=intent,
            redirect_url=_absolute(request, "/api/payments/return/"),
            webhook_url=_absolute(request, "/api/payments/webhook/%s/" % provider.name),
        )
    except ProviderError:
        intent.state = PaymentIntent.STATE_FAILED
        intent.failure_reason = "gateway rejected the create call"
        intent.save(update_fields=["state", "failure_reason", "updated_at"])
        raise

    intent.provider_payment_id = created.provider_payment_id
    intent.provider_token = created.provider_token
    intent.checkout_url = created.checkout_url
    intent.last_provider_response = created.raw
    intent.save(update_fields=["provider_payment_id", "provider_token",
                               "checkout_url", "last_provider_response",
                               "updated_at"])
    return intent


def sync_intent(intent):
    """Asks the gateway what happened, and settles the intent if it succeeded.

    Safe to call repeatedly and concurrently — the webhook and the app polling
    on return routinely race. The row is locked and `applied_at` is re-checked
    inside the transaction, so the wallet is credited exactly once.

    Returns the refreshed [PaymentIntent].
    """
    if intent.applied_at is not None:
        return intent

    provider = get_provider(intent.provider)
    status = provider.fetch_status(intent=intent)

    with transaction.atomic():
        # Re-read under a lock: another worker may have settled this row
        # between the fetch above and here.
        locked = PaymentIntent.objects.select_for_update().get(pk=intent.pk)
        locked.last_provider_response = status.raw
        locked.state = status.state

        if status.state != PaymentIntent.STATE_SUCCEEDED or locked.applied_at:
            locked.save(update_fields=["state", "last_provider_response", "updated_at"])
            return locked

        _apply(locked)

    return locked


def check_still_paid(intent):
    """Asks again about a payment already credited. A card holder who disputes
    the charge gets it back from the bank; the gateway then answers 'revoked',
    and nobody here would have known. Returns True when it was taken back.

    The wallet is not touched: what was bought with it is already someone's. A
    person decides, which is why they are told."""
    status = get_provider(intent.provider).fetch_status(intent=intent)
    if status.state not in (PaymentIntent.STATE_FAILED, PaymentIntent.STATE_CANCELLED):
        return False
    flagged = PaymentIntent.objects.filter(pk=intent.pk, reversed_at__isnull=True).update(
        reversed_at=timezone.now(), last_provider_response=status.raw)
    if flagged:
        logger.error("payment %s of user %s (%s) was taken back by the gateway",
                     intent.reference, intent.user_id, intent.amount)
        from core.models import User
        from core.notifications import notify_push
        for admin in User.objects.filter(is_active=True, is_superuser=True):
            notify_push(admin, "دفعة بطاقة أُلغيت بعد نجاحها",
                        "أعادت البوابة %s د.ع لصاحب البطاقة (%s، %s). راجع الحساب."
                        % ("{:,.0f}".format(intent.amount), intent.user.username, intent.reference),
                        data={"type": "general"})
    return bool(flagged)


def _apply(intent):
    """Credits what the payment bought. Caller holds the row lock."""
    if intent.purpose != PaymentIntent.PURPOSE_WALLET_TOPUP:
        # Unreachable today; guards the next purpose against silently
        # crediting a wallet it was never meant to touch.
        raise ProviderError("no handler for payment purpose %r" % intent.purpose)

    # The fee was fixed when the payment was opened: the customer was shown
    # it then, and a payment opened before a change of rate keeps its own.
    credited = intent.amount - intent.fee
    deposit = DepositRequest.objects.create(
        user=intent.user,
        amount=credited,
        fee=intent.fee,
        reference=intent.reference,
        status="completed",
        completed_at=timezone.now(),
    )
    wallet = get_or_create_wallet(intent.user)
    wallet.credit(credited)
    # The delivery fees they owe come out of it first.
    from core.money import dues
    dues.collect_later(intent.user)

    # What reached the wallet, not what the card paid: the card-money rule in
    # services/withdrawals.py (unspent_topups) counts this amount.
    Transaction.objects.create(
        user=intent.user,
        transaction_type="payment",
        amount=credited,
        status="completed",
    )

    intent.deposit = deposit
    intent.applied_at = timezone.now()
    intent.save(update_fields=["deposit", "applied_at", "state",
                               "last_provider_response", "updated_at"])
    logger.info("payment %s settled: charged %s, fee %s, credited %s to %s",
                intent.reference, intent.amount, intent.fee, credited, intent.user_id)
