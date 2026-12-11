"""
ReSell Trust - Enhanced Core Django Models
P2P Marketplace with Auctions, Deposits, Representative System, and Advanced Item Transfer
"""
import uuid
from datetime import timedelta
from django.db import models, transaction
from django.contrib.auth.models import AbstractUser
from django.core.validators import MinValueValidator, MaxValueValidator
from django.utils import timezone
from decimal import Decimal
from django.core.exceptions import ValidationError
from .uploads import validate_image
from .iraq_governorates import IRAQ_GOVERNORATE_CHOICES
from .phone_utils import to_e164


def validate_iraqi_mobile(value):
    """Field-level guard so admin forms and serializers both reject a bad
    number with a readable message instead of it reaching save()."""
    if value and not to_e164(value):
        raise ValidationError(
            'رقم هاتف عراقي غير صالح — يجب أن يبدأ بـ 075 أو 077 أو 078 أو 079'
        )


class User(AbstractUser):
    """Extended user model with trust scoring"""
    # The phone is the account's identity: it is required at signup, it is
    # how an account is recovered, and no two accounts may share one.
    #
    # NULL rather than '' for "no phone": MySQL allows any number of NULLs
    # in a unique index but only a single '', so blanks stored as '' would
    # make the second phone-less account (an admin, a fixture) fail to save.
    phone = models.CharField(
        max_length=20, blank=True, null=True, unique=True,
        validators=[validate_iraqi_mobile],
        help_text="E.164, normalised on save (+9647XXXXXXXXX)",
    )
    # Optional now that the phone carries identity, but still a lookup key
    # for password recovery, so one address cannot belong to two accounts.
    # AbstractUser declares it blank and non-unique; both are overridden.
    email = models.EmailField('email address', blank=True, null=True, unique=True)
    phone_verified = models.BooleanField(default=False)
    # A number just swapped in cannot withdraw for a while (services.withdrawals).
    phone_changed_at = models.DateTimeField(null=True, blank=True)
    # Support decided this person may take card money back out.
    topups_withdrawable = models.BooleanField(
        default=False, help_text='السماح بسحب الرصيد المشحون بالبطاقة')
    # Access tokens issued before this are dead (core.auth_tokens).
    tokens_valid_after = models.DateTimeField(null=True, blank=True, editable=False)
    # When they were told, once, that wholesale money is held.
    wholesale_notice_at = models.DateTimeField(null=True, blank=True)
    email_verified = models.BooleanField(default=False)
    identity_verified = models.BooleanField(default=False)
    avatar = models.ImageField(upload_to='avatars/', validators=[validate_image], null=True, blank=True)
    bio = models.TextField(max_length=500, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    # يُسأل عند التسجيل ويُعدَّل من إعدادات الحساب. فارغ لمن سجّل قبل
    # وجوده ولمن لم يُجب، وكل شيء يعمل بدونه. لا يُعرض لغير صاحبه.
    #
    # يُستعمل في الترتيب فقط (services.home_ranking): ما صُنع للجنس الآخر
    # يتأخّر ولا يُخفى، ومن لا اهتمامات له بعد يبدأ بما يهتمّ به أمثاله.
    GENDER_CHOICES = [('male', 'ذكر'), ('female', 'أنثى')]
    gender = models.CharField(max_length=6, choices=GENDER_CHOICES, blank=True, default='')
    # Updated from ChatConsumer on connect/disconnect — see
    # is_user_present_in_chat() for the live "online now" signal this backs.
    last_seen_at = models.DateTimeField(null=True, blank=True)
    trust_score = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=Decimal('0.00'),
        validators=[MinValueValidator(0), MaxValueValidator(5)]
    )
    total_sales = models.PositiveIntegerField(default=0)
    total_purchases = models.PositiveIntegerField(default=0)
    fcm_token = models.CharField(max_length=500, blank=True, null=True, help_text="Firebase Cloud Messaging token for push notifications")
    firebase_uid = models.CharField(max_length=128, blank=True, null=True, unique=True, db_index=True, help_text="Firebase Auth UID, set when the user signs in via Google/Facebook")
    # Explicit interests chosen during onboarding — optional/skippable, and
    # only a seed: UserCategoryAffinity (below) is what recommendations
    # actually rank on, and it keeps growing from behavior afterward.
    interests = models.ManyToManyField('Category', blank=True, related_name='interested_users')
    # Staff-only — suspension reasons, verification notes, etc. Never
    # exposed to the user themselves via the API.
    admin_notes = models.TextField(blank=True, help_text='ملاحظات داخلية للإدارة (أسباب الحظر، ملاحظات التحقق، ...)')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # One-time verification code, reused for email verification, phone
    # verification, and password reset (only one can be pending at a time —
    # requesting a new one for any purpose invalidates the previous one).
    VERIFICATION_PURPOSE_CHOICES = [
        ('email', 'تحقق البريد الإلكتروني'),
        ('phone', 'تحقق الهاتف'),
        ('password_reset', 'استعادة كلمة المرور'),
    ]
    verification_code = models.CharField(max_length=6, null=True, blank=True)
    verification_code_purpose = models.CharField(
        max_length=20, choices=VERIFICATION_PURPOSE_CHOICES, null=True, blank=True
    )
    verification_code_sent_at = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        """Store one canonical spelling of the phone, or nothing.

        A UNIQUE index compares strings, so without this '07701234567' and
        '+9647701234567' would be accepted as two accounts on one phone —
        the exact thing the constraint exists to prevent. Normalising here
        rather than only in the serializer means admin edits, management
        commands and fixtures obey the invariant too.

        Empty collapses to NULL for both fields (see the field comments).
        An unparseable non-empty phone raises instead of being silently
        dropped: validate_iraqi_mobile should already have rejected it, so
        reaching this means a caller bypassed validation, and losing the
        number quietly would cost the user their account recovery.
        """
        if self.phone:
            canonical = to_e164(self.phone)
            if not canonical:
                raise ValueError(f'رقم الهاتف العراقي غير صحيح: {self.phone!r}')
            self.phone = canonical
        else:
            self.phone = None

        self.email = (self.email or '').strip().lower() or None
        super().save(*args, **kwargs)

    def calculate_trust_score(self):
        """Calculate trust score based on ratings and history"""
        ratings = self.received_ratings.all()
        if ratings.exists():
            avg_rating = ratings.aggregate(models.Avg('score'))['score__avg']
            self.trust_score = Decimal(str(avg_rating))
            self.save()

    def generate_verification_code(self, purpose):
        """Generate and store a fresh 6-digit code for the given purpose."""
        # secrets, not random: this code is a credential (it resets a
        # password), and random's Mersenne Twister can be predicted from
        # its own earlier outputs.
        import secrets
        code = f"{secrets.randbelow(1000000):06d}"
        self.verification_code = code
        self.verification_code_purpose = purpose
        self.verification_code_sent_at = timezone.now()
        self.save(update_fields=[
            'verification_code', 'verification_code_purpose', 'verification_code_sent_at'
        ])
        return code

    def check_verification_code(self, purpose, code, validity_minutes=15):
        """Check a submitted code against the stored one for the given purpose."""
        if not self.verification_code or self.verification_code_purpose != purpose:
            return False
        if not self.verification_code_sent_at:
            return False
        if timezone.now() - self.verification_code_sent_at > timedelta(minutes=validity_minutes):
            return False
        import hmac
        return hmac.compare_digest(self.verification_code, str(code or ''))

    def clear_verification_code(self):
        self.verification_code = None
        self.verification_code_purpose = None
        self.verification_code_sent_at = None
        self.save(update_fields=[
            'verification_code', 'verification_code_purpose', 'verification_code_sent_at'
        ])

    class Meta:
        verbose_name = 'مستخدم'
        verbose_name_plural = 'المستخدمون'


class Location(models.Model):
    """Location model for items and users"""
    LOCATION_TYPE_CHOICES = [
        ('user_address', 'عنوان مستخدم'),
        ('warehouse', 'مخزن'),
        ('store', 'متجر'),
        ('other', 'أخرى'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='locations', null=True, blank=True)
    location_type = models.CharField(max_length=20, choices=LOCATION_TYPE_CHOICES, default='user_address')
    name = models.CharField(max_length=200, help_text="Location name (e.g., 'My Home', 'Main Warehouse')")

    # Address fields
    address_line1 = models.CharField(max_length=255)
    address_line2 = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100)
    # المحافظة — constrained to Iraq's fixed 18 governorates so search by
    # governorate is a reliable exact match instead of free-text guessing.
    state = models.CharField(max_length=100, choices=IRAQ_GOVERNORATE_CHOICES)
    postal_code = models.CharField(max_length=20, blank=True)
    # افتراضية: التطبيق عراقي و state مقيّد بقائمة محافظات العراق،
    # فالحقل كان إجبارياً جوابه معروف سلفاً. بقي عموداً لا ثابتة
    # لأن التوسّع خارج العراق يغيّر قيمته لا بنيته.
    country = models.CharField(max_length=100, default='العراق', blank=True)

    # GPS coordinates (optional)
    latitude = models.DecimalField(max_digits=11, decimal_places=6, null=True, blank=True,
                                   validators=[MinValueValidator(-90), MaxValueValidator(90)])
    longitude = models.DecimalField(max_digits=11, decimal_places=6, null=True, blank=True,
                                    validators=[MinValueValidator(-180), MaxValueValidator(180)])

    # Contact info — required so a courier always has someone to reach
    contact_person = models.CharField(max_length=200)
    contact_phone = models.CharField(max_length=20)

    # Additional info
    notes = models.TextField(blank=True, help_text="Special delivery instructions")
    is_primary = models.BooleanField(default=False, help_text="Primary location for this user")
    is_active = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_primary', '-created_at']
        verbose_name = 'موقع'
        verbose_name_plural = 'المواقع والعناوين'
        # The map asks for what stands between two latitudes and two longitudes.
        indexes = [models.Index(fields=['latitude', 'longitude'], name='location_lat_lng')]

    def __str__(self):
        return f"{self.name} - {self.city}, {self.country}"

    def get_full_address(self):
        """Return formatted full address"""
        parts = [self.address_line1]
        if self.address_line2:
            parts.append(self.address_line2)
        parts.append(f"{self.city}, {self.state} {self.postal_code}")
        parts.append(self.country)
        return ", ".join(parts)


class UserStore(models.Model):
    """Each user's store/profile"""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='store')
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    logo = models.ImageField(upload_to='store_logos/', validators=[validate_image], null=True, blank=True)
    cover_image = models.ImageField(upload_to='store_covers/', validators=[validate_image], null=True, blank=True)
    is_active = models.BooleanField(default=True)
    # The platform closed it (a report, or the admin action). is_active alone
    # could not tell that apart from the owner pausing it, so the owner's own
    # switch reopened a store the platform had shut. Only staff clear this.
    suspended_by_admin = models.BooleanField(default=False)
    phone_number = models.CharField(
        max_length=20, blank=True,
        help_text="رقم هاتف المتجر للتواصل"
    )
    whatsapp_number = models.CharField(
        max_length=20, blank=True,
        help_text="رقم واتساب المتجر (مع رمز الدولة، بدون + أو أصفار بادئة)"
    )
    rating = models.DecimalField(
        max_digits=3, decimal_places=2, default=Decimal('0.00'),
        validators=[MinValueValidator(0), MaxValueValidator(5)]
    )

    # NEW: Default location for this store
    default_location = models.ForeignKey(
        Location,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='default_for_stores',
        help_text="Default location for items in this store"
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'متجر'
        verbose_name_plural = 'المتاجر'

    def __str__(self):
        return f"{self.user.username}'s Store - {self.name}"

    # Performance level (برونزي/فضّي/ذهبي/ماسي). Derived — recomputed by
    # tasks.recompute_store_levels from confirmed sales, rating and
    # followers (rules in services/store_badges.py); never edited by hand.
    LEVEL_NONE, LEVEL_BRONZE, LEVEL_SILVER, LEVEL_GOLD, LEVEL_DIAMOND = '', 'bronze', 'silver', 'gold', 'diamond'
    LEVEL_CHOICES = [
        (LEVEL_NONE, 'بلا مستوى'), (LEVEL_BRONZE, 'برونزي'), (LEVEL_SILVER, 'فضّي'),
        (LEVEL_GOLD, 'ذهبي'), (LEVEL_DIAMOND, 'ماسي'),
    ]
    level = models.CharField(max_length=10, choices=LEVEL_CHOICES, default='', blank=True, db_index=True)
    level_updated_at = models.DateTimeField(null=True, blank=True)

    def update_rating(self):
        """Recalculate average rating from all store reviews"""
        avg = self.store_reviews.aggregate(models.Avg('score'))['score__avg']
        self.rating = Decimal(str(avg)) if avg else Decimal('0.00')
        self.save(update_fields=['rating'])

    def badge_kinds(self):
        """Every badge this store currently shows, granted and derived alike,
        in display order. What the app renders next to the store name."""
        from .services.store_badges import badges_for_store
        return badges_for_store(self)


class StoreBadge(models.Model):
    """A badge the platform *gave* a store — as opposed to the performance
    level, which the store earns and loses on its own (UserStore.level).

    founder / pioneer / certified are admin-only and capped (the first 50
    stores, the next 200, course graduates). `verified` is granted
    automatically when the owner's identity and phone are verified, but is
    still a row so support can see when and revoke it. Revoking never
    deletes: the row keeps `revoked_at` so a re-grant is visibly a re-grant."""
    KIND_FOUNDER, KIND_PIONEER, KIND_CERTIFIED, KIND_VERIFIED = 'founder', 'pioneer', 'certified', 'verified'
    # متجر جملة: متجر تثق به المنصة وتتحمّل مسؤوليته، فيصله ثمن البيع
    # بالجملة عند الموافقة بدل أن يُحجز (انظر services/wholesale.py).
    KIND_WHOLESALE = 'wholesale'
    KIND_CHOICES = [
        (KIND_FOUNDER, 'مؤسِّس'), (KIND_PIONEER, 'رائد'),
        (KIND_CERTIFIED, 'بائع معتمد'), (KIND_VERIFIED, 'موثَّق'),
        (KIND_WHOLESALE, 'متجر جملة'),
    ]
    ADMIN_ONLY = (KIND_FOUNDER, KIND_PIONEER, KIND_CERTIFIED, KIND_WHOLESALE)
    # Founders are the first 50 stores, pioneers the next 200: caps, not
    # first-come — the admin chooses who, the cap just cannot be exceeded.
    CAPS = {KIND_FOUNDER: 50, KIND_PIONEER: 200}
    # Lifetime platform-commission multiplier the badge promises. There is
    # no platform commission charged yet; this is the single place the
    # promise is recorded so the fee code, when it comes, reads it here.
    COMMISSION_MULTIPLIER = {KIND_FOUNDER: Decimal('0'), KIND_PIONEER: Decimal('0.5')}

    store = models.ForeignKey(UserStore, on_delete=models.CASCADE, related_name='badges')
    kind = models.CharField(max_length=12, choices=KIND_CHOICES)
    granted_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='badges_granted',
        help_text='فارغ = مُنح تلقائياً')
    note = models.CharField(max_length=200, blank=True)
    granted_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        verbose_name = 'شارة متجر'
        verbose_name_plural = 'شارات المتاجر'
        ordering = ['-granted_at']
        constraints = [
            # One live badge of a kind per store; history rows (revoked) may repeat.
            models.UniqueConstraint(
                fields=['store', 'kind'], condition=models.Q(revoked_at__isnull=True),
                name='one_active_badge_per_kind'),
        ]

    def __str__(self):
        return '%s — %s' % (self.store.name, self.get_kind_display())

    @property
    def is_active(self):
        return self.revoked_at is None


class Category(models.Model):
    """Item categories"""
    name = models.CharField(max_length=100)
    name_ar = models.CharField(max_length=100, blank=True)
    slug = models.SlugField(unique=True)
    parent = models.ForeignKey('self', null=True, blank=True, on_delete=models.CASCADE, related_name='children')
    icon = models.CharField(
        max_length=255, blank=True,
        help_text='رمز Material Icon الرقمي (مثال: 57688) أو رابط صورة مباشر — يُتجاهل إذا رُفعت صورة أدناه.',
    )
    image = models.ImageField(
        upload_to='categories/', blank=True, null=True,
        help_text='صورة/أيقونة مرفوعة للتصنيف — لها الأولوية على حقل "icon" أعلاه.',
    )
    order = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    # Platform commission taken from the SELLER on every released sale in
    # this category, as a percentage of the item price. Blank = inherit
    # from the parent category, then from settings.PLATFORM_COMMISSION_PERCENT.
    # Read through effective_commission_percent(); never this field directly.
    commission_percent = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text='نسبة عمولة المنصّة من البائع (%)؛ فارغ = ترث من الفئة الأم أو الافتراضي',
    )
    # لمن صُنعت بضاعة هذا التصنيف. «للجميع» يرث من الأب، فيكفي وسم
    # «ملابس نسائية» لتتبعها كل فروعها. تقرؤه effective_audience().
    AUDIENCE_CHOICES = [('all', 'للجميع'), ('men', 'رجالي'), ('women', 'نسائي')]
    audience = models.CharField(
        max_length=6, choices=AUDIENCE_CHOICES, default='all',
        help_text='لمن تُعرض أولاً: رجالي يتأخّر عند النساء ونسائي عند الرجال (لا يُخفى)',
    )

    class Meta:
        verbose_name = 'تصنيف'
        verbose_name_plural = 'التصنيفات'
        ordering = ['order']

    def __str__(self):
        return self.name

    def effective_commission_percent(self):
        """This category's rate, or the nearest ancestor's, or the platform
        default. Walks up at most the tree's depth (a few levels)."""
        from django.conf import settings
        node, seen = self, 0
        while node is not None and seen < 10:
            if node.commission_percent is not None:
                return node.commission_percent
            node, seen = node.parent, seen + 1
        return Decimal(str(getattr(settings, 'PLATFORM_COMMISSION_PERCENT', '0')))

    def effective_audience(self):
        """'men', 'women' or 'all': this category's own, else the nearest
        ancestor that says. Same walk as effective_commission_percent."""
        node, seen = self, 0
        while node is not None and seen < 10:
            if node.audience != 'all':
                return node.audience
            node, seen = node.parent, seen + 1
        return 'all'


class UserCategoryAffinity(models.Model):
    """How strongly a user is interested in a category — seeded from the
    onboarding interest picker, reinforced by behavior (purchases, store
    follows). A plain incrementing counter rather than an aggregate over raw
    event logs, so ranking recommendations is a cheap indexed read instead of
    a GROUP BY over history on every request."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='category_affinities')
    category = models.ForeignKey(Category, on_delete=models.CASCADE, related_name='user_affinities')
    score = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user', 'category')
        indexes = [models.Index(fields=['user', '-score'])]
        verbose_name = 'اهتمام المستخدم بالتصنيف'
        verbose_name_plural = 'اهتمامات المستخدمين بالتصنيفات'

    def __str__(self):
        return f"{self.user.username} → {self.category.name} ({self.score})"


def record_interest(user, category, weight=1):
    """Bump a user's affinity score for a category. Safe to call from hot
    paths (purchase completion, store follow) — a single get_or_create plus
    an F()-expression UPDATE, no read-modify-write race and no heavy query."""
    if user is None or category is None:
        return
    affinity, created = UserCategoryAffinity.objects.get_or_create(
        user=user, category=category, defaults={'score': weight}
    )
    if not created:
        UserCategoryAffinity.objects.filter(pk=affinity.pk).update(score=models.F('score') + weight)
    # «مقترح لك» is cached per user: drop it so the next home load reflects
    # what they just did, not what they did half an hour ago.
    forget_home_ranking(user)


def forget_home_ranking(user):
    """Drop this person's cached home orderings («مقترح لك» and «اكتشف
    المزيد»): after a new interest, or after they set their gender."""
    try:
        from django.core.cache import cache
        cache.delete_many([f'recommended_listing_ids:{user.id}',
                           f'discover_listing_ids:{user.id}'])
    except Exception:
        pass


class ListingView(models.Model):
    """An item a signed-in user opened, for «شاهدتها مؤخراً». One row per
    (user, item); opening it again only moves viewed_at."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='listing_views')
    item = models.ForeignKey('Item', on_delete=models.CASCADE, related_name='views')
    viewed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        unique_together = ('user', 'item')
        indexes = [models.Index(fields=['user', '-viewed_at'])]

    def __str__(self):
        return f'{self.user_id} saw {self.item_id}'


# Coarse package-size tiers, used only to decide how many reservations from
# one seller can ride in a single delivery trip (see
# delivery_utils.pack_into_delivery_groups) — deliberately not exact
# dimensions/weight, since that's more precision than a casual seller will
# reliably fill in.
PACKAGE_SIZE_CHOICES = [
    ('small', 'صغير'),
    ('medium', 'متوسط'),
    ('large', 'كبير'),
    ('bulky', 'ضخم'),
]
PACKAGE_SIZE_UNITS = {'small': 1, 'medium': 2, 'large': 4, 'bulky': 8}


