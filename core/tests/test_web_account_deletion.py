"""صفحة حذف الحساب على الويب (/delete-account/) — رابط Google Play.

Wevlix مُحاكاة عند core.otp_views: لا رسالة تُرسَل أثناء الاختبار.
"""
from decimal import Decimal as D
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from core.account_deletion_views import WEAK, WRONG
from core.models import Item, Wallet, get_or_create_wallet

User = get_user_model()
pytestmark = pytest.mark.django_db

URL = '/delete-account/'
PW = 'Str0ng!pass99'
PHONE = '07701234567'


@pytest.fixture
def owner():
    return User.objects.create_user(username='saher', password=PW, phone=PHONE,
                                    first_name='ساهر', email='s@example.com')


def post(**data):
    return Client().post(URL, {'action': 'delete', 'confirm': '1', **data})


def text(r):
    return r.content.decode()


def gone(user):
    user.refresh_from_db()
    return not user.is_active


def test_the_page_names_the_app_and_says_what_goes_and_what_stays():
    r = Client().get(URL)
    assert r.status_code == 200
    page = text(r)
    assert 'الشورجة' in page
    assert '«حذف الحساب»' in page              # the steps in the app
    assert 'ما الذي يُحذف فوراً' in page
    assert 'ما الذي يبقى ولماذا' in page
    assert 'csrfmiddlewaretoken' in page


def test_the_owner_deletes_with_the_password(owner):
    r = post(identifier='saher', password=PW)
    assert r.status_code == 200
    assert 'حُذف حسابك' in text(r)
    owner.refresh_from_db()
    assert not owner.is_active
    assert owner.username.startswith('deleted-user-')
    assert not owner.phone and not owner.email and not owner.first_name
    assert not owner.has_usable_password()


def test_the_phone_number_finds_the_account_too(owner):
    assert post(identifier='0770 123 4567', password=PW).status_code == 200
    assert gone(owner)


def test_a_wrong_password_deletes_nothing(owner):
    r = post(identifier='saher', password='Wrong!pass99')
    assert r.status_code == 400
    assert WRONG in text(r)
    assert not gone(owner)


def test_an_unknown_account_reads_exactly_like_a_wrong_password(owner):
    unknown = text(post(identifier='nobody-here', password=PW))
    wrong = text(post(identifier='saher', password='Wrong!pass99'))
    assert WRONG in unknown and WRONG in wrong


def test_a_guessable_password_is_not_enough(owner):
    User.objects.filter(pk=owner.pk).update(password='')
    owner.set_password('12345678')
    owner.save()
    r = post(identifier='saher', password='12345678')
    assert r.status_code == 400
    assert WEAK in text(r)
    assert not gone(owner)


def test_nothing_happens_without_ticking_that_it_is_final(owner):
    r = Client().post(URL, {'action': 'delete', 'identifier': 'saher', 'password': PW})
    assert r.status_code == 400
    assert not gone(owner)


def test_money_still_in_the_wallet_stops_it(owner):
    wallet = get_or_create_wallet(owner)
    Wallet.objects.filter(pk=wallet.pk).update(balance=D('5000'))
    r = post(identifier='saher', password=PW)
    assert r.status_code == 400
    assert 'رصيد في محفظتك' in text(r)
    assert not gone(owner)


def test_products_leave_the_shop_with_the_account(owner):
    from core.models import Category
    cat = Category.objects.create(name='c', slug='c')
    item = Item.objects.create(owner=owner, title='t', description='d', category=cat,
                               condition='used', quantity=1, status='active')
    post(identifier='saher', password=PW)
    item.refresh_from_db()
    assert item.status == 'archived'


def test_a_code_goes_to_the_accounts_own_number(owner):
    with patch('core.otp_views.send_otp', return_value='msg-1') as sent:
        r = Client().post(URL, {'action': 'send_code', 'identifier': 'saher'})
    assert r.status_code == 200
    sent.assert_called_once_with('+9647701234567')
    assert 'id-code' in text(r)                    # the code form is shown


