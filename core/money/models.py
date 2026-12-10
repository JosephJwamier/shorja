"""ثلاثة جداول للمال في اللوحة: لقطات التسوية، وقيود التصحيح، وقوائم التحويل.

مستوردة في آخر core/models.py مثل InboxClaim وStaffNote، فهي من تطبيق core.
"""
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone


def tolerance():
    """فرقٌ أصغر من هذا ليس فرقاً: كسور الدينار لا يحملها البنك."""
    return Decimal(str(getattr(settings, 'RECONCILE_TOLERANCE', 1)))


class MoneySnapshot(models.Model):
    """ما يجب أن يكون في حساب المنصة في لحظة، وما كان فيه فعلاً إن كُتب.

    نوعان:
    - لقطة آخر اليوم: تأخذها مهمّة ليلية (core/money/tasks.py) بعد منتصف
      الليل لليوم الذي انتهى. الفرق بين لقطتين متتاليتين يجب أن يساوي حركة
      المال الداخل والخارج في ذلك اليوم، وإلا فهناك مال تحرّك بلا أثر.
    - مطابقة مع البنك: يكتب الموظف رصيد الحساب الفعلي، فتُؤخذ لقطة في اللحظة
      نفسها ويُحسب الفرق. الرقمان من لحظة واحدة، وإلا فكل شحنة بينهما فرق.

    الفرق المفتوح (open_difference) يبقى في «ما ينتظرك» حتى يُكتب تفسيره.
    """
    KIND_NIGHTLY = 'nightly'
    KIND_BANK = 'bank'
    KIND_CHOICES = [
        (KIND_NIGHTLY, 'لقطة آخر اليوم'),
        (KIND_BANK, 'مطابقة مع البنك'),
    ]

    kind = models.CharField('النوع', max_length=10, choices=KIND_CHOICES)
    day = models.DateField('اليوم', db_index=True)
    taken_at = models.DateTimeField('وقت اللقطة', default=timezone.now)

    wallets = models.DecimalField('أرصدة المحافظ', max_digits=16, decimal_places=2)
    platform = models.DecimalField('حساب المنصة', max_digits=16, decimal_places=2)
    escrow = models.DecimalField('المحجوز في الضمان', max_digits=16, decimal_places=2)
    courier_cash = models.DecimalField('نقد عند شركات التوصيل', max_digits=16, decimal_places=2)
    expected = models.DecimalField('ما يجب أن يكون في الحساب', max_digits=16, decimal_places=2)

    actual = models.DecimalField('الرصيد الفعلي', max_digits=16, decimal_places=2, null=True, blank=True)
    entered_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name='+')
    explanation = models.TextField('تفسير الفرق', blank=True)
    explained_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                     null=True, blank=True, related_name='+')
    explained_at = models.DateTimeField(null=True, blank=True)
    open_difference = models.BooleanField('فرق بلا تفسير', default=False, db_index=True)

    class Meta:
        app_label = 'core'
        ordering = ['-taken_at']
        verbose_name = 'لقطة تسوية'
        verbose_name_plural = 'لقطات التسوية'

    def __str__(self):
        return f'{self.get_kind_display()} {self.day}'

    @property
    def difference(self):
        if self.actual is None:
            return None
        return self.actual - self.expected

    def refresh_open(self):
        diff = self.difference
        self.open_difference = bool(
            diff is not None and abs(diff) >= tolerance() and not self.explanation.strip())