class Item(models.Model):
    """Core item model"""
    CONDITION_CHOICES = [
        ('new', 'جديد'),
        ('like_new', 'شبه جديد'),
        ('used', 'مستعمل'),
        ('unknown', 'غير معروف'),
    ]
    # اختُصرت من خمس درجات (new/like_new/good/fair/poor) إلى أربع. الثلاث
    # الوسطى كانت تطلب من البائع حكماً على بضاعته بدقة لا يملكها ولا
    # يملك المشتري وسيلة للتحقق منها — فالفرق بين «جيد» و«مقبول» رأي لا
    # وصف. و'unknown' يعترف بالحالة الشائعة فعلاً: بضاعة جملة لم يفحصها
    # بائعها قطعة قطعة.
    #
    # لا منطق في الخادم يقرأ القيمة (بحثت: choices فقط)، فالتبديل وصفي.

    STATUS_CHOICES = [
        ('draft', 'مسودة'),
        ('active', 'نشط'),
        ('reserved', 'محجوز'),
        ('sold', 'مُباع'),
        ('transferred', 'منقول لتاجر آخر'),
        ('archived', 'مؤرشف'),
    ]

    # Ownership
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='owned_items')
    current_holder = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='held_items',
        help_text="User currently holding/storing the item"
    )

    # Basic Info
    title = models.CharField(max_length=200)
    name_ar = models.CharField(max_length=200, blank=True)
    description = models.TextField()
    category = models.ForeignKey(Category, on_delete=models.PROTECT)
    condition = models.CharField(max_length=20, choices=CONDITION_CHOICES)
    # Kept as the denormalised TOTAL across variants. Stock actually lives on
    # ItemVariant rows; every read site that only wants "how many are left"
    # keeps working unchanged, while every write goes through
    # ItemVariant.take_stock / return_stock, which recompute this.
    quantity = models.PositiveIntegerField(default=1, help_text="Number of items available")
    # أقل كمية يقبلها البائع في الطلب الواحد (بائع الجملة لا يبيع قطعة).
    # تُفحص على كل طريق يكتب فيه المشتري كمية: الحجز، والبث، وعرض السعر،
    # وحجز المندوب، وطلب الجملة بين المتاجر. فإن بقي في المخزون أقل منها
    # بِيع الباقي كله معاً، فلا تبقى قطع لا يشتريها أحد (order_floor).
    min_order_quantity = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(100000)],
        verbose_name='أقل كمية للطلب')
    # لمن المنتج، كما اختار البائع. الفارغ = لم يختر، فيتبع تصنيفه
    # (effective_audience): «حقائب» للجميع، و«ملابس نسائية» نسائي. ويغلب
    # اختياره التصنيفَ ولو كان «للجميع». يُستعمل في الترتيب فقط، ولا يُخفى
    # به منتج عن أحد (services.home_ranking).
    audience = models.CharField(
        'لمن المنتج', max_length=6, choices=Category.AUDIENCE_CHOICES, blank=True, default='',
        help_text='فارغ = كتصنيفه. يظهر أولاً لمن اختير له ويتأخّر عند غيرهم، ولا يُخفى')

    # The axes a buyer picks along, e.g.
    #   [{"name": "اللون", "values": ["أحمر", "أزرق"]},
    #    {"name": "المقاس", "values": ["M", "L"]}]
    # Empty for a plain item. JSON rather than tables because these are only
    # ever rendered inside one product page — nothing queries "every red item
    # in the marketplace" — and a nested table trio would buy that query at
    # the price of three joins on every product read.
    options = models.JSONField(default=list, blank=True)
    package_size = models.CharField(
        max_length=10, choices=PACKAGE_SIZE_CHOICES, default='medium',
        help_text='الحجم التقريبي للطرد — يُستخدم لتحديد عدد المنتجات القابلة لدمجها بشحنة توصيل واحدة'
    )
    warranty_days = models.PositiveIntegerField(
        default=7,
        validators=[MinValueValidator(1), MaxValueValidator(365)],
        help_text='مدة الضمان بالأيام قبل تحرير الدفعة المحجوزة تلقائياً للبائع (ما لم يوافق المشتري أو يُفتح نزاع). الحد الأدنى يوم واحد — انظر Reservation.can_release_payment.'
    )

    # «يُشحن من الخارج» — طلب مسبق. البضاعة ليست في العراق بعد: يطلبها
    # البائع من المصنع بعد أن يدفع المشتري، فتصل نقطة استلامه في العراق
    # (وكيل أو مستودع)، ومن هناك تأخذها شركة التوصيل كأي طلب عادي.
    #
    # المدة مدى لا رقم: «20–45 يوماً» صادقة، و«30 يوماً» وعدٌ يُكسر غالباً.
    # والحد الأعلى هو الوعد الذي يُحاسَب عليه البائع: بعده بمهلة
    # ABROAD_LATE_GRACE_DAYS يحق للمشتري الإلغاء واسترداد ماله كاملاً
    # (Reservation.abroad_is_late).
    ships_from_abroad = models.BooleanField(default=False)
    origin_country = models.CharField(max_length=40, blank=True)
    abroad_min_days = models.PositiveSmallIntegerField(null=True, blank=True)
    abroad_max_days = models.PositiveSmallIntegerField(null=True, blank=True)
    # حيث تصل البضاعة داخل العراق، ومنها يستلمها المندوب. عنوان من عناوين
    # البائع لا نص حر: سعر التوصيل يُحسب من محافظته (delivery_utils.resolve_pickup).
    abroad_receiving_location = models.ForeignKey(
        Location, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='abroad_items_received',
    )

    # Home screen metrics
    sold_count = models.IntegerField(default=0)
    rating = models.DecimalField(max_digits=3, decimal_places=2, default=Decimal('0.00'),
                                 validators=[MinValueValidator(0), MaxValueValidator(5)])
    is_daily_deal = models.BooleanField(default=False)

    # Status
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')

    # NEW: Location tracking
    current_location = models.ForeignKey(
        Location,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='items_at_location',
        help_text="Current physical location of the item"
    )

    # Staff-only — why a moderator archived/hid this listing.
    admin_notes = models.TextField(blank=True, help_text='ملاحظات إدارية (سبب الإخفاء/الأرشفة، ...)')

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'منتج'
        verbose_name_plural = 'المنتجات'
        indexes = [
            models.Index(fields=['category', 'status']),
            models.Index(fields=['status', 'condition']),
        ]

    @property
    def default_variant(self):
        """The variant a plain item carries. Also the fallback for any legacy
        reservation created before variants existed (variant FK is null)."""
        return self.variants.filter(is_active=True).order_by('id').first()

    def sync_stock_from_variants(self):
        """Recomputes the denormalised total and the derived status.

        Status follows stock the same way the old per-item code did: sold out
        when nothing is left, otherwise active — except a draft stays a draft,
        the seller hasn't published it yet regardless of what's in stock."""
        from django.db.models import Sum
        total = self.variants.filter(is_active=True).aggregate(
            t=Sum('quantity'))['t'] or 0
        self.quantity = total
        # Nor does stock bring back what was taken down: an item a moderator
        # archived was republished by editing its quantity, or by a cancel.
        if self.status not in ('draft', 'archived'):
            self.status = 'sold' if total == 0 else 'active'
        self.save(update_fields=['quantity', 'status'])

    def order_floor(self, available):
        """The fewest one order may take when `available` are left: the
        seller's minimum, or all that is left once fewer remain."""
        return max(1, min(self.min_order_quantity or 1, available))

    def min_order_refusal(self, quantity, available):
        """Why `quantity` is too few, in Arabic, or None when it is enough.
        Stock is checked apart: this only answers "too few"."""
        floor = self.order_floor(available)
        if quantity >= floor:
            return None
        if floor < (self.min_order_quantity or 1):
            return f'بقي من هذا المنتج {floor} فقط، ويُباع الباقي كله معاً'
        return f'أقل كمية للطلب من هذا المنتج {floor}'

    def __str__(self):
        return f"{self.title} - {self.owner.username}"

    @property
    def package_units(self):
        return PACKAGE_SIZE_UNITS.get(self.package_size, PACKAGE_SIZE_UNITS['medium'])

    def update_rating(self):
        """Recalculate average rating from all product reviews"""
        avg = self.product_reviews.aggregate(models.Avg('score'))['score__avg']
        self.rating = Decimal(str(avg)) if avg else Decimal('0.00')
        self.save(update_fields=['rating'])

    def update_location(self, new_location):
        """Update item location and create history entry"""
        if self.current_location != new_location:
            # Create location history
            ItemLocationHistory.objects.create(
                item=self,
                location=new_location,
                moved_by=self.current_holder or self.owner,
                moved_at=timezone.now()
            )
            self.current_location = new_location
            self.save(update_fields=['current_location'])


class ItemLocationHistory(models.Model):
    """Track item location changes"""
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='location_history')
    location = models.ForeignKey(Location, on_delete=models.SET_NULL, null=True)
    moved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True)
    moved_at = models.DateTimeField(default=timezone.now)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ['-moved_at']
        verbose_name = 'سجل تنقّل منتج'
        verbose_name_plural = 'سجل تنقّل المنتجات'

    def __str__(self):
        return f"{self.item.title} moved to {self.location} on {self.moved_at}"


class ItemVariant(models.Model):
    """One sellable combination of an item's options — what a buyer actually
    reserves, what stock is counted on, and what a wholesale transfer moves.

    Every item has at least one. A plain item with no options carries a single
    variant with empty `attributes` holding all of its stock; the data
    migration creates it for every pre-existing row. That invariant is what
    lets reservations, transfers and delivery all speak to a variant without
    a "but what if the item has none" branch anywhere.

    `price` is an override: null means "the item's listing price". `image` is
    likewise optional and falls back to the item's gallery. A variant is
    deactivated rather than deleted once anything references it, so a
    reservation for "red / L" still knows what it was for after the seller
    drops red from the range.
    """
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='variants')
    # {"اللون": "أحمر", "المقاس": "L"} — keys are the names in Item.options.
    attributes = models.JSONField(default=dict, blank=True)
    sku = models.CharField(max_length=64, blank=True)
    quantity = models.PositiveIntegerField(default=0)
    price = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        help_text='سعر خاص بهذا المتغيّر؛ فارغ = سعر المنتج الأساسي'
    )
    # What the merchant paid per unit. Optional and private to the seller:
    # the dashboard uses it for gross profit, the buyer never sees it.
    cost_price = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        help_text='كلفة الوحدة على التاجر (اختياري، لا تظهر للمشتري)'
    )
    image = models.ForeignKey(
        'ItemImage', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='variants'
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']
        verbose_name = 'متغيّر منتج'
        verbose_name_plural = 'متغيّرات المنتجات'

    def __str__(self):
        return "%s [%s]" % (self.item_id, self.label or 'default')

    @property
    def label(self):
        """'أحمر / L' — for receipts, admin and notifications.

        Ordered by the item's option declaration, not the JSON's key order:
        MySQL normalises object keys (shorter first), which would turn
        اللون / المقاس into المقاس / اللون on the way back out."""
        attrs = self.attributes or {}
        names = [str(o.get('name')) for o in (self.item.options or [])]
        ordered = [attrs[n] for n in names if n in attrs]
        rest = [v for k, v in attrs.items() if k not in names]
        return " / ".join(str(v) for v in ordered + rest)

    @property
    def effective_price(self):
        if self.price is not None:
            return self.price
        listing = getattr(self.item, 'fixed_listing', None)
        return listing.price if listing else None

    # -- the only two ways stock changes ---------------------------------
    def take_stock(self, qty):
        """Removes [qty] units. Raises ValueError when there aren't enough,
        so a caller can never overdraw by racing another buyer — call this on
        a `select_for_update()`-locked row inside the caller's transaction."""
        if qty > self.quantity:
            raise ValueError("الكمية غير كافية، المتوفر %d فقط" % self.quantity)
        self.quantity -= qty
        self.save(update_fields=['quantity'])
        self.item.sync_stock_from_variants()

    def return_stock(self, qty):
        self.quantity += qty
        self.save(update_fields=['quantity'])
        self.item.sync_stock_from_variants()


class ItemImage(models.Model):
    """Item images"""
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='images')
    image = models.ImageField(upload_to='item_images/', validators=[validate_image])
    order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order']
        verbose_name = 'صورة منتج'
        verbose_name_plural = 'صور المنتجات'


class Favorite(models.Model):
    """A buyer marking an item as a favorite/wishlist entry — mirrors ReelLike's pattern."""
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='favorited_by')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='favorites')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['item', 'user']
        ordering = ['-created_at']
        verbose_name = 'مفضلة'
        verbose_name_plural = 'المفضلات'

    def __str__(self):
        return f"{self.user.username} favorited item #{self.item_id}"


class FixedPriceListing(models.Model):
    """Fixed price sale listing"""
    item = models.OneToOneField(Item, on_delete=models.CASCADE, related_name='fixed_listing')
    price = models.DecimalField(max_digits=14, decimal_places=2)
    original_price = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        help_text="Pre-discount reference price, used to show a discount badge"
    )
    deposit_amount = models.DecimalField(max_digits=14, decimal_places=2)
    deposit_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'قائمة سعر ثابت'
        verbose_name_plural = 'قوائم السعر الثابت'

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.original_price is not None and self.price is not None and self.price >= self.original_price:
            raise ValidationError({'price': 'يجب أن يكون السعر أقل من السعر الأصلي عند وضع خصم'})

    def save(self, *args, **kwargs):
        self.deposit_amount = (self.price * self.deposit_percentage) / 100
        super().save(*args, **kwargs)

    @property
    def discount_percentage(self):
        if self.original_price and self.original_price > 0 and self.price is not None:
            return round((1 - self.price / self.original_price) * 100)
        return 0


class AuctionListing(models.Model):
    """Auction sale listing"""
    STATUS_CHOICES = [
        ('upcoming', 'قادم'),
        ('active', 'جارٍ'),
        ('ended', 'انتهى'),
        ('completed', 'مكتمل'),
        ('cancelled', 'ملغى'),
    ]

    item = models.OneToOneField(Item, on_delete=models.CASCADE, related_name='auction_listing')
    starting_price = models.DecimalField(max_digits=14, decimal_places=2)
    current_price = models.DecimalField(max_digits=14, decimal_places=2)
    minimum_increment = models.DecimalField(max_digits=14, decimal_places=2)
    bid_deposit = models.DecimalField(max_digits=14, decimal_places=2)

    start_time = models.DateTimeField()
    end_time = models.DateTimeField()

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='upcoming')
    winner = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='won_auctions'
    )

    # Set if this auction was started as a quick 2-minute live auction during
    # a broadcast (see LiveSessionViewSet.quick_auction). Bidding/settlement
    # are otherwise completely unchanged — this only adds a live broadcast
    # channel for bid updates and the final result (see place_bid's
    # _broadcast_auction_update and tasks.finalize_live_auction).
    live_session = models.ForeignKey(
        'LiveSession', on_delete=models.SET_NULL, null=True, blank=True, related_name='auctions'
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'مزاد'
        verbose_name_plural = 'المزادات'

    def is_active(self):
        now = timezone.now()
        return self.start_time <= now <= self.end_time and self.status == 'active'


class Bid(models.Model):
    """Auction bids"""
    auction = models.ForeignKey(AuctionListing, on_delete=models.CASCADE, related_name='bids')
    bidder = models.ForeignKey(User, on_delete=models.CASCADE, related_name='bids')
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    deposit_paid = models.BooleanField(default=False)
    deposit_refunded = models.BooleanField(default=False)
    is_winning = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-amount', '-created_at']
        verbose_name = 'مزايدة'
        verbose_name_plural = 'المزايدات'


class AuctionReminder(models.Model):
    """«ذكّرني»: a push when an upcoming auction opens for bidding
    (tasks.activate_upcoming_auctions). Sent once, then the row stays as a
    record that it was sent."""
    auction = models.ForeignKey(AuctionListing, on_delete=models.CASCADE, related_name='reminders')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='auction_reminders')
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('auction', 'user')
        verbose_name = 'تذكير مزاد'
        verbose_name_plural = 'تذكيرات المزادات'


class AutoBid(models.Model):
    """The most a bidder will pay: the platform bids for them, one step above
    whoever overtakes them, until this ceiling (services.auto_bids). A ceiling
    the price has passed is switched off and its owner told once."""
    auction = models.ForeignKey(AuctionListing, on_delete=models.CASCADE, related_name='auto_bids')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='auto_bids')
    max_amount = models.DecimalField(max_digits=14, decimal_places=2)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('auction', 'user')
        verbose_name = 'مزايدة تلقائية'
        verbose_name_plural = 'المزايدات التلقائية'


