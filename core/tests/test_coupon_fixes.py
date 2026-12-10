"""Coupon fixes from the 2026-12-09 coupons report.

- The platform's promise on its coupon is fixed on the order when it is
  booked (Reservation.platform_subsidy), so editing or deleting the coupon
  later cannot cut what sellers are paid.
- On a representative's order the coupon is from their own store and comes
  out of their commission; the seller nets what they would without it. A
  platform coupon on their store is the platform's to pay.
- Customers keep what they collected: edits only in their favour, stopping
  tells them, a coupon held by an unpaid order says so.
- Collecting: by code too, never your own, never from a closed store, a
  platform coupon not for a week-old account. Guests see the offer.
- Money on coupons is finance's in the admin, and shows in «من فعل ماذا».
"""
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

import pytest
from auditlog.context import set_actor
from django.contrib.auth.models import Group
from django.db import transaction
from django.test import RequestFactory
from django.utils import timezone
from rest_framework.test import APIClient

from core.admin import CouponCollectionAdmin, StoreCouponAdmin, UserStoreAdmin
from core.models import (
    CouponCollection, Representative, Reservation, StoreCoupon, StoreFollow, User, UserStore,
)
from core.money import audit
from core.services import coupons as coupon_service
from core.services.commission import commission_for
from core.services.store_badges import grant_reward_coupon
from core.tests.test_money_faults import P, api, bal, res, w  # noqa: F401  (w is a fixture)
from core.wallet_utils import complete_reservation, release_reservation_payment

pytestmark = pytest.mark.django_db
FINANCE, CONTENT = 'الشؤون المالية', 'إدارة المحتوى'


def verified(*users):
    for u in users:
        User.objects.filter(pk=u.pk).update(
            phone_verified=True, phone=f'+96478{u.pk:08d}',
            date_joined=timezone.now() - timedelta(days=60))
        u.refresh_from_db()


def store(user, **k):
    return UserStore.objects.create(user=user, name=f'متجر {user.username}', is_active=True, **k)


def held(user, coupon):
    return CouponCollection.objects.create(coupon=coupon, user=user, phone=user.phone or '')


def book(w, cc, **extra):
    return api(w.buyer).post('/api/reservations/create_reservation/', {
        'item_id': w.item.id, 'quantity': 1, 'delivery_location_id': w.loc.id,
        'coupon_collection_id': cc.id, **extra}, format='json')


def rep(w, percent=10):
    return Representative.objects.create(item=w.item, owner=w.seller, representative=w.rep,
                                         commission_percentage=percent, status='accepted')


def rep_book(w, asg, cc):
    return api(w.buyer).post(f'/api/representatives/{asg.id}/create_reservation_for_buyer/', {
        'item_id': w.item.id, 'quantity': 1, 'delivery_location_id': w.loc.id,
        'coupon_collection_id': cc.id}, format='json')


def pay_and_release(r):
    with transaction.atomic():
        complete_reservation(r, 'full')
        release_reservation_payment(r)


def order_of(response):
    assert response.status_code == 201, response.data
    return Reservation.objects.get(pk=response.data['data']['id'])


def staff(name, group=None):
    user = User.objects.create_user(username=name, password='x', is_staff=True)
    if group:
        user.groups.add(Group.objects.get(name=group))
    return User.objects.get(pk=user.pk)


def admin_request(user):
    request = RequestFactory().get('/')
    request.user = user
    return request


def site_admin(admin_class, model):
    from django.contrib import admin as django_admin
    return admin_class(model, django_admin.site)


# ---- the platform's promise is fixed on the order ---------------------------

def test_the_platforms_promise_is_fixed_when_the_order_is_booked(w):
    verified(w.buyer)
    coupon = grant_reward_coupon(store(w.seller))
    r = order_of(book(w, held(w.buyer, coupon)))
    assert (r.coupon_discount, r.platform_subsidy) == (D(5000), D(5000))
    # Staff end the promotion afterwards: the order keeps what it was promised.
    StoreCoupon.objects.filter(pk=coupon.pk).update(amount=D(1000), platform_funded=False)
    before = bal(w.seller)
    pay_and_release(r)
    assert bal(w.seller) - before == P - r.platform_commission_amount


def test_deleting_the_coupon_does_not_cost_the_seller_the_discount(w):
    verified(w.buyer)
    coupon = grant_reward_coupon(store(w.seller))
    r = order_of(book(w, held(w.buyer, coupon)))
    coupon.delete()                      # cascades the copies; the order lets go of it
    r.refresh_from_db()
    assert r.applied_coupon_id is None and r.platform_subsidy == D(5000)
    before = bal(w.seller)
    pay_and_release(r)
    assert bal(w.seller) - before == P - r.platform_commission_amount


