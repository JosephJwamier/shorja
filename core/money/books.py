"""ما يجب أن يكون في حساب المنصة، وما عبر حافّته في يوم.

المنصة لا تملك مال المحافظ: هو دَينٌ عليها لأصحابه. فما يجب أن يكون في
الحساب البنكي هو كل ما تدين به:

    أرصدة المحافظ (كل الناس وشركات التوصيل)
  + رصيد حساب المنصة (عمولاتها، وقد يكون سالباً بعد دعم الكوبونات)
  + المحجوز في الضمان (مالٌ دُفع ولم يصل بائعه بعد)
  − النقد الذي جمعته شركات التوصيل ولم تسلّمه بعد (يُحسب في الضمان، وليس في البنك)

وكل حركة داخل النظام (شراء، تحرير للبائع، عمولة، استرداد، كوبون) تنقل المال
بين هذه البنود ولا تغيّر مجموعها. لا يغيّره إلا ما يعبر حافّة الحساب:
شحنٌ بالبطاقة، وتمويل كي كارد، ونقدٌ سلّمته شركة توصيل، وسحبٌ حُوِّل، وقيد
تصحيح من خارج النظام. لذلك:

    لقطة الليلة − لقطة البارحة = الداخل − الخارج في ذلك اليوم

وأي فرق بينهما مالٌ تحرّك بلا أثر: خطأ برمجي، أو تعديل مباشر في القاعدة،
أو بابٌ للمال لم يُحسب هنا. هذا هو فحص الدفاتر، والمطابقة مع البنك فوقه.

لا شيء هنا يكتب إلا take_snapshot.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

ZERO = Decimal('0.00')


def _total(queryset, field):
    return queryset.aggregate(t=Coalesce(Sum(field), ZERO))['t']


def day_bounds(day):
    """[start, end) of a Baghdad day, as aware datetimes."""
    start = timezone.make_aware(datetime.combine(day, time.min))
    return start, start + timedelta(days=1)


# ------------------------------------------------------------------ position

def escrow_parts():
    """Money paid in the app and not yet in anyone's wallet, by where it waits."""
    from core.models import Bid, DeliveryOrder, ItemTransfer, Reservation

    # Paid and not yet handed to the seller. amount_charged counts a
    # deposit-only order's cash once the courier confirms collecting it.
    orders = ZERO
    open_orders = Reservation.objects.filter(
        completed_at__isnull=False, payment_released_to_seller=False,
        status__in=('completed', 'confirmed', 'disputed'))
    for reservation in open_orders.select_related('item').prefetch_related('delivery_orders'):
        orders += reservation.amount_charged

    wholesale = ZERO
    for deal in ItemTransfer.objects.filter(status='active', escrow=True):
        wholesale += deal.held_amount

    # An auction's deposits: taken from each bidder's wallet once, given back
    # to the losers when it ends, and the winner's carried onto their order.
    auctions = ZERO
    paid = (Bid.objects.filter(deposit_paid=True, deposit_refunded=False)
            .values_list('auction_id', 'bidder_id', 'auction__bid_deposit').distinct())
    for _auction, _bidder, deposit in paid:
        auctions += deposit or ZERO
    # The winner's deposit waits on the order until they pay the rest.
    auctions += _total(Reservation.objects.filter(
        auction__isnull=False, completed_at__isnull=True, status='pending'), 'deposit_amount')

    # A trip back's fee, taken when a dispute refunded the buyer, until the
    # goods reach the seller (services/trip_terms.refund_by_ruling).
    trips = _total(DeliveryOrder.objects.filter(trip_held__gt=0, trip_paid__isnull=True), 'trip_held')

    return {'orders': orders, 'wholesale': wholesale, 'auctions': auctions, 'trips': trips,
            'total': orders + wholesale + auctions + trips}


def courier_cash():
    """Cash couriers collected for the platform and have not handed over:
    every delivery company's debt (couriers.total_debt). Netting and
    write-offs move a wallet by the same amount, so they need no flow."""
    from . import couriers
    return couriers.total_debt()


