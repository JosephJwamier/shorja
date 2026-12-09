"""صفحة الشخص، صفحة المتجر، والبحث الموحّد (core/people): المرحلة الثالثة من
تطوير لوحة الإدارة، 2026-12-09.

ما يجب أن يصحّ: البحث برقم هاتف أو رقم حجز يوصل إلى الصفحة الصحيحة بضغطة،
وصفحة الشخص تجيب عن «أين مالي؟» دون فتح صفحة أخرى، وكل موظف يرى منها ما
يخصّ دوره، والأزرار فيها تمرّ بالصلاحيات والخدمات نفسها التي تمرّ بها إجراءات
القوائم.
"""
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.inbox import queues
from core.models import (
    Category, Dispute, Item, PaymentIntent, Reservation, StoreBadge, User, UserStore,
    WithdrawalRequest, get_or_create_wallet,
)
from core.people import profile, search

pytestmark = pytest.mark.django_db

FINANCE, SUPPORT, CONTENT, DELIVERY = 'الشؤون المالية', 'الدعم الفني', 'إدارة المحتوى', 'عمليات التوصيل'
PHONE = '+9647701234567'


# ---------------------------------------------------------------- helpers

def staff(name, group=None):
    user = User.objects.create_user(username=name, password='pass12345', is_staff=True)
    if group:
        user.groups.add(Group.objects.get(name=group))
    return User.objects.get(pk=user.pk)


def boss(name='people_boss'):
    return User.objects.create_superuser(username=name, password='x', email=f'{name}@example.com')


def customer(name='ali', phone=PHONE, **extra):
    return User.objects.create_user(username=name, password='pass12345', phone=phone,
                                    phone_verified=True, first_name='علي', **extra)


def shop(owner, name='متجر النور'):
    return UserStore.objects.create(user=owner, name=name, is_active=True)


def item(owner):
    category, _ = Category.objects.get_or_create(name='cat', slug='cat')
    return Item.objects.create(owner=owner, title='هاتف', description='d', category=category,
                               condition='used', quantity=3, status='active')


def order(seller, buyer):
    return Reservation.objects.create(
        item=item(seller), buyer=buyer, quantity=1, deposit_amount=Decimal('100'),
        total_price=Decimal('100'), expires_at=timezone.now() + timedelta(days=1))


def logged_in(user):
    client = Client()
    client.force_login(user)
    return client


def titles(hits):
    return [h['title'] for h in hits]


# ---------------------------------------------------------------- search

@pytest.mark.parametrize('typed', ['07701234567', '0770 123 4567', '+964 770 123 4567', '7701234567'])
def test_a_phone_in_any_shape_finds_its_owner(typed):
    person = customer()
    hits = search.find(boss(), typed)
    assert hits[0]['link'] == reverse('admin-person', args=[person.pk])


def test_a_phone_also_finds_the_store():
    store = shop(customer())
    links = [h['link'] for h in search.find(boss(), '07701234567')]
    assert reverse('admin-store', args=[store.pk]) in links


def test_a_number_finds_the_order_the_withdrawal_and_the_dispute():
    buyer, seller = customer(), customer('seller', phone='+9647801234567')
    r = order(seller, buyer)
    w = WithdrawalRequest.objects.create(user=seller, amount=Decimal('5000'), status='pending')
    d = Dispute.objects.create(item=r.item, reservation=r, complainant=buyer, defendant=seller,
                               title='لم يصل', description='d')
    user = boss()
    assert f'حجز #{r.pk}' in titles(search.find(user, str(r.pk)))
    assert f'طلب سحب #{w.pk}' in titles(search.find(user, f'#{w.pk}'))
    assert f'نزاع #{d.pk}' in titles(search.find(user, str(d.pk)))


def test_a_single_digit_is_still_a_number_but_a_single_letter_is_nothing():
    """The first withdrawals are #1 to #9; one letter would match half the names."""
    seller = customer('seller', phone='+9647801234567')
    WithdrawalRequest.objects.create(pk=7, user=seller, amount=Decimal('5000'), status='pending')
    assert 'طلب سحب #7' in titles(search.find(boss(), '7'))
    assert search.find(boss('b2'), 'ع') == []


def test_a_pi_reference_finds_the_payment_in_any_case():
    p = PaymentIntent.objects.create(user=customer(), provider='fake', amount=Decimal('25000'),
                                     reference='PI-ab12cd34ef56ab12cd34')
    hits = search.find(boss(), 'pi-ab12cd34')
    assert [h['link'] for h in hits] == [reverse('admin:core_paymentintent_change', args=[p.pk])]