def test_an_order_that_dies_gives_back_its_coupon_and_its_promise(w):
    verified(w.buyer)
    r = order_of(book(w, held(w.buyer, grant_reward_coupon(store(w.seller)))))
    assert api(w.buyer).post(f'/api/reservations/{r.id}/cancel/').status_code == 200
    r.refresh_from_db()
    assert (r.applied_coupon_id, r.platform_subsidy) == (None, D(0))


def test_the_seller_sees_the_platforms_part_in_their_net(w):
    from core.serializers import ReservationSerializer
    verified(w.buyer)
    r = order_of(book(w, held(w.buyer, grant_reward_coupon(store(w.seller)))))
    row = ReservationSerializer(r, context={'request': admin_request(w.seller)}).data
    assert D(row['seller_net']) == P - r.platform_commission_amount
    assert row['coupon_paid_by'] == 'platform'


# ---- a representative's coupon is theirs to pay ------------------------------

def test_a_representatives_coupon_comes_out_of_their_commission(w):
    verified(w.buyer)
    asg = rep(w, percent=10)
    coupon = StoreCoupon.objects.create(store=store(w.rep), code='REP', amount=D(5000))
    r = order_of(rep_book(w, asg, held(w.buyer, coupon)))
    full_cut = commission_for(w.item, P)[1]
    assert (r.total_price, r.coupon_discount, r.commission_amount) == (P - 5000, D(5000), D(5000))
    assert (r.platform_commission_amount, r.platform_subsidy) == (full_cut, D(0))
    seller_before = bal(w.seller)
    pay_and_release(r)
    # Exactly what the seller nets on a representative's sale with no coupon.
    assert bal(w.seller) - seller_before == P - full_cut - D(10000)
    assert bal(w.rep) == D(5000)


def test_a_representatives_coupon_never_takes_more_than_their_commission(w):
    from core.models import Transaction
    verified(w.buyer)
    asg = rep(w, percent=10)
    coupon = StoreCoupon.objects.create(store=store(w.rep), code='BIG', amount=D(20000))
    r = order_of(rep_book(w, asg, held(w.buyer, coupon)))
    assert (r.coupon_discount, r.commission_amount, r.total_price) == (D(10000), D(0), P - 10000)
    # Nothing left to pay them: no pending commission that would never close
    # (and would hold their account deletion back).
    assert not Transaction.objects.filter(user=w.rep, transaction_type='commission').exists()


def test_a_platform_coupon_that_leaves_no_room_for_the_commission_is_refused(w):
    verified(w.buyer)
    asg = rep(w, percent=20)
    coupon = StoreCoupon.objects.create(
        store=store(w.rep), code='HUGE', amount=D(90000), min_order_amount=D(95000),
        platform_funded=True, max_uses=5, expires_at=timezone.now() + timedelta(days=5))
    x = rep_book(w, asg, held(w.buyer, coupon))
    assert (x.status_code, x.data['code']) == (400, 'coupon_no_room')


def test_the_sellers_coupon_is_not_used_on_a_representatives_order(w):
    verified(w.buyer)
    asg = rep(w)
    coupon = StoreCoupon.objects.create(store=store(w.seller), code='OWN', amount=D(5000))
    x = rep_book(w, asg, held(w.buyer, coupon))
    assert (x.status_code, x.data['code']) == (400, 'coupon_other_store')


def test_a_platform_coupon_on_the_representatives_store_is_the_platforms(w):
    verified(w.buyer)
    asg = rep(w, percent=10)
    coupon = grant_reward_coupon(store(w.rep))
    r = order_of(rep_book(w, asg, held(w.buyer, coupon)))
    assert (r.coupon_discount, r.platform_subsidy, r.commission_amount) == (D(5000), D(5000), D(10000))
    assert r.total_price == P - 5000


# ---- what customers collected stays theirs -----------------------------------

