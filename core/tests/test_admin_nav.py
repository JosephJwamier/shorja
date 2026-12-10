"""The admin redesign, phase 1 (2026-12-08): the panel is called الشورجة, the
sidebar follows the work, each role sees its own part, and no status is
shown in English.

core/admin_nav.py builds the sidebar per request from the staff member's
permissions; migration 0115 gave each of the four role groups the tables
its sections show.
"""
import re

import pytest
from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import Group
from django.test import Client, RequestFactory

from core.admin_nav import navigation, sections, show_all_applications
from core.models import User

pytestmark = pytest.mark.django_db

FINANCE, SUPPORT, CONTENT, DELIVERY = 'الشؤون المالية', 'الدعم الفني', 'إدارة المحتوى', 'عمليات التوصيل'


def staff(name, group=None, **extra):
    user = User.objects.create_user(username=name, password='pass12345', is_staff=True, **extra)
    if group:
        user.groups.add(Group.objects.get(name=group))
    return User.objects.get(pk=user.pk)  # a fresh object: no cached permissions


def boss():
    return User.objects.create_superuser(username='nav_boss', password='x', email='b@example.com')


def sidebar(user):
    request = RequestFactory().get('/')
    request.user = user
    return {group['title']: [item['link'] for item in group['items']] for group in navigation(request)}


def links(user):
    return [link for group in sidebar(user).values() for link in group]


def opens(user, table):
    return any(f'/{table}/' in link for link in links(user))


# ---- the name -------------------------------------------------------------

def test_the_panel_is_called_shorjeh():
    client = Client()
    client.force_login(boss())
    html = client.get(f'/{settings.ADMIN_URL_PATH}').content.decode()
    assert 'لوحة إدارة الشورجة' in html
    assert 'الشورجة · الإدارة' in html
    assert 'ReSell Trust' not in html


# ---- sections by the work ---------------------------------------------------

def test_the_superuser_sees_every_section_in_order():
    assert list(sidebar(boss())) == [
        'ما ينتظرك', 'الطلبات', 'المال', 'الناس', 'المحتوى', 'التقارير', 'الإعدادات', 'متقدّم']


def test_tables_managed_by_hand_are_in_the_sidebar_now():
    """Before, the wholesale badge and the legal documents had no link at all."""
    user = boss()
    for table in ('core/storebadge', 'core/legaldocument', 'core/userblock',
                  'core/livesessionban', 'core/deliveryrate', 'core/paymentintent'):
        assert opens(user, table), table


def test_what_waits_links_to_the_waiting_rows_only():
    waiting = sidebar(boss())['ما ينتظرك']
    assert any('core/withdrawalrequest/?status__exact=pending' in link for link in waiting)
    assert any('core/dispute/?status__in=open,investigating' in link for link in waiting)
    assert any('core/report/?status__in=pending,reviewing' in link for link in waiting)
    assert any('core/installmentplan/?state__exact=requested' in link for link in waiting)


def test_every_sidebar_link_opens_for_the_superuser():
    client = Client()
    user = boss()
    client.force_login(user)
    broken = []
    for link in links(user):
        if 'monitoring' in link:
            continue  # its own tests; it pings the workers
        response = client.get(link)
        if response.status_code != 200:
            broken.append(f'{link} -> {response.status_code}')
    assert broken == []


def test_each_link_names_a_table_or_a_check():
    for _, items in sections():
        for item in items:
            assert 'model' in item or 'allowed' in item, item['title']


# ---- each role sees its own part --------------------------------------------

def test_finance_sees_the_money_and_not_the_content():
    user = staff('nav_fin', FINANCE)
    for table in ('core/withdrawalrequest', 'core/depositrequest', 'core/paymentintent',
                  'core/installmentplan', 'core/wallet', 'core/storebadge'):
        assert opens(user, table), table
    assert 'المحتوى' not in sidebar(user)
    assert not opens(user, 'core/deliveryrate')


def test_support_sees_reports_and_disputes_and_no_money_tables():
    user = staff('nav_sup', SUPPORT)
    for table in ('core/report', 'core/dispute', 'core/chat', 'core/user', 'core/userblock'):
        assert opens(user, table), table
    for table in ('core/withdrawalrequest', 'core/wallet', 'core/paymentintent'):
        assert not opens(user, table), table


def test_content_sees_items_reels_and_the_reports_on_them():
    user = staff('nav_con', CONTENT)
    for table in ('core/item', 'core/category', 'core/reel', 'core/report', 'core/livesessionban'):
        assert opens(user, table), table
    assert 'المال' not in sidebar(user)


def test_delivery_sees_orders_companies_and_the_tariff():
    user = staff('nav_del', DELIVERY)
    for table in ('core/deliveryorder', 'core/deliverybatch', 'core/deliverycompany',
                  'core/deliveryrate', 'core/cashsettlement', 'delivery/dispatch'):
        assert opens(user, table), table
    for table in ('core/withdrawalrequest', 'core/item', 'core/report'):
        assert not opens(user, table), table


