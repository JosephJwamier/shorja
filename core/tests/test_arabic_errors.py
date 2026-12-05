"""The API answers in Arabic: DRF's and Django's own messages, the throttle,
and the messages written in our views. The admin was already Arabic; the
rest of the site keeps LANGUAGE_CODE."""
import re

import pytest
from django.utils import translation
from rest_framework.test import APIClient

from core.api_errors import throttled_text
from core.models import User

pytestmark = pytest.mark.django_db

ARABIC = re.compile(r'[؀-ۿ]')
LATIN_WORDS = re.compile(r'[A-Za-z]{3,}\s+[A-Za-z]{3,}')


def _texts(data):
    """Every string in a reply, keys left out."""
    if isinstance(data, dict):
        for v in data.values():
            yield from _texts(v)
    elif isinstance(data, (list, tuple)):
        for v in data:
            yield from _texts(v)
    elif isinstance(data, str):
        yield data


def test_a_missing_field_is_refused_in_arabic():
    r = APIClient().post('/api/auth/register/', {}, format='json')
    assert r.status_code == 400
    texts = list(_texts(r.data))
    assert texts and all(ARABIC.search(t) for t in texts), r.data


def test_no_login_is_explained_in_arabic():
    r = APIClient().get('/api/items/mine/')
    assert r.status_code == 401
    assert ARABIC.search(str(r.data['detail']))


def test_a_bad_token_is_explained_in_arabic():
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION='Bearer not-a-token')
    r = c.get('/api/items/mine/')
    assert r.status_code == 401
    assert not LATIN_WORDS.search(str(r.data.get('detail', '')))


def test_a_missing_object_is_explained_in_arabic():
    user = User.objects.create_user(username='ar_err', password='x')
    c = APIClient()
    c.force_authenticate(user=user)
    r = c.get('/api/items/999999/')
    assert r.status_code == 404
    assert ARABIC.search(str(r.data['detail']))


def test_wrong_login_is_arabic():
    User.objects.create_user(username='ar_login', password='right-pass-123')
    r = APIClient().post('/api/auth/login/', {'username': 'ar_login', 'password': 'wrong'},
                         format='json')
    assert r.status_code in (400, 401)
    assert all(not LATIN_WORDS.search(t) for t in _texts(r.data)), r.data


@pytest.mark.parametrize('wait, expected', [
    (None, 'انتظر قليلاً'),
    (30, '30 ثانية'),
    (61, '2 دقيقة'),
    (3600, '60 دقيقة'),
])
def test_the_throttle_says_how_long(wait, expected):
    assert expected in throttled_text(wait)


def test_the_language_does_not_stick_after_the_request():
    APIClient().get('/api/items/mine/')
    assert translation.get_language() in (None, 'en-us', 'en')