def test_a_collected_coupon_only_changes_in_the_customers_favour(w):
    st = store(w.seller)
    coupon = StoreCoupon.objects.create(store=st, code='KEEP', amount=D(10000), min_order_amount=D(20000),
                                        expires_at=timezone.now() + timedelta(days=10))
    held(w.buyer, coupon)
    url = f'/api/stores/{st.id}/coupons/{coupon.id}/'
    seller = api(w.seller)
    for body in ({'amount': '5000'}, {'min_order_amount': '30000'}, {'code': 'OTHER'},
                 {'expires_at': (timezone.now() + timedelta(days=2)).isoformat()}):
        x = seller.patch(url, body, format='json')
        assert x.status_code == 400, body
    for body in ({'amount': '15000'}, {'min_order_amount': '10000'},
                 {'expires_at': (timezone.now() + timedelta(days=30)).isoformat()}):
        assert seller.patch(url, body, format='json').status_code == 200, body
    coupon.refresh_from_db()
    assert (coupon.amount, coupon.min_order_amount, coupon.code) == (D(15000), D(10000), 'KEEP')


def test_a_coupon_nobody_collected_can_still_change_freely(w):
    st = store(w.seller)
    coupon = StoreCoupon.objects.create(store=st, code='FREE', amount=D(10000))
    x = api(w.seller).patch(f'/api/stores/{st.id}/coupons/{coupon.id}/', {'amount': '2000'}, format='json')
    assert x.status_code == 200


def test_a_coupon_the_platform_stopped_is_not_the_stores_to_restart(w):
    st = store(w.seller)
    coupon = StoreCoupon.objects.create(store=st, code='BAD', amount=D(1000))
    with patch('core.tasks.notify_coupon_stopped.delay'):
        with transaction.atomic():
            coupon_service.stop_coupon(coupon, by_staff=True)
    x = api(w.seller).patch(f'/api/stores/{st.id}/coupons/{coupon.id}/', {'is_active': True}, format='json')
    assert x.status_code == 400
    coupon.refresh_from_db()
    assert not coupon.is_active


def test_an_expired_coupons_unchanged_date_does_not_block_other_edits(w):
    st = store(w.seller)
    coupon = StoreCoupon.objects.create(store=st, code='OLD', amount=D(1000),
                                        expires_at=timezone.now() - timedelta(days=1))
    x = api(w.seller).patch(f'/api/stores/{st.id}/coupons/{coupon.id}/', {
        'description': 'انتهى', 'expires_at': coupon.expires_at.isoformat()}, format='json')
    assert x.status_code == 200, x.data


def test_malformed_store_numbers_are_refused_not_crashed(w):
    verified(w.buyer)
    x = api(w.buyer).post('/api/stores/coupons/collect-by-code/', {'code': 'A', 'store_id': 'abc'},
                          format='json')
    assert x.status_code == 400
    assert api(w.buyer).get('/api/stores/my_coupons/?store=abc').status_code == 400


def test_stopping_a_coupon_tells_whoever_still_holds_it(w, django_capture_on_commit_callbacks):
    verified(w.buyer, w.buyer2)
    st = store(w.seller)
    coupon = StoreCoupon.objects.create(store=st, code='STOP', amount=D(5000))
    held(w.buyer, coupon)
    res(w, buyer=w.buyer2, status='confirmed', applied_coupon=held(w.buyer2, coupon))
    with patch('core.tasks.notify_coupon_stopped.delay') as later:
        with django_capture_on_commit_callbacks(execute=True):
            assert coupon_service.stop_coupon(coupon)
    assert later.called
    with patch('core.notifications.notify_push') as push:
        coupon_service.notify_stopped(coupon)
    assert [c.args[0].pk for c in push.call_args_list] == [w.buyer.pk]


def test_a_coupon_held_by_an_unpaid_order_says_so(w):
    verified(w.buyer)
    coupon = StoreCoupon.objects.create(store=store(w.seller), code='HOLD', amount=D(5000))
    cc = held(w.buyer, coupon)
    first = order_of(book(w, cc))
    assert first.status == 'pending'
    x = book(w, cc)
    assert (x.status_code, x.data['code']) == (400, 'coupon_held')
    mine = api(w.buyer).get('/api/stores/my_coupons/').data['data'][0]
    # Still «used» for builds that read no held_by_reservation; the new app
    # tells the hold from it and says how to get the coupon back.
    assert (mine['is_used'], mine['held_by_reservation']) == (True, first.id)


def test_my_coupons_can_be_narrowed_to_what_one_store_takes_now(w):
    verified(w.buyer)
    a, b = store(w.seller), store(w.rep)
    held(w.buyer, StoreCoupon.objects.create(store=a, code='A', amount=D(1000)))
    held(w.buyer, StoreCoupon.objects.create(store=b, code='B', amount=D(1000)))
    held(w.buyer, StoreCoupon.objects.create(store=a, code='OFF', amount=D(1000), is_active=False))
    data = api(w.buyer).get(f'/api/stores/my_coupons/?store={a.id}&usable=1').data['data']
    assert [row['coupon']['code'] for row in data] == ['A']


