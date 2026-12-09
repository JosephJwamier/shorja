"""«تم التأكد من المنتج» ينهي الضمان، والمشحون بالبطاقة يُسحب (2026-12-08).

The buyer presses «تم الاستلام» (receipt) and later «تم التأكد من المنتج»
(approve_and_release_payment). The second press ends the warranty there and
then: no dispute after it, and the seller may withdraw the money at once.
Receipt alone keeps the warranty, and the money waits as before.
"""
from datetime import timedelta
from decimal import Decimal as D

import pytest
from django.db import transaction
from django.utils import timezone

from core.models import Reservation, Transaction, User
from core.services.withdrawals import earnings_still_disputable, unspent_topups, withdrawable_balance
from core.tests.test_money_faults import api, bal, res, user, w  # noqa
from core.wallet_utils import complete_reservation, release_reservation_payment

pytestmark = pytest.mark.django_db

CARD = {'account_number': '6330123456789012', 'holder_name': 'x'}


def verify(u):
    User.objects.filter(pk=u.pk).update(phone='+9647801234567', phone_verified=True)


def withdraw(u, amount):
    return api(User.objects.get(pk=u.pk)).post(
        '/api/wallet/withdraw/', {'amount': str(amount), **CARD}, format='json')


def dispute(w, r):
    return api(w.buyer).post('/api/disputes/create_dispute/', {
        'item_id': w.item.id, 'reservation_id': r.id,
        'title': 't', 'description': 'd', 'reason': 'other'}, format='json')


def paid(w):
    r = res(w)
    with transaction.atomic():
        complete_reservation(r, 'full')
    return r


def confirm_product(w, r):
    return api(w.buyer).post(f'/api/reservations/{r.id}/approve_and_release_payment/')


# ---- «تم التأكد من المنتج» ---------------------------------------------------

def test_confirming_the_product_frees_the_earnings_at_once(w):
    verify(w.seller)
    r = paid(w)
    assert confirm_product(w, r).status_code == 200
    assert earnings_still_disputable(w.seller) == 0
    assert bal(w.seller) > 0
    assert withdrawable_balance(w.seller) == bal(w.seller)
    assert withdraw(w.seller, 5000).status_code == 201


def test_after_confirming_the_buyer_cannot_dispute(w):
    r = paid(w)
    confirm_product(w, r)
    x = dispute(w, r)
    assert x.status_code == 400 and 'انتهى ضمانه' in x.data['message']
    r = Reservation.objects.get(pk=r.pk)
    assert r.dispute_deadline == r.buyer_approved_at


def test_the_buyer_is_told_the_warranty_ended(w):
    r = paid(w)
    assert 'انتهى ضمان المنتج' in confirm_product(w, r).data['message']


# ---- receipt alone, or the warranty running out -----------------------------

def released_without_confirming(w, days_ago=1):
    """Paid out by the warranty task, not by the buyer: buyer_approved stays False."""
    r = paid(w)
    with transaction.atomic():
        release_reservation_payment(r)
    then = timezone.now() - timedelta(days=days_ago)
    Reservation.objects.filter(pk=r.pk).update(status='confirmed', payment_released_at=then, completed_at=then)
    return Reservation.objects.get(pk=r.pk)


def test_without_confirming_the_warranty_and_its_grace_still_hold(w):
    verify(w.seller)
    r = released_without_confirming(w)
    assert not r.buyer_approved
    assert earnings_still_disputable(w.seller) > 0
    assert withdrawable_balance(w.seller) == 0
    assert withdraw(w.seller, 5000).status_code == 400
    assert dispute(w, r).status_code in (200, 201)


def test_once_the_warranty_and_grace_pass_the_money_is_free(w):
    verify(w.seller)
    released_without_confirming(w, days_ago=60)
    assert earnings_still_disputable(w.seller) == 0
    assert withdraw(w.seller, 5000).status_code == 201


# ---- card money --------------------------------------------------------------

def topped_up(name, amount):
    u = user(name, amount)
    Transaction.objects.create(user=u, transaction_type='payment', amount=amount, status='completed')
    verify(u)
    return User.objects.get(pk=u.pk)


def test_card_money_can_be_withdrawn(settings):
    settings.CARD_TOPUPS_WITHDRAWABLE = True
    u = topped_up('card_out', 100000)
    assert unspent_topups(u) == 0
    assert withdrawable_balance(u) == D(100000)
    assert withdraw(u, 50000).status_code == 201


def test_the_old_card_lock_comes_back_with_one_setting(settings):
    """If stolen cards start being emptied through the wallet."""
    settings.CARD_TOPUPS_WITHDRAWABLE = False
    u = topped_up('card_locked', 100000)
    assert unspent_topups(u) == D(100000)
    assert withdrawable_balance(u) == 0
    x = withdraw(u, 50000)
    assert x.status_code == 400 and 'رصيد مشحون بالبطاقة' in x.data['message']
