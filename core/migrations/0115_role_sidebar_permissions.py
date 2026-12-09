"""Give each staff role the tables its part of the new sidebar shows.

The admin redesign (2026-12-08, core/admin_nav.py) shows each staff member
the tables their group may open. Several tables each role works with were
never granted, so the role could not see them at all:

- الشؤون المالية decides card top-ups and installment requests, but could
  not open the gateway payments or the installment plans. It also reads
  the store badges and the cash settlements, and now opens the stores
  list, because turning a store into «متجر جملة» (paid at once, no
  warranty hold) is its decision since this redesign
  (UserStoreAdmin.has_wholesale_permission), no longer content's.
- الدعم الفني handles reports and disputes, but could not open the reports,
  a dispute's replies and photos, or the blocks between users.
- إدارة المحتوى moderates items and live streams, but could not see the
  reports on them, the reels, or who is banned from a stream.
- عمليات التوصيل runs the delivery companies, but could not open the
  batches, the cash settlements, or the tariff.

View is all most of them need. Where the role makes the decision, change
is granted too: installment requests (finance), reports (support),
archiving a reel (content), and the delivery tariff (delivery). Nothing
here lets a role move money it could not move before. Approving a
withdrawal or settling held wholesale money still needs
change_withdrawalrequest, and only finance has it.
"""
from django.db import migrations

GRANTS = {
    'الشؤون المالية': [
        'view_paymentintent',
        'view_installmentplan', 'change_installmentplan',
        'view_installmentcollection', 'view_installmentreversal',
        'view_cashsettlement', 'view_storebadge', 'view_userstore',
    ],
    'الدعم الفني': [
        'view_report', 'change_report',
        'view_disputereply', 'view_disputeimage', 'view_userblock',
    ],
    'إدارة المحتوى': [
        'view_report',
        'view_reel', 'change_reel', 'view_reelcomment',
        'view_livesessionban',
    ],
    'عمليات التوصيل': [
        'view_deliverybatch', 'view_cashsettlement',
        'view_deliveryrate', 'add_deliveryrate', 'change_deliveryrate',
    ],
}


def grant(apps, schema_editor):
    # Permission rows appear on post_migrate, after the whole run; a fresh
    # database (tests, CI) needs them now. Same as 0033 and 0090.
    from django.apps import apps as global_apps
    from django.contrib.auth.management import create_permissions

    create_permissions(global_apps.get_app_config('core'), verbosity=0)

    Group = apps.get_model('auth', 'Group')
    Permission = apps.get_model('auth', 'Permission')
    for name, codenames in GRANTS.items():
        group = Group.objects.filter(name=name).first()
        if group is None:
            continue
        group.permissions.add(*Permission.objects.filter(
            content_type__app_label='core', codename__in=codenames))


def revoke(apps, schema_editor):
    Group = apps.get_model('auth', 'Group')
    Permission = apps.get_model('auth', 'Permission')
    for name, codenames in GRANTS.items():
        group = Group.objects.filter(name=name).first()
        if group is None:
            continue
        group.permissions.remove(*Permission.objects.filter(
            content_type__app_label='core', codename__in=codenames))


class Migration(migrations.Migration):
    dependencies = [('core', '0114_arabic_choice_labels')]
    operations = [migrations.RunPython(grant, revoke)]