class WalletCorrection(models.Model):
    """«قيد تصحيح»: الطريقة الوحيدة لتغيير رصيد محفظة باليد.

    لا شاشة تعدّل الرصيد مباشرة (WalletAdmin للقراءة فقط). من يحتاج أن يضيف
    مبلغاً أو يخصمه يكتب قيداً بسبب، فيصير معاملةً في حركة أموال الزبون باسم
    «تصحيح من الإدارة»، وسطراً في السجل باسم كاتبه، وبنداً في تسوية يومه.

    المصدر يقرّر أين يذهب الطرف الآخر من المبلغ:
    - من حساب المنصة: تعويض زبون أو استرجاع مبلغ صُرف خطأً. ينتقل المال بين
      محفظة الزبون ومحفظة المنصة، فلا يتغيّر ما يجب أن يكون في البنك.
    - من خارج النظام: مالٌ دخل الحساب البنكي أو خرج منه ولم يسجّله النظام
      (دفعة بوابة ضاعت، تحويل يدوي). يدخل التسوية كحركة داخلة أو خارجة.

    فوق CORRECTION_MANAGER_ABOVE ينتظر موافقة المدير قبل أن يتحرّك شيء.
    """
    DIRECTION_CREDIT = 'credit'
    DIRECTION_DEBIT = 'debit'
    DIRECTION_CHOICES = [
        (DIRECTION_CREDIT, 'إضافة إلى المحفظة'),
        (DIRECTION_DEBIT, 'خصم من المحفظة'),
    ]
    SOURCE_PLATFORM = 'platform'
    SOURCE_OUTSIDE = 'outside'
    SOURCE_CHOICES = [
        (SOURCE_PLATFORM, 'من حساب المنصة وإليه'),
        (SOURCE_OUTSIDE, 'مال دخل الحساب البنكي أو خرج منه خارج النظام'),
    ]
    STATUS_PENDING = 'pending'
    STATUS_APPLIED = 'applied'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'بانتظار المدير'),
        (STATUS_APPLIED, 'نُفِّذ'),
        (STATUS_REJECTED, 'رفضه المدير'),
    ]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name='wallet_corrections', verbose_name='صاحب المحفظة')
    direction = models.CharField('الاتجاه', max_length=10, choices=DIRECTION_CHOICES)
    amount = models.DecimalField('المبلغ', max_digits=14, decimal_places=2)
    source = models.CharField('المصدر', max_length=10, choices=SOURCE_CHOICES)
    reason = models.TextField('السبب', max_length=500)
    status = models.CharField('الحالة', max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                   null=True, related_name='+', verbose_name='كتبه')
    created_at = models.DateTimeField('وقت الكتابة', auto_now_add=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name='+', verbose_name='قرّره')
    decided_at = models.DateTimeField('وقت التنفيذ أو الرفض', null=True, blank=True)
    decision_note = models.TextField('ملاحظة القرار', blank=True)
    transaction = models.ForeignKey('core.Transaction', on_delete=models.SET_NULL,
                                    null=True, blank=True, related_name='+')

    class Meta:
        app_label = 'core'
        ordering = ['-created_at']
        verbose_name = 'قيد تصحيح'
        verbose_name_plural = 'قيود التصحيح'

    def __str__(self):
        sign = '+' if self.direction == self.DIRECTION_CREDIT else '−'
        return f'{sign}{self.amount:,.0f} د.ع — {self.user}'

    @property
    def signed_amount(self):
        return self.amount if self.direction == self.DIRECTION_CREDIT else -self.amount


class TransferBatch(models.Model):
    """«قائمة تحويل اليوم»: سحوبات تُحوَّل من البنك دفعةً واحدة.

    ما دام الطلب في قائمة مفتوحة فهو عند البنك: صاحبه لا يلغيه، ولا يُقرَّر
    وحده من شاشة المراجعة (services/withdrawals). حين يُعلَّم الكل «حُوِّل»
    يُعتمد كل طلب بالخدمة نفسها، فيُخصم من المحفظة ويُحذف رقم الحساب.
    """
    STATUS_OPEN = 'open'
    STATUS_PAID = 'paid'
    STATUS_CANCELLED = 'cancelled'
    STATUS_CHOICES = [
        (STATUS_OPEN, 'مفتوحة'),
        (STATUS_PAID, 'حُوِّلت'),
        (STATUS_CANCELLED, 'أُلغيت'),
    ]

    status = models.CharField('الحالة', max_length=10, choices=STATUS_CHOICES, default=STATUS_OPEN)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                   null=True, related_name='+', verbose_name='أنشأها')
    created_at = models.DateTimeField('وقت الإنشاء', auto_now_add=True)
    paid_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                null=True, blank=True, related_name='+', verbose_name='علّمها محوَّلة')
    paid_at = models.DateTimeField('وقت التحويل', null=True, blank=True)
    bank_reference = models.CharField('رقم عملية البنك', max_length=100, blank=True)
    # What Qi Card took for the whole list; what its people were charged is
    # the sum of their requests' fees (core/money/withdraw_fees.py).
    bank_fee = models.DecimalField('ما أخذته كي كارد', max_digits=12, decimal_places=2, null=True, blank=True)

    class Meta:
        app_label = 'core'
        ordering = ['-created_at']
        verbose_name = 'قائمة تحويل'
        verbose_name_plural = 'قوائم التحويل'

    def __str__(self):
        return f'قائمة تحويل #{self.pk} ({self.get_status_display()})'