class ItemTransfer(models.Model):
    """
    Wholesale Ownership Transfer:
    - to_user (reseller) requests a quantity of from_user's (owner) item
    - On approval, that quantity is deducted from the owner's stock and a new,
      fully independent Item is created for the reseller (their own to price,
      sell, or transfer freely)
    - The reseller pays the owner a wholesale price for the quantity, taken
      from their wallet at approval time
    - The stock physically stays in the owner's warehouse, so the owner may
      still charge the reseller storage fees
    """
    STATUS_CHOICES = [
        ('pending', 'بانتظار الموافقة'),
        ('active', 'سارية'),
        ('rejected', 'مرفوضة'),
        ('completed', 'مكتملة'),
        ('cancelled', 'ملغاة'),
        ('expired', 'منتهية'),
    ]

    STORAGE_FEE_TYPE_CHOICES = [
        ('none', 'بلا رسوم تخزين'),
        ('flat_rate', 'مبلغ ثابت لكل فترة'),
        ('percentage', 'نسبة من سعر إعادة البيع'),
    ]

    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='transfers')
    from_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='transfers_as_owner',
        help_text="Original owner — item stays physically with them"
    )
    to_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='transfers_as_reseller',
        help_text="Reseller — lists the item in their online store"
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')

    # Agreement terms
    request_message = models.TextField(blank=True, help_text="Message from reseller to owner")
    rejection_reason = models.TextField(blank=True)
    notes = models.TextField(blank=True)

    # Duration of the hosting agreement (null = open-ended)
    duration_days = models.PositiveIntegerField(null=True, blank=True)
    agreement_start_date = models.DateTimeField(null=True, blank=True)
    agreement_end_date = models.DateTimeField(null=True, blank=True)

    # --- WHOLESALE PURCHASE: quantity requested and the price the owner sets for it ---
    quantity = models.PositiveIntegerField(
        default=1, validators=[MinValueValidator(1)],
        help_text="Quantity of the item being transferred to the reseller's ownership"
    )
    # Which combination is being bought wholesale. Same PROTECT/nullable
    # reasoning as Reservation.variant.
    variant = models.ForeignKey(
        'ItemVariant', on_delete=models.PROTECT, null=True, blank=True,
        related_name='transfers'
    )
    wholesale_price_per_unit = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        help_text="Snapshot of the item's per-unit price at approval time"
    )
    # عمولة المنصة على البيعة بالجملة: القاعدة نفسها التي على كل بيع —
    # نسبة التصنيف مضروبة في شارة البائع (services.commission.commission_for)
    # — تُقتطع من حصّة البائع لا تُضاف على المشتري. تُجمَّد عند الموافقة
    # لأنها لحظة انتقال المال، فلا يمسّ تغييرُ النسبة لاحقاً بيعةً تمّت.
    platform_commission_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('0.00'))
    platform_commission_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00'))
    # --- المال المحجوز (services/wholesale.py). escrow تُجمَّد عند الموافقة:
    # سحب شارة «متجر جملة» أو منحها لاحقاً لا يمسّ بيعة تمّت.
    escrow = models.BooleanField(default=False)
    released_quantity = models.PositiveIntegerField(default=0)
    refunded_quantity = models.PositiveIntegerField(default=0)
    refund_requested_at = models.DateTimeField(null=True, blank=True)
    handover_claimed_at = models.DateTimeField(null=True, blank=True)

    resulting_item = models.ForeignKey(
        Item, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='acquired_via_transfer',
        help_text="The reseller's new, fully-owned item created on approval"
    )

    # --- STORAGE FEES: reseller pays owner periodically to keep stock in their warehouse ---
    storage_fee_type = models.CharField(
        max_length=20, choices=STORAGE_FEE_TYPE_CHOICES, default='none'
    )
    storage_fee_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True
    )
    storage_fee_period_days = models.PositiveIntegerField(default=30)
    total_storage_fees_paid = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00')
    )
    next_storage_fee_due = models.DateTimeField(null=True, blank=True)

    # Timestamps
    initiated_at = models.DateTimeField(auto_now_add=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    rejected_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-initiated_at']
        verbose_name = 'اتفاقية إعادة بيع'
        verbose_name_plural = 'اتفاقيات إعادة البيع'

    def __str__(self):
        return f"Resale agreement: {self.item.title} | {self.from_user.username} → {self.to_user.username}"

    def is_expired(self):
        if self.status == 'active' and self.agreement_end_date:
            return timezone.now() > self.agreement_end_date
        return False

    def days_remaining(self):
        if self.status == 'active' and self.agreement_end_date:
            return max(0, (self.agreement_end_date - timezone.now()).days)
        return None

    def term_has_ended(self):
        """True if there's no fixed hosting term, or the agreed term has already passed."""
        if not self.agreement_end_date:
            return True
        return timezone.now() >= self.agreement_end_date

    @property
    def total_wholesale_price(self):
        if self.wholesale_price_per_unit is None:
            return None
        return self.quantity * self.wholesale_price_per_unit

    @property
    def held_quantity(self):
        """Pieces paid for whose money has not reached the seller."""
        if not self.escrow:
            return 0
        return max(self.quantity - self.released_quantity - self.refunded_quantity, 0)

    @property
    def held_amount(self):
        return self.held_quantity * (self.wholesale_price_per_unit or Decimal('0'))

    def activate(self):
        """
        Owner approves → deducts the requested quantity from their item's stock,
        charges the reseller's wallet at the per-unit price they asked at, and
        creates a new, fully independent Item owned by the reseller.

        A wholesale store is paid that price less the platform commission now.
        Any other seller is paid as the goods leave (services/wholesale.py).
        """
        from .services.wholesale import is_wholesale_store
        from .wallet_utils import check_amount, debit_balance, credit_earnings

        if self.status != 'pending':
            raise ValueError("لا يُفعَّل إلا اتفاق ما زال بانتظار الموافقة")

        item = self.item
        if item.status == 'archived' or not self.to_user.is_active:
            raise ValueError('لم تعد هذه الاتفاقية متاحة')
        fixed_listing = getattr(item, 'fixed_listing', None)
        if not fixed_listing or not fixed_listing.price or fixed_listing.price <= 0:
            raise ValueError("هذا المنتج ليس له سعر بيع")

        # Stock comes off one specific combination. A transfer that named no
        # variant (legacy, or a plain item) resolves to the default one.
        variant = self.variant or item.default_variant
        if variant is None:
            raise ValueError("لا يوجد نوع متاح للبيع من هذا المنتج")
        variant = ItemVariant.objects.select_for_update().get(pk=variant.pk)
        if self.quantity > variant.quantity:
            raise ValueError(f"الكمية غير كافية، المتوفر {variant.quantity} فقط")

        # The price the reseller saw when asking (frozen by create_agreement),
        # not the one on the listing now: the owner could raise it between the
        # request and their own approval and charge the reseller's wallet a
        # price nobody agreed to. A price that came down since is passed on.
        wholesale_price_per_unit = variant.price if variant.price is not None else fixed_listing.price
        if self.wholesale_price_per_unit is not None:
            wholesale_price_per_unit = min(self.wholesale_price_per_unit, wholesale_price_per_unit)
        total_price = check_amount(wholesale_price_per_unit * self.quantity)

        variant.take_stock(self.quantity)

        from .services.commission import commission_for, platform_account
        commission_percent, commission = commission_for(item, total_price)
        commission = min(commission, total_price)

        debit_balance(self.to_user, total_price, 'purchase', item=item, transfer=self)
        escrow = not is_wholesale_store(self.from_user)
        if not escrow:
            credit_earnings(self.from_user, total_price - commission, 'payout',
                            item=item, transfer=self)
            credit_earnings(platform_account(), commission, 'commission',
                            item=item, transfer=self)

        new_item = Item.objects.create(
            owner=self.to_user,
            current_holder=self.to_user,
            title=item.title,
            name_ar=item.name_ar,
            description=item.description,
            category=item.category,
            condition=item.condition,
            audience=item.audience,
            quantity=self.quantity,
            current_location=item.current_location,
            status='draft',
        )
        for img in item.images.all():
            ItemImage.objects.create(item=new_item, image=img.image, order=img.order)
        # The reseller's copy is a single-combination item: they bought "red /
        # L", so that is all their listing offers. The post_save signal already
        # created its one variant holding `quantity`; label it with the
        # attributes they were sold rather than adding a second row, which
        # would double the stock.
        new_variant = new_item.default_variant
        new_variant.attributes = dict(variant.attributes or {})
        new_variant.sku = variant.sku
        new_variant.save(update_fields=['attributes', 'sku'])

        now = timezone.now()
        self.wholesale_price_per_unit = wholesale_price_per_unit
        self.platform_commission_percent = commission_percent
        self.platform_commission_amount = commission
        self.escrow = escrow
        self.resulting_item = new_item
        self.status = 'active'
        self.approved_at = now
        self.agreement_start_date = now
        if self.duration_days:
            self.agreement_end_date = now + timedelta(days=self.duration_days)
        if self.storage_fee_type != 'none':
            self.next_storage_fee_due = now + timedelta(days=self.storage_fee_period_days)
        self.save(update_fields=[
            'wholesale_price_per_unit', 'platform_commission_percent',
            'platform_commission_amount', 'escrow', 'resulting_item', 'status', 'approved_at',
            'agreement_start_date', 'agreement_end_date', 'next_storage_fee_due',
        ])

    def calculate_due_storage_fee(self):
        """How much is owed for the current storage period."""
        if self.storage_fee_type == 'none':
            return Decimal('0.00')
        if self.storage_fee_type == 'flat_rate':
            return self.storage_fee_amount or Decimal('0.00')
        if self.storage_fee_type == 'percentage' and self.total_wholesale_price:
            return (self.total_wholesale_price * (self.storage_fee_amount or Decimal('0.00'))) / 100
        return Decimal('0.00')

    def is_storage_fee_due(self):
        if not self.next_storage_fee_due or self.storage_fee_type == 'none':
            return False
        return timezone.now() >= self.next_storage_fee_due


class StorageFeePayment(models.Model):
    """Track storage fee payments for item transfers"""
    STATUS_CHOICES = [
        ('pending', 'مستحقة'),
        ('paid', 'مدفوعة'),
        ('overdue', 'متأخرة'),
        ('waived', 'مُعفاة'),
    ]

    transfer = models.ForeignKey(ItemTransfer, on_delete=models.CASCADE, related_name='storage_fee_payments')
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    period_start = models.DateTimeField()
    period_end = models.DateTimeField()
    due_date = models.DateTimeField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    paid_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'دفعة رسوم تخزين'
        verbose_name_plural = 'رسوم التخزين'

    def __str__(self):
        return f"Storage fee ${self.amount} for {self.transfer} - {self.status}"

    def is_overdue(self):
        """Check if payment is overdue"""
        return self.status == 'pending' and timezone.now() > self.due_date


class Reservation(models.Model):
    """Item reservation with deposit - ENHANCED to support transferred items

    Status lifecycle:
      pending   -> buyer has reserved the item but not yet paid; expires at `expires_at`.
      completed -> buyer finished the in-app payment step (deposit-only or
                   full — see `is_deposit_only`). Money is held; item stock is
                   taken now. This is the window during which a dispute can
                   be filed (see ReservationViewSet.create_dispute).
      confirmed -> the sale is fully settled: the full price has been
                   collected (in-app, or in cash at delivery for
                   deposit-only orders) AND the buyer confirmed receipt
                   (approve_and_release_payment) or the item's warranty
                   period passed with no open dispute
                   (tasks.release_payments_after_week). The warranty clock
                   is anchored to when the buyer actually received the item
                   (DeliveryOrder.delivered_at — see `received_at` below),
                   never to `completed_at`/payment time, so a reservation
                   the seller hasn't shipped yet can never age into
                   'confirmed' on its own. Terminal success state.
      expired   -> 'pending' reservation whose hold ran out unpaid.
      cancelled -> buyer or seller cancelled (seller may cancel even a paid
                   'completed'/'confirmed' reservation; the buyer is refunded).
      disputed  -> a dispute was filed while 'completed'; resolved by an
                   admin back to 'confirmed' (pay_seller/no_action) or
                   'refunded' (refund_buyer/partial_refund).
      refunded  -> buyer was refunded (in full or in part) via dispute resolution.
    """
    STATUS_CHOICES = [
        ('pending', 'معلّق'),
        ('confirmed', 'مؤكَّد'),
        ('completed', 'مكتمل'),
        ('expired', 'منتهي'),
        ('cancelled', 'ملغى'),
        ('disputed', 'عليه نزاع'),
        ('refunded', 'مُسترَد'),
    ]

    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='reservations')
    # Which combination was reserved. PROTECT rather than SET_NULL: a variant
    # with reservations against it is deactivated, never deleted, so the
    # receipt for "red / L" keeps saying red / L. Nullable only for rows that
    # predate variants — see `stock_variant`.
    variant = models.ForeignKey(
        'ItemVariant', on_delete=models.PROTECT, null=True, blank=True,
        related_name='reservations'
    )
    buyer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reservations')

    # Orders made through a representative used to take their stock before being
    # paid for. True only on the ones made then and still open.
    stock_held = models.BooleanField(default=False, editable=False)
    item_snapshot = models.JSONField(default=dict, blank=True, editable=False)
    quantity = models.PositiveIntegerField(default=1)
    deposit_amount = models.DecimalField(max_digits=14, decimal_places=2)
    total_price = models.DecimalField(max_digits=14, decimal_places=2)
    # Charged to the buyer in full at complete() regardless of payment_type —
    # computed from the active delivery company's intra/inter-governorate
    # rate (0 if no active company at that time). See ReservationViewSet.complete.
    delivery_fee = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    # The company whose tariff that fee is, chosen when it was first computed
    # (services.dispatch.company_for) and kept until the order is sent: with
    # several companies, choosing again at dispatch would send the order with
    # one company at another's price.
    delivery_company = models.ForeignKey(
        'DeliveryCompany', on_delete=models.SET_NULL, null=True, blank=True, editable=False,
        related_name='priced_reservations')
    # Snapshot of item.warranty_days taken when the buyer reserves
    # (see wallet_utils.complete_reservation) — a later edit to the item's
    # warranty by the seller must not retroactively change the terms of an
    # already in-flight order. See can_release_payment below.
    warranty_days = models.PositiveIntegerField(default=7)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')

    reserved_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    # Set when the buyer finishes their in-app payment step (deposit-only or
    # full) — i.e. when status first becomes 'completed'. 'confirmed' is a
    # later, separate milestone (see STATUS_CHOICES below) so this timestamp
    # does not move again after that.
    completed_at = models.DateTimeField(null=True, blank=True)

    # متى ذُكّر البائع بتسليم الطلب لشركة التوصيل.
    #
    # حقل لا راية: المسح دوري، وبلا طابع زمني يُرسل التذكير في كل
    # مرور — فيتلقّى البائع رسالة واتساب كل بضع ساعات عن الطلب نفسه،
    # وهو أسرع طريق إلى أن يحظر رقمنا.
    handover_reminder_sent_at = models.DateTimeField(null=True, blank=True)
    # True if the buyer paid only the deposit at completion (remainder is
    # collected in cash at delivery, outside the app). Kept separate from
    # `status` because status moves on through 'confirmed'/'disputed'/
    # 'cancelled'/'refunded', at which point we still need to know which
    # amount was actually charged in-app.
    is_deposit_only = models.BooleanField(default=False)

    # Approval fields
    buyer_approved = models.BooleanField(default=False)
    buyer_approved_at = models.DateTimeField(null=True, blank=True)
    # The seller gave it to the buyer face to face, with no courier leg: from
    # here the buyer cannot cancel alone, and the warranty clock runs as if
    # it had been delivered (see received_at).
    handed_over_at = models.DateTimeField(null=True, blank=True, editable=False)
    # البائع فصل هذا الطلب عن بقية طلبات المشتري نفسه من متجره: يُرسل
    # للتوصيل وحده، برحلته وأجرته. الافتراضي الدمج — انظر
    # delivery_utils.merge_key.
    ship_separately = models.BooleanField(default=False, editable=False)
    # The order came back (refund or cancel) after an in-person hand-over:
    # the piece is with the buyer, so stock waits for the seller to say it is
    # back on the shelf (ReservationViewSet.goods_returned).
    goods_returned_at = models.DateTimeField(null=True, blank=True, editable=False)
    seller_cancellation_approved = models.BooleanField(default=False)
    payment_released_to_seller = models.BooleanField(default=False)
    payment_released_at = models.DateTimeField(null=True, blank=True)

    # Representative fields
    representative = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='representative_sales',
        help_text='Representative who facilitated this sale'
    )
    representative_assignment = models.ForeignKey(
        'Representative',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reservations',
        help_text='The representative assignment used for this sale'
    )
    commission_amount = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        help_text='Commission amount for representative'
    )
    commission_paid = models.BooleanField(default=False)
    commission_paid_at = models.DateTimeField(null=True, blank=True)

    # Platform commission, frozen at creation like the price: the category
    # rate (after the store's badge multiplier — founders pay 0, pioneers
    # half) applied to total_price. Taken from the SELLER's share when the
    # payment is released — never before, the money is in escrow until then.
    platform_commission_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('0.00'))
    platform_commission_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00'))

    # NEW: Transfer-related fields
    is_transfer_resale = models.BooleanField(
        default=False,
        help_text="Is this a resale during an item transfer?"
    )
    related_transfer = models.ForeignKey(
        ItemTransfer,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='transfer_reservations',
        help_text="The transfer this reservation is part of (if applicable)"
    )
    original_owner_commission = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Commission for original owner if sold during transfer"
    )

    # NEW: Delivery location
    delivery_location = models.ForeignKey(
        Location,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='deliveries',
        help_text="Where the item should be delivered"
    )

    # Coupon applied at reservation time (كوبون المتجر). OneToOne so a
    # collected coupon can be spent on at most one reservation (single use).
    applied_coupon = models.OneToOneField(
        'CouponCollection',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='used_in_reservation',
        help_text='The collected store coupon redeemed for this reservation'
    )
    coupon_discount = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00'),
        help_text='Amount discounted from total_price by the applied coupon'
    )
    # What the platform owes the seller for its own coupon on this order,
    # fixed when the order is booked. Read at release instead of the coupon,
    # so editing or deleting the coupon later cannot change a promise made.
    platform_subsidy = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00'),
        help_text='Platform-funded part of coupon_discount, frozen at booking'
    )

    # Accepted chat offer redeemed at reservation time (عرض مقبول بالشات).
    # OneToOne so an accepted offer can be spent on at most one reservation.
    applied_offer = models.OneToOneField(
        'Message',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='redeemed_in_reservation',
        help_text='The accepted chat offer message this reservation was priced from'
    )

    # Set if this reservation was made during a live shopping broadcast
    live_session = models.ForeignKey(
        'LiveSession',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reservations',
        help_text='The live broadcast this reservation was made during, if any'
    )
    live_session_item = models.ForeignKey(
        'LiveSessionItem',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reservations',
        help_text='The live-session queue entry (price/deposit snapshot) this was reserved from'
    )
    auction = models.OneToOneField(
        'AuctionListing',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='winner_reservation',
        help_text=(
            'The auction this reservation settles, if any. deposit_amount here is the bid '
            'deposit the winner already paid while bidding — complete() must not re-charge it.'
        )
    )
    proof_screenshot = models.ImageField(
        upload_to='live_reservation_proofs/',
        null=True,
        blank=True,
        help_text='Client-captured frame of the live video at the moment of reservation'
    )

    # ── طلب من الخارج ────────────────────────────────────────────────
    # شروط المنتج كما كانت لحظة الحجز (انظر save): البائع قد يغيّر المدة
    # بعد ذلك، والمشتري وافق على هذه.
    ships_from_abroad = models.BooleanField(default=False, editable=False)
    origin_country = models.CharField(max_length=40, blank=True, editable=False)
    abroad_min_days = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    abroad_max_days = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    # متى أشّر المشتري «أعرف أن هذا طلب مسبق يصل خلال…». دليل في أي نزاع
    # على أن المدة لم تكن مفاجأة.
    abroad_terms_accepted_at = models.DateTimeField(null=True, blank=True, editable=False)
    # الدفع + أقصى مدة: آخر يوم وعد به البائع. حقل لا خاصية لأن شاشة
    # المراقبة تفرز عليه (monitoring/ops.py).
    abroad_due_at = models.DateTimeField(null=True, blank=True, editable=False, db_index=True)
    abroad_shipped_at = models.DateTimeField(null=True, blank=True, editable=False)
    abroad_tracking_number = models.CharField(max_length=64, blank=True, editable=False)
    abroad_carrier = models.CharField(max_length=60, blank=True, editable=False)
    abroad_arrived_at = models.DateTimeField(null=True, blank=True, editable=False)
    # أيّ تنبيهات الشحن خرجت: {'ship_reminder': iso, ...}. قاموس لا عمود لكل
    # تنبيه — أربعة أعمدة تواريخ لا يُستعلم عنها إلا من مهمة واحدة.
    abroad_notices = models.JSONField(default=dict, blank=True, editable=False)

    def is_expired(self):
        return timezone.now() > self.expires_at and self.status == 'pending'

    @property
    def amount_charged(self):
        """
        How much is releasable in total so far. delivery_fee follows
        whichever timing the buyer chose for the item itself (see
        wallet_utils.complete_reservation): for a full payment it's charged
        in-app immediately, so it's part of the total right away; for a
        deposit-only sale it's deferred to COD, bundled into the delivery
        order's cash_to_collect alongside the item's remainder, so it only
        counts in once the company has confirmed collecting that cash.
        Based on completed_at/is_deposit_only rather than the current
        status, since status can move on to 'disputed'/'cancelled'/
        'refunded' while this needs to keep reflecting what was really
        charged/collected. Split between the seller and the delivery
        company by release_reservation_payment.
        """
        if not self.completed_at:
            return Decimal('0.00')
        if not self.is_deposit_only:
            return self.total_price + self.delivery_fee
        charged = self.deposit_amount
        outbound = next((o for o in self.delivery_orders.all()
                         if o.direction == 'outbound' and o.cash_collected), None)
        if outbound:
            # cash_due_to_platform, not cash_to_collect: the company kept its
            # own share of the fee out of the cash, so that part never
            # reaches the platform and cannot be released to anyone. The
            # platform's cut of the fee DID arrive (inside the settlement)
            # and is paid out in release_reservation_payment.
            charged += outbound.cash_due_to_platform
        return charged

    def can_buyer_cancel(self):
        """Check if buyer can cancel (within 2 hours or seller approved)"""
        # Once the courier has the goods there is nothing to pull back, however
        # recent the order and even if the seller had agreed: a cancel here
        # refunded the buyer while the goods kept travelling to them.
        if any(o.direction == 'outbound' and o.status not in ('assigned', 'cancelled', 'failed')
               for o in self.delivery_orders.all()):
            return False
        # Collected in person: the goods are with the buyer already, so only
        # the seller's agreement opens a cancel (and its refund).
        if self.handed_over_at:
            return self.seller_cancellation_approved
        # طلب من الخارج مدفوع: مهلة الساعتين لا معنى لها هنا. الإلغاء مجاني
        # حتى يسجّل البائع الشحن برقم تتبع؛ بعده لا يُلغى إلا إن تجاوز
        # الطلب وعد البائع بمهلة السماح، أو وافق البائع.
        if self.ships_from_abroad and self.status == 'completed':
            if not self.abroad_shipped_at:
                return True
            return self.abroad_is_late() or self.seller_cancellation_approved
        time_since_reservation = timezone.now() - self.reserved_at
        within_two_hours = time_since_reservation.total_seconds() <= 7200  # 2 hours
        return within_two_hours or self.seller_cancellation_approved

    def hand_over_refusal(self):
        """Why the seller cannot record a face-to-face hand-over, or None."""
        if self.status != 'completed' or self.payment_released_to_seller:
            return 'يُسلَّم الطلب المدفوع الذي لم تُحرَّر دفعته فقط'
        if self.handed_over_at:
            return 'سُجّل تسليم هذا الطلب مسبقاً'
        abroad = self.abroad_dispatch_refusal()
        if abroad:
            return abroad
        if self.is_deposit_only:
            # The rest is cash at the door; only a courier's record says it
            # was collected (see approve_and_release_payment).
            return 'لم يُدفع ثمن هذا الطلب كاملاً — يُسلَّم عبر شركة التوصيل'
        if any(o.direction == 'outbound' and o.status not in ('cancelled', 'failed')
               for o in self.delivery_orders.all()):
            return 'الطلب مُسند لشركة التوصيل'
        return None

    def goods_return_refusal(self):
        """Why the seller cannot put this order's pieces back in stock, or None."""
        if self.status not in ('cancelled', 'refunded') or not self.handed_over_at:
            return 'يُعاد للمخزون الطلب المُسلَّم يداً بيد بعد إلغائه أو استرداده فقط'
        if self.goods_returned_at:
            return 'أُعيدت القطعة إلى المخزون مسبقاً'
        if self.disputes.filter(resolution_action='partial_refund', goods_back=False).exists():
            return 'بقيت القطعة مع المشتري باسترداد جزئي'
        if self.delivery_orders.filter(direction='return').exists():
            # execute_return_refund puts it back when the courier brings it.
            return 'تعود القطعة عبر شركة التوصيل'
        return None

    @property
    def received_at(self):
        """
        When the buyer actually got the item in hand, if that has happened
        yet — the anchor for the warranty clock in can_release_payment().
        Deliberately NOT completed_at/payment time: a reservation can sit
        'completed' for a long time before the seller ships it (send_to_delivery
        is a separate, later action), and payment landing in the seller's
        account has to wait for delivery either way.

        Sourced from the outbound DeliveryOrder reaching the buyer's door
        (status 'delivered' or the buyer-confirmed 'confirmed'), not from
        'assigned'/'picked_up' — those mean the company has the item, not
        the buyer. None if no outbound leg has been delivered yet (including
        when the seller hasn't sent it to a delivery company at all), in
        which case can_release_payment() can only succeed via buyer_approved.
        """
        delivered = max((o.delivered_at for o in self.delivery_orders.all()
                         if o.direction == 'outbound' and o.delivered_at
                         and o.status in ('delivered', 'confirmed')), default=None)
        return delivered or self.handed_over_at

    # ── طلب من الخارج ────────────────────────────────────────────────

    @property
    def abroad_ship_by(self):
        """آخر يوم متوقَّع لأن يسجّل البائع الشحن. بعده يُنبَّه الطرفان؛
        والإلغاء قبل الشحن مجاني أصلاً في أي وقت."""
        if not (self.ships_from_abroad and self.completed_at):
            return None
        return self.completed_at + timedelta(days=settings.ABROAD_SHIP_DAYS)

    @property
    def abroad_refund_from(self):
        """من متى يحق للمشتري الإلغاء والاسترداد ولو بعد الشحن: وعد البائع
        (abroad_due_at) زائد مهلة السماح."""
        if not self.abroad_due_at:
            return None
        return self.abroad_due_at + timedelta(days=settings.ABROAD_LATE_GRACE_DAYS)

    def abroad_is_late(self, now=None):
        """تجاوز الطلب وعد البائع ومهلته ولم يصل المشتري بعد."""
        if not self.ships_from_abroad or self.status != 'completed' or self.received_at:
            return False
        refund_from = self.abroad_refund_from
        return bool(refund_from and (now or timezone.now()) >= refund_from)

    @property
    def abroad_stage(self):
        """أين الطلب في رحلته — ما يرسمه خط الطلب الزمني في التطبيق."""
        if not self.ships_from_abroad:
            return None
        if self.status in ('cancelled', 'expired', 'refunded'):
            return self.status
        if self.received_at or self.status == 'confirmed':
            return 'received'
        if any(o.direction == 'outbound' and o.status not in ('cancelled', 'failed')
               for o in self.delivery_orders.all()):
            return 'with_courier'
        if self.abroad_arrived_at:
            return 'arrived'
        if self.abroad_shipped_at:
            return 'shipped'
        if self.status == 'completed':
            return 'awaiting_shipment'
        return 'not_paid'

    def abroad_dispatch_refusal(self):
        """لماذا لا يُرسل هذا الطلب للتوصيل أو يُسلَّم بعد، أو None.

        لا يغادر طلبٌ من الخارج نقطة الاستلام قبل أن يُسجَّل شحنه برقم
        تتبع: رقم التتبع هو ما يملكه المشتري ليعرف أن بضاعته في الطريق،
        وتسليمٌ بلا شحن مسجَّل يعني أن البضاعة كانت في العراق أصلاً —
        فلا هي من الخارج ولا مدّتها مدّة طلب مسبق."""
        if self.ships_from_abroad and not self.abroad_shipped_at:
            return 'سجّل شحن الطلب من الخارج ورقم التتبع أولاً'
        return None

    def save(self, *args, **kwargs):
        if self._state.adding:
            item = self.item
            # What was being sold, as it read when it was ordered: the seller may
            # edit the product afterwards, and a dispute is about this.
            if not self.item_snapshot:
                self.item_snapshot = {
                    **{f: getattr(item, f) for f in self.SNAPSHOT_FIELDS},
                    'images': [i.image.name for i in item.images.all()[:5]],
                }
            # وكذلك شروط الشحن من الخارج: يسري على الطلب ما وافق عليه المشتري.
            if item.ships_from_abroad and not self.ships_from_abroad:
                self.ships_from_abroad = True
                self.origin_country = item.origin_country
                self.abroad_min_days = item.abroad_min_days
                self.abroad_max_days = item.abroad_max_days
        # يُختم موعد الوصول عند الدفع، من أي مسار جاء الدفع (المحفظة،
        # التقسيط…): كلها تحفظ completed_at، فالختم هنا لا في كل مسار.
        if (self.ships_from_abroad and self.completed_at and self.abroad_due_at is None
                and self.abroad_max_days):
            self.abroad_due_at = self.completed_at + timedelta(days=self.abroad_max_days)
            update_fields = kwargs.get('update_fields')
            if update_fields is not None:
                kwargs['update_fields'] = {*update_fields, 'abroad_due_at'}
        super().save(*args, **kwargs)

    SNAPSHOT_FIELDS = ('title', 'name_ar', 'description', 'condition')

    @property
    def dispute_deadline(self):
        """The warranty, plus a few days for a complaint about its last day.

        Pressing «تم التأكد من المنتج» (buyer_approved) ends it there and then:
        the buyer was told they give up what was left of the warranty, and the
        seller may withdraw the money at once (services/withdrawals.py)."""
        if self.buyer_approved and self.buyer_approved_at:
            return self.buyer_approved_at
        since = (self.received_at or self.buyer_approved_at
                 or self.payment_released_at or self.completed_at)
        return since and since + timedelta(days=self.warranty_days + settings.DISPUTE_GRACE_DAYS)

    def can_release_payment(self):
        """Check if payment can be released to seller"""
        if self.payment_released_to_seller or self.status not in ('completed', 'confirmed'):
            return False

        # Payment released if buyer approved OR the item's warranty period
        # passed without dispute, counted from when the buyer received the
        # item (see `received_at`) — not from payment time.
        if self.buyer_approved:
            return True

        received_at = self.received_at
        if received_at:
            warranty_passed = timezone.now() - received_at >= timedelta(days=self.warranty_days)
            has_open_dispute = Dispute.objects.filter(
                reservation=self,
                status__in=['open', 'investigating']
            ).exists()
            return warranty_passed and not has_open_dispute

        return False

    class Meta:
        verbose_name = 'حجز'
        verbose_name_plural = 'الحجوزات'

    @property
    def stock_variant(self):
        """The variant this reservation's stock lives on. Legacy rows carry
        no variant and resolve to the item's default one — the same row the
        data migration moved their stock into."""
        return self.variant or self.item.default_variant

    def __str__(self):
        return f"Reservation #{self.id} - {self.item.title} by {self.buyer.username}"