def test_only_the_superuser_sees_advanced_and_security():
    request = RequestFactory().get('/')
    for group in (FINANCE, SUPPORT, CONTENT, DELIVERY):
        user = staff(f'nav_{len(group)}_{group[:2]}', group)
        titles = sidebar(user)
        assert 'متقدّم' not in titles
        for table in ('auth/group', 'axes/accessattempt', 'auditlog/logentry'):
            assert not opens(user, table), (group, table)
        request.user = user
        assert show_all_applications(request) is False
    request.user = boss()
    assert show_all_applications(request) is True


def test_staff_without_a_group_see_only_their_inbox_and_the_search():
    """Their home page (an empty «ما ينتظرك»), the search (which finds them
    nothing they may not open), and nothing with the platform's income."""
    assert sidebar(staff('nav_none')) == {
        'ما ينتظرك': [f'/{settings.ADMIN_URL_PATH}'],
        'الناس': [f'/{settings.ADMIN_URL_PATH}find/'],
    }


def test_the_rendered_page_hides_what_the_role_cannot_open():
    client = Client()
    client.force_login(staff('nav_page', DELIVERY))
    html = client.get(f'/{settings.ADMIN_URL_PATH}').content.decode()
    assert 'core/deliveryrate/' in html
    assert 'core/withdrawalrequest/' not in html


# ---- the new grants (migration 0115) ---------------------------------------

@pytest.mark.parametrize('group, codenames', [
    (FINANCE, {'view_paymentintent', 'change_installmentplan', 'view_storebadge', 'view_cashsettlement',
               'view_userstore'}),
    (SUPPORT, {'view_report', 'change_report', 'view_disputereply', 'view_userblock'}),
    (CONTENT, {'view_report', 'change_reel', 'view_livesessionban'}),
    (DELIVERY, {'view_deliverybatch', 'change_deliveryrate', 'view_cashsettlement'}),
])
def test_each_role_was_given_its_tables(group, codenames):
    have = set(Group.objects.get(name=group).permissions.values_list('codename', flat=True))
    assert codenames <= have


def test_no_role_gained_a_money_decision():
    """Approving a withdrawal or settling held wholesale money stays finance's."""
    for group in (SUPPORT, CONTENT, DELIVERY):
        have = set(Group.objects.get(name=group).permissions.values_list('codename', flat=True))
        assert 'change_withdrawalrequest' not in have, group
        assert 'change_wallet' not in have, group
    content = set(Group.objects.get(name=CONTENT).permissions.values_list('codename', flat=True))
    assert 'change_report' not in content


# ---- «متجر جملة» is finance's decision ---------------------------------------

def _store(owner_name):
    from core.models import UserStore
    owner = User.objects.create_user(username=owner_name, password='pass12345')
    return UserStore.objects.create(user=owner, name=owner_name, is_active=True)


def _run_store_action(user, action, store):
    client = Client()
    client.force_login(user)
    return client.post(f'/{settings.ADMIN_URL_PATH}core/userstore/',
                       {'action': action, '_selected_action': [store.pk]})


def _wholesale(store):
    from core.models import StoreBadge
    return store.badges.filter(kind=StoreBadge.KIND_WHOLESALE, revoked_at__isnull=True).exists()


def test_content_staff_cannot_make_a_store_wholesale():
    """A wholesale store is paid at once, so content (which edits stores)
    no longer sees the action, and posting it by hand changes nothing."""
    from django.contrib import admin as django_admin
    from core.models import UserStore
    user = staff('ws_content', CONTENT)
    request = RequestFactory().get('/')
    request.user = user
    actions = django_admin.site._registry[UserStore].get_actions(request)
    assert 'grant_wholesale' not in actions and 'revoke_wholesale' not in actions
    assert 'grant_founder' in actions  # the other badges stay content's

    store = _store('ws_shop_c')
    _run_store_action(user, 'grant_wholesale', store)
    assert not _wholesale(store)


def test_finance_makes_a_store_wholesale_and_takes_it_back():
    user = staff('ws_finance', FINANCE)
    store = _store('ws_shop_f')
    _run_store_action(user, 'grant_wholesale', store)
    assert _wholesale(store)
    badge = store.badges.get()
    assert badge.granted_by_id == user.pk

    _run_store_action(user, 'revoke_wholesale', store)
    assert not _wholesale(store)


def test_finance_opens_the_stores_list_for_it():
    assert opens(staff('ws_fin_nav', FINANCE), 'core/userstore')


# ---- no status in English -----------------------------------------------------

def test_every_choice_label_is_arabic():
    arabic = re.compile(r'[؀-ۿ]')
    english = []
    for model in apps.get_app_config('core').get_models():
        for field in model._meta.get_fields():
            for value, label in getattr(field, 'flatchoices', None) or ():
                label = str(label)
                if re.search('[A-Za-z]', label) and not arabic.search(label):
                    english.append(f'{model._meta.model_name}.{field.name}: {value} = {label}')
    assert english == []


def test_a_status_reads_in_arabic_in_the_admin():
    from core.models import Transaction, WithdrawalRequest
    assert WithdrawalRequest(status='pending').get_status_display() == 'بانتظار الموافقة'
    assert Transaction(transaction_type='payout').get_transaction_type_display() == 'صرف'