def test_asking_a_code_for_a_stranger_sends_nothing_and_says_the_same(owner):
    with patch('core.otp_views.send_otp', return_value='msg-1') as sent:
        stranger = text(Client().post(URL, {'action': 'send_code', 'identifier': 'nobody-here'}))
    sent.assert_not_called()
    with patch('core.otp_views.send_otp', return_value='msg-2'):
        real = text(Client().post(URL, {'action': 'send_code', 'identifier': 'saher'}))
    assert 'إن كان هذا حساباً مسجّلاً برقم هاتف' in stranger
    assert 'إن كان هذا حساباً مسجّلاً برقم هاتف' in real


def test_the_owner_deletes_with_the_whatsapp_code(owner):
    with patch('core.otp_views.send_otp', return_value='msg-1'):
        Client().post(URL, {'action': 'send_code', 'identifier': 'saher'})
    with patch('core.otp_views.verify_otp', return_value=True) as verified:
        r = post(identifier='saher', code='123456')
    verified.assert_called_once_with('msg-1', '123456')
    assert r.status_code == 200
    assert gone(owner)


def test_a_wrong_code_deletes_nothing(owner):
    with patch('core.otp_views.send_otp', return_value='msg-1'):
        Client().post(URL, {'action': 'send_code', 'identifier': 'saher'})
    with patch('core.otp_views.verify_otp', return_value=False):
        r = post(identifier='saher', code='000000')
    assert WRONG in text(r)
    assert not gone(owner)


def test_a_google_only_account_without_a_phone_is_not_deleted_from_here():
    """Nothing to prove it with: from the web, knowing the username would be
    enough to delete it. Its owner deletes it in the app, or writes to us."""
    u = User.objects.create_user(username='gmailer')
    u.set_unusable_password()
    u.save()
    r = post(identifier='gmailer', password='anything', code='123456')
    assert r.status_code == 400
    assert not gone(u)


def test_an_already_deleted_account_is_not_found_again(owner):
    post(identifier='saher', password=PW)
    owner.refresh_from_db()
    r = post(identifier=owner.username, password=PW)
    assert WRONG in text(r)


def test_one_address_cannot_try_without_end(owner):
    from core.account_deletion_views import ATTEMPTS_PER_IP_PER_HOUR
    c = Client()
    for _ in range(ATTEMPTS_PER_IP_PER_HOUR):
        c.post(URL, {'action': 'delete', 'confirm': '1', 'identifier': 'x', 'password': 'y'})
    r = c.post(URL, {'action': 'delete', 'confirm': '1', 'identifier': 'saher', 'password': PW})
    assert r.status_code == 429
    assert not gone(owner)


def test_the_app_button_keeps_its_rules(owner):
    """The in-app endpoint now shares the same rules: still refused with money
    in the wallet, still deletes once it is empty."""
    from rest_framework.test import APIClient
    api = APIClient()
    api.force_authenticate(owner)
    wallet = get_or_create_wallet(owner)
    Wallet.objects.filter(pk=wallet.pk).update(balance=D('100'))
    r = api.post('/api/users/delete-account/', {'current_password': PW}, format='json')
    assert r.status_code == 400 and 'رصيد' in r.data['message']
    Wallet.objects.filter(pk=wallet.pk).update(balance=D('0'))
    r = api.post('/api/users/delete-account/', {'current_password': PW}, format='json')
    assert r.status_code == 200
    assert gone(owner)


def test_the_legal_pages_link_to_it():
    from core.models import LegalDocument
    from django.utils import timezone
    LegalDocument.objects.create(doc_type='privacy', language='ar', version=1, title='الخصوصية',
                                 content='<p>نص</p>', effective_at=timezone.now(), is_published=True)
    assert '/delete-account/' in text(Client().get('/legal/privacy/'))
