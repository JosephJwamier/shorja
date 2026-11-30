"""Auto-bidding: a bidder names the most they will pay, and the platform
bids for them one step above whoever overtakes them, until that ceiling.

Runs inside place_bid's transaction, with the auction row already locked, so
it sees the same price every other bid sees. Each round places exactly one
real Bid row, so the history, deposits and notices are the ordinary ones.

Two ceilings meeting settle in two bids, not a step-by-step duel: the higher
ceiling wins at one step above the lower (capped at its own ceiling), and a
tie goes to whoever set theirs first.
"""
from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction

from ..models import AutoBid, Bid
from ..wallet_utils import debit_balance

# A ring of ceilings cannot loop forever: each round raises the price, and
# this bounds how many rounds one call may run.
MAX_ROUNDS = 20


@dataclass
class PlacedBid:
    bid: Bid
    previous: Bid | None
    old_price: Decimal


def bid_ceiling(auction, minimum_bid):
    """The highest single bid accepted now: a slip of the thumb, or a bid
    nobody means to pay, ends the auction for everyone else. Shared with
    place_bid so a typed bid and a ceiling are held to the same limit."""
    return max(auction.current_price * 5,
               auction.current_price + Decimal('1000000'), minimum_bid)


def record_bid(auction, user, amount):
    """One bid, with everything a bid means: the deposit on a first bid,
    the winning flag moved, the price raised. Raises ValueError when the
    deposit cannot be paid. Returns a PlacedBid."""
    already_paid = Bid.objects.filter(auction=auction, bidder=user, deposit_paid=True).exists()
    if not already_paid and auction.bid_deposit > 0:
        debit_balance(user=user, amount=auction.bid_deposit, transaction_type='deposit', auction=auction)
    previous = Bid.objects.filter(auction=auction, is_winning=True).first()
    bid = Bid.objects.create(
        auction=auction, bidder=user, amount=amount,
        deposit_paid=(already_paid or auction.bid_deposit > 0), is_winning=True)
    Bid.objects.filter(auction=auction).exclude(id=bid.id).update(is_winning=False)
    old_price = auction.current_price
    auction.current_price = amount
    auction.save(update_fields=['current_price'])
    return PlacedBid(bid=bid, previous=previous, old_price=old_price)


def _live_ceiling(auction, user_id):
    return AutoBid.objects.filter(auction=auction, user_id=user_id, is_active=True).first()


def run_auto_bids(auction):
    """Answers the current leader on behalf of every ceiling still above the
    price. Call with the auction row locked. Returns (placed, exhausted):
    the bids made, and the AutoBid rows switched off because the price
    passed them (their owners are told once, after the commit)."""
    placed, exhausted = [], []
    for _ in range(MAX_ROUNDS):
        lead = Bid.objects.filter(auction=auction, is_winning=True).select_related('bidder').first()
        next_min = auction.current_price + auction.minimum_increment
        lead_user_id = lead.bidder_id if lead else None

        # Ceilings the price has now passed are done for.
        passed = list(AutoBid.objects.filter(auction=auction, is_active=True, max_amount__lt=next_min)
                      .exclude(user_id=lead_user_id))
        for row in passed:
            row.is_active = False
            row.save(update_fields=['is_active', 'updated_at'])
            exhausted.append(row)

        challenger = (AutoBid.objects.filter(auction=auction, is_active=True, max_amount__gte=next_min)
                      .exclude(user_id=lead_user_id)
                      .order_by('-max_amount', 'created_at').select_related('user').first())
        if challenger is None:
            break

        lead_auto = _live_ceiling(auction, lead_user_id) if lead_user_id else None
        lead_cap = lead_auto.max_amount if lead_auto else auction.current_price
        challenger_first = lead_auto is None or challenger.created_at < lead_auto.created_at

        if challenger.max_amount > lead_cap or (challenger.max_amount == lead_cap and challenger_first
                                                and lead_auto is not None):
            # The challenger takes the lead, at one step above what the
            # leader would go to, never past its own ceiling.
            who, amount = challenger.user, max(next_min, min(challenger.max_amount,
                                                             lead_cap + auction.minimum_increment))
        else:
            # The leader's ceiling is higher (or set first): it answers at
            # one step above the challenger's ceiling, capped at its own,
            # and the challenger is out.
            who, amount = lead.bidder, max(next_min, min(lead_cap,
                                                         challenger.max_amount + auction.minimum_increment))
            challenger.is_active = False
            challenger.save(update_fields=['is_active', 'updated_at'])
            exhausted.append(challenger)

        try:
            with transaction.atomic():
                placed.append(record_bid(auction, who, amount))
        except ValueError:
            # No balance for the deposit: that ceiling cannot bid.
            row = AutoBid.objects.get(auction=auction, user=who)
            row.is_active = False
            row.save(update_fields=['is_active', 'updated_at'])
            exhausted.append(row)
    return placed, exhausted