class Dispute(models.Model):
    """Dispute resolution system"""
    STATUS_CHOICES = [
        ('open', 'مفتوح'),
        ('investigating', 'قيد التحقيق'),
        ('resolved', 'محسوم'),
        ('closed', 'مغلق'),
    ]

    RESOLUTION_CHOICES = [
        ('refund_buyer', 'إرجاع المبلغ للمشتري'),
        ('refund_less_deposit', 'إرجاع المبلغ إلا العربون'),
        ('partial_refund', 'إرجاع جزئي'),
        ('pay_seller', 'الدفع للبائع'),
        ('no_action', 'لا إجراء'),
    ]

    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='disputes')
    reservation = models.ForeignKey(Reservation, on_delete=models.CASCADE, related_name='disputes', null=True, blank=True)
    complainant = models.ForeignKey(User, on_delete=models.CASCADE, related_name='filed_disputes')
    defendant = models.ForeignKey(User, on_delete=models.CASCADE, related_name='disputes_against')

    title = models.CharField(max_length=200)
    description = models.TextField()
    reason = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='open')

    admin_notes = models.TextField(blank=True)
    resolution = models.TextField(blank=True)
    resolution_action = models.CharField(max_length=20, choices=RESOLUTION_CHOICES, blank=True)
    # Whether the ruling sends the goods back to the seller. A part refunded
    # may go either way; `refund_amount` is that part.
    goods_back = models.BooleanField('البضاعة تعود إلى البائع', default=False)
    refund_amount = models.DecimalField(
        'المبلغ الذي قُرّر إرجاعه', max_digits=14, decimal_places=2, null=True, blank=True)
    # The goods go back and the company is paid for both trips whatever
    # happens (services/trip_terms.py): by whom, the ruling says. Blank when
    # there was no such trip.
    PAYER_CHOICES = [('buyer', 'الزبون'), ('seller', 'البائع')]
    outbound_payer = models.CharField(
        max_length=10, choices=PAYER_CHOICES, blank=True, verbose_name='من يدفع أجرة التوصيل إلى الزبون')
    return_payer = models.CharField(
        max_length=10, choices=PAYER_CHOICES, blank=True, verbose_name='من يدفع أجرة الإرجاع إلى البائع')

    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'نزاع'
        verbose_name_plural = 'النزاعات'

    def __str__(self):
        return f"Dispute #{self.id} - {self.title}"

    @property
    def sends_goods_back(self):
        # Full refunds ruled before goods_back existed sent them back too.
        return self.goods_back or self.resolution_action == 'refund_buyer'


def _dispute_image_path(instance, filename):
    # Unguessable: a complaint's pictures are for its two sides and the admins.
    return 'dispute_images/%s.%s' % (uuid.uuid4().hex, filename.rsplit('.', 1)[-1].lower()[:5])


class DisputeReply(models.Model):
    """What one side said, or showed, about a dispute."""
    dispute = models.ForeignKey(Dispute, on_delete=models.CASCADE, related_name='replies')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+')
    text = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']
        verbose_name = 'رد على نزاع'
        verbose_name_plural = 'الردود على النزاعات'


class DisputeImage(models.Model):
    reply = models.ForeignKey(DisputeReply, on_delete=models.CASCADE, related_name='images')
    image = models.ImageField(upload_to=_dispute_image_path, validators=[validate_image])

    class Meta:
        ordering = ['id']
        verbose_name = 'صورة نزاع'
        verbose_name_plural = 'صور النزاعات'


class Report(models.Model):
    """A user's report that a listing, store, or another user violates the
    app's policies (counterfeit goods, scams, harassment, ...). Distinct
    from Dispute, which is a claim tied to one specific paid reservation —
    a Report has no reservation/financial angle and any authenticated user
    can file one against any item/store/user, not just a trading partner.

    Exactly one of reported_item/reported_store/reported_user is set (the
    report's target); enforced both by the CheckConstraint below and by
    CreateReportSerializer at the API layer.
    """
    REASON_CHOICES = [
        ('counterfeit', 'منتج مقلد أو مخالف'),
        ('prohibited', 'منتج ممنوع أو غير قانوني'),
        ('misleading', 'وصف مضلل للمنتج'),
        ('scam', 'احتيال أو نصب'),
        ('harassment', 'مضايقة أو إساءة'),
        ('spam', 'محتوى مزعج أو متكرر'),
        ('inappropriate', 'محتوى غير لائق'),
        ('fake_account', 'حساب أو متجر وهمي'),
        ('other', 'أخرى'),
    ]

    STATUS_CHOICES = [
        ('pending', 'قيد الانتظار'),
        ('reviewing', 'قيد المراجعة'),
        ('resolved', 'تم اتخاذ إجراء'),
        ('dismissed', 'مرفوض'),
    ]

    # What (if anything) the admin did about it — recorded on the report
    # itself so its history reads standalone, in addition to the note
    # resolve_report() appends to the target's own admin_notes.
    ACTION_CHOICES = [
        ('none', 'لا إجراء'),
        ('warning', 'تحذير للمُبلَغ عنه'),
        ('item_archived', 'أرشفة المنتج'),
        ('store_suspended', 'إيقاف المتجر'),
        ('user_suspended', 'تعليق الحساب'),
        ('reel_archived', 'أرشفة الريل'),
    ]

    reporter = models.ForeignKey(User, on_delete=models.CASCADE, related_name='filed_reports')

    reported_item = models.ForeignKey(Item, on_delete=models.CASCADE, null=True, blank=True, related_name='reports')
    reported_store = models.ForeignKey(UserStore, on_delete=models.CASCADE, null=True, blank=True, related_name='reports')
    reported_user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='reports_against')
    # Forward reference — Reel is defined later in this file (after
    # LiveSessionBan), same as how Report itself precedes several other
    # models it doesn't need to reference by string.
    reported_reel = models.ForeignKey('Reel', on_delete=models.CASCADE, null=True, blank=True, related_name='reports')

    reason = models.CharField(max_length=20, choices=REASON_CHOICES)
    description = models.TextField(blank=True, help_text='تفاصيل إضافية اختيارية من المُبلِغ')

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    action_taken = models.CharField(max_length=20, choices=ACTION_CHOICES, default='none')
    # Staff-only, same convention as Item.admin_notes/User.admin_notes.
    admin_notes = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_reports'
    )

    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'بلاغ'
        verbose_name_plural = 'البلاغات'
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(reported_item__isnull=False, reported_store__isnull=True, reported_user__isnull=True, reported_reel__isnull=True) |
                    models.Q(reported_item__isnull=True, reported_store__isnull=False, reported_user__isnull=True, reported_reel__isnull=True) |
                    models.Q(reported_item__isnull=True, reported_store__isnull=True, reported_user__isnull=False, reported_reel__isnull=True) |
                    models.Q(reported_item__isnull=True, reported_store__isnull=True, reported_user__isnull=True, reported_reel__isnull=False)
                ),
                name='report_exactly_one_target',
            )
        ]

    def __str__(self):
        target = self.reported_item or self.reported_store or self.reported_reel or self.reported_user
        return f"Report #{self.id} - {target} ({self.get_reason_display()})"

    @property
    def target_type(self):
        if self.reported_item_id:
            return 'item'
        if self.reported_store_id:
            return 'store'
        if self.reported_reel_id:
            return 'reel'
        return 'user'

    @property
    def target(self):
        return self.reported_item or self.reported_store or self.reported_reel or self.reported_user


class DeliveryCompany(models.Model):
    """
    The delivery company products are handed off to. Deliberately thin —
    the platform does not model this company's drivers/dispatch internally;
    it hands off a DeliveryOrder with the info needed and the company does
    the rest. `account` is the one login the company uses to see its
    assigned orders and report back coarse status (picked up / arrived /
    failed) — not a per-driver access model.
    """
    name = models.CharField(max_length=200, verbose_name='اسم الشركة')
    account = models.OneToOneField(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='delivery_company', verbose_name='حساب البوابة',
        help_text='الحساب الذي تدخل به الشركة بوابة التوصيل، وإلى محفظته تذهب أجورها'
    )
    primary_contact_name = models.CharField(max_length=200, blank=True, verbose_name='المسؤول فيها')
    primary_contact_phone = models.CharField(max_length=20, blank=True, verbose_name='هاتف المسؤول')
    is_active = models.BooleanField(
        default=True, verbose_name='عاملة',
        help_text='الشركة الموقوفة لا ترى طلباتها: انقل ما عندها قبل إيقافها، أو أوقف استلامها الجديد وحده')
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='أُضيفت')

    # Flat-rate pricing: the company charges one price for a delivery that
    # stays within the seller's governorate, and another for a delivery that
    # crosses into a different one. Charged to the buyer at Reservation
    # completion — see ReservationViewSet.complete.
    intra_governorate_fee = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00'),
        verbose_name='أجرة داخل المحافظة', help_text='رسم التوصيل داخل نفس محافظة البائع'
    )
    inter_governorate_fee = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00'),
        verbose_name='أجرة بين المحافظات', help_text='رسم التوصيل إلى محافظة مختلفة عن محافظة البائع'
    )
    # What الشورجة keeps out of this company's delivery fee. Negotiated per
    # company (each signs its own terms), so there is no platform-wide
    # default: a company nobody negotiated with keeps 100%, exactly as
    # before this field existed.
    platform_commission_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('0.00'),
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name='عمولة المنصة %', help_text='نسبة عمولة المنصّة من رسم التوصيل لهذه الشركة (%)',
    )
    # Cap on combined Item.package_units a single delivery trip can carry —
    # see delivery_utils.pack_into_delivery_groups. A seller's reservations
    # that exceed this ship as more than one trip instead of being blocked.
    max_combined_units = models.PositiveIntegerField(
        default=6, verbose_name='سعة الرحلة الواحدة',
        help_text='أقصى مجموع "وحدات حجم" يمكن دمجها برحلة توصيل واحدة برسم واحد'
    )
    # The company's account with the platform (core/money/couriers.py): above
    # this much unsettled cash, or cash older than this many days, the staff
    # inbox calls on it. Neither stops its orders.
    cash_limit = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('3000000.00'),
        validators=[MinValueValidator(0)], verbose_name='حدّ النقد قبل التنبيه')
    settle_every_days = models.PositiveSmallIntegerField(
        default=3, validators=[MinValueValidator(1), MaxValueValidator(60)],
        verbose_name='تُسوّى كل (يوم)')
    # How much of the platform's orders it gets (services/dispatch.py, the
    # «توزيع التوصيل» page). Not `is_active`: a company that stops taking new
    # orders still finishes, and is seen working, those it has.
    accepts_new = models.BooleanField(
        default=True, verbose_name='تستلم طلبات جديدة',
        help_text='أطفئها لتنهي الشركة ما عندها دون أن يُسند إليها جديد')
    priority = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1)], verbose_name='الترتيب',
        help_text='الأصغر أولاً')
    share = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(100)], verbose_name='الحصة',
        help_text='شركة حصتها 2 تأخذ ضعف ما تأخذه شركة حصتها 1')
    daily_capacity = models.PositiveIntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)], verbose_name='أقصى رحلات في اليوم',
        help_text='فارغ = بلا حدّ')
    governorates = models.JSONField(
        default=list, blank=True, verbose_name='المحافظات التي تخدمها',
        help_text='بلا تحديد = كل العراق. تُسند إليها الرحلة إن كانت محافظتا الاستلام والتسليم من هذه')

    # Who pays for a trip the buyer refused with no complaint, or that could
    # not be delivered (services/trip_terms.py): the company itself by default.
    # Frozen on each DeliveryOrder, as the commission is. Goods sent back by a
    # ruling are another matter: both trips are always paid, by whom the
    # ruling says (Dispute.outbound_payer).
    # The platform is not a choice: it pays for nobody.
    BEARER_COMPANY, BEARER_BUYER, BEARER_SELLER = 'company', 'buyer', 'seller'
    BEARER_CHOICES = [
        (BEARER_COMPANY, 'الشركة، فلا أجرة لها'),
        (BEARER_BUYER, 'الزبون مما دفعه في التطبيق، وإن لم يدفع شيئاً فالشركة'),
        (BEARER_SELLER, 'البائع، يدفعها نقداً للسائق حين يعيد إليه البضاعة'),
    ]
    refused_bearer = models.CharField(
        max_length=10, choices=BEARER_CHOICES, default=BEARER_COMPANY,
        verbose_name='من يتحمّل المرفوض بلا سبب')
    refused_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('100.00'),
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name='أجرة المرفوض (% من أجرة التوصيل)')
    return_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('100.00'),
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name='أجرة الإرجاع (% من أجرة التوصيل)',
        help_text='حين يُحسم نزاع بإعادة البضاعة إلى البائع. من يدفعها يُختار في كل نزاع')
    # Since when it has held cash no entry covers: one row per company in the
    # inbox instead of one per order. Kept by couriers.refresh_cash_since.
    cash_since = models.DateTimeField(null=True, blank=True, editable=False, db_index=True)

    class Meta:
        verbose_name = 'شركة توصيل'
        verbose_name_plural = 'شركات التوصيل'

    def __str__(self):
        return self.name

    def outstanding_cash_liability(self):
        """What the company owes the platform right now: the cash it
        collected (net of its own fee) less what it handed over, had netted
        or had written off. The formula is in core/money/couriers.py."""
        from core.money import couriers
        return couriers.debt(self)