class WithdrawalFee(models.Model):
    """عمولة كي كارد على السحب، يدفعها صاحبه (core/money/withdraw_fees.py). صف
    واحد تغيّره الإدارة متى غيّرت كي كارد عمولتها، ويسري على ما يُطلب بعده."""
    fixed = models.DecimalField('مبلغ ثابت على كل سحب', max_digits=10, decimal_places=2, default=Decimal('0.00'))
    percent = models.DecimalField('نسبة من المبلغ (%)', max_digits=6, decimal_places=3, default=Decimal('0.000'))
    updated_at = models.DateTimeField('آخر تغيير', auto_now=True)

    class Meta:
        app_label = 'core'
        verbose_name = 'عمولة السحب'
        verbose_name_plural = 'عمولة السحب'

    def __str__(self):
        parts = []
        if self.fixed:
            parts.append(f'{self.fixed:,.0f} د.ع')
        if self.percent:
            parts.append(f'{self.percent_text}%')
        return ' + '.join(parts) or 'بلا عمولة'

    @property
    def percent_text(self):
        """0.500 as 0.5, with a point whatever the page's language is."""
        return f'{self.percent.normalize():f}'

    @classmethod
    def current(cls):
        return cls.objects.get_or_create(pk=1)[0]


class TripDue(models.Model):
    """أجرة رحلة توصيل على بائع، يدفعها نقداً لسائق شركة التوصيل التي قامت بها
    (core/money/dues.py). ما بقي منها = المبلغ − المدفوع، حتى تُغلق بدفعها أو
    بإسقاطها."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name='trip_dues', verbose_name='على من')
    order = models.ForeignKey('core.DeliveryOrder', on_delete=models.CASCADE,
                              related_name='dues', verbose_name='رحلة التوصيل')
    amount = models.DecimalField('المبلغ', max_digits=14, decimal_places=2)
    paid = models.DecimalField('دُفع منها', max_digits=14, decimal_places=2, default=Decimal('0.00'))
    cash = models.DecimalField('منه نقداً للشركة', max_digits=14, decimal_places=2, default=Decimal('0.00'))
    created_at = models.DateTimeField('منذ', auto_now_add=True)
    settled_at = models.DateTimeField('أُغلق', null=True, blank=True, db_index=True)
    waived = models.DecimalField('أُسقط منه', max_digits=14, decimal_places=2, default=Decimal('0.00'))
    waived_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                  null=True, blank=True, related_name='+', verbose_name='أسقطه')
    waived_note = models.CharField('سبب الإسقاط', max_length=500, blank=True)

    class Meta:
        app_label = 'core'
        ordering = ['-pk']
        verbose_name = 'أجرة توصيل مستحقة'
        verbose_name_plural = 'أجور توصيل مستحقة'

    def __str__(self):
        return f'{self.left:,.0f} د.ع على {self.user}'

    @property
    def left(self):
        return self.amount - self.paid - self.waived

    @property
    def trip(self):
        return 'أجرة الإرجاع إلى البائع' if self.order.direction == 'return' else 'أجرة التوصيل إلى الزبون'
