"""The money pages of the admin redesign, phase 4 (core/money).

Three tables: the reconciliation snapshots, the correction entries (the only
way to change a balance by hand), and the bank transfer lists. A withdrawal
learns which list it is in, who gave the first of two approvals, and why it
was approved despite the «شحن ثم سحب» warning. Two transaction types record
a correction in the customer's own money story.

Finance (الشؤون المالية) gets the tables it works with: it reconciles,
writes corrections (the large ones still wait for the superuser), and pays
the transfer lists. Nobody else gets anything.
"""

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


FINANCE = 'الشؤون المالية'
GRANTS = [
    'view_moneysnapshot', 'change_moneysnapshot',
    'view_walletcorrection', 'add_walletcorrection',
    'view_transferbatch', 'change_transferbatch',
]


def grant(apps, schema_editor):
    # Permission rows appear on post_migrate; a fresh database needs them now (as 0115).
    from django.apps import apps as global_apps
    from django.contrib.auth.management import create_permissions

    create_permissions(global_apps.get_app_config('core'), verbosity=0)
    Group = apps.get_model('auth', 'Group')
    Permission = apps.get_model('auth', 'Permission')
    group = Group.objects.filter(name=FINANCE).first()
    if group is not None:
        group.permissions.add(*Permission.objects.filter(
            content_type__app_label='core', codename__in=GRANTS))


def revoke(apps, schema_editor):
    Group = apps.get_model('auth', 'Group')
    Permission = apps.get_model('auth', 'Permission')
    group = Group.objects.filter(name=FINANCE).first()
    if group is not None:
        group.permissions.remove(*Permission.objects.filter(
            content_type__app_label='core', codename__in=GRANTS))


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0117_staff_notes'),
    ]

    operations = [
        migrations.AddField(
            model_name='withdrawalrequest',
            name='first_approved_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='withdrawalrequest',
            name='first_approved_by',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='الموافقة الأولى'),
        ),
        migrations.AddField(
            model_name='withdrawalrequest',
            name='risk_note',
            field=models.TextField(blank=True, verbose_name='سبب الموافقة رغم التنبيه'),
        ),
        migrations.AlterField(
            model_name='transaction',
            name='transaction_type',
            field=models.CharField(choices=[('deposit', 'عربون'), ('payment', 'دفعة'), ('refund', 'استرداد'), ('commission', 'عمولة'), ('penalty', 'غرامة'), ('withdrawal', 'سحب'), ('storage_fee', 'رسوم تخزين'), ('purchase', 'شراء'), ('payout', 'صرف'), ('delivery_fee', 'رسوم توصيل'), ('installment', 'تمويل بالتقسيط'), ('installment_fee', 'رسوم التقسيط'), ('coupon_subsidy', 'دعم كوبون'), ('correction_in', 'تصحيح من الإدارة (إضافة)'), ('correction_out', 'تصحيح من الإدارة (خصم)')], max_length=20),
        ),
        migrations.CreateModel(
            name='MoneySnapshot',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('kind', models.CharField(choices=[('nightly', 'لقطة آخر اليوم'), ('bank', 'مطابقة مع البنك')], max_length=10, verbose_name='النوع')),
                ('day', models.DateField(db_index=True, verbose_name='اليوم')),
                ('taken_at', models.DateTimeField(default=django.utils.timezone.now, verbose_name='وقت اللقطة')),
                ('wallets', models.DecimalField(decimal_places=2, max_digits=16, verbose_name='أرصدة المحافظ')),
                ('platform', models.DecimalField(decimal_places=2, max_digits=16, verbose_name='حساب المنصة')),
                ('escrow', models.DecimalField(decimal_places=2, max_digits=16, verbose_name='المحجوز في الضمان')),
                ('courier_cash', models.DecimalField(decimal_places=2, max_digits=16, verbose_name='نقد عند شركات التوصيل')),
                ('expected', models.DecimalField(decimal_places=2, max_digits=16, verbose_name='ما يجب أن يكون في الحساب')),
                ('actual', models.DecimalField(blank=True, decimal_places=2, max_digits=16, null=True, verbose_name='الرصيد الفعلي')),
                ('explanation', models.TextField(blank=True, verbose_name='تفسير الفرق')),
                ('explained_at', models.DateTimeField(blank=True, null=True)),
                ('open_difference', models.BooleanField(db_index=True, default=False, verbose_name='فرق بلا تفسير')),
                ('entered_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('explained_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'لقطة تسوية',
                'verbose_name_plural': 'لقطات التسوية',
                'ordering': ['-taken_at'],
            },
        ),
        migrations.CreateModel(
            name='TransferBatch',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(choices=[('open', 'مفتوحة'), ('paid', 'حُوِّلت'), ('cancelled', 'أُلغيت')], default='open', max_length=10, verbose_name='الحالة')),
                ('created_at', models.DateTimeField(auto_now_add=True, verbose_name='وقت الإنشاء')),
                ('paid_at', models.DateTimeField(blank=True, null=True, verbose_name='وقت التحويل')),
                ('bank_reference', models.CharField(blank=True, max_length=100, verbose_name='رقم عملية البنك')),
                ('created_by', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='أنشأها')),
                ('paid_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='علّمها محوَّلة')),
            ],
            options={
                'verbose_name': 'قائمة تحويل',
                'verbose_name_plural': 'قوائم التحويل',
                'ordering': ['-created_at'],
            },
        ),
        migrations.AddField(
            model_name='withdrawalrequest',
            name='batch',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='withdrawals', to='core.transferbatch', verbose_name='قائمة التحويل'),
        ),
        migrations.CreateModel(
            name='WalletCorrection',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('direction', models.CharField(choices=[('credit', 'إضافة إلى المحفظة'), ('debit', 'خصم من المحفظة')], max_length=10, verbose_name='الاتجاه')),
                ('amount', models.DecimalField(decimal_places=2, max_digits=14, verbose_name='المبلغ')),
                ('source', models.CharField(choices=[('platform', 'من حساب المنصة وإليه'), ('outside', 'مال دخل الحساب البنكي أو خرج منه خارج النظام')], max_length=10, verbose_name='المصدر')),
                ('reason', models.TextField(max_length=500, verbose_name='السبب')),
                ('status', models.CharField(choices=[('pending', 'بانتظار المدير'), ('applied', 'نُفِّذ'), ('rejected', 'رفضه المدير')], default='pending', max_length=10, verbose_name='الحالة')),
                ('created_at', models.DateTimeField(auto_now_add=True, verbose_name='وقت الكتابة')),
                ('decided_at', models.DateTimeField(blank=True, null=True, verbose_name='وقت التنفيذ أو الرفض')),
                ('decision_note', models.TextField(blank=True, verbose_name='ملاحظة القرار')),
                ('created_by', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='كتبه')),
                ('decided_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='قرّره')),
                ('transaction', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to='core.transaction')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='wallet_corrections', to=settings.AUTH_USER_MODEL, verbose_name='صاحب المحفظة')),
            ],
            options={
                'verbose_name': 'قيد تصحيح',
                'verbose_name_plural': 'قيود التصحيح',
                'ordering': ['-created_at'],
            },
        ),
        migrations.RunPython(grant, revoke),
    ]
