"""The gateway's fee on wallet top-ups (2026-12-08).

1% of the amount goes to the payment gateway and the wallet gets the rest:
nothing below 5,000 IQD, and above 5,000,000 the fee stays at that amount's
fee. The fee is fixed when the payment is opened, so the customer gets what
they were shown even if the rate changes before the gateway confirms.
"""
from decimal import Decimal as D
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from core.models import DepositRequest, PaymentIntent, Transaction, User, get_or_create_wallet
from core.services.payments.base import CreatedPayment, PaymentStatus
from core.services.payments.registry import get_provider, reset_cache
from core.services.payments.service import sync_intent, topup_fee
from core.services.withdrawals import unspent_topups, withdrawable_balance

pytestmark = pytest.mark.django_db

PROVIDER_SETTINGS = {
    'alqaseh': {
        'BASE_URL': 'https://api-test.example/v1',
        'CHECKOUT_BASE_URL': 'https://pay-test.example',
        'CLIENT_ID': 'test_id',
        'CLIENT_SECRET': 'test_secret',
    }
}


@pytest.fixture(autouse=True)
def configured(settings):
    settings.PAYMENT_PROVIDERS = PROVIDER_SETTINGS
    settings.TOPUP_FEE_PERCENT = '1'
    settings.TOPUP_FEE_FREE_BELOW = '5000'
    settings.TOPUP_FEE_FLAT_FROM = '5000000'
    reset_cache()
    yield
    reset_cache()


def gateway():
    return type(get_provider('alqaseh'))


def open_topup(user, amount):
    """Through the endpoint, as the app does it."""
    client = APIClient()
    client.force_authenticate(user=user)
    created = CreatedPayment(provider_payment_id='pay_%s' % amount, provider_token='tok',
                             checkout_url='https://pay-test.example/pay/tok')
    with patch.object(gateway(), 'create_payment', return_value=created):
        response = client.post('/api/payments/create/',
                               {'provider': 'alqaseh', 'amount': str(amount)}, format='json')
    assert response.status_code == 201, response.data
    return response, PaymentIntent.objects.get(reference=response.data['data']['reference'])


def settle(intent):
    with patch.object(gateway(), 'fetch_status',
                      return_value=PaymentStatus(state='succeeded', raw={'payment_status': 'succeeded'})):
        return sync_intent(intent)


# ---- the rule --------------------------------------------------------------

@pytest.mark.parametrize('amount, fee', [
    (1000, 0), (4999, 0),             # below 5,000: none
    (5000, 50), (12345, 123),         # 1%, whole dinars
    (12350, 124),                     # a half dinar rounds up
    (200000, 2000), (1000000, 10000),
    (5000000, 50000),
    (5000001, 50000), (9000000, 50000),  # above 5,000,000 it stays put
])
def test_fee_table(amount, fee):
    assert topup_fee(amount) == D(fee)


def test_the_rate_comes_from_settings(settings):
    settings.TOPUP_FEE_PERCENT = '2'
    settings.TOPUP_FEE_FREE_BELOW = '10000'
    assert topup_fee(9999) == 0
    assert topup_fee(100000) == D('2000')
    assert topup_fee(9000000) == D('100000')


# ---- the money --------------------------------------------------------------

def test_the_wallet_gets_the_amount_less_the_fee():
    user = User.objects.create_user(username='fee_net', password='pass12345')
    response, intent = open_topup(user, 200000)

    assert intent.amount == D('200000') and intent.fee == D('2000')
    assert D(response.data['data']['fee']) == D('2000')

    settle(intent)
    assert get_or_create_wallet(user).balance == D('198000')

    deposit = DepositRequest.objects.get(user=user)
    assert (deposit.amount, deposit.fee) == (D('198000'), D('2000'))
    payment = Transaction.objects.get(user=user, transaction_type='payment')
    assert payment.amount == D('198000')


def test_small_top_ups_pay_no_fee():
    user = User.objects.create_user(username='fee_small', password='pass12345')
    _, intent = open_topup(user, 4000)
    assert intent.fee == 0
    settle(intent)
    assert get_or_create_wallet(user).balance == D('4000')


def test_settling_twice_takes_the_fee_once():
    user = User.objects.create_user(username='fee_twice', password='pass12345')
    _, intent = open_topup(user, 100000)
    settle(intent)
    settle(PaymentIntent.objects.get(pk=intent.pk))
    assert get_or_create_wallet(user).balance == D('99000')
    assert DepositRequest.objects.filter(user=user).count() == 1


def test_a_payment_keeps_the_fee_it_was_opened_with(settings):
    """Shown 1% before paying; the rate changes before the gateway confirms."""
    user = User.objects.create_user(username='fee_kept', password='pass12345')
    _, intent = open_topup(user, 100000)
    settings.TOPUP_FEE_PERCENT = '3'
    settle(intent)
    assert get_or_create_wallet(user).balance == D('99000')


def test_payments_opened_before_the_fee_are_credited_whole():
    """Rows from before migration 0113 carry fee 0."""
    user = User.objects.create_user(username='fee_old', password='pass12345')
    intent = PaymentIntent.objects.create(
        user=user, provider='alqaseh', amount=D('50000'), currency='IQD',
        reference='PI-old-fee', provider_payment_id='pay_old')
    settle(intent)
    assert get_or_create_wallet(user).balance == D('50000')


def test_card_money_held_for_buying_is_what_reached_the_wallet(settings):
    """With the card lock on (CARD_TOPUPS_WITHDRAWABLE=0), the locked card
    money must not count the fee the wallet never had, or it would lock more
    than the wallet holds."""
    settings.CARD_TOPUPS_WITHDRAWABLE = False
    user = User.objects.create_user(username='fee_pot', password='pass12345')
    _, intent = open_topup(user, 200000)
    settle(intent)
    assert unspent_topups(user) == D('198000')
    assert withdrawable_balance(user) == 0


def test_card_money_is_withdrawable_less_the_fee(settings):
    settings.CARD_TOPUPS_WITHDRAWABLE = True
    user = User.objects.create_user(username='fee_out', password='pass12345')
    _, intent = open_topup(user, 200000)
    settle(intent)
    assert withdrawable_balance(user) == D('198000')


def test_the_deposit_list_shows_the_fee():
    user = User.objects.create_user(username='fee_list', password='pass12345')
    _, intent = open_topup(user, 300000)
    settle(intent)
    client = APIClient()
    client.force_authenticate(user=user)
    row = client.get('/api/wallet/my_deposits/').data['data'][0]
    assert (D(row['amount']), D(row['fee'])) == (D('297000'), D('3000'))