# ---- collecting ---------------------------------------------------------------

def test_a_guest_sees_the_stores_coupons(w):
    st = store(w.seller)
    StoreCoupon.objects.create(store=st, code='HELLO', amount=D(2000))
    x = APIClient().get(f'/api/stores/{st.id}/coupons/')
    assert x.status_code == 200 and [c['code'] for c in x.data['data']] == ['HELLO']


def test_the_owner_manages_everything_and_sees_their_page_as_customers_do(w):
    st = store(w.seller)
    StoreCoupon.objects.create(store=st, code='ON', amount=D(2000))
    StoreCoupon.objects.create(store=st, code='OFF', amount=D(2000), is_active=False)
    seller = api(w.seller)
    # Every build's «إدارة الكوبونات» asks without a flag: all of them, newest first.
    assert [c['code'] for c in seller.get(f'/api/stores/{st.id}/coupons/').data['data']] == ['OFF', 'ON']
    public = seller.get(f'/api/stores/{st.id}/coupons/?public=1').data['data']
    assert [c['code'] for c in public] == ['ON']


@pytest.mark.parametrize('case, code', [
    ('own', 'own_coupon'), ('closed', 'store_closed'), ('young', 'account_too_new'),
])
def test_collecting_is_refused_with_a_reason(w, case, code):
    verified(w.buyer, w.seller)
    st = store(w.seller)
    coupon = StoreCoupon.objects.create(store=st, code='X', amount=D(1000))
    who = w.buyer
    if case == 'own':
        who = w.seller
    elif case == 'closed':
        UserStore.objects.filter(pk=st.pk).update(is_active=False)
    elif case == 'young':
        coupon = grant_reward_coupon(st)
        User.objects.filter(pk=w.buyer.pk).update(date_joined=timezone.now())
        w.buyer.refresh_from_db()     # the API reads the user it is handed
    x = api(who).post(f'/api/stores/{st.id}/coupons/{coupon.id}/collect/')
    assert (x.status_code, x.data['code']) == (400, code)


def test_a_published_code_is_collected_by_typing_it(w):
    verified(w.buyer)
    st = store(w.seller)
    StoreCoupon.objects.create(store=st, code='Insta20', amount=D(2000))
    x = api(w.buyer).post('/api/stores/coupons/collect-by-code/', {'code': ' insta20 '}, format='json')
    assert x.status_code == 200, x.data
    assert CouponCollection.objects.filter(user=w.buyer, coupon__code='Insta20').exists()


def test_a_code_two_stores_share_needs_the_store(w):
    verified(w.buyer)
    a, b = store(w.seller), store(w.rep)
    StoreCoupon.objects.create(store=a, code='SALE', amount=D(1000))
    StoreCoupon.objects.create(store=b, code='SALE', amount=D(1000))
    x = api(w.buyer).post('/api/stores/coupons/collect-by-code/', {'code': 'SALE'}, format='json')
    assert (x.status_code, x.data['code']) == (400, 'code_ambiguous')
    x = api(w.buyer).post('/api/stores/coupons/collect-by-code/', {'code': 'SALE', 'store_id': b.id},
                          format='json')
    assert x.status_code == 200
    assert CouponCollection.objects.get(user=w.buyer).coupon.store_id == b.id
    x = api(w.buyer).post('/api/stores/coupons/collect-by-code/', {'code': 'NOPE'}, format='json')
    assert (x.status_code, x.data['code']) == (400, 'code_unknown')


# ---- telling people -------------------------------------------------------------

def test_followers_hear_of_a_new_coupon_once_a_day(w):
    st = store(w.seller)
    StoreFollow.objects.create(follower=w.buyer, store=st)
    first = StoreCoupon.objects.create(store=st, code='N1', amount=D(1000))
    second = StoreCoupon.objects.create(store=st, code='N2', amount=D(1000))
    with patch('core.notifications.notify_push') as push:
        assert coupon_service.notify_followers(first) == 1
        assert coupon_service.notify_followers(second) == 0
    assert push.call_args.kwargs['data']['type'] == 'coupon_new'