def position():
    """What the platform owes right now, and so what the bank should hold."""
    from core.models import Wallet
    from core.services.commission import platform_account

    platform_user = platform_account()
    wallets = _total(Wallet.objects.exclude(user=platform_user), 'balance')
    platform = Wallet.objects.filter(user=platform_user).values_list('balance', flat=True).first() or ZERO
    escrow = escrow_parts()
    cash = courier_cash()
    return {
        'wallets': wallets,
        'platform': platform,
        'escrow': escrow['total'],
        'escrow_parts': escrow,
        'courier_cash': cash,
        'expected': wallets + platform + escrow['total'] - cash,
    }


# ------------------------------------------------------------------ flows

def flows(start, end):
    """What crossed the account's edge in [start, end), each with its rows' count.

    `in` and `out` move the books (and so the continuity check). `bank_only`
    are things the bank sees and the books do not: a card payment the gateway
    took back after it became balance leaves the wallet credited, so the bank
    holds less than the books say until someone corrects it."""
    from core.models import (
        CashSettlement, DepositRequest, PaymentIntent, Transaction, WithdrawalRequest,
    )
    from .models import WalletCorrection

    topups = DepositRequest.objects.filter(status='completed', completed_at__gte=start, completed_at__lt=end)
    topup_net = _total(topups, 'amount')
    topup_fee = _total(topups, 'fee')
    financing = Transaction.objects.filter(
        transaction_type='installment', status='completed', created_at__gte=start, created_at__lt=end)
    # Cash actually handed over, on the day it was applied (a large one waits
    # for a second person first). Netting and write-offs are not cash.
    settlements = CashSettlement.objects.filter(
        kind=CashSettlement.KIND_CASH, status=CashSettlement.STATUS_APPLIED,
        applied_at__gte=start, applied_at__lt=end)
    paid_out = WithdrawalRequest.objects.filter(status='approved', reviewed_at__gte=start, reviewed_at__lt=end)
    earned = platform_earned(start, end)
    # What their owners were charged for Qi Card, and the difference from what
    # it took (core/money/withdraw_fees.py): together, what it took.
    charged = _total(paid_out, 'fee')
    corrections = WalletCorrection.objects.filter(
        status=WalletCorrection.STATUS_APPLIED, source=WalletCorrection.SOURCE_OUTSIDE,
        decided_at__gte=start, decided_at__lt=end)
    corrections_in = _total(corrections.filter(direction=WalletCorrection.DIRECTION_CREDIT), 'amount')
    corrections_out = _total(corrections.filter(direction=WalletCorrection.DIRECTION_DEBIT), 'amount')
    reversed_ = PaymentIntent.objects.filter(reversed_at__gte=start, reversed_at__lt=end)

    rows_in = [
        {'key': 'topups', 'title': 'شحن بالبطاقة (الصافي الذي دخل المحافظ)', 'amount': topup_net,
         'count': topups.count(), 'note': 'دفع الزبائن %s، وأخذت البوابة رسمها %s' % (
             _iqd(topup_net + topup_fee), _iqd(topup_fee))},
        {'key': 'financing', 'title': 'تمويل كي كارد للطلبات بالتقسيط', 'amount': _total(financing, 'amount'),
         'count': financing.count(), 'note': ''},
        {'key': 'courier_cash', 'title': 'نقد سلّمته شركات التوصيل', 'amount': _total(settlements, 'amount'),
         'count': settlements.count(), 'note': ''},
        {'key': 'corrections_in', 'title': 'قيود تصحيح: مال دخل من خارج النظام', 'amount': corrections_in,
         'count': corrections.filter(direction=WalletCorrection.DIRECTION_CREDIT).count(), 'note': ''},
    ]
    rows_out = [
        {'key': 'withdrawals', 'title': 'سحوبات حُوِّلت لأصحابها', 'amount': _total(paid_out, 'amount') - charged,
         'count': paid_out.count(), 'note': ''},
        {'key': 'withdrawal_fees', 'title': 'عمولة كي كارد على السحوبات', 'amount': charged + earned['transfer_loss'],
         'count': paid_out.filter(fee__gt=0).count(), 'note': 'خُصم من أصحابها %s' % _iqd(charged)},
        {'key': 'corrections_out', 'title': 'قيود تصحيح: مال خرج خارج النظام', 'amount': corrections_out,
         'count': corrections.filter(direction=WalletCorrection.DIRECTION_DEBIT).count(), 'note': ''},
    ]
    total_in = sum((r['amount'] for r in rows_in), ZERO)
    total_out = sum((r['amount'] for r in rows_out), ZERO)
    return {
        'in': rows_in, 'out': rows_out,
        'total_in': total_in, 'total_out': total_out, 'net': total_in - total_out,
        'gateway_fee': topup_fee,
        'bank_only': {'reversed_count': reversed_.count(), 'reversed_amount': _total(reversed_, 'amount')},
        'earned': earned,
    }