def test_a_name_finds_people_and_stores():
    person = customer()
    store = shop(person)
    hits = search.find(boss(), 'علي')
    assert reverse('admin-person', args=[person.pk]) in [h['link'] for h in hits]
    assert reverse('admin-store', args=[store.pk]) in [h['link'] for h in search.find(boss('b2'), 'النور')]


def test_search_shows_only_what_the_viewer_can_open():
    seller = customer()
    w = WithdrawalRequest.objects.create(user=seller, amount=Decimal('5000'), status='pending')
    shop(seller)
    assert search.find(staff('srch_del', DELIVERY), str(w.pk)) == []
    content = search.find(staff('srch_con', CONTENT), 'النور')
    assert content and all('/people/' not in h['link'] for h in content)
    assert search.find(staff('srch_con2', CONTENT), 'علي') == []  # people are not content's


def test_one_answer_opens_straight_away():
    person = customer()
    response = logged_in(boss()).get(reverse('admin-search') + '?q=07701234567')
    assert response.status_code == 302
    assert response['Location'] == reverse('admin-person', args=[person.pk])


def test_no_answer_says_so():
    html = logged_in(boss()).get(reverse('admin-search') + '?q=لا_أحد').content.decode()
    assert 'لا شيء يطابق' in html


def test_the_ctrl_k_box_finds_people():
    assert settings.UNFOLD['COMMAND']['search_callback'] == 'core.people.search.command_search'
    assert settings.UNFOLD['SIDEBAR']['command_search'] is True
    person = customer()
    html = logged_in(boss()).get(reverse('admin:search') + '?s=07701234567&extended=1').content.decode()
    assert reverse('admin-person', args=[person.pk]) in html


# ---------------------------------------------------------------- «أين مالي؟»

def test_the_person_page_answers_where_my_money_is():
    person = customer()
    wallet = get_or_create_wallet(person)
    wallet.credit(Decimal('100000'))
    wallet.hold(Decimal('30000'))
    WithdrawalRequest.objects.create(user=person, amount=Decimal('30000'), status='pending')

    money = profile.money(person)
    assert money['balance'] == Decimal('100000')
    assert (money['held'], money['held_count']) == (Decimal('30000'), 1)
    assert money['available'] == Decimal('70000')
    assert money['withdrawable'] <= Decimal('70000')

    html = logged_in(staff('pp_sup', SUPPORT)).get(reverse('admin-person', args=[person.pk])).content.decode()
    assert 'أين مالي؟' in html and '100,000' in html and '30,000' in html


def test_a_person_without_a_wallet_shows_zeros_and_gets_none():
    person = customer()
    assert profile.money(person)['balance'] == Decimal('0')
    from core.models import Wallet
    assert not Wallet.objects.filter(user=person).exists()  # opening the page writes nothing


# ---------------------------------------------------------------- each role its part

def test_support_sees_orders_and_disputes_not_the_money_tables():
    ctx = profile.person_context(staff('pp_sup2', SUPPORT), customer())
    assert ctx['orders_bought'] is not None and ctx['disputes'] is not None
    assert ctx['topups'] is None and ctx['withdrawals'] is None and ctx['audit'] is None


def test_finance_sees_top_ups_and_withdrawals():
    ctx = profile.person_context(staff('pp_fin', FINANCE), customer())
    assert ctx['topups'] is not None and ctx['withdrawals'] is not None
    assert ctx['disputes'] is None


def test_roles_without_people_cannot_open_the_page():
    person = customer()
    for name, group in (('pp_con', CONTENT), ('pp_del', DELIVERY), ('pp_none', None)):
        assert logged_in(staff(name, group)).get(reverse('admin-person', args=[person.pk])).status_code == 403


def test_the_superuser_sees_what_staff_did_on_the_account():
    from auditlog.context import set_actor
    user, person = boss(), customer()
    with set_actor(user):
        person.identity_verified = True
        person.save()
    audit = profile.person_context(user, person)['audit']
    # A sentence now («من فعل ماذا», core/money/audit.py), with its actor.
    assert audit and audit[0]['actor'] == user and audit[0]['who'] in audit[0]['text']


# ---------------------------------------------------------------- notes and actions

def test_a_note_keeps_its_author_and_time():
    person, writer = customer(), staff('pp_note', SUPPORT)
    logged_in(writer).post(reverse('admin-person-act', args=[person.pk]),
                           {'do': 'note', 'text': 'اتصل مرتين يسأل عن طلب 112'})
    note = person.staff_notes.get()
    assert (note.author, note.text) == (writer, 'اتصل مرتين يسأل عن طلب 112')