class DispatchSettings(models.Model):
    """How new orders are spread over the delivery companies: one row, edited
    on the «توزيع التوصيل» page (services/dispatch.py)."""
    METHOD_PRIORITY, METHOD_SHARE, METHOD_LOAD = 'priority', 'share', 'load'
    METHOD_CHOICES = [
        (METHOD_PRIORITY, 'بالترتيب: الأولى ما دامت تستطيع، ثم التي بعدها'),
        (METHOD_SHARE, 'بالحصص: لكل شركة نصيبها من الطلبات'),
        (METHOD_LOAD, 'الأقل انشغالاً: من عندها أقل طلبات مفتوحة'),
    ]
    method = models.CharField(max_length=10, choices=METHOD_CHOICES, default=METHOD_PRIORITY,
                              verbose_name='طريقة التوزيع')
    # Shares are counted from here: a company added today starts level with the
    # others instead of taking every order until it catches up with their week.
    balance_from = models.DateTimeField(default=timezone.now, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'إعدادات توزيع التوصيل'
        verbose_name_plural = 'إعدادات توزيع التوصيل'

    def __str__(self):
        return self.get_method_display()

    @classmethod
    def current(cls):
        return cls.objects.get_or_create(pk=1)[0]


class CashSettlement(models.Model):
    """
    One movement on a delivery company's account with the platform
    (core/money/couriers.py): cash it handed over, netting against its own
    fees, a write-off the platform bears, or a correction upward.

    The sign comes from the kind, so amount is always positive. Rows from
    before the account existed are cash handed over, applied: exactly what
    they were. Written only through couriers.record/decide, which move the
    wallets and tell the company; the admin shows them read-only.
    """
    KIND_CASH, KIND_NETTING, KIND_WRITE_OFF, KIND_ADJUST_UP = 'cash', 'netting', 'write_off', 'adjust_up'
    # Written by the system when a trip's fee falls on a seller
    # (services/trip_terms.py, core/money/dues.py), never by staff.
    KIND_FEE_BACK, KIND_SELLER_CUT = 'fee_back', 'seller_cut'
    UP_KINDS = (KIND_ADJUST_UP, KIND_FEE_BACK, KIND_SELLER_CUT)
    AUTO_KINDS = (KIND_FEE_BACK, KIND_SELLER_CUT)
    KIND_CHOICES = [
        (KIND_CASH, 'نقد سلّمته الشركة'),
        (KIND_NETTING, 'مقاصّة من أجورها'),
        (KIND_WRITE_OFF, 'شطب تتحمّله المنصة'),
        (KIND_ADJUST_UP, 'تصحيح يزيد ما عليها'),
        (KIND_FEE_BACK, 'أجرة عادت للزبون، تُحصَّل من البائع'),
        (KIND_SELLER_CUT, 'حصة المنصة مما دفعه البائع نقداً'),
    ]
    METHOD_CHOICES = [('cash', 'نقداً'), ('bank', 'حوالة بنكية')]
    STATUS_PENDING, STATUS_APPLIED, STATUS_REJECTED = 'pending', 'applied', 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'بانتظار موافقة'), (STATUS_APPLIED, 'مُطبَّقة'), (STATUS_REJECTED, 'مرفوضة')]
    ACK_CONFIRMED, ACK_DISPUTED, ACK_RESOLVED = 'confirmed', 'disputed', 'resolved'
    ACK_CHOICES = [('', 'لم تُجب'), (ACK_CONFIRMED, 'أكّدته الشركة'), (ACK_DISPUTED, 'اعترضت عليه الشركة'),
                   (ACK_RESOLVED, 'عولج اعتراضها')]

    # PROTECT: deleting a company took its whole cash history with it.
    company = models.ForeignKey(DeliveryCompany, on_delete=models.PROTECT, related_name='cash_settlements')
    kind = models.CharField(max_length=12, choices=KIND_CHOICES, default=KIND_CASH, db_index=True)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    method = models.CharField(max_length=6, choices=METHOD_CHOICES, blank=True)
    reference = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_APPLIED, db_index=True)
    settled_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name='cash_settlements_recorded'
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name='cash_settlements_decided')
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.TextField(blank=True)
    # When the money moved; the books date a cash receipt by it.
    applied_at = models.DateTimeField(null=True, blank=True)
    # The company's own answer, from its portal.
    company_ack = models.CharField(max_length=10, choices=ACK_CHOICES, blank=True, default='')
    company_ack_at = models.DateTimeField(null=True, blank=True)
    company_note = models.TextField(blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'حركة حساب شركة توصيل'
        verbose_name_plural = 'حركات حسابات شركات التوصيل'

    def __str__(self):
        return f'{self.company.name} — {self.get_kind_display()} — {self.amount}'

    def save(self, *args, **kwargs):
        # An applied entry always has its day: the statement and the books
        # date it by applied_at.
        if self.status == self.STATUS_APPLIED and self.applied_at is None:
            self.applied_at = timezone.now()
        super().save(*args, **kwargs)

    @property
    def signed_amount(self):
        """What it took off the company's debt: negative when it added to it."""
        return -self.amount if self.kind in self.UP_KINDS else self.amount


class DeliveryBatch(models.Model):
    """
    One physical delivery trip covering several reservations bundled
    together (same seller, same buyer, same delivery address, combined
    Item.package_units within the company's max_combined_units) — see
    delivery_utils.combine_deliveries. `combined_fee` is what's actually
    owed for the trip; each underlying DeliveryOrder still tracks its own
    reservation's status independently (a buyer can refuse one item and
    keep the rest), this just tags them as one trip so only one of them
    keeps a nonzero DeliveryOrder.delivery_fee/Reservation.delivery_fee —
    the others were already refunded (or excused from COD) the difference.
    """
    buyer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='delivery_batches')
    delivery_location = models.ForeignKey(
        Location, on_delete=models.SET_NULL, null=True, related_name='delivery_batches'
    )
    company = models.ForeignKey(
        DeliveryCompany, on_delete=models.SET_NULL, null=True, related_name='delivery_batches'
    )
    combined_fee = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'دفعة توصيل مجمّعة'
        verbose_name_plural = 'دفعات التوصيل المجمّعة'

    def __str__(self):
        return f"Batch #{self.id} — {self.buyer.username} ({self.delivery_orders.count()} items)"


class DeliveryRate(models.Model):
    """One delivery price for a company: from a governorate, to a
    governorate, for a package size. Any of the three may be blank as a
    wildcard, and the most specific matching row wins — see
    delivery_utils.compute_delivery_fee for the fallback order. The
    company's two flat fees remain the last resort, so a company with no
    rate rows behaves exactly as before."""
    company = models.ForeignKey(DeliveryCompany, on_delete=models.CASCADE, related_name='rates')
    from_governorate = models.CharField(
        max_length=100, choices=IRAQ_GOVERNORATE_CHOICES, blank=True,
        verbose_name='من', help_text='فارغ = أي محافظة')
    to_governorate = models.CharField(
        max_length=100, choices=IRAQ_GOVERNORATE_CHOICES, blank=True,
        verbose_name='إلى', help_text='فارغ = أي محافظة')
    package_size = models.CharField(
        max_length=10, choices=PACKAGE_SIZE_CHOICES, blank=True,
        verbose_name='حجم الطرد', help_text='فارغ = أي حجم')
    fee = models.DecimalField(max_digits=14, decimal_places=2, verbose_name='الأجرة',
                              validators=[MinValueValidator(0)])
    is_active = models.BooleanField(default=True, verbose_name='سارية')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'تعرفة توصيل'
        verbose_name_plural = 'تعرفة التوصيل'
        constraints = [
            models.UniqueConstraint(
                fields=['company', 'from_governorate', 'to_governorate', 'package_size'],
                name='one_rate_per_route_and_size'),
        ]

    def __str__(self):
        return '%s → %s (%s): %s' % (self.from_governorate or '*', self.to_governorate or '*',
                                     self.package_size or '*', self.fee)

    @property
    def specificity(self):
        return int(bool(self.from_governorate)) + int(bool(self.to_governorate)) \
            + int(bool(self.package_size))


class DeliveryOrder(models.Model):
    """
    A single leg handed off to the delivery company: either the outbound
    trip (seller -> buyer) after the seller chooses to deliver, or a return
    trip (buyer -> seller) after a refused delivery or a dispute resolved
    in the buyer's favor. Contact/address fields are a snapshot taken at
    creation time, independent of the underlying Location later changing.

    Status lifecycle (outbound):
      assigned -> picked_up -> delivered (company handed item to buyer,
      triggers a "confirm or refuse receipt" prompt) -> confirmed (buyer
      pressed received — settles the reservation) or refused (buyer
      rejected at the door -> spawns a return leg).

    Status lifecycle (return):
      assigned -> picked_up (company took the item back from the buyer —
      this is what actually releases the refund, see DisputeViewSet.resolve
      and DeliveryOrderViewSet.refuse_receipt) -> delivered (handed back to
      the seller — administrative closure only, no financial effect).
    """
    STATUS_CHOICES = [
        ('assigned', 'أُسند إلى الشركة'),
        ('picked_up', 'استُلم من البائع'),
        ('delivered', 'سُلِّم'),
        ('confirmed', 'أكّده المشتري'),
        ('refused', 'رفضه المشتري'),
        ('failed', 'تعذّر'),
        ('cancelled', 'ملغى'),
    ]
    DIRECTION_CHOICES = [
        ('outbound', 'ذهاب: من البائع إلى المشتري'),
        ('return', 'إرجاع: من المشتري إلى البائع'),
    ]

    reservation = models.ForeignKey(Reservation, on_delete=models.CASCADE, related_name='delivery_orders')
    direction = models.CharField(max_length=10, choices=DIRECTION_CHOICES, default='outbound')
    company = models.ForeignKey(
        DeliveryCompany, on_delete=models.SET_NULL, null=True, related_name='delivery_orders'
    )
    # Set only when this outbound leg was created as part of a combined
    # shipment — see delivery_utils.combine_deliveries. Null for every
    # ordinary single-reservation delivery, which is still the common case.
    batch = models.ForeignKey(
        DeliveryBatch, on_delete=models.SET_NULL, null=True, blank=True, related_name='delivery_orders'
    )
    # Set only for return legs spawned by a dispute resolved 'refund_buyer' —
    # see DisputeViewSet.resolve. Refusal-triggered returns leave this null.
    dispute = models.ForeignKey(
        Dispute, on_delete=models.SET_NULL, null=True, blank=True, related_name='return_delivery_orders'
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='assigned')

    from_name = models.CharField(max_length=200)
    from_phone = models.CharField(max_length=20)
    from_address = models.TextField()
    from_lat = models.DecimalField(max_digits=11, decimal_places=6, null=True, blank=True)
    from_lng = models.DecimalField(max_digits=11, decimal_places=6, null=True, blank=True)
    # Snapshot of the pickup Location's governorate at creation time — lets
    # the delivery company filter/sort its queue by where each order starts
    # without parsing from_address. Blank when there was no Location on file.
    from_governorate = models.CharField(max_length=100, choices=IRAQ_GOVERNORATE_CHOICES, blank=True)

    to_name = models.CharField(max_length=200)
    to_phone = models.CharField(max_length=20)
    to_address = models.TextField()
    to_lat = models.DecimalField(max_digits=11, decimal_places=6, null=True, blank=True)
    to_lng = models.DecimalField(max_digits=11, decimal_places=6, null=True, blank=True)

    item_summary = models.CharField(max_length=255, help_text="Item title/description shown to the company")
    quantity = models.PositiveIntegerField(default=1)
    special_notes = models.TextField(blank=True)
    # Only meaningful on outbound legs with is_deposit_only reservations —
    # the amount the company must collect in cash from the buyer.
    cash_to_collect = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    # Set when the buyer confirms receipt, or the warranty ends without a word
    # (delivery_utils.record_receipt): not at the door. This is what makes the
    # remainder part of Reservation.amount_charged, i.e. releasable to the
    # seller, and the company's debt to the platform (core/money/couriers.py).
    cash_collected = models.BooleanField(default=False)
    cash_collected_at = models.DateTimeField(null=True, blank=True)
    # Which account entry covered this order's cash, oldest orders first. For
    # reading only: what the company owes is couriers.debt, not this link.
    cash_settlement = models.ForeignKey(
        CashSettlement, on_delete=models.SET_NULL, null=True, blank=True, related_name='delivery_orders'
    )
    # Snapshot of Reservation.delivery_fee at the moment this outbound leg
    # was created — the gross fee for this trip, before the platform's cut.
    delivery_fee = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    # The platform's cut of delivery_fee, frozen from
    # DeliveryCompany.platform_commission_percent when this leg was created —
    # same rule as the seller's commission: a later renegotiation never
    # changes a trip already dispatched.
    platform_commission_percent = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal('0.00'))
    platform_commission_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00'))
    # What the company must actually hand over out of the cash it collected.
    #
    # The company nets its own earnings out of the cash on the spot — it
    # keeps (delivery_fee - platform_commission_amount) and hands the
    # platform the rest — so the platform never physically receives the
    # company's share and must not book it as owed. cash_to_collect stays
    # the GROSS figure the buyer pays; this is the net the books chase.
    # See DeliveryCompany.outstanding_cash_liability and
    # core/money/couriers.py, which both use this field.
    cash_due_to_platform = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00'))

    # Who pays the company if this trip brings no sale (services/
    # trip_terms.py): refused on the way out, frozen from the company's terms
    # when the leg was created; or, when a dispute sends the goods back,
    # whoever the ruling put this trip on. trip_held is a trip back's fee,
    # taken when the buyer was refunded and waiting for the goods to reach the
    # seller. trip_paid is what the company got so far; null until the trip is
    # settled, so it is settled once. A seller's part is a TripDue.
    trip_bearer = models.CharField(
        max_length=10, choices=DeliveryCompany.BEARER_CHOICES, default=DeliveryCompany.BEARER_COMPANY,
        verbose_name='من يتحمّل أجرتها إن لم تتمّ')
    trip_bearer_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('100.00'))
    trip_held = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True, editable=False,
        verbose_name='أجرة إرجاع محجوزة حتى تصل البضاعة')
    trip_paid = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True, editable=False,
        verbose_name='ما أخذته الشركة عن رحلة لم تتمّ')

    failure_reason = models.TextField(blank=True)

    assigned_at = models.DateTimeField(auto_now_add=True)
    picked_up_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    refused_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-assigned_at']
        verbose_name = 'طلب توصيل'
        verbose_name_plural = 'طلبات التوصيل'

    def __str__(self):
        return f"DeliveryOrder #{self.id} ({self.direction}) - {self.item_summary}"


class DeliveryTransfer(models.Model):
    """One order moved from a delivery company to another (services/
    dispatch.transfer): who moved it, when and why. Never edited."""
    order = models.ForeignKey(DeliveryOrder, on_delete=models.CASCADE, related_name='transfers')
    from_company = models.ForeignKey(
        DeliveryCompany, on_delete=models.PROTECT, null=True, related_name='transfers_out')
    to_company = models.ForeignKey(DeliveryCompany, on_delete=models.PROTECT, related_name='transfers_in')
    reason = models.CharField(max_length=300)
    # The old company already had the goods, and staff said they changed hands.
    with_goods = models.BooleanField(default=False)
    moved_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name='delivery_transfers')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        verbose_name = 'نقل طلب توصيل'
        verbose_name_plural = 'نقل طلبات التوصيل'

    def __str__(self):
        return f'طلب #{self.order_id}: {self.from_company or "—"} ← {self.to_company}'


class Representative(models.Model):
    """Representative assignment for selling items"""
    STATUS_CHOICES = [
        ('pending', 'بانتظار الرد'),
        ('accepted', 'مقبول'),
        ('rejected', 'مرفوض'),
        ('active', 'نشط'),
        ('completed', 'مكتمل'),
        ('cancelled', 'ملغى'),
    ]

    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='representatives')
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name='items_represented_for')
    representative = models.ForeignKey(User, on_delete=models.CASCADE, related_name='representing_items')

    commission_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Commission percentage the representative will earn"
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')

    # Permissions
    can_list = models.BooleanField(default=True)
    can_negotiate = models.BooleanField(default=True)
    can_complete_sale = models.BooleanField(default=True)

    # Request details
    request_message = models.TextField(blank=True, help_text="Message from representative to owner")
    rejection_reason = models.TextField(blank=True, help_text="Reason for rejection if applicable")

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    rejected_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ['item', 'representative']
        ordering = ['-created_at']
        verbose_name = 'مندوب'
        verbose_name_plural = 'المندوبون'

    def __str__(self):
        return f"{self.representative.username} representing {self.item.title} for {self.owner.username}"

    def is_active(self):
        """Check if representative assignment is active"""
        return self.status in ['accepted', 'active']


class Transaction(models.Model):
    """Financial transactions - ENHANCED"""
    TRANSACTION_TYPE_CHOICES = [
        ('deposit', 'عربون'),
        ('payment', 'دفعة'),
        ('refund', 'استرداد'),
        ('commission', 'عمولة'),
        ('penalty', 'غرامة'),
        ('withdrawal', 'سحب'),
        ('storage_fee', 'رسوم تخزين'),  # NEW
        ('purchase', 'شراء'),  # NEW
        ('payout', 'صرف'),  # NEW
        ('delivery_fee', 'رسوم توصيل'),
        # تمويل تقسيط وصل من مموّل خارجي (كي كارد) ليدفع ثمن حجز بدل
        # المحفظة، ورسم ذلك التمويل الذي يحمله البائع. انظر
        # services/installments/ و InstallmentPlan بالأسفل.
        ('installment', 'تمويل بالتقسيط'),
        ('installment_fee', 'رسوم التقسيط'),
        # The platform paying a seller the discount of a coupon it granted.
        ('coupon_subsidy', 'دعم كوبون'),
        # «قيد تصحيح» كتبه موظف بسبب (core/money/corrections.py): الطريقة
        # الوحيدة لتغيير رصيد باليد. نوعان لأن اسم النوع وحده يقول الاتجاه.
        ('correction_in', 'تصحيح من الإدارة (إضافة)'),
        ('correction_out', 'تصحيح من الإدارة (خصم)'),
        # حساب شركة التوصيل (core/money/couriers.py).
        ('courier_netting', 'مقاصّة مع نقد التوصيل'),
        ('courier_write_off', 'شطب نقد توصيل'),
        ('courier_adjust', 'تصحيح نقد توصيل'),
        ('courier_trip', 'أجرة رحلة توصيل'),
        # عمولة كي كارد على السحب (core/money/withdraw_fees.py): ما خُصم من
        # صاحبه، ثم فرق ما أخذته كي كارد فعلاً على حساب المنصة أو له.
        ('withdrawal_fee', 'عمولة سحب'),
        ('transfer_loss', 'عمولة سحب زادت عمّا خُصم من الناس'),
        ('transfer_gain', 'عمولة سحب نقصت عمّا خُصم من الناس'),
    ]

    STATUS_CHOICES = [
        ('pending', 'معلّقة'),
        ('processing', 'قيد المعالجة'),
        ('completed', 'مكتملة'),
        ('failed', 'فشلت'),
        ('refunded', 'مُسترَدة'),
        ('cancelled', 'ملغاة'),  # NEW
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='transactions')
    transaction_type = models.CharField(max_length=20, choices=TRANSACTION_TYPE_CHOICES)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')

    # Relationships
    item = models.ForeignKey(Item, on_delete=models.SET_NULL, null=True, blank=True)
    reservation = models.ForeignKey(Reservation, on_delete=models.SET_NULL, null=True, blank=True)
    auction = models.ForeignKey(AuctionListing, on_delete=models.SET_NULL, null=True, blank=True)
    transfer = models.ForeignKey(ItemTransfer, on_delete=models.SET_NULL, null=True, blank=True)  # NEW

    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'معاملة مالية'
        verbose_name_plural = 'المعاملات المالية'


class UserBlock(models.Model):
    """`blocker` does not want to hear from `blocked`: neither can message the
    other, in any chat, until the blocker changes their mind."""
    blocker = models.ForeignKey(User, on_delete=models.CASCADE, related_name='blocks_made')
    blocked = models.ForeignKey(User, on_delete=models.CASCADE, related_name='blocks_received')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('blocker', 'blocked')]
        ordering = ['-created_at']
        verbose_name = 'حظر بين مستخدمين'
        verbose_name_plural = 'الحظر بين المستخدمين'


def chat_between(**who):
    """(chat, created) for exactly these `item`, `store`, `buyer`, `seller`.

    Not get_or_create: the unique rule covers `item`, which is NULL in a store's
    or support's chat, and NULLs are never equal, so nothing stopped a second
    one; and once there were two, get_or_create could only fail."""
    with transaction.atomic():
        # Whoever opens it waits for their own other tap.
        User.objects.select_for_update().get(pk=who['buyer'].pk)
        found = Chat.objects.filter(**who).order_by('id').first()
        return (found, False) if found else (Chat.objects.create(**who), True)