def platform_earned(start, end):
    """What the platform's account took in the window, by kind, less the coupons it paid."""
    from core.models import Transaction
    from core.services.commission import platform_account

    rows = Transaction.objects.filter(user=platform_account(), status='completed',
                                      created_at__gte=start, created_at__lt=end)

    def kind(name):
        return _total(rows.filter(transaction_type=name), 'amount')
    commission, fee, coupons = kind('commission'), kind('installment_fee'), kind('coupon_subsidy')
    # Cash of delivery companies the platform wrote off, less corrections the
    # other way (core/money/couriers.py): losses like any other. It pays for
    # nobody's trip, so there is nothing else here (services/trip_terms.py).
    courier_loss = kind('courier_write_off') - kind('courier_adjust')
    # Qi Card's fees on withdrawals above what people were charged for them.
    transfer_loss = kind('transfer_loss') - kind('transfer_gain')
    return {'commission': commission, 'installment_fee': fee, 'coupons': coupons,
            'courier_loss': courier_loss, 'transfer_loss': transfer_loss,
            'net': commission + fee - coupons - courier_loss - transfer_loss}


# ------------------------------------------------------------------ snapshots

def take_snapshot(kind, day=None, *, actual=None, entered_by=None):
    """Records the position now. A nightly one replaces that day's earlier
    nightly one (the task may run twice); bank checks are never replaced."""
    from .models import MoneySnapshot

    now = timezone.now()
    pos = position()
    values = {k: pos[k] for k in ('wallets', 'platform', 'escrow', 'courier_cash', 'expected')}
    if kind == MoneySnapshot.KIND_NIGHTLY:
        snap, _ = MoneySnapshot.objects.update_or_create(
            kind=kind, day=day, defaults={**values, 'taken_at': now})
        return snap
    snap = MoneySnapshot(kind=kind, day=timezone.localdate(now), taken_at=now,
                         actual=actual, entered_by=entered_by, **values)
    snap.refresh_open()
    snap.save()
    return snap


def nightly(day):
    from .models import MoneySnapshot

    return MoneySnapshot.objects.filter(kind=MoneySnapshot.KIND_NIGHTLY, day=day).first()


def continuity(day, now=None):
    """Did the books move by exactly what crossed the edge that day?

    From the snapshot closing the day before to the one closing this day;
    for today, to the live position now. None while the opening snapshot is
    missing (the first night after deploy)."""
    from .models import tolerance

    now = now or timezone.now()
    opening = nightly(day - timedelta(days=1))
    if opening is None:
        return None
    closing = nightly(day)
    if closing is not None:
        closing_expected, closing_at, live = closing.expected, closing.taken_at, False
    elif day == timezone.localdate(now):
        closing_expected, closing_at, live = position()['expected'], now, True
    else:
        return None
    moved = flows(opening.taken_at, closing_at)
    should = opening.expected + moved['net']
    drift = closing_expected - should
    return {
        'opening': opening.expected, 'closing': closing_expected, 'live': live,
        'net': moved['net'], 'should': should, 'drift': drift, 'ok': abs(drift) < tolerance(),
    }


def _iqd(amount):
    return '{:,.0f} د.ع'.format(amount or 0)
