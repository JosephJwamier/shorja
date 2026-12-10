"""القائمة الجانبية للوحة الإدارة: مرتّبة حسب العمل، وكل موظف يرى ما يخصّه.

Unfold reads UNFOLD['SIDEBAR']['navigation'] through `navigation()` on every
admin page (settings.py names it by import path), so the list is built per
request. A link to a table the user cannot open is left out, and a section
left with no links disappears with it. That is what makes the role groups
(migrations 0033, 0038, 0090 and 0114) show each staff member their own
part of the panel: the four groups decide what a role may open, and this file
only decides where it sits.

Sections follow the work, not the database: what is waiting, orders, money,
people, content, reports, settings. Tables nobody manages day to day (likes,
views, favourites, saved reels and the like) are not listed; the superuser
reaches every table under «متقدّم».

Phase 1 of the admin redesign, 2026-12-08. Phase 2 (2026-12-09) made the
home page the «ما ينتظرك» inbox and moved the charts to «التقارير». Phase 4
put the money pages (core/money) at the top of «المال».
"""
from django.urls import reverse

from core.monitoring.views import sidebar_permission as can_open_monitoring


def can_open(user, model):
    """`model` is 'app_label.modelname'. Django's admin opens a changelist for
    the view or the change permission, so either is enough to show the link."""
    app_label, name = model.split('.')
    return (user.has_perm(f'{app_label}.view_{name}')
            or user.has_perm(f'{app_label}.change_{name}'))


def _table(title, icon, model, query='', **extra):
    app_label, name = model.split('.')
    return {
        'title': title,
        'icon': icon,
        'link': reverse(f'admin:{app_label}_{name}_changelist') + query,
        'model': model,
        **extra,
    }


def _page(title, icon, link, allowed=None, **extra):
    return {'title': title, 'icon': icon, 'link': link, 'allowed': allowed, **extra}


def _superuser(request):
    return bool(request.user.is_superuser)


def _perm(codename):
    """A page (not a table) shown to whoever holds this permission."""
    return lambda request: request.user.has_perm(codename)