class Chat(models.Model):
    """Chat between users about an item, or directly with a store"""
    # item is optional: null when the chat is a direct store-level conversation
    item = models.ForeignKey(
        Item, on_delete=models.CASCADE, related_name='chats',
        null=True, blank=True
    )
    # store is set for direct store-level conversations (contact the store)
    store = models.ForeignKey(
        'UserStore', on_delete=models.CASCADE, related_name='chats',
        null=True, blank=True
    )
    buyer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='buyer_chats')
    seller = models.ForeignKey(User, on_delete=models.CASCADE, related_name='seller_chats')

    # Chat status
    is_active = models.BooleanField(default=True)
    is_archived_by_buyer = models.BooleanField(default=False)
    is_archived_by_seller = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['item', 'buyer', 'seller']
        ordering = ['-updated_at']
        verbose_name = 'محادثة'
        verbose_name_plural = 'المحادثات'

    def __str__(self):
        about = self.item.title if self.item else (self.store.name if self.store else 'store')
        return f"Chat: {self.buyer.username} - {self.seller.username} about {about}"

    def get_other_user(self, user):
        """Get the other participant in the chat"""
        return self.seller if user == self.buyer else self.buyer

    def get_unread_count(self, user):
        """Get unread message count for a specific user"""
        return self.messages.filter(is_read=False).exclude(sender=user).count()

    def mark_all_read(self, user):
        """Mark all messages as read for a specific user"""
        self.messages.exclude(sender=user).update(is_read=True)


class Message(models.Model):
    """Chat messages"""
    MESSAGE_TYPE_CHOICES = [
        ('user', 'رسالة مستخدم'),
        ('image', 'صورة'),
        ('system', 'رسالة النظام'),
        ('offer', 'عرض سعر'),
        ('counter_offer', 'عرض مقابل'),
    ]

    chat = models.ForeignKey(Chat, on_delete=models.CASCADE, related_name='messages')
    sender = models.ForeignKey(User, on_delete=models.CASCADE, related_name='sent_messages', null=True, blank=True)
    message_type = models.CharField(max_length=20, choices=MESSAGE_TYPE_CHOICES, default='user')
    content = models.TextField()

    # For offers — offer_amount is the total price for offer_quantity items
    # (not a per-unit price)
    offer_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    offer_quantity = models.PositiveIntegerField(null=True, blank=True, default=1)
    # Which combination the price was offered for; null for a plain item.
    offer_variant = models.ForeignKey(
        'ItemVariant', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    offer_accepted_at = models.DateTimeField(null=True, blank=True)
    offer_status = models.CharField(
        max_length=20,
        choices=[
            ('pending', 'بانتظار الرد'),
            ('accepted', 'مقبول'),
            ('rejected', 'مرفوض'),
            ('expired', 'منتهي'),
            # The seller answered with a counter-offer of their own.
            ('countered', 'رُدّ عليه بعرض مقابل'),
        ],
        null=True,
        blank=True
    )

    # Attachments
    attachment = models.FileField(upload_to='chat_attachments/', null=True, blank=True)

    # «ردّ على»: the message this one answers, shown quoted above it.
    reply_to = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name='+')
    # «حذف للجميع»: the text and picture are gone for both sides; the row
    # stays so the thread reads «حُذفت هذه الرسالة» where it was.
    is_deleted_for_everyone = models.BooleanField(default=False)

    is_read = models.BooleanField(default=False)
    is_deleted_by_sender = models.BooleanField(default=False)
    is_deleted_by_receiver = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    edited_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_at']
        verbose_name = 'رسالة'
        verbose_name_plural = 'الرسائل'

    def __str__(self):
        return f"Message from {self.sender.username if self.sender else 'System'} in {self.chat}"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        # Update chat's updated_at timestamp
        self.chat.updated_at = timezone.now()
        self.chat.save(update_fields=['updated_at'])


class Rating(models.Model):
    """User ratings"""
    RATING_TYPE_CHOICES = [
        ('buyer', 'كمشترٍ'),
        ('seller', 'كبائع'),
        ('representative', 'كمندوب'),
    ]

    rater = models.ForeignKey(User, on_delete=models.CASCADE, related_name='given_ratings')
    rated_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='received_ratings')
    rating_type = models.CharField(max_length=20, choices=RATING_TYPE_CHOICES)
    score = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    comment = models.TextField(blank=True)
    item = models.ForeignKey(Item, on_delete=models.SET_NULL, null=True, blank=True, related_name='user_ratings')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['rater', 'rated_user', 'item', 'rating_type']
        verbose_name = 'تقييم مستخدم'
        verbose_name_plural = 'تقييمات المستخدمين'


class ProductReview(models.Model):
    """تقييم المنتج بنجوم وتعليق وصورة اختيارية"""
    reviewer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='product_reviews_given')
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='product_reviews')
    score = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    comment = models.TextField(blank=True)
    image = models.ImageField(upload_to='review_images/', validators=[validate_image], null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['reviewer', 'item']
        ordering = ['-created_at']
        verbose_name = 'مراجعة منتج'
        verbose_name_plural = 'مراجعات المنتجات'

    def __str__(self):
        return f"{self.reviewer.username} → {self.item.title} ({self.score}★)"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.item.update_rating()

    def delete(self, *args, **kwargs):
        item = self.item
        super().delete(*args, **kwargs)
        item.update_rating()


class StoreReview(models.Model):
    """تقييم المتجر بنجوم وتعليق"""
    reviewer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='store_reviews_given')
    store = models.ForeignKey(UserStore, on_delete=models.CASCADE, related_name='store_reviews')
    score = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['reviewer', 'store']
        ordering = ['-created_at']
        verbose_name = 'مراجعة متجر'
        verbose_name_plural = 'مراجعات المتاجر'

    def __str__(self):
        return f"{self.reviewer.username} → {self.store.name} ({self.score}★)"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.store.update_rating()

    def delete(self, *args, **kwargs):
        store = self.store
        super().delete(*args, **kwargs)
        store.update_rating()


class StoreFollow(models.Model):
    """A customer following a store (متابعة المتجر)"""
    follower = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='following_stores'
    )
    store = models.ForeignKey(
        UserStore, on_delete=models.CASCADE, related_name='followers'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['follower', 'store']
        ordering = ['-created_at']
        verbose_name = 'متابعة متجر'
        verbose_name_plural = 'متابعات المتاجر'

    def __str__(self):
        return f"{self.follower.username} follows {self.store.name}"


class StoreCoupon(models.Model):
    """A discount coupon a store gives to customers (كوبونات المتجر)"""
    store = models.ForeignKey(
        UserStore, on_delete=models.CASCADE, related_name='coupons'
    )
    code = models.CharField(max_length=40)
    # discount value in IQD (the amount shown on the coupon card)
    amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00'),
        validators=[MinValueValidator(0)]
    )
    # minimum order value required to use the coupon (للطلبات فوق ...)
    min_order_amount = models.DecimalField(
        max_digits=14, decimal_places=2, default=Decimal('0.00'),
        validators=[MinValueValidator(0)]
    )
    description = models.CharField(max_length=200, blank=True)
    is_active = models.BooleanField(default=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Granted by the platform (store_badges.grant_reward_coupon): the
    # discount comes out of the platform's money, not the store's — the
    # seller is paid it at release (wallet_utils.pay_coupon_subsidy).
    platform_funded = models.BooleanField(default=False)
    # How many customers may collect it; empty = no limit. Each customer
    # collects a coupon once (CouponCollection's unique_together).
    max_uses = models.PositiveIntegerField(null=True, blank=True)
    # Stopped by the platform (moderation), and its holders were told so:
    # only staff bring it back, not the store (services/coupons.stop_coupon).
    stopped_by_staff = models.BooleanField(default=False)

    class Meta:
        unique_together = ['store', 'code']
        ordering = ['-created_at']
        verbose_name = 'كوبون متجر'
        verbose_name_plural = 'كوبونات المتاجر'

    def __str__(self):
        return f"{self.code} ({self.amount} IQD) - {self.store.name}"

    def clean(self):
        from django.core.exceptions import ValidationError
        # A platform coupon takes its whole amount off: the order it needs
        # must be larger, or it would be a gift (and a sale for nothing).
        if self.platform_funded and self.min_order_amount <= self.amount:
            raise ValidationError({'min_order_amount':
                                   'كوبون المنصة يحتاج حداً أدنى للطلب أكبر من قيمته'})

    def remaining(self):
        """How many more customers may collect it, or None for no limit. A
        list annotates collected_count once for all its coupons."""
        if self.max_uses is None:
            return None
        taken = getattr(self, 'collected_count', None)
        if taken is None:
            taken = self.collections.count()
        return max(self.max_uses - taken, 0)

    @property
    def is_valid(self):
        """Active and not expired"""
        if not self.is_active:
            return False
        if self.expires_at and self.expires_at < timezone.now():
            return False
        return True


class CouponCollection(models.Model):
    """Records a customer collecting a coupon (جمع الكوبون)"""
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='collected_coupons'
    )
    coupon = models.ForeignKey(
        StoreCoupon, on_delete=models.CASCADE, related_name='collections'
    )
    collected_at = models.DateTimeField(auto_now_add=True)
    # The verified number it was collected with. A number moves between
    # accounts (change it on one, verify it on the next), so the account
    # alone let one SIM collect the same coupon again and again.
    phone = models.CharField(max_length=20, blank=True, db_index=True, editable=False)
    # The «ينتهي قريباً» reminder was sent (tasks.remind_expiring_coupons).
    expiry_reminded_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        unique_together = ['user', 'coupon']
        ordering = ['-collected_at']
        verbose_name = 'كوبون مُجمَّع'
        verbose_name_plural = 'الكوبونات المُجمَّعة'

    def __str__(self):
        return f"{self.user.username} collected {self.coupon.code}"


class LiveSession(models.Model):
    """Store owner's live video shopping broadcast (البث المباشر)."""
    STATUS_CHOICES = [
        ('scheduled', 'مجدول'),
        ('live', 'مباشر الآن'),
        ('ended', 'انتهى'),
        ('cancelled', 'ملغى'),
    ]

    store = models.ForeignKey(UserStore, on_delete=models.CASCADE, related_name='live_sessions')
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    thumbnail = models.ImageField(upload_to='live_thumbnails/', validators=[validate_image], null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='scheduled')

    # Public stream name on the media server. Media never passes through
    # Django — this only names the stream the app publishes to or watches
    # (see core/services/live_media/). It is in every viewer's URL, so it
    # is deliberately unguessable rather than secret: the *right* to use it
    # is a signed token, not knowledge of the name. Generated at creation
    # time so a scheduled session already has a stable stream.
    stream_name = models.CharField(max_length=64, unique=True, blank=True, editable=False)

    scheduled_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    # When the seller's video stopped reaching the media server (SRS
    # on_unpublish), cleared when it comes back. A dead phone used to leave
    # the session 'live' for hours, still taking orders on a black screen;
    # tasks.end_abandoned_live_sessions ends it after a grace period.
    publisher_left_at = models.DateTimeField(null=True, blank=True, editable=False)

    # Denormalized counters — there's no persisted row per anonymous WS
    # viewer to COUNT() over, so these are maintained directly by
    # LiveSessionConsumer/views via F() updates.
    current_viewer_count = models.PositiveIntegerField(default=0)
    peak_viewer_count = models.PositiveIntegerField(default=0)
    total_views = models.PositiveIntegerField(default=0)
    likes_count = models.PositiveIntegerField(default=0)
    # Taps on the screen, as many as a viewer likes (TikTok's hearts). Not
    # likes_count, which is one per viewer and says who likes the stream.
    hearts_count = models.PositiveIntegerField(default=0)
    # One comment the seller (or a moderator) keeps on top: an offer, an
    # answer everyone keeps asking for. Gone with the comment.
    pinned_comment = models.ForeignKey(
        'LiveSessionComment', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'جلسة بث مباشر'
        verbose_name_plural = 'جلسات البث المباشر'
        indexes = [
            models.Index(fields=['status']),
            models.Index(fields=['status', '-current_viewer_count']),
            models.Index(fields=['status', '-likes_count']),
        ]

    def __str__(self):
        return f"{self.title} - {self.store.name} [{self.status}]"

    def save(self, *args, **kwargs):
        if not self.stream_name:
            self.stream_name = f"live_{uuid.uuid4().hex[:16]}"
        super().save(*args, **kwargs)

    def is_live(self):
        return self.status == 'live'


class LiveSessionItem(models.Model):
    """A catalog Item queued/shown during a LiveSession, with its own
    live-only price/deposit snapshot (independent of any FixedPriceListing)."""
    STATUS_CHOICES = [
        ('queued', 'في الانتظار'),
        ('now_showing', 'يُعرض الآن'),
        ('sold_out', 'نفد'),
        ('skipped', 'تُخطّي'),
    ]

    session = models.ForeignKey(LiveSession, on_delete=models.CASCADE, related_name='items')
    item = models.ForeignKey(Item, on_delete=models.CASCADE, related_name='live_session_entries')

    price = models.DecimalField(max_digits=14, decimal_places=2)
    deposit_amount = models.DecimalField(max_digits=14, decimal_places=2)

    order = models.PositiveIntegerField(default=0, help_text="Queue position")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='queued')
    shown_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'created_at']

    def __str__(self):
        return f"{self.item.title} in {self.session.title} [{self.status}]"


class LiveSessionLike(models.Model):
    """A viewer liking a live session — mirrors StoreFollow's pattern."""
    session = models.ForeignKey(LiveSession, on_delete=models.CASCADE, related_name='likes')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='live_session_likes')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['session', 'user']
        ordering = ['-created_at']
        verbose_name = 'إعجاب بث مباشر'
        verbose_name_plural = 'إعجابات البث المباشر'

    def __str__(self):
        return f"{self.user.username} likes {self.session.title}"


class LiveSessionComment(models.Model):
    """A viewer's live comment during a broadcast (تعليق مباشر). Persisted
    (not purely ephemeral) so a viewer who joins mid-stream can fetch recent
    history, and so the store owner can moderate (delete) abusive comments."""
    session = models.ForeignKey(LiveSession, on_delete=models.CASCADE, related_name='comments')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='live_session_comments')
    content = models.CharField(max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'تعليق بث مباشر'
        verbose_name_plural = 'تعليقات البث المباشر'

    def __str__(self):
        return f"{self.user.username}: {self.content[:40]}"


class LiveSessionViewer(models.Model):
    """Tracks which signed-in users have watched a live session, upserted by
    LiveSessionConsumer on connect/disconnect. Anonymous viewers have no
    identity to track here — they still count toward
    LiveSession.current_viewer_count, they just can't appear in this list.
    active_connections counts simultaneous open sockets (multiple tabs/
    devices) so closing one doesn't flip is_watching off while another from
    the same user is still connected."""
    session = models.ForeignKey(LiveSession, on_delete=models.CASCADE, related_name='viewers')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='live_session_views')
    is_watching = models.BooleanField(default=True)
    active_connections = models.PositiveIntegerField(default=0)
    joined_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['session', 'user']
        ordering = ['-last_seen_at']
        indexes = [models.Index(fields=['session', 'is_watching'])]
        verbose_name = 'مشاهد بث مباشر'
        verbose_name_plural = 'مشاهدو البث المباشر'

    def __str__(self):
        return f"{self.user.username} watching {self.session.title}"


class LiveSessionModerator(models.Model):
    """A user the store owner has granted moderator powers (delete comments,
    ban/unban viewers) for one specific live session — scoped to that session
    only, not the store's other broadcasts."""
    session = models.ForeignKey(LiveSession, on_delete=models.CASCADE, related_name='moderators')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='moderated_live_sessions')
    added_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['session', 'user']
        ordering = ['-created_at']
        verbose_name = 'مشرف بث مباشر'
        verbose_name_plural = 'مشرفو البث المباشر'

    def __str__(self):
        return f"{self.user.username} moderates {self.session.title}"


class LiveSessionBan(models.Model):
    """A viewer banned from one specific live session — can't post comments
    or reconnect to its WebSocket room. Scoped to this session only; it does
    not carry over to the store's other broadcasts."""
    session = models.ForeignKey(LiveSession, on_delete=models.CASCADE, related_name='bans')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='live_session_bans')
    banned_by = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+')
    reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['session', 'user']
        ordering = ['-created_at']
        verbose_name = 'حظر بث مباشر'
        verbose_name_plural = 'حظورات البث المباشر'

    def __str__(self):
        return f"{self.user.username} banned from {self.session.title}"


class Reel(models.Model):
    """Short vertical video posted by a store (ريلز) — TikTok/Instagram-Reels
    style shoppable video. Video/thumbnail bytes never touch Django: they're
    uploaded directly to the Cloudflare R2 bucket via presigned URLs
    (core/aws_utils.py, ReelViewSet.request_upload_url/finalize) and served
    for playback from that bucket's custom domain on Cloudflare's CDN.
    video_key/thumbnail_key store only the object key (never a full URL) so
    switching storage/CDN needs no migration — the S3 -> R2 move was exactly
    that: a new REELS_PUBLIC_BASE_URL, same keys. See video_url/thumbnail_url."""
    STATUS_CHOICES = [
        ('pending_upload', 'بانتظار الرفع'),
        ('published', 'منشور'),
        ('failed', 'فشل الرفع'),
        ('archived', 'مؤرشف'),
        # Owner asked for a permanent delete but the reel had been reported,
        # so the row survives as a tombstone (media purged from S3, keys
        # blanked) to keep Report.reported_reel — a CASCADE FK — intact.
        # See ReelViewSet.destroy(). Hidden from both the feed and my_reels.
        ('deleted', 'محذوف'),
    ]

    store = models.ForeignKey(UserStore, on_delete=models.CASCADE, related_name='reels')
    # SET_NULL, not CASCADE: purge_archived_items (core/tasks.py) hard-deletes
    # Items that have sat archived for a year — a Reel tagging one of those
    # items must survive that purge instead of being silently wiped out with
    # it, so it just loses its product tag (item becomes None) and stays up.
    item = models.ForeignKey(
        Item, on_delete=models.SET_NULL, null=True, blank=True, related_name='reels'
    )
    caption = models.TextField(blank=True)
    # The seller's answer kept first in the comments («السعر 25 ألف»), so
    # the same question is not asked fifty times. Gone with the comment.
    pinned_comment = models.ForeignKey(
        'ReelComment', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+')

    # S3 object keys only — never a full URL. See video_url/thumbnail_url.
    video_key = models.CharField(max_length=500)
    thumbnail_key = models.CharField(max_length=500, blank=True)

    duration_seconds = models.PositiveIntegerField()
    # Trusted value from S3's HEAD response at finalize time, not whatever
    # the client claims.
    file_size_bytes = models.PositiveBigIntegerField(null=True, blank=True)

    # pending_upload -> published/failed, or published -> archived (soft
    # delete — same convention as Item since commit df880d2).
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending_upload')

    view_count = models.PositiveIntegerField(default=0)
    likes_count = models.PositiveIntegerField(default=0)
    comments_count = models.PositiveIntegerField(default=0)

    # Staff-only, same convention as Item.admin_notes/User.admin_notes.
    admin_notes = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        # -id as a tiebreaker, same as Favorite and SavedReel: MySQL's
        # datetime(6) is still coarser than how fast two INSERTs can fire,
        # so two reels posted back-to-back can share a created_at. This is
        # the model the feed and every per-store grid paginate with
        # LIMIT/OFFSET, and tied rows leave their relative order up to the
        # database — which can hand the same reel to two pages, or no page
        # at all. test_store_reels.test_newest_first caught it as a flake.
        ordering = ['-created_at', '-id']
        verbose_name = 'ريل'
        verbose_name_plural = 'الريلز'
        indexes = [
            models.Index(fields=['status', '-created_at']),
            models.Index(fields=['store', 'status']),
        ]

    def __str__(self):
        return f"Reel #{self.id} - {self.store.name} [{self.status}]"

    @property
    def video_url(self):
        # Imported locally (not at module scope) to keep this module free of
        # any import-time dependency on core.aws_utils.
        from . import aws_utils
        return aws_utils.object_url(self.video_key)

    @property
    def thumbnail_url(self):
        from . import aws_utils
        return aws_utils.object_url(self.thumbnail_key)


class ReelLike(models.Model):
    """A viewer liking a reel — mirrors LiveSessionLike's pattern."""
    reel = models.ForeignKey(Reel, on_delete=models.CASCADE, related_name='likes')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reel_likes')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['reel', 'user']
        ordering = ['-created_at']
        verbose_name = 'إعجاب ريل'
        verbose_name_plural = 'إعجابات الريلز'

    def __str__(self):
        return f"{self.user.username} likes reel #{self.reel_id}"


class ReelCommentLike(models.Model):
    """A heart on a reel comment: the most liked question rises to the top."""
    comment = models.ForeignKey('ReelComment', on_delete=models.CASCADE, related_name='likes')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reel_comment_likes')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['comment', 'user']
        verbose_name = 'إعجاب بتعليق ريل'
        verbose_name_plural = 'إعجابات تعليقات الريلز'


class ReelNotInterested(models.Model):
    """«غير مهتم»: this reel leaves the viewer's feed for good, and its
    category weighs a little less in what is shown to them."""
    reel = models.ForeignKey(Reel, on_delete=models.CASCADE, related_name='not_interested')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reels_not_interested')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['reel', 'user']
        verbose_name = 'ريل غير مرغوب'
        verbose_name_plural = 'ريلز غير مرغوبة'


class SavedReel(models.Model):
    """A viewer bookmarking a reel to watch again (الريلز المحفوظة).

    Deliberately NOT a flag on ReelLike, and deliberately not a second
    target on Favorite:

    - A like is public. It bumps Reel.likes_count and notifies the store
      owner at milestones (core.notifications.notify_reel_liked). A save is
      private: nobody but the saver sees it, no counter moves, and the owner
      is never told. Folding the two together would mean bookmarking a reel
      sends its owner a notification.
    - Favorite.item is non-nullable and Favorite.unique_together is
      ('item', 'user'), so adding reels there means nullable FKs plus an
      exactly-one-target CheckConstraint — a migration with real risk on a
      live MySQL table — for two things the app renders on separate tabs
      anyway.

    No counter on Reel either: a private bookmark count would tell a store
    owner how many people saved a reel without telling them who, which is
    a number that invites guessing and answers nothing.
    """
    reel = models.ForeignKey(Reel, on_delete=models.CASCADE, related_name='saved_by')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='saved_reels')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['reel', 'user']
        # الأحدث حفظاً أولاً: شاشة المفضلة تُقرأ من أعلى، وما حُفظ قبل قليل
        # هو ما يُبحث عنه.
        ordering = ['-created_at']
        indexes = [
            # الاستعلام الوحيد على هذا الجدول: «ريلزات هذا المستخدم المحفوظة،
            # الأحدث أولاً».
            models.Index(fields=['user', '-created_at']),
        ]
        verbose_name = 'ريل محفوظ'
        verbose_name_plural = 'الريلز المحفوظة'

    def __str__(self):
        return f"{self.user.username} saved reel #{self.reel_id}"