def test_suspending_needs_a_reason_and_records_it():
    person, support = customer(), staff('pp_susp', SUPPORT)
    url = reverse('admin-person-act', args=[person.pk])
    logged_in(support).post(url, {'do': 'suspend', 'reason': ''})
    assert User.objects.get(pk=person.pk).is_active
    logged_in(support).post(url, {'do': 'suspend', 'reason': 'احتيال مثبت'})
    person.refresh_from_db()
    assert not person.is_active and 'احتيال مثبت' in person.admin_notes

    logged_in(support).post(url, {'do': 'reactivate'})
    assert User.objects.get(pk=person.pk).is_active


def test_only_the_owner_acts_on_a_staff_account():
    colleague = staff('pp_colleague', SUPPORT)
    url = reverse('admin-person-act', args=[colleague.pk])
    assert logged_in(staff('pp_sup3', SUPPORT)).post(url, {'do': 'suspend', 'reason': 'x'}).status_code == 403
    assert User.objects.get(pk=colleague.pk).is_active


def test_finance_reads_the_page_but_cannot_suspend():
    person = customer()
    response = logged_in(staff('pp_fin2', FINANCE)).post(
        reverse('admin-person-act', args=[person.pk]), {'do': 'suspend', 'reason': 'x'})
    assert response.status_code == 403


def test_notify_sends_a_push():
    person = customer()
    with patch('core.notifications.notify_push') as push:
        logged_in(boss()).post(reverse('admin-person-act', args=[person.pk]),
                               {'do': 'notify', 'title': 'طلبك', 'body': 'وصل'})
    push.assert_called_once()
    assert push.call_args.args[:3] == (person, 'طلبك', 'وصل')


def test_actions_are_post_only():
    assert logged_in(boss()).get(reverse('admin-person-act', args=[customer().pk])).status_code == 405


# ---------------------------------------------------------------- the store

def test_the_store_page_explains_the_wholesale_badge():
    store = shop(customer())
    html = logged_in(staff('st_con', CONTENT)).get(reverse('admin-store', args=[store.pk])).content.decode()
    assert 'يقبض ثمن صفقات الجملة فور إتمامها' in html


def test_amounts_keep_the_comma_in_the_arabic_panel():
    """Django's Arabic format writes 100000 as «100.000», which reads as a hundred."""
    from django.template import Context, Template
    from django.utils import translation
    with translation.override('ar'):
        out = Template('{% load admin_money %}{{ v|iqd }}').render(Context({'v': Decimal('100000.00')}))
    assert out == '100,000'


def test_finance_makes_a_store_wholesale_from_its_page_with_a_reason():
    store = shop(customer())
    url = reverse('admin-store-badge', args=[store.pk])
    finance = staff('st_fin', FINANCE)
    logged_in(finance).post(url, {'kind': 'wholesale', 'do': 'grant', 'reason': ''})
    assert not store.badges.exists()
    logged_in(finance).post(url, {'kind': 'wholesale', 'do': 'grant', 'reason': 'تاجر جملة موثّق'})
    badge = store.badges.get(kind=StoreBadge.KIND_WHOLESALE)
    assert (badge.granted_by, badge.note) == (finance, 'تاجر جملة موثّق')


def test_content_gives_the_other_badges_but_not_wholesale():
    store = shop(customer())
    url = reverse('admin-store-badge', args=[store.pk])
    content = staff('st_con2', CONTENT)
    assert logged_in(content).post(url, {'kind': 'wholesale', 'do': 'grant', 'reason': 'x'}).status_code == 403
    logged_in(content).post(url, {'kind': 'founder', 'do': 'grant', 'reason': 'من الأوائل'})
    assert store.badges.filter(kind=StoreBadge.KIND_FOUNDER, revoked_at__isnull=True).exists()
    ctx = profile.store_context(content, store)
    assert {b['kind']: b['can_change'] for b in ctx['badges']}['wholesale'] is False


def test_trust_numbers_start_empty_not_zero_percent():
    trust = profile.store_context(boss(), shop(customer()))['trust']
    assert trust['dispute_rate'] is None and trust['delivery_days'] is None and trust['reports_90'] == 0


# ---------------------------------------------------------------- the links into it

def test_the_inbox_row_links_to_whose_it_is():
    person = customer()
    WithdrawalRequest.objects.create(user=person, amount=Decimal('5000'), status='pending')
    row = next(r for r in queues.rows_for(boss()) if r['queue'] == 'withdrawals')
    assert row['person_link'] == reverse('admin-person', args=[person.pk])


def test_the_users_and_stores_tables_link_to_the_full_page():
    person = customer()
    store = shop(person)
    client = logged_in(boss())
    assert reverse('admin-person', args=[person.pk]) in client.get(
        reverse('admin:core_user_changelist')).content.decode()
    assert reverse('admin-store', args=[store.pk]) in client.get(
        reverse('admin:core_userstore_changelist')).content.decode()
