"""Several delivery companies: how new orders are spread over them, orders
moved from one to another, and who pays for a trip that brought no sale.

The owner's rules of 2026-12-10. A refusal with no complaint costs the buyer the
deposit, which is the seller's, and the delivery company bears its trip: the
default for companies and for legs already dispatched. When a dispute sends
goods back, the ruling says how much of their money the buyer gets and who pays
each trip. The platform pays for nobody: the buyer's part comes out of what
goes back to them, and the seller pays theirs in cash to the courier who brings
the goods home (TripDue). Disputes already ruled keep the new fields blank,
and their trips stay unpaid as they were.

Companies all start at order 1, share 1, the whole country and no daily limit,
so with one company nothing changes. The altered fields on deliverycompany and
deliveryrate only gained Arabic labels.
"""
import django.core.validators
import django.db.models.deletion
import django.utils.timezone
from decimal import Decimal
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0121_courier_accounts'),
    ]

    operations = [
        migrations.CreateModel(
            name='DispatchSettings',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('method', models.CharField(choices=[('priority', 'بالترتيب: الأولى ما دامت تستطيع، ثم التي بعدها'), ('share', 'بالحصص: لكل شركة نصيبها من الطلبات'), ('load', 'الأقل انشغالاً: من عندها أقل طلبات مفتوحة')], default='priority', max_length=10, verbose_name='طريقة التوزيع')),
                ('balance_from', models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'verbose_name': 'إعدادات توزيع التوصيل',
                'verbose_name_plural': 'إعدادات توزيع التوصيل',
            },
        ),
        migrations.AddField(
            model_name='deliverycompany',
            name='accepts_new',
            field=models.BooleanField(default=True, help_text='أطفئها لتنهي الشركة ما عندها دون أن يُسند إليها جديد', verbose_name='تستلم طلبات جديدة'),
        ),
        migrations.AddField(
            model_name='deliverycompany',
            name='daily_capacity',
            field=models.PositiveIntegerField(blank=True, help_text='فارغ = بلا حدّ', null=True, validators=[django.core.validators.MinValueValidator(1)], verbose_name='أقصى رحلات في اليوم'),
        ),
        migrations.AddField(
            model_name='deliverycompany',
            name='governorates',
            field=models.JSONField(blank=True, default=list, help_text='بلا تحديد = كل العراق. تُسند إليها الرحلة إن كانت محافظتا الاستلام والتسليم من هذه', verbose_name='المحافظات التي تخدمها'),
        ),
        migrations.AddField(
            model_name='deliverycompany',
            name='priority',
            field=models.PositiveSmallIntegerField(default=1, help_text='الأصغر أولاً', validators=[django.core.validators.MinValueValidator(1)], verbose_name='الترتيب'),
        ),
        migrations.AddField(
            model_name='deliverycompany',
            name='refused_bearer',
            field=models.CharField(choices=[('company', 'الشركة، فلا أجرة لها'), ('buyer', 'الزبون مما دفعه في التطبيق، وإن لم يدفع شيئاً فالشركة'), ('seller', 'البائع، يدفعها نقداً للسائق حين يعيد إليه البضاعة')], default='company', max_length=10, verbose_name='من يتحمّل المرفوض بلا سبب'),
        ),
        migrations.AddField(
            model_name='deliverycompany',
            name='refused_percent',
            field=models.DecimalField(decimal_places=2, default=Decimal('100.00'), max_digits=5, validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(100)], verbose_name='أجرة المرفوض (% من أجرة التوصيل)'),
        ),
        migrations.AddField(
            model_name='deliverycompany',
            name='return_percent',
            field=models.DecimalField(decimal_places=2, default=Decimal('100.00'), help_text='حين يُحسم نزاع بإعادة البضاعة إلى البائع. من يدفعها يُختار في كل نزاع', max_digits=5, validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(100)], verbose_name='أجرة الإرجاع (% من أجرة التوصيل)'),
        ),
        migrations.AddField(
            model_name='deliverycompany',
            name='share',
            field=models.PositiveSmallIntegerField(default=1, help_text='شركة حصتها 2 تأخذ ضعف ما تأخذه شركة حصتها 1', validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(100)], verbose_name='الحصة'),
        ),
        migrations.AddField(
            model_name='deliveryorder',
            name='trip_bearer',
            field=models.CharField(choices=[('company', 'الشركة، فلا أجرة لها'), ('buyer', 'الزبون مما دفعه في التطبيق، وإن لم يدفع شيئاً فالشركة'), ('seller', 'البائع، يدفعها نقداً للسائق حين يعيد إليه البضاعة')], default='company', max_length=10, verbose_name='من يتحمّل أجرتها إن لم تتمّ'),
        ),
        migrations.AddField(
            model_name='deliveryorder',
            name='trip_bearer_percent',
            field=models.DecimalField(decimal_places=2, default=Decimal('100.00'), max_digits=5),
        ),
        migrations.AddField(
            model_name='deliveryorder',
            name='trip_held',
            field=models.DecimalField(blank=True, decimal_places=2, editable=False, max_digits=14, null=True, verbose_name='أجرة إرجاع محجوزة حتى تصل البضاعة'),
        ),
        migrations.AddField(
            model_name='deliveryorder',
            name='trip_paid',
            field=models.DecimalField(blank=True, decimal_places=2, editable=False, max_digits=14, null=True, verbose_name='ما أخذته الشركة عن رحلة لم تتمّ'),
        ),
        migrations.AddField(
            model_name='dispute',
            name='goods_back',
            field=models.BooleanField(default=False, verbose_name='البضاعة تعود إلى البائع'),
        ),
        migrations.AddField(
            model_name='dispute',
            name='outbound_payer',
            field=models.CharField(blank=True, choices=[('buyer', 'الزبون'), ('seller', 'البائع')], max_length=10, verbose_name='من يدفع أجرة التوصيل إلى الزبون'),
        ),
        migrations.AddField(
            model_name='dispute',
            name='refund_amount',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=14, null=True, verbose_name='المبلغ الذي قُرّر إرجاعه'),
        ),
        migrations.AddField(
            model_name='dispute',
            name='return_payer',
            field=models.CharField(blank=True, choices=[('buyer', 'الزبون'), ('seller', 'البائع')], max_length=10, verbose_name='من يدفع أجرة الإرجاع إلى البائع'),
        ),
        migrations.AddField(
            model_name='reservation',
            name='delivery_company',
            field=models.ForeignKey(blank=True, editable=False, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='priced_reservations', to='core.deliverycompany'),
        ),
        migrations.AlterField(
            model_name='cashsettlement',
            name='kind',
            field=models.CharField(choices=[('cash', 'نقد سلّمته الشركة'), ('netting', 'مقاصّة من أجورها'), ('write_off', 'شطب تتحمّله المنصة'), ('adjust_up', 'تصحيح يزيد ما عليها'), ('fee_back', 'أجرة عادت للزبون، تُحصَّل من البائع'), ('seller_cut', 'حصة المنصة مما دفعه البائع نقداً')], db_index=True, default='cash', max_length=12),
        ),
        migrations.AlterField(
            model_name='deliverycompany',
            name='account',
            field=models.OneToOneField(blank=True, help_text='الحساب الذي تدخل به الشركة بوابة التوصيل، وإلى محفظته تذهب أجورها', null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='delivery_company', to=settings.AUTH_USER_MODEL, verbose_name='حساب البوابة'),
        ),
        migrations.AlterField(
            model_name='deliverycompany',
            name='created_at',
            field=models.DateTimeField(auto_now_add=True, verbose_name='أُضيفت'),
        ),
        migrations.AlterField(
            model_name='deliverycompany',
            name='inter_governorate_fee',
            field=models.DecimalField(decimal_places=2, default=Decimal('0.00'), help_text='رسم التوصيل إلى محافظة مختلفة عن محافظة البائع', max_digits=14, verbose_name='أجرة بين المحافظات'),
        ),
        migrations.AlterField(
            model_name='deliverycompany',
            name='intra_governorate_fee',
            field=models.DecimalField(decimal_places=2, default=Decimal('0.00'), help_text='رسم التوصيل داخل نفس محافظة البائع', max_digits=14, verbose_name='أجرة داخل المحافظة'),
        ),
        migrations.AlterField(
            model_name='deliverycompany',
            name='is_active',
            field=models.BooleanField(default=True, help_text='الشركة الموقوفة لا ترى طلباتها: انقل ما عندها قبل إيقافها، أو أوقف استلامها الجديد وحده', verbose_name='عاملة'),
        ),
        migrations.AlterField(
            model_name='deliverycompany',
            name='max_combined_units',
            field=models.PositiveIntegerField(default=6, help_text='أقصى مجموع "وحدات حجم" يمكن دمجها برحلة توصيل واحدة برسم واحد', verbose_name='سعة الرحلة الواحدة'),
        ),
        migrations.AlterField(
            model_name='deliverycompany',
            name='name',
            field=models.CharField(max_length=200, verbose_name='اسم الشركة'),
        ),
        migrations.AlterField(
            model_name='deliverycompany',
            name='platform_commission_percent',
            field=models.DecimalField(decimal_places=2, default=Decimal('0.00'), help_text='نسبة عمولة المنصّة من رسم التوصيل لهذه الشركة (%)', max_digits=5, validators=[django.core.validators.MinValueValidator(0), django.core.validators.MaxValueValidator(100)], verbose_name='عمولة المنصة %'),
        ),
        migrations.AlterField(
            model_name='deliverycompany',
            name='primary_contact_name',
            field=models.CharField(blank=True, max_length=200, verbose_name='المسؤول فيها'),
        ),
        migrations.AlterField(
            model_name='deliverycompany',
            name='primary_contact_phone',
            field=models.CharField(blank=True, max_length=20, verbose_name='هاتف المسؤول'),
        ),
        migrations.AlterField(
            model_name='deliveryrate',
            name='fee',
            field=models.DecimalField(decimal_places=2, max_digits=14, validators=[django.core.validators.MinValueValidator(0)], verbose_name='الأجرة'),
        ),
        migrations.AlterField(
            model_name='deliveryrate',
            name='from_governorate',
            field=models.CharField(blank=True, choices=[('بغداد', 'بغداد'), ('البصرة', 'البصرة'), ('نينوى', 'نينوى'), ('أربيل', 'أربيل'), ('النجف', 'النجف'), ('كربلاء', 'كربلاء'), ('كركوك', 'كركوك'), ('الأنبار', 'الأنبار'), ('بابل', 'بابل'), ('ذي قار', 'ذي قار'), ('ديالى', 'ديالى'), ('واسط', 'واسط'), ('ميسان', 'ميسان'), ('المثنى', 'المثنى'), ('القادسية', 'القادسية'), ('صلاح الدين', 'صلاح الدين'), ('دهوك', 'دهوك'), ('السليمانية', 'السليمانية')], help_text='فارغ = أي محافظة', max_length=100, verbose_name='من'),
        ),
        migrations.AlterField(
            model_name='deliveryrate',
            name='is_active',
            field=models.BooleanField(default=True, verbose_name='سارية'),
        ),
        migrations.AlterField(
            model_name='deliveryrate',
            name='package_size',
            field=models.CharField(blank=True, choices=[('small', 'صغير'), ('medium', 'متوسط'), ('large', 'كبير'), ('bulky', 'ضخم')], help_text='فارغ = أي حجم', max_length=10, verbose_name='حجم الطرد'),
        ),
        migrations.AlterField(
            model_name='deliveryrate',
            name='to_governorate',
            field=models.CharField(blank=True, choices=[('بغداد', 'بغداد'), ('البصرة', 'البصرة'), ('نينوى', 'نينوى'), ('أربيل', 'أربيل'), ('النجف', 'النجف'), ('كربلاء', 'كربلاء'), ('كركوك', 'كركوك'), ('الأنبار', 'الأنبار'), ('بابل', 'بابل'), ('ذي قار', 'ذي قار'), ('ديالى', 'ديالى'), ('واسط', 'واسط'), ('ميسان', 'ميسان'), ('المثنى', 'المثنى'), ('القادسية', 'القادسية'), ('صلاح الدين', 'صلاح الدين'), ('دهوك', 'دهوك'), ('السليمانية', 'السليمانية')], help_text='فارغ = أي محافظة', max_length=100, verbose_name='إلى'),
        ),
        migrations.AlterField(
            model_name='dispute',
            name='resolution_action',
            field=models.CharField(blank=True, choices=[('refund_buyer', 'إرجاع المبلغ للمشتري'), ('refund_less_deposit', 'إرجاع المبلغ إلا العربون'), ('partial_refund', 'إرجاع جزئي'), ('pay_seller', 'الدفع للبائع'), ('no_action', 'لا إجراء')], max_length=20),
        ),
        migrations.AlterField(
            model_name='transaction',
            name='transaction_type',
            field=models.CharField(choices=[('deposit', 'عربون'), ('payment', 'دفعة'), ('refund', 'استرداد'), ('commission', 'عمولة'), ('penalty', 'غرامة'), ('withdrawal', 'سحب'), ('storage_fee', 'رسوم تخزين'), ('purchase', 'شراء'), ('payout', 'صرف'), ('delivery_fee', 'رسوم توصيل'), ('installment', 'تمويل بالتقسيط'), ('installment_fee', 'رسوم التقسيط'), ('coupon_subsidy', 'دعم كوبون'), ('correction_in', 'تصحيح من الإدارة (إضافة)'), ('correction_out', 'تصحيح من الإدارة (خصم)'), ('courier_netting', 'مقاصّة مع نقد التوصيل'), ('courier_write_off', 'شطب نقد توصيل'), ('courier_adjust', 'تصحيح نقد توصيل'), ('courier_trip', 'أجرة رحلة توصيل')], max_length=20),
        ),
        migrations.CreateModel(
            name='DeliveryTransfer',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('reason', models.CharField(max_length=300)),
                ('with_goods', models.BooleanField(default=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('from_company', models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name='transfers_out', to='core.deliverycompany')),
                ('moved_by', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='delivery_transfers', to=settings.AUTH_USER_MODEL)),
                ('order', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='transfers', to='core.deliveryorder')),
                ('to_company', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='transfers_in', to='core.deliverycompany')),
            ],
            options={
                'verbose_name': 'نقل طلب توصيل',
                'verbose_name_plural': 'نقل طلبات التوصيل',
                'ordering': ['-created_at', '-pk'],
            },
        ),
        migrations.CreateModel(
            name='TripDue',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('amount', models.DecimalField(decimal_places=2, max_digits=14, verbose_name='المبلغ')),
                ('paid', models.DecimalField(decimal_places=2, default=Decimal('0.00'), max_digits=14, verbose_name='دُفع منها')),
                ('cash', models.DecimalField(decimal_places=2, default=Decimal('0.00'), max_digits=14, verbose_name='منه نقداً للشركة')),
                ('created_at', models.DateTimeField(auto_now_add=True, verbose_name='منذ')),
                ('settled_at', models.DateTimeField(blank=True, db_index=True, null=True, verbose_name='أُغلق')),
                ('waived', models.DecimalField(decimal_places=2, default=Decimal('0.00'), max_digits=14, verbose_name='أُسقط منه')),
                ('waived_note', models.CharField(blank=True, max_length=500, verbose_name='سبب الإسقاط')),
                ('order', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='dues', to='core.deliveryorder', verbose_name='رحلة التوصيل')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='trip_dues', to=settings.AUTH_USER_MODEL, verbose_name='على من')),
                ('waived_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL, verbose_name='أسقطه')),
            ],
            options={
                'verbose_name': 'أجرة توصيل مستحقة',
                'verbose_name_plural': 'أجور توصيل مستحقة',
                'ordering': ['-pk'],
            },
        ),
    ]