class ReelComment(models.Model):
    """A viewer's comment on a reel — mirrors LiveSessionComment's pattern."""
    reel = models.ForeignKey(Reel, on_delete=models.CASCADE, related_name='comments')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reel_comments')
    content = models.CharField(max_length=300)
    # الردود بمستوى واحد كإنستغرام: الردّ على ردّ يُعلَّق تحت التعليق الأصلي
    # نفسه، ويُحفظ صاحب الردّ المقصود في reply_to. السلسلة المتداخلة بلا حدّ
    # تنضغط على شاشة هاتف إلى عمود ضيّق لا يُقرأ.
    parent = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.CASCADE,
        related_name='replies',
    )
    reply_to = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    # Denormalised from ReelCommentLike: the comments are ordered by it.
    likes_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'تعليق ريل'
        verbose_name_plural = 'تعليقات الريلز'

    def __str__(self):
        return f"{self.user.username}: {self.content[:40]}"


class ReelView(models.Model):
    """Tracks which signed-in users have watched a reel (upserted by
    ReelViewSet.view). Anonymous views still bump Reel.view_count but have
    no identity to record here — user is nullable, and unique_together with
    a nullable FK is safe since both Django and MySQL treat each NULL as
    distinct, so it never collapses multiple anonymous rows together (in
    practice no row is ever created for an anonymous view at all — see
    ReelViewSet.view)."""
    reel = models.ForeignKey(Reel, on_delete=models.CASCADE, related_name='view_records')
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, null=True, blank=True, related_name='reel_views'
    )
    view_count = models.PositiveIntegerField(default=1)

    # هل بلغ المشاهد نهاية الريل مرّة على الأقل؟
    #
    # أقوى إشارة اهتمام نملكها وأرخصها: الإعجاب والتعليق فعلان واعيان
    # يفعلهما قلّة، أمّا إكمال المشاهدة فيفعله كل من أعجبه الريل فعلاً
    # بلا أن يُطلب منه شيء. ومن يمرّ بعد ثانيتين سجّل «مشاهدة» أيضاً —
    # فبدون هذا الحقل لا فرق بين من شاهد ومن مرّ.
    completed = models.BooleanField(default=False)

    first_viewed_at = models.DateTimeField(auto_now_add=True)
    last_viewed_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ['reel', 'user']
        ordering = ['-last_viewed_at']
        verbose_name = 'مشاهدة ريل'
        verbose_name_plural = 'مشاهدات الريلز'

    def __str__(self):
        who = self.user.username if self.user else 'anonymous'
        return f"{who} watched reel #{self.reel_id}"


from django.db import models, transaction as db_transaction
from django.db.models import F
from django.conf import settings
from decimal import Decimal


class Wallet(models.Model):
    """One wallet per user. Balance is the single source of truth for spendable money."""
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='wallet'
    )
    balance = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    # Money locked in pending withdrawals (can't be spent or withdrawn twice)
    held_balance = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0.00'))
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'محفظة'
        verbose_name_plural = 'المحافظ'

    def __str__(self):
        return f"{self.user.username} wallet: {self.balance}"

    @property
    def available_balance(self):
        """What the user can actually spend or withdraw right now."""
        return self.balance - self.held_balance

    def credit(self, amount):
        """Add money to balance. Atomic, row-locked. Call inside a transaction.atomic()."""
        amount = Decimal(str(amount))
        if amount <= 0:
            raise ValueError("يجب أن يكون المبلغ أكبر من صفر")
        Wallet.objects.filter(pk=self.pk).update(balance=F('balance') + amount)
        self.refresh_from_db(fields=['balance'])

    def debit(self, amount):
        """Remove money from balance. Checks available funds."""
        amount = Decimal(str(amount))
        if amount <= 0:
            raise ValueError("يجب أن يكون المبلغ أكبر من صفر")
        # Re-read with a lock to avoid race conditions
        wallet = Wallet.objects.select_for_update().get(pk=self.pk)
        if wallet.available_balance < amount:
            raise ValueError(
                f"الرصيد غير كافٍ. المتاح: {wallet.available_balance}، المطلوب: {amount}"
            )
        Wallet.objects.filter(pk=self.pk).update(balance=F('balance') - amount)
        self.refresh_from_db(fields=['balance'])

    def hold(self, amount):
        """Move money into held (e.g. while a withdrawal is pending approval)."""
        amount = Decimal(str(amount))
        wallet = Wallet.objects.select_for_update().get(pk=self.pk)
        if wallet.available_balance < amount:
            raise ValueError(
                f"الرصيد غير كافٍ للحجز. المتاح: {wallet.available_balance}، المطلوب: {amount}"
            )
        Wallet.objects.filter(pk=self.pk).update(held_balance=F('held_balance') + amount)
        self.refresh_from_db(fields=['held_balance'])

    def release_hold(self, amount):
        """Release held money back to spendable (e.g. withdrawal rejected)."""
        amount = Decimal(str(amount))
        Wallet.objects.filter(pk=self.pk).update(held_balance=F('held_balance') - amount)
        self.refresh_from_db(fields=['held_balance'])

    def settle_hold(self, amount):
        """Withdrawal approved & paid out: remove from both held and balance."""
        amount = Decimal(str(amount))
        Wallet.objects.filter(pk=self.pk).update(
            held_balance=F('held_balance') - amount,
            balance=F('balance') - amount,
        )
        self.refresh_from_db(fields=['held_balance', 'balance'])


def get_or_create_wallet(user):
    wallet, _ = Wallet.objects.get_or_create(user=user)
    return wallet