def test_a_coupon_about_to_end_is_recalled_once(w):
    st = store(w.seller)
    soon = StoreCoupon.objects.create(store=st, code='SOON', amount=D(1000),
                                      expires_at=timezone.now() + timedelta(hours=20))
    later = StoreCoupon.objects.create(store=st, code='LATER', amount=D(1000),
                                       expires_at=timezone.now() + timedelta(days=9))
    held(w.buyer, soon)
    held(w.buyer, later)
    with patch('core.notifications.notify_push') as push:
        assert coupon_service.remind_expiring() == 1
        assert coupon_service.remind_expiring() == 0
    assert push.call_count == 1


# ---- the admin: coupon money is finance's ----------------------------------------

def test_content_staff_see_a_coupons_money_read_only(w):
    st = store(w.seller)
    coupon = StoreCoupon.objects.create(store=st, code='M', amount=D(1000))
    model_admin = site_admin(StoreCouponAdmin, StoreCoupon)
    content = admin_request(staff('content_staff', CONTENT))
    assert 'platform_funded' in model_admin.get_readonly_fields(content, coupon)
    assert 'amount' in model_admin.get_readonly_fields(content, coupon)
    finance = admin_request(staff('finance_staff', FINANCE))
    assert model_admin.get_readonly_fields(finance, coupon) == ()


def test_a_platform_coupon_is_finances_bounded_and_costly_ones_the_managers():
    from core.services.coupons import platform_coupon_problem
    end = timezone.now() + timedelta(days=30)
    ok = dict(amount=D(5000), max_uses=10, expires_at=end, finance=True, superuser=False)
    assert platform_coupon_problem(**ok) is None                         # 50,000
    assert platform_coupon_problem(**{**ok, 'finance': False}) is not None
    assert platform_coupon_problem(**{**ok, 'max_uses': None}) is not None   # no limit
    assert platform_coupon_problem(**{**ok, 'expires_at': None}) is not None
    assert 'المدير' in platform_coupon_problem(**{**ok, 'max_uses': 50})   # 250,000
    assert platform_coupon_problem(**{**ok, 'max_uses': 50, 'superuser': True}) is None


def test_collected_copies_cannot_be_deleted_or_added_by_hand(w):
    st = store(w.seller)
    coupon = StoreCoupon.objects.create(store=st, code='D', amount=D(1000))
    held(w.buyer, coupon)
    boss = admin_request(User.objects.create_superuser(username='boss', password='x', email='b@example.com'))
    assert not site_admin(StoreCouponAdmin, StoreCoupon).has_delete_permission(boss, coupon)
    collections = site_admin(CouponCollectionAdmin, CouponCollection)
    assert not collections.has_add_permission(boss)
    assert not collections.has_change_permission(boss)


def test_the_reward_coupon_is_finances_to_grant_and_the_managers_above_the_line(w):
    stores = site_admin(UserStoreAdmin, UserStore)
    content = admin_request(staff('content_staff', CONTENT))
    finance = admin_request(staff('finance_staff', FINANCE))
    assert 'grant_reward_coupon' not in stores.get_actions(content)
    assert 'grant_reward_coupon' in stores.get_actions(finance)
    st = store(w.seller)
    with patch.object(UserStoreAdmin, 'message_user'):
        # 5,000 × 50 = 250,000 of the platform's money: above the manager's line.
        stores.grant_reward_coupon(finance, UserStore.objects.filter(pk=st.pk))
        assert not StoreCoupon.objects.filter(store=st).exists()
        boss = User.objects.create_superuser(username='boss', password='x', email='b@example.com')
        stores.grant_reward_coupon(admin_request(boss), UserStore.objects.filter(pk=st.pk))
    assert StoreCoupon.objects.filter(store=st, platform_funded=True).count() == 1


def test_stopping_a_reward_coupon_does_not_free_the_store_for_another(w):
    st = store(w.seller)
    first = grant_reward_coupon(st)
    StoreCoupon.objects.filter(pk=first.pk).update(is_active=False)
    assert grant_reward_coupon(st) is None


def test_a_platform_coupon_made_by_staff_is_told_in_the_log(w):
    st = store(w.seller)
    boss = User.objects.create_superuser(username='boss', password='x', email='b@example.com',
                                         first_name='سارة')
    with set_actor(boss):
        StoreCoupon.objects.create(store=st, code='GIFT-1', amount=D(5000), min_order_amount=D(50000),
                                   platform_funded=True, max_uses=20,
                                   expires_at=timezone.now() + timedelta(days=30))
    texts = [row['text'] for row in audit.describe(audit.staff_entries())]
    assert any('كوبوناً تدفعه الشورجة' in t and 'GIFT-1' in t for t in texts), texts
