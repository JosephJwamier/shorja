"""A delivery company's account with the platform (core/money/couriers.py).

CashSettlement becomes the account's entries: cash handed over, netting
against the company's own fees, write-offs and corrections, each with a
status, a decision and the company's own answer. Existing rows stay what
they were: cash handed over, applied, dated when they were written.

Recording cash received was delivery operations' action; it is finance's
now, and finance can open the orders behind it.
"""
import django.core.validators
import django.db.models.deletion
from decimal import Decimal
from django.conf import settings
from django.db import migrations, models

FINANCE = ['view_deliveryorder', 'view_deliverycompany',
           'view_cashsettlement', 'add_cashsettlement', 'change_cashsettlement']


def forward(apps, schema_editor):
    from django.apps import apps as global_apps
    from django.contrib.auth.management import create_permissions

    create_permissions(global_apps.get_app_config('core'), verbosity=0)
    Group = apps.get_model('auth', 'Group')
    Permission = apps.get_model('auth', 'Permission')
    finance = Group.objects.filter(name='الشؤون المالية').first()
    if finance is not None:
        finance.permissions.add(*Permission.objects.filter(
            content_type__app_label='core', codename__in=FINANCE))
    CashSettlement = apps.get_model('core', 'CashSettlement')
    CashSettlement.objects.filter(applied_at__isnull=True).update(applied_at=models.F('created_at'))
    DeliveryCompany = apps.get_model('core', 'DeliveryCompany')
    DeliveryOrder = apps.get_model('core', 'DeliveryOrder')
    for company in DeliveryCompany.objects.all():
        oldest = DeliveryOrder.objects.filter(
            company=company, cash_collected=True, cash_settlement__isnull=True, cash_due_to_platform__gt=0,
        ).order_by('cash_collected_at').values_list('cash_collected_at', flat=True).first()
        if oldest:
            DeliveryCompany.objects.filter(pk=company.pk).update(cash_since=oldest)


def backward(apps, schema_editor):
    Group = apps.get_model('auth', 'Group')
    Permission = apps.get_model('auth', 'Permission')
    finance = Group.objects.filter(name='الشؤون المالية').first()
    if finance is not None:
        finance.permissions.remove(*Permission.objects.filter(
            content_type__app_label='core', codename__in=('add_cashsettlement', 'change_cashsettlement')))


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0120_coupon_fixes'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='cashsettlement',
            options={'ordering': ['-created_at'], 'verbose_name': 'حركة حساب شركة توصيل', 'verbose_name_plural': 'حركات حسابات شركات التوصيل'},
        ),
        migrations.AddField(
            model_name='cashsettlement',
            name='applied_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='cashsettlement',
            name='company_ack',
            field=models.CharField(blank=True, choices=[('', 'لم تُجب'), ('confirmed', 'أكّدته الشركة'), ('disputed', 'اعترضت عليه الشركة'), ('resolved', 'عولج اعتراضها')], default='', max_length=10),
        ),
        migrations.AddField(
            model_name='cashsettlement',
            name='company_ack_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='cashsettlement',
            name='company_note',
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name='cashsettlement',
            name='decided_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='cashsettlement',
            name='decided_by',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='cash_settlements_decided', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddField(
            model_name='cashsettlement',
            name='decision_note',
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name='cashsettlement',
            name='kind',
            field=models.CharField(choices=[('cash', 'نقد سلّمته الشركة'), ('netting', 'مقاصّة من أجورها'), ('write_off', 'شطب تتحمّله المنصة'), ('adjust_up', 'تصحيح يزيد ما عليها')], db_index=True, default='cash', max_length=12),
        ),
        migrations.AddField(
            model_name='cashsettlement',
            name='method',
            field=models.CharField(blank=True, choices=[('cash', 'نقداً'), ('bank', 'حوالة بنكية')], max_length=6),
        ),
        migrations.AddField(
            model_name='cashsettlement',
            name='reference',
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.AddField(
            model_name='cashsettlement',
            name='status',
            field=models.CharField(choices=[('pending', 'بانتظار موافقة'), ('applied', 'مُطبَّقة'), ('rejected', 'مرفوضة')], db_index=True, default='applied', max_length=10),
        ),
        migrations.AddField(
            model_name='deliverycompany',
            name='cash_limit',
            field=models.DecimalField(decimal_places=2, default=Decimal('3000000.00'), max_digits=14, validators=[django.core.validators.MinValueValidator(0)], verbose_name='حدّ النقد قبل التنبيه'),
        ),
        migrations.AddField(
            model_name='deliverycompany',
            name='cash_since',
            field=models.DateTimeField(blank=True, db_index=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='deliverycompany',
            name='settle_every_days',
            field=models.PositiveSmallIntegerField(default=3, validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(60)], verbose_name='تُسوّى كل (يوم)'),
        ),
        migrations.AlterField(
            model_name='cashsettlement',
            name='company',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='cash_settlements', to='core.deliverycompany'),
        ),
        migrations.AlterField(
            model_name='transaction',
            name='transaction_type',
            field=models.CharField(choices=[('deposit', 'عربون'), ('payment', 'دفعة'), ('refund', 'استرداد'), ('commission', 'عمولة'), ('penalty', 'غرامة'), ('withdrawal', 'سحب'), ('storage_fee', 'رسوم تخزين'), ('purchase', 'شراء'), ('payout', 'صرف'), ('delivery_fee', 'رسوم توصيل'), ('installment', 'تمويل بالتقسيط'), ('installment_fee', 'رسوم التقسيط'), ('coupon_subsidy', 'دعم كوبون'), ('correction_in', 'تصحيح من الإدارة (إضافة)'), ('correction_out', 'تصحيح من الإدارة (خصم)'), ('courier_netting', 'مقاصّة مع نقد التوصيل'), ('courier_write_off', 'شطب نقد توصيل'), ('courier_adjust', 'تصحيح نقد توصيل')], max_length=20),
        ),
        migrations.RunPython(forward, backward),
    ]