def sections():
    """(section title, links). Each link carries either `model` (shown to
    whoever may open that table) or `allowed` (a check on the request)."""
    return [
        ('ما ينتظرك', [
            # The admin's home page is the inbox (core/inbox): every staff
            # member lands on it, and it shows each one only what their
            # roles may open, so the link needs no permission of its own.
            _page('كل ما ينتظرك', 'inbox', reverse('admin:index'),
                  badge='core.inbox.queues.sidebar_badge', badge_variant='danger'),
            _table('نزاعات تنتظر القرار', 'balance', 'core.dispute', '?status__in=open,investigating',
                   badge='core.admin_site.open_disputes', badge_variant='danger'),
            _table('سحوبات تنتظر الموافقة', 'payments', 'core.withdrawalrequest', '?status__exact=pending',
                   badge='core.admin_site.pending_withdrawals', badge_variant='warning'),
            _table('شحنات تنتظر التأكيد', 'add_card', 'core.depositrequest', '?status__exact=pending',
                   badge='core.admin_site.pending_deposits', badge_variant='warning'),
            _table('طلبات تقسيط تنتظر المراجعة', 'credit_card', 'core.installmentplan',
                   '?state__exact=requested',
                   badge='core.admin_site.pending_installment_requests', badge_variant='warning'),
            _table('بلاغات تنتظر المراجعة', 'flag', 'core.report', '?status__in=pending,reviewing',
                   badge='core.admin_site.pending_reports', badge_variant='warning'),
        ]),
        ('الطلبات', [
            _table('الحجوزات', 'shopping_cart', 'core.reservation'),
            _page('توزيع التوصيل', 'alt_route', reverse('admin-dispatch'),
                  allowed=lambda request: can_open(request.user, 'core.deliveryorder')
                  or can_open(request.user, 'core.deliverycompany')),
            _table('طلبات التوصيل', 'package_2', 'core.deliveryorder'),
            _table('دفعات التوصيل المجمّعة', 'merge_type', 'core.deliverybatch'),
            _table('النزاعات', 'balance', 'core.dispute'),
            _table('المحادثات', 'forum', 'core.chat'),
        ]),
        ('المال', [
            # The money pages (core/money, phase 4 of the redesign, 2026-12-09).
            _page('التسوية اليومية', 'account_balance', reverse('admin-money-day'),
                  allowed=_perm('core.view_moneysnapshot'),
                  badge='core.admin_site.open_differences', badge_variant='danger'),
            _page('قائمة تحويل اليوم', 'outbox', reverse('admin-money-transfers'),
                  allowed=_perm('core.change_withdrawalrequest')),
            _page('حسابات شركات التوصيل', 'local_shipping', reverse('admin-money-couriers'),
                  allowed=lambda request: can_open(request.user, 'core.cashsettlement')
                  or can_open(request.user, 'core.deliverycompany'),
                  badge='core.admin_site.pending_courier_entries', badge_variant='warning'),
            _page('قيود التصحيح', 'edit_note', reverse('admin-money-corrections'),
                  allowed=lambda request: can_open(request.user, 'core.walletcorrection'),
                  badge='core.admin_site.pending_corrections', badge_variant='warning'),
            _page('أجور توصيل على البائعين', 'request_quote', reverse('admin-money-dues'),
                  allowed=_perm('core.view_moneysnapshot'),
                  badge='core.admin_site.open_dues', badge_variant='warning'),
            _page('التقرير الشهري', 'calendar_month', reverse('admin-money-month'),
                  allowed=_perm('core.view_moneysnapshot')),
            _table('المحافظ', 'account_balance_wallet', 'core.wallet'),
            _table('طلبات السحب', 'payments', 'core.withdrawalrequest'),
            _table('شحنات المحفظة', 'add_card', 'core.depositrequest'),
            _table('عمليات بوابة الدفع', 'receipt', 'core.paymentintent'),
            _table('المعاملات المالية', 'receipt_long', 'core.transaction'),
            _table('خطط التقسيط', 'credit_card', 'core.installmentplan'),
            _table('الأقساط المحصَّلة', 'event_repeat', 'core.installmentcollection'),
            _table('إرجاعات التمويل', 'undo', 'core.installmentreversal'),
            _table('صفقات الجملة', 'swap_horiz', 'core.itemtransfer'),
            _table('رسوم التخزين', 'warehouse', 'core.storagefeepayment'),
            _table('حركات شركات التوصيل', 'price_check', 'core.cashsettlement'),
        ]),
        ('الناس', [
            # Every staff member may search; the page shows only what they may open.
            _page('ابحث عن شخص أو طلب', 'person_search', reverse('admin-search')),
            _table('المستخدمون', 'person', 'core.user'),
            _table('المتاجر', 'storefront', 'core.userstore'),
            _table('شارات المتاجر', 'workspace_premium', 'core.storebadge'),
            # Beside the stores: finance decides a coupon's money, content stops
            # one, and neither should open the other's section for it.
            _table('كوبونات المتاجر', 'confirmation_number', 'core.storecoupon'),
            _table('الكوبونات المُجمَّعة', 'redeem', 'core.couponcollection'),
            _table('المندوبون', 'badge', 'core.representative'),
            _table('البلاغات', 'flag', 'core.report'),
            _table('الحظر بين المستخدمين', 'block', 'core.userblock'),
            _table('التقييمات', 'star', 'core.rating'),
            _table('مراجعات المنتجات', 'rate_review', 'core.productreview'),
            _table('مراجعات المتاجر', 'reviews', 'core.storereview'),
        ]),
        ('المحتوى', [
            _table('المنتجات', 'inventory_2', 'core.item'),
            _table('الأقسام', 'category', 'core.category'),
            _table('قوائم السعر الثابت', 'sell', 'core.fixedpricelisting'),
            _table('المزادات', 'gavel', 'core.auctionlisting'),
            _table('البث المباشر', 'live_tv', 'core.livesession'),
            _table('المحظورون من البث', 'voice_over_off', 'core.livesessionban'),
            _table('تعليقات البث', 'chat_bubble', 'core.livesessioncomment'),
            _table('الريلز', 'movie', 'core.reel'),
            _table('تعليقات الريلز', 'comment', 'core.reelcomment'),
            _table('الكتيّبات والباركود', 'qr_code_2', 'core.campaign'),
        ]),
        ('التقارير', [
            # Both include the platform's income: for whoever may open the
            # monitoring page (the superuser, or a group given its permission).
            _page('نبض المنصة', 'monitoring', reverse('admin-reports'), allowed=can_open_monitoring),
            _page('صحة المنصة والنمو', 'monitor_heart', reverse('admin-monitoring'),
                  allowed=can_open_monitoring),
        ]),
        ('الإعدادات', [
            _table('الوثائق القانونية', 'policy', 'core.legaldocument'),
            _table('شركات التوصيل', 'local_shipping', 'core.deliverycompany'),
            _table('تعرفة التوصيل', 'request_quote', 'core.deliveryrate'),
            _table('مجموعات الصلاحيات', 'shield_person', 'auth.group'),
            _table('محاولات الدخول', 'lock_clock', 'axes.accessattempt'),
            _table('أجهزة التحقق بخطوتين', 'verified_user', 'otp_totp.totpdevice'),
            _page('من فعل ماذا', 'manage_history', reverse('admin-money-log'),
                  allowed=lambda request: can_open(request.user, 'auditlog.logentry')),
            _table('سجل التدقيق', 'history', 'auditlog.logentry'),
        ]),
        ('متقدّم', [
            _page('كل جداول المنصة', 'table_view',
                  reverse('admin:app_list', kwargs={'app_label': 'core'}), allowed=_superuser),
        ]),
    ]


def _shown(request, link):
    if 'model' in link:
        return can_open(request.user, link['model'])
    allowed = link.get('allowed')
    return allowed is None or bool(allowed(request))


def navigation(request):
    """UNFOLD['SIDEBAR']['navigation']: the sections this request's user may see."""
    result = []
    for title, links in sections():
        items = [
            {key: value for key, value in link.items() if key not in ('model', 'allowed')}
            for link in links if _shown(request, link)
        ]
        if items:
            result.append({'title': title, 'items': items})
    return result


def show_all_applications(request):
    """Unfold's «كل التطبيقات» drawer lists every table: the superuser's only."""
    return _superuser(request)