class Notification(models.Model):
    """Persisted notifications per user — retrieved on app login"""
    NOTIFICATION_TYPES = [
        ('new_bid', 'مزايدة جديدة'),
        ('outbid', 'تجاوزك مزايد آخر'),
        ('auction_won', 'فوز بمزاد'),
        ('auction_ending_soon', 'مزاد ينتهي قريباً'),
        ('auction_started', 'بدء مزاد'),
        ('auto_bid_exhausted', 'نفاد حد المزايدة التلقائية'),
        ('reservation_created', 'حجز جديد'),
        ('reservation_confirmed', 'تأكيد حجز'),
        ('reservation_completed', 'اكتمال حجز'),
        ('reservation_cancelled_by_seller', 'إلغاء حجز من البائع'),
        ('reservation_cancelled_by_buyer', 'إلغاء حجز من المشتري'),
        ('reservation_expiring', 'حجز يوشك أن ينتهي'),
        ('payment_release_requested', 'طلب تحرير دفعة'),
        ('new_message', 'رسالة جديدة'),
        ('payment_successful', 'نجاح دفعة'),
        ('payment_failed', 'فشل دفعة'),
        ('refund_processed', 'إتمام استرداد'),
        ('dispute_created', 'نزاع جديد'),
        ('item_transfer', 'نقل منتج'),
        ('representative_assigned', 'تعيين مندوب'),
        ('live_stream_started', 'بدء بث مباشر'),
        ('live_item_reserved', 'حجز منتج في البث'),
        ('live_item_sold_out', 'نفاد منتج في البث'),
        ('report_submitted', 'بلاغ جديد'),
        ('report_reviewed', 'مراجعة بلاغ'),
        ('reel_liked', 'إعجاب بريل'),
        ('reel_comment', 'تعليق على ريل'),
        ('reel_comment_reply', 'رد على تعليق ريل'),
        ('coupon_new', 'كوبون جديد من متجر تتابعه'),
        ('coupon_stopped', 'إيقاف كوبون جمعته'),
        ('coupon_expiring', 'كوبون يوشك أن ينتهي'),
        ('general', 'عام'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    notification_type = models.CharField(max_length=50, choices=NOTIFICATION_TYPES, default='general')
    title = models.CharField(max_length=255)
    body = models.TextField()
    data = models.JSONField(default=dict, blank=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'إشعار'
        verbose_name_plural = 'الإشعارات'

    def __str__(self):
        return f"Notification({self.user.username}): {self.title}"


class DepositRequest(models.Model):
    """A card top-up that reached the wallet. `amount` is what the wallet got;
    the card paid `amount + fee`, the fee being the gateway's."""
    STATUS_CHOICES = [
        ('pending', 'معلّق'),
        ('completed', 'مكتمل'),
        ('failed', 'فشل'),
    ]
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='deposits'
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    fee = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    # Simulated card details (store ONLY last 4 in real life — never full PAN)
    card_last4 = models.CharField(max_length=4, blank=True)
    reference = models.CharField(max_length=64, blank=True)  # fake gateway ref
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'طلب إيداع'
        verbose_name_plural = 'طلبات الإيداع'

    def __str__(self):
        return f"Deposit {self.amount} by {self.user.username} [{self.status}]"


class WithdrawalRequest(models.Model):
    """User cashes out balance to their own Mastercard. Needs admin approval."""
    STATUS_CHOICES = [
        ('pending', 'بانتظار الموافقة'),
        ('approved', 'وافقت الإدارة وحُوِّل'),
        ('rejected', 'مرفوض'),
        ('cancelled', 'ألغاه صاحبه'),
    ]
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='withdrawals'
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    # Out of `amount`, fixed when it was asked for (core/money/withdraw_fees.py).
    fee = models.DecimalField('عمولة كي كارد', max_digits=12, decimal_places=2, default=Decimal('0.00'))
    # What Qi Card took, when it was paid alone; in a list, see its bank_fee.
    bank_fee = models.DecimalField('ما أخذته كي كارد', max_digits=12, decimal_places=2, null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    card_last4 = models.CharField(max_length=4, blank=True)  # destination card
    # Where to send the money. Kept only while the request is open — the admin
    # needs it to pay, and nobody needs it after the decision (the same rule as
    # an installment request's account number). Never returned by the API.
    account_number = models.CharField(max_length=20, blank=True)
    holder_name = models.CharField(max_length=120, blank=True)
    admin_notes = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='reviewed_withdrawals'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    # «قائمة تحويل اليوم» (core/money/transfers.py). In an open list the bank
    # is paying it: its owner cannot cancel it and nobody decides it alone.
    batch = models.ForeignKey(
        'TransferBatch', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='withdrawals', verbose_name='قائمة التحويل',
    )
    # A large one needs two people once finance has two (money/transfers.py).
    first_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='+', verbose_name='الموافقة الأولى',
    )
    first_approved_at = models.DateTimeField(null=True, blank=True)
    # Why it was approved despite the «شحن ثم سحب» warning (money/risk.py).
    risk_note = models.TextField('سبب الموافقة رغم التنبيه', blank=True)

    class Meta:
        verbose_name = 'طلب سحب'
        verbose_name_plural = 'طلبات السحب'

    def __str__(self):
        return f"Withdrawal {self.amount} by {self.user.username} [{self.status}]"

    @property
    def net(self):
        """What is sent, and reaches its owner."""
        return self.amount - self.fee


# =============================================================================
# الوثائق القانونية (سياسة الخصوصية / شروط الاستخدام) + تسجيل موافقة المستخدم
# -----------------------------------------------------------------------------
# كل (نوع + لغة) له سلسلة إصدارات متصاعدة؛ "النسخة الحالية" = أعلى إصدار منشور.
# تُسجَّل موافقة كل مستخدم على إصدار محدّد (بوقت و IP) لأغراض الإثبات القانوني.
# =============================================================================
class LegalDocument(models.Model):
    """وثيقة قانونية منشورة ومُصدَّرة (سياسة خصوصية أو شروط استخدام)."""

    DOC_PRIVACY = 'privacy'
    DOC_TERMS = 'terms'
    DOC_TYPE_CHOICES = [
        (DOC_PRIVACY, 'سياسة الخصوصية'),
        (DOC_TERMS, 'شروط الاستخدام'),
    ]

    LANG_AR = 'ar'
    LANG_EN = 'en'
    LANG_CHOICES = [
        (LANG_AR, 'العربية'),
        (LANG_EN, 'الإنجليزية'),
    ]

    doc_type = models.CharField('النوع', max_length=20, choices=DOC_TYPE_CHOICES)
    language = models.CharField('اللغة', max_length=5, choices=LANG_CHOICES, default=LANG_AR)
    version = models.PositiveIntegerField(
        'الإصدار', default=1,
        help_text='رقم إصدار متصاعد لكل (نوع + لغة). أعلى إصدار منشور هو الحالي.',
    )
    title = models.CharField('العنوان', max_length=200)
    content = models.TextField(
        'المحتوى (HTML)',
        help_text='محتوى الوثيقة بصيغة HTML — يُعرض كما هو في التطبيق والصفحة العلنية.',
    )
    summary = models.CharField(
        'ملخّص التغيير', max_length=300, blank=True,
        help_text='سبب/ملخّص هذا الإصدار يُعرض للمستخدم عند طلب الموافقة (اختياري).',
    )
    effective_at = models.DateTimeField('تاريخ السريان', default=timezone.now)
    is_published = models.BooleanField('منشور', default=True)
    requires_reacceptance = models.BooleanField(
        'يتطلب موافقة جديدة', default=True,
        help_text='إذا كان هذا الإصدار يُلزم المستخدمين الحاليين بإعادة الموافقة.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'وثيقة قانونية'
        verbose_name_plural = 'الوثائق القانونية'
        ordering = ['doc_type', 'language', '-version']
        constraints = [
            models.UniqueConstraint(
                fields=['doc_type', 'language', 'version'],
                name='uniq_legal_doc_type_lang_version',
            ),
        ]

    def __str__(self):
        return f"{self.get_doc_type_display()} [{self.language}] v{self.version}"

    @classmethod
    def current(cls, doc_type, language=LANG_AR):
        """أحدث إصدار منشور لنوع/لغة معيّنين، أو None."""
        return (
            cls.objects.filter(
                doc_type=doc_type, language=language, is_published=True
            )
            .order_by('-version')
            .first()
        )


class LegalAcceptance(models.Model):
    """سجلّ موافقة مستخدم على إصدار محدّد من وثيقة قانونية (دليل إثبات)."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='legal_acceptances',
    )
    # PROTECT: لا يُحذف إصدار سبق أن وافق عليه مستخدمون — يبقى الأثر القانوني.
    document = models.ForeignKey(
        LegalDocument, on_delete=models.PROTECT, related_name='acceptances',
    )
    accepted_at = models.DateTimeField(auto_now_add=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    app_version = models.CharField(max_length=40, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)

    class Meta:
        verbose_name = 'موافقة قانونية'
        verbose_name_plural = 'الموافقات القانونية'
        ordering = ['-accepted_at']
        constraints = [
            models.UniqueConstraint(
                fields=['user', 'document'],
                name='uniq_user_legal_document_acceptance',
            ),
        ]

    def __str__(self):
        return f"{self.user_id} ✓ {self.document}"

class PaymentIntent(models.Model):
    """One attempt to take money from a customer through a payment gateway.

    Provider-agnostic on purpose: `provider` names which gateway handled it and
    the two `provider_*` columns hold whatever references that gateway issued.
    Adding a second gateway adds rows here, not columns.

    `purpose` is what the money is for. Only wallet top-up exists today —
    reservations are already paid out of the wallet balance — but paying for an
    order directly is the obvious next one, so the column exists rather than
    being retrofitted later.

    `applied_at` is the idempotency guard. A successful payment can be reported
    twice (webhook plus the app polling on return), and crediting a wallet twice
    is the worst bug this feature could have. Money moves only in the
    transition to `applied_at IS NOT NULL`, under a row lock.
    """

    STATE_PENDING = 'pending'
    STATE_SUCCEEDED = 'succeeded'
    STATE_FAILED = 'failed'
    STATE_CANCELLED = 'cancelled'
    STATE_CHOICES = [
        (STATE_PENDING, 'بانتظار البوابة'),
        (STATE_SUCCEEDED, 'نجحت'),
        (STATE_FAILED, 'فشلت'),
        (STATE_CANCELLED, 'ألغيت'),
    ]

    PURPOSE_WALLET_TOPUP = 'wallet_topup'
    PURPOSE_CHOICES = [
        (PURPOSE_WALLET_TOPUP, 'شحن المحفظة'),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='payment_intents'
    )
    provider = models.CharField(max_length=32, db_index=True)
    purpose = models.CharField(
        max_length=32, choices=PURPOSE_CHOICES, default=PURPOSE_WALLET_TOPUP
    )

    # What the card is charged. The gateway keeps `fee` of it (fixed when the
    # payment is opened, so a later change of rate never touches it), and the
    # wallet gets the rest.
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    fee = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    currency = models.CharField(max_length=8, default='IQD')
    description = models.CharField(max_length=255, blank=True)

    # Our own id for this payment, sent to the gateway as its order reference
    # and the only thing we trust out of a webhook body.
    reference = models.CharField(max_length=64, unique=True, db_index=True)

    state = models.CharField(
        max_length=16, choices=STATE_CHOICES, default=STATE_PENDING, db_index=True
    )
    provider_payment_id = models.CharField(max_length=128, blank=True, db_index=True)
    provider_token = models.CharField(max_length=255, blank=True)
    checkout_url = models.URLField(max_length=500, blank=True)

    # Last authenticated read from the gateway. Kept for support and disputes;
    # never the basis of a decision on its own.
    last_provider_response = models.JSONField(null=True, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)

    deposit = models.OneToOneField(
        'DepositRequest', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='payment_intent'
    )
    # The gateway took a settled payment back (a chargeback, a void).
    reversed_at = models.DateTimeField(null=True, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'عملية دفع'
        verbose_name_plural = 'عمليات الدفع'
        indexes = [
            models.Index(fields=['user', '-created_at']),
            models.Index(fields=['provider', 'state']),
        ]

    def __str__(self):
        return "Payment %s %s %s via %s [%s]" % (
            self.reference, self.amount, self.currency, self.provider, self.state
        )

    @property
    def is_final(self):
        return self.state in (self.STATE_SUCCEEDED, self.STATE_FAILED,
                              self.STATE_CANCELLED)


# =============================================================================
# التقسيط — تمويل خارجي (كي كارد)
#
# الفرق الجوهري عن PaymentIntent أعلاه: هناك المشتري يدفع مالَه الآن عبر
# بوابة، وهنا **مموّل** يدفع بدلاً عنه ويستقطع من راتبه شهرياً. فالمال الذي
# يصل المنصة ليس مال المشتري بل مال المموّل، وهذا يغيّر إجابة سؤالين:
#
#   من يحمل الكلفة؟  المشتري يحمل نسبة المموّل منه (تُضاف على سعره)، والبائع
#                    يحمل نسبة المموّل من التاجر (تُخصم من حصّته عند التحرير —
#                    انظر wallet_utils.release_reservation_payment).
#   إلى أين يرجع المال عند الإلغاء؟  إلى المموّل، لا إلى محفظة المشتري. محفظته
#                    لم تدفع شيئاً، وإيداع المبلغ فيها يعني أنه قبض ثمن
#                    المنتج نقداً وما زال الراتب يُستقطع. الاستثناء هو ما
#                    استُقطع منه فعلاً ووصل حساب المنصة (collected_amount) —
#                    ذاك مالُه ويعود إليه. انظر wallet_utils.refund_to_buyer.
# =============================================================================


class InstallmentPlan(models.Model):
    """خطة تقسيط واحدة على حجز واحد.

    السطر يُنشأ في حالة `quoted` لحظة فحص الأهلية، لا عند التأكيد: هكذا
    يعبر رقم البطاقة خادمنا **مرّة واحدة** (نداء الفحص) ويُحتفظ منه بآخر
    أربعة أرقام ورمز المموّل فقط، ثم يُؤكّد التطبيق بـ `reference` لا بالرقم.
    انظر services/installments/cards.py — الرقم لا يُخزَّن ولا يُسجَّل في أي
    مكان، فحفظه يُدخل المنصة في نطاق PCI بلا أي مقابل.

    المبالغ كلها مجمَّدة لحظة التأكيد، مثل سعر الحجز وعمولة المنصة: تغيير
    نسبة في الإعدادات غداً لا يجوز أن يمسّ خطّة جارية، والمشتري يوقّع على
    جدول أقساط لا على معادلة.
    """

    # المسار اليدوي (QICARD_MODE=manual، الافتراضي): المشتري يرسل رقم حسابه
    # فيُنشأ السطر `requested`، والإدارة تتحقّق وتفعّل الخطة في منصة كي كارد
    # ثم توافق هنا فيصير `active` — أو ترفض فيصير `rejected`.
    STATE_REQUESTED = 'requested'
    STATE_REJECTED = 'rejected'
    STATE_CANCELLED = 'cancelled'
    # المسار الآلي (QICARD_MODE=api): عرضٌ، ثم «قيد التأكيد» أثناء نداء
    # كي كارد — حالة وسيطة تحجز العرض لطلبٍ واحد فلا يُنشئ طلبان متزامنان
    # خطّتين عند المموّل.
    STATE_QUOTED = 'quoted'
    STATE_CONFIRMING = 'confirming'
    STATE_ACTIVE = 'active'
    STATE_SETTLED = 'settled'
    STATE_REVERSED = 'reversed'
    STATE_FAILED = 'failed'
    STATE_EXPIRED = 'expired'
    STATE_CHOICES = [
        (STATE_REQUESTED, 'طلب — بانتظار مراجعة الإدارة'),
        (STATE_REJECTED, 'رفضته الإدارة'),
        (STATE_CANCELLED, 'أُلغي الطلب'),
        (STATE_QUOTED, 'عرض — بانتظار تأكيد المشتري'),
        (STATE_CONFIRMING, 'قيد التأكيد مع المموّل'),
        (STATE_ACTIVE, 'نشطة — الاستقطاع جارٍ'),
        (STATE_SETTLED, 'مسدّدة بالكامل'),
        (STATE_REVERSED, 'ملغاة ومُرجَعة للمموّل'),
        (STATE_FAILED, 'مرفوضة'),
        (STATE_EXPIRED, 'انتهت صلاحية العرض'),
    ]

    # النموذجان اللذان عرضتهما كي كارد. الكود واحد والفرق حقلٌ واحد:
    #   upfront  المموّل يسدّد للمنصة كامل المبلغ الآن ناقص نسبة التاجر،
    #            ويتابع هو الاستقطاع من المشتري. لا مخاطرة ولا تمويل علينا.
    #   monthly  المموّل يستقطع شهرياً ويودع في حساب المنصة. لا نسبة تاجر،
    #            لكن المنصة هي من يموّل البائع حتى آخر قسط — انظر
    #            QICARD_INSTALLMENTS_README.md للحساب الذي رجّح upfront.
    SETTLEMENT_UPFRONT = 'upfront'
    SETTLEMENT_MONTHLY = 'monthly'
    SETTLEMENT_CHOICES = [
        (SETTLEMENT_UPFRONT, 'تسوية فورية من المموّل'),
        (SETTLEMENT_MONTHLY, 'تحصيل شهري لحساب المنصة'),
    ]

    reservation = models.ForeignKey(
        Reservation, on_delete=models.CASCADE, related_name='installment_plans'
    )
    buyer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='installment_plans'
    )
    provider = models.CharField(max_length=32, db_index=True)
    reference = models.CharField(max_length=64, unique=True, db_index=True)
    state = models.CharField(
        max_length=16, choices=STATE_CHOICES, default=STATE_QUOTED, db_index=True
    )
    settlement_mode = models.CharField(
        max_length=16, choices=SETTLEMENT_CHOICES, default=SETTLEMENT_UPFRONT
    )

    # ما مُوّل فعلاً: ثمن المنتج + أجرة التوصيل، أي ما كان سيُخصم من المحفظة.
    principal = models.DecimalField(max_digits=14, decimal_places=2)
    months = models.PositiveSmallIntegerField(default=10)
    # نسبة المموّل من المشتري — تُضاف على سعره ولا تدخل حساب المنصة أبداً.
    customer_fee_percent = models.DecimalField(max_digits=5, decimal_places=2,
                                               default=Decimal('0.00'))
    customer_fee_amount = models.DecimalField(max_digits=14, decimal_places=2,
                                              default=Decimal('0.00'))
    # ما يدفعه المشتري إجمالاً، وقسطه الشهري. جدول المموّل هو المرجع إن
    # أعاده نداؤه؛ هذه قيم العرض والتدقيق.
    total_payable = models.DecimalField(max_digits=14, decimal_places=2)
    monthly_amount = models.DecimalField(max_digits=14, decimal_places=2)

    # نسبة المموّل من التاجر (upfront فقط)، وما يصل حساب المنصة بعدها.
    merchant_fee_percent = models.DecimalField(max_digits=5, decimal_places=2,
                                               default=Decimal('0.00'))
    merchant_fee_amount = models.DecimalField(max_digits=14, decimal_places=2,
                                              default=Decimal('0.00'))
    # ما يُخصم من حصّة البائع عند التحرير. صفر في كل خطة جديدة: الزبون صار
    # يحمل نسبة المموّل من التاجر (انظر qi_amount)؛ يبقى الحقل لخطط قديمة
    # حُسبت حين كان البائع يحملها.
    seller_fee_amount = models.DecimalField(max_digits=14, decimal_places=2,
                                            default=Decimal('0.00'))
    platform_settlement = models.DecimalField(max_digits=14, decimal_places=2,
                                              default=Decimal('0.00'))

    # المبلغ الذي يُكتب في كي كارد. أكبر من principal لأن الزبون يحمل كل
    # الرسوم: كي كارد تخصم نسبة التاجر منه، فيُرفع بحيث يبقى للمنصة بعد
    # الخصم principal + رسم المنصة بالضبط:
    #     qi_amount = (principal + platform_fee) ÷ (1 − merchant_fee%)
    # ونسبة الزبون تُضاف فوقه (total_payable). صفر في خطط قديمة — هناك كان
    # المبلغ المكتوب هو principal نفسه (انظر amount_at_qi).
    qi_amount = models.DecimalField(max_digits=14, decimal_places=2,
                                    default=Decimal('0.00'))
    # رسم المنصة على البيعة المقسّطة — نسبة من principal يدفعها الزبون ضمن
    # أقساطه، وتُقيَّد لحساب المنصة عند تحرير المبلغ للبائع.
    platform_fee_percent = models.DecimalField(max_digits=5, decimal_places=2,
                                               default=Decimal('0.00'))
    platform_fee_amount = models.DecimalField(max_digits=14, decimal_places=2,
                                              default=Decimal('0.00'))

    # ما استُقطع من المشتري ووصل حساب المنصة فعلاً (مجموع InstallmentCollection).
    # في upfront يبقى صفراً: المموّل سدّد مرّة واحدة ويحصّل لنفسه.
    collected_amount = models.DecimalField(max_digits=14, decimal_places=2,
                                           default=Decimal('0.00'))
    reversed_amount = models.DecimalField(max_digits=14, decimal_places=2,
                                          default=Decimal('0.00'))
    # ما أُعيد من المحصَّل إلى محفظة المشتري. حقل قائم بذاته لأن الاسترداد
    # قد يتجزّأ (نزاع بتسوية جزئية ثم إلغاء): بلا عدّاد، كل استرداد يعيد
    # كامل collected_amount فيُدفع المال مرّتين.
    buyer_refunded_amount = models.DecimalField(max_digits=14, decimal_places=2,
                                                default=Decimal('0.00'))

    # رقم حساب كي كارد كما أرسله المشتري — المسار اليدوي وحده يحفظه، لأن
    # الإدارة تحتاجه لتتحقّق وتفعّل الخطة في منصة كي كارد. يُمحى لحظة
    # القرار (موافقة أو رفض أو إلغاء) ولا يبقى منه إلا آخر أربعة أرقام؛
    # ولا يظهر في أي استجابة API ولا في بريد ولا في لوج.
    account_number = models.CharField(max_length=32, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name='reviewed_installment_plans'
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    admin_notes = models.TextField(blank=True)
    # حين تحقّقت الإدارة من المخزون وحجزت القطع لهذا الطلب (hold_stock).
    # فارغ إن لم تُحجز، أو إن كان الحجز يحمل مخزونه من قبل (stock_held) —
    # فلا يُعاد عند الرفض إلا ما أخذه هذا الطلب.
    stock_held_at = models.DateTimeField(null=True, blank=True, editable=False)

    card_last4 = models.CharField(max_length=4, blank=True)
    card_holder_name = models.CharField(max_length=120, blank=True)
    # رمز المموّل للبطاقة، بديل الرقم في كل نداء لاحق.
    card_token = models.CharField(max_length=255, blank=True)

    # مرجع الخطة عند المموّل: يعود من نداء الإنشاء في المسار الآلي، وتُدخله
    # الإدارة من منصة كي كارد عند الموافقة في المسار اليدوي.
    provider_plan_id = models.CharField(max_length=128, blank=True, db_index=True)
    last_provider_response = models.JSONField(null=True, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)

    # صلاحية العرض. بعدها يُرفض التأكيد ويُعاد الفحص — سعر البطاقة وأهليتها
    # قابلان للتغيّر، وتأكيد عرضٍ من الأمس يبيع للمشتري جدولاً لم يوافق عليه
    # المموّل.
    expires_at = models.DateTimeField()
    # حرس التكرار، كـ PaymentIntent.applied_at: المال يتحرّك مرّة واحدة في
    # الانتقال إلى `applied_at IS NOT NULL` وتحت قفل صفّ.
    applied_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'خطة تقسيط'
        verbose_name_plural = 'خطط التقسيط'
        indexes = [
            models.Index(fields=['buyer', '-created_at']),
            models.Index(fields=['provider', 'state']),
        ]
        constraints = [
            # حجز واحد لا يحمل خطّتين فاعلتين. العروض (quoted) مستثناة:
            # المشتري قد يجرّب بطاقتين قبل أن يؤكّد بواحدة.
            models.UniqueConstraint(
                fields=['reservation'],
                condition=models.Q(state__in=['active', 'settled']),
                name='one_live_installment_plan_per_reservation',
            ),
        ]

    def __str__(self):
        return "Installment %s %s/%s via %s [%s]" % (
            self.reference, self.principal, self.months, self.provider, self.state
        )

    @property
    def is_live(self):
        """الخطّة قائمة: الاستقطاع جارٍ أو تمّ، ولم تُلغَ."""
        return self.state in (self.STATE_ACTIVE, self.STATE_SETTLED)

    @property
    def amount_at_qi(self):
        """ما كُتب في كي كارد — أساس أي إرجاع لها."""
        return self.qi_amount or self.principal

    @property
    def fees_amount(self):
        """كل ما يدفعه الزبون فوق ثمن الطلب: نسبتا كي كارد ورسم المنصة."""
        return max(self.total_payable - self.principal, Decimal('0.00'))

    @property
    def buyer_money_held(self):
        """ما يحمله حساب المنصة من مال المشتري نفسه، بعبارة ثمن الطلب.

        وهو سقف ما يُعاد إلى محفظته عند الإلغاء؛ ما بعده يعود إلى المموّل.
        وقيمته تختلف جوهرياً بين النموذجين:

        upfront  صفر دائماً. كي كارد سدّدت للمنصة مرّة واحدة عند التفعيل، ثم
                 صارت تحصّل الأقساط **لنفسها** — فما استُقطع من المشتري لم
                 يمرّ بحساب المنصة قطّ. وإعادته له من عندها تدفع مالاً لم
                 تقبضه، وتُنقص في الوقت نفسه ما يُلغى عند كي كارد بالقدر
                 نفسه، فيبقى جزء من الخطة قائماً والاستقطاع من راتب المشتري
                 مستمرّاً على طلب أُلغي. الصحيح أن تُلغى الخطة كاملة، وكي
                 كارد هي من يُعيد له ما استقطعته.

        monthly  كي كارد تودع ما تحصّله في حساب المنصة بعد أن تخصم نسبتها من
                 المشتري، فجزءٌ من كل قسط مالُ المشتري فعلاً وفي يد المنصة.

        والتحويل ضروري لا تجميل: `collected_amount` بعبارة **القسط** (يحمل
        نسبة كي كارد ورسم المنصة فوق الثمن)، وهذا الحقل بعبارة **الطلب** —
        وهي عبارة كل مبلغ استرداد في المنصة (`amount_charged`). بلا التحويل
        يُعاد للمشتري رسمٌ لم يصل حساب المنصة أصلاً.
        """
        if self.settlement_mode != self.SETTLEMENT_MONTHLY:
            return Decimal('0.00')
        if self.total_payable <= 0:
            return Decimal('0.00')
        return (self.collected_amount * self.principal / self.total_payable
                ).quantize(Decimal('0.01'))

    @property
    def outstanding(self):
        """ما لم يُطلب إرجاعه بعد من أصل التمويل — سقف أي إرجاع جديد.

        يُطرح كل سطر إرجاع لا المؤكَّد وحده: إرجاعٌ معلّق أو مرفوض ما زال
        مطلوباً من المموّل، وتجاهله يجعل الاسترداد التالي يطلب المبلغ نفسه
        مرّة ثانية فيتجاوز مجموع الطلبات أصل التمويل.
        """
        requested = self.reversals.aggregate(total=models.Sum('amount'))['total']
        return max(self.amount_at_qi - (requested or Decimal('0.00')), Decimal('0.00'))

    @property
    def account_mask(self):
        return '****%s' % self.card_last4 if self.card_last4 else '—'


class InstallmentCollection(models.Model):
    """قسط واحد أبلغ المموّل عن استقطاعه.

    يُقيَّد في النموذجين: في `monthly` هو المال الداخل فعلاً لحساب المنصة،
    وفي `upfront` هو تتبُّع فقط (المال وصل مقدّماً) — لكنه يبقى ضرورياً
    هناك أيضاً، لأنه يحدّد عند الإلغاء كم استُقطع من المشتري حتى الآن، وهو
    القدر الذي يعود إلى محفظته بدل أن يعود إلى المموّل.

    `sequence` مع الخطّة مفتاح فريد: الـ webhook يُعاد إرساله، وقيد القسط
    مرّتين يُضخّم المحصَّل ويُنتج إرجاعاً لمال لم يُقبض.
    """

    plan = models.ForeignKey(
        InstallmentPlan, on_delete=models.CASCADE, related_name='collections'
    )
    sequence = models.PositiveSmallIntegerField(help_text='رقم القسط 1..months')
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    collected_at = models.DateTimeField()
    provider_reference = models.CharField(max_length=128, blank=True)
    raw = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['plan', 'sequence']
        verbose_name = 'قسط محصَّل'
        verbose_name_plural = 'الأقساط المحصَّلة'
        constraints = [
            models.UniqueConstraint(fields=['plan', 'sequence'],
                                    name='one_row_per_installment_sequence'),
        ]

    def __str__(self):
        return "%s #%d %s" % (self.plan.reference, self.sequence, self.amount)


class InstallmentReversal(models.Model):
    """طلب إرجاع تمويل إلى المموّل عند إلغاء حجز مموَّل أو استرداده.

    سطرٌ لا نداءٌ فقط، لأن النداء قد يفشل والمال في منتصف الطريق: الحجز
    أُلغي والبضاعة رجعت، والمموّل ما زال يستقطع من راتب المشتري. حين يفشل
    الإرجاع تبقى الحالة `failed` ويظهر الصفّ في لوحة الإدارة ليُسوّى يدوياً
    مع كي كارد — بدل أن يُبتّ بإيداع المبلغ في محفظة المشتري، فذاك يخلق
    مالاً من لا شيء لو نجح الإرجاع لاحقاً.
    """

    STATE_PENDING = 'pending'
    STATE_CONFIRMED = 'confirmed'
    STATE_FAILED = 'failed'
    STATE_CHOICES = [
        (STATE_PENDING, 'مُرسَل للمموّل / بانتظار التنفيذ'),
        (STATE_CONFIRMED, 'أكّده المموّل'),
        (STATE_FAILED, 'فشل — تسوية يدوية'),
    ]

    plan = models.ForeignKey(
        InstallmentPlan, on_delete=models.CASCADE, related_name='reversals'
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    state = models.CharField(max_length=16, choices=STATE_CHOICES,
                             default=STATE_PENDING, db_index=True)
    reason = models.CharField(max_length=255, blank=True)
    provider_reference = models.CharField(max_length=128, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)
    raw = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'إرجاع تمويل'
        verbose_name_plural = 'إرجاعات التمويل'

    def __str__(self):
        return "Reversal %s %s [%s]" % (self.plan.reference, self.amount, self.state)


class Campaign(models.Model):
    """كتيّب مطبوع له باركود خاص: shorjeh.com/f/<code>.

    النصوص هنا لا في القالب، فتُعدَّل من لوحة الإدارة بعد الطباعة."""
    CUSTOMER, MERCHANT = 'customer', 'merchant'
    AUDIENCE_CHOICES = [(CUSTOMER, 'زبائن'), (MERCHANT, 'بائعون')]

    code = models.SlugField('الرمز', max_length=20, unique=True,
                            help_text='يظهر في الباركود. لا يتغيّر بعد الحفظ.')
    name = models.CharField('الاسم', max_length=80)
    audience = models.CharField('الجمهور', max_length=10, choices=AUDIENCE_CHOICES)
    headline = models.CharField('العنوان', max_length=90)
    lede = models.CharField('الوصف', max_length=220)
    points = models.TextField('النقاط', blank=True, help_text='كل نقطة في سطر.')
    image_name = models.SlugField('الصورة', max_length=20, blank=True,
                                  help_text='من c1 إلى c3 أو من m1 إلى m3.')
    has_book = models.BooleanField('له كتيّب يُقلَّب', default=False)
    printed_copies = models.PositiveIntegerField('النسخ الموزّعة', default=0,
                                                 help_text='لحساب المسح لكل نسخة.')
    is_active = models.BooleanField('مفعّل', default=True)
    created_at = models.DateTimeField('أُنشئ', auto_now_add=True)

    class Meta:
        verbose_name = 'كتيّب تسويقي'
        verbose_name_plural = 'الكتيّبات التسويقية'
        ordering = ['code']

    def __str__(self):
        return f'{self.code} · {self.name}'

    def save(self, *args, **kwargs):
        # الصفحة تبحث بالأحرف الصغيرة، فرمزٌ بحرف كبير لا يُفتح أبداً.
        self.code = self.code.lower()
        super().save(*args, **kwargs)


class CampaignEvent(models.Model):
    """مسحة باركود أو ضغطة تحميل. بلا IP وبلا أيّ شيء يدلّ على شخص."""
    SCAN, CLICK = 'scan', 'click'
    KIND_CHOICES = [(SCAN, 'فتح الصفحة'), (CLICK, 'ضغط التحميل')]
    ANDROID, IOS, OTHER = 'android', 'ios', 'other'
    PLATFORM_CHOICES = [(ANDROID, 'أندرويد'), (IOS, 'آيفون'), (OTHER, 'غيرهما')]
    QR, WEB = 'qr', 'web'
    SOURCE_CHOICES = [(QR, 'باركود'), (WEB, 'كتيّب الويب')]

    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name='events')
    kind = models.CharField(max_length=5, choices=KIND_CHOICES)
    target = models.CharField(max_length=5, blank=True)
    platform = models.CharField(max_length=7, choices=PLATFORM_CHOICES)
    source = models.CharField(max_length=3, choices=SOURCE_CHOICES, default=QR)
    is_new = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'حدث كتيّب'
        verbose_name_plural = 'أحداث الكتيّبات'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['campaign', 'kind', 'created_at'],
                                name='campaign_event_lookup')]


# Monitoring's tables live beside their code (core/monitoring/models.py);
# imported here so Django finds them as models of the core app.
from .monitoring.models import DailyCounter, UserDailyActivity  # noqa: E402,F401
# The same for the admin's «ما ينتظرك» claims (core/inbox/models.py) and the
# staff's notes on a person (core/people/models.py).
from .inbox.models import InboxClaim  # noqa: E402,F401
from .people.models import StaffNote  # noqa: E402,F401
# And the money pages' snapshots, corrections and transfer lists (core/money/models.py).
from .money.models import MoneySnapshot, TransferBatch, TripDue, WalletCorrection, WithdrawalFee  # noqa: E402,F401
