"""Coupon fixes from the 2026-12-09 coupons report.

- Reservation.platform_subsidy: what the platform owes the seller for its own
  coupon, fixed at booking. Existing orders get it from their coupon now, while
  the coupon still says what was promised.
- Money on coupons is finance's: «إدارة المحتوى» keeps moderating store coupons
  (change, to stop one), but no longer adds coupons or collected coupons, which
  let it spend the platform's money and hand coupons around the rules. Finance
  gets view/add/change on store coupons; the admin lets only finance touch a
  coupon's money fields (StoreCouponAdmin).
"""
from decimal import Decimal

from django.db import migrations, models

REVOKE = {'إدارة المحتوى': ['add_storecoupon', 'add_couponcollection', 'change_couponcollection']}
GRANT = {'الشؤون المالية': ['view_storecoupon', 'add_storecoupon', 'change_storecoupon',
                            'view_couponcollection']}


def _perms(apps, codenames):
    Permission = apps.get_model('auth', 'Permission')
    return Permission.objects.filter(content_type__app_label='core', codename__in=codenames)


def forward(apps, schema_editor):
    from django.apps import apps as global_apps
    from django.contrib.auth.management import create_permissions

    create_permissions(global_apps.get_app_config('core'), verbosity=0)
    Group = apps.get_model('auth', 'Group')
    for name, codenames in REVOKE.items():
        group = Group.objects.filter(name=name).first()
        if group is not None:
            group.permissions.remove(*_perms(apps, codenames))
    for name, codenames in GRANT.items():
        group = Group.objects.filter(name=name).first()
        if group is not None:
            group.permissions.add(*_perms(apps, codenames))

    Reservation = apps.get_model('core', 'Reservation')
    for r in Reservation.objects.filter(applied_coupon__coupon__platform_funded=True).select_related(
            'applied_coupon__coupon'):
        r.platform_subsidy = min(r.coupon_discount or Decimal('0.00'), r.applied_coupon.coupon.amount)
        r.save(update_fields=['platform_subsidy'])


def backward(apps, schema_editor):
    Group = apps.get_model('auth', 'Group')
    for name, codenames in REVOKE.items():
        group = Group.objects.filter(name=name).first()
        if group is not None:
            group.permissions.add(*_perms(apps, codenames))
    for name, codenames in GRANT.items():
        group = Group.objects.filter(name=name).first()
        if group is not None:
            group.permissions.remove(*_perms(apps, codenames))


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0119_item_min_order_quantity'),
    ]

    operations = [
        migrations.AddField(
            model_name='couponcollection',
            name='expiry_reminded_at',
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='storecoupon',
            name='stopped_by_staff',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='reservation',
            name='platform_subsidy',
            field=models.DecimalField(decimal_places=2, default=Decimal('0.00'), help_text='Platform-funded part of coupon_discount, frozen at booking', max_digits=14),
        ),
        migrations.AlterField(
            model_name='notification',
            name='notification_type',
            field=models.CharField(choices=[('new_bid', 'مزايدة جديدة'), ('outbid', 'تجاوزك مزايد آخر'), ('auction_won', 'فوز بمزاد'), ('auction_ending_soon', 'مزاد ينتهي قريباً'), ('auction_started', 'بدء مزاد'), ('auto_bid_exhausted', 'نفاد حد المزايدة التلقائية'), ('reservation_created', 'حجز جديد'), ('reservation_confirmed', 'تأكيد حجز'), ('reservation_completed', 'اكتمال حجز'), ('reservation_cancelled_by_seller', 'إلغاء حجز من البائع'), ('reservation_cancelled_by_buyer', 'إلغاء حجز من المشتري'), ('reservation_expiring', 'حجز يوشك أن ينتهي'), ('payment_release_requested', 'طلب تحرير دفعة'), ('new_message', 'رسالة جديدة'), ('payment_successful', 'نجاح دفعة'), ('payment_failed', 'فشل دفعة'), ('refund_processed', 'إتمام استرداد'), ('dispute_created', 'نزاع جديد'), ('item_transfer', 'نقل منتج'), ('representative_assigned', 'تعيين مندوب'), ('live_stream_started', 'بدء بث مباشر'), ('live_item_reserved', 'حجز منتج في البث'), ('live_item_sold_out', 'نفاد منتج في البث'), ('report_submitted', 'بلاغ جديد'), ('report_reviewed', 'مراجعة بلاغ'), ('reel_liked', 'إعجاب بريل'), ('reel_comment', 'تعليق على ريل'), ('reel_comment_reply', 'رد على تعليق ريل'), ('coupon_new', 'كوبون جديد من متجر تتابعه'), ('coupon_stopped', 'إيقاف كوبون جمعته'), ('coupon_expiring', 'كوبون يوشك أن ينتهي'), ('general', 'عام')], default='general', max_length=50),
        ),
        migrations.RunPython(forward, backward),
    ]
