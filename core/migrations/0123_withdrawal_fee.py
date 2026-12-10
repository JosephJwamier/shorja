"""Qi Card's fee on withdrawals, paid by whoever withdraws (2026-12-10).

Starts at nothing, so a deploy changes no request until the fee is written on
the transfer list page. Requests already waiting keep the zero they were asked
with: their owners were promised the whole amount.
"""
from decimal import Decimal
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0122_delivery_dispatch'),
    ]

    operations = [
        migrations.CreateModel(
            name='WithdrawalFee',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('fixed', models.DecimalField(decimal_places=2, default=Decimal('0.00'), max_digits=10, verbose_name='مبلغ ثابت على كل سحب')),
                ('percent', models.DecimalField(decimal_places=3, default=Decimal('0.000'), max_digits=6, verbose_name='نسبة من المبلغ (%)')),
                ('updated_at', models.DateTimeField(auto_now=True, verbose_name='آخر تغيير')),
            ],
            options={
                'verbose_name': 'عمولة السحب',
                'verbose_name_plural': 'عمولة السحب',
            },
        ),
        migrations.AddField(
            model_name='transferbatch',
            name='bank_fee',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True, verbose_name='ما أخذته كي كارد'),
        ),
        migrations.AddField(
            model_name='withdrawalrequest',
            name='bank_fee',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True, verbose_name='ما أخذته كي كارد'),
        ),
        migrations.AddField(
            model_name='withdrawalrequest',
            name='fee',
            field=models.DecimalField(decimal_places=2, default=Decimal('0.00'), max_digits=12, verbose_name='عمولة كي كارد'),
        ),
        migrations.AlterField(
            model_name='transaction',
            name='transaction_type',
            field=models.CharField(choices=[('deposit', 'عربون'), ('payment', 'دفعة'), ('refund', 'استرداد'), ('commission', 'عمولة'), ('penalty', 'غرامة'), ('withdrawal', 'سحب'), ('storage_fee', 'رسوم تخزين'), ('purchase', 'شراء'), ('payout', 'صرف'), ('delivery_fee', 'رسوم توصيل'), ('installment', 'تمويل بالتقسيط'), ('installment_fee', 'رسوم التقسيط'), ('coupon_subsidy', 'دعم كوبون'), ('correction_in', 'تصحيح من الإدارة (إضافة)'), ('correction_out', 'تصحيح من الإدارة (خصم)'), ('courier_netting', 'مقاصّة مع نقد التوصيل'), ('courier_write_off', 'شطب نقد توصيل'), ('courier_adjust', 'تصحيح نقد توصيل'), ('courier_trip', 'أجرة رحلة توصيل'), ('withdrawal_fee', 'عمولة سحب'), ('transfer_loss', 'عمولة سحب زادت عمّا خُصم من الناس'), ('transfer_gain', 'عمولة سحب نقصت عمّا خُصم من الناس')], max_length=20),
        ),
    ]
