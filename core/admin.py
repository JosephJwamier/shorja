from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, F, Q
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils import timezone
from import_export import resources
from import_export.admin import ExportActionMixin, ImportExportModelAdmin
from unfold.admin import ModelAdmin, TabularInline
from unfold.contrib.import_export.forms import ExportForm, ImportForm, SelectableFieldsExportForm
from unfold.widgets import (
    UnfoldAdminCheckboxSelectMultipleWidget, UnfoldAdminPasswordToggleWidget, UnfoldAdminTextInputWidget,
)

from .models import (
    User, Location, UserStore, Representative,
    Category, Item, ItemImage, ItemLocationHistory, Favorite,
    FixedPriceListing, AuctionListing, Bid, ItemTransfer, StorageFeePayment,
    Reservation, Transaction, Dispute, Report,
    Rating, ProductReview, StoreReview, Chat, Message,
    StoreFollow, StoreCoupon, CouponCollection,
    LiveSession, LiveSessionItem, LiveSessionLike, LiveSessionComment,
    DeliveryCompany, DeliveryOrder, CashSettlement, DeliveryBatch,
    Wallet, Notification, DepositRequest, WithdrawalRequest,
    Reel, ReelLike, ReelComment, ReelView, SavedReel,
    ReelCommentLike, ReelNotInterested, AuctionReminder, AutoBid,
    ItemVariant, PaymentIntent, StoreBadge, DeliveryRate, UserBlock, DisputeReply, DisputeImage,
    InstallmentPlan, InstallmentCollection, InstallmentReversal,
    LiveSessionViewer, LiveSessionBan, LiveSessionModerator, UserCategoryAffinity, ListingView,
    Campaign, CampaignEvent, DeliveryTransfer,
)
from .iraq_governorates import IRAQ_GOVERNORATE_CHOICES
from .password_rules import password_error
from .services.disputes import resolve_dispute, DisputeResolutionError
from .services.withdrawals import (
    approve_withdrawal, first_approve, needs_second_person, reject_withdrawal, WithdrawalReviewError,
)
from .services.moderation import (
    archive_item, archive_reel, lift_store_suspension, reactivate_user, stop_live_session,
    suspend_store, suspend_user,
    resolve_report, ReportResolutionError,
)
from .services.support import SUPPORT_USERNAME
from .notifications import notify_report_reviewed


# =============================================================================
# تصدير التقارير (Phase 7) — resources referenced by the ExportActionMixin
# on UserAdmin/ReservationAdmin/TransactionAdmin/DisputeAdmin below. Kept
# read-only exports only (no ImportMixin) — nobody should be able to
# bulk-overwrite users/reservations/transactions/disputes via CSV upload.
# =============================================================================

class UserExportResource(resources.ModelResource):
    class Meta:
        model = User
        fields = (
            'id', 'username', 'email', 'phone', 'is_active', 'is_staff',
            'identity_verified', 'phone_verified', 'email_verified',
            'trust_score', 'total_sales', 'total_purchases',
            'date_joined', 'created_at',
        )
        export_order = fields


class ReservationExportResource(resources.ModelResource):
    class Meta:
        model = Reservation
        fields = ('id', 'item', 'buyer', 'quantity', 'total_price', 'status',
                   'reserved_at', 'completed_at', 'warranty_days')
        export_order = fields

    def dehydrate_item(self, obj):
        return obj.item.title

    def dehydrate_buyer(self, obj):
        return obj.buyer.username


class TransactionExportResource(resources.ModelResource):
    class Meta:
        model = Transaction
        fields = ('id', 'user', 'transaction_type', 'amount', 'status', 'created_at', 'completed_at')
        export_order = fields

    def dehydrate_user(self, obj):
        return obj.user.username


class DisputeExportResource(resources.ModelResource):
    class Meta:
        model = Dispute
        fields = ('id', 'title', 'item', 'complainant', 'defendant', 'status',
                   'resolution_action', 'created_at', 'resolved_at')
        export_order = fields

    def dehydrate_item(self, obj):
        return obj.item.title

    def dehydrate_complainant(self, obj):
        return obj.complainant.username

    def dehydrate_defendant(self, obj):
        return obj.defendant.username


# =============================================================================
# المستخدمون والمتاجر
# =============================================================================

# Not auto-registered by Django since this is a custom AUTH_USER_MODEL —
# needed so an admin can create a plain login (e.g. a delivery company's
# account) from the admin without going through the public registration
# flow. Combines Django's own field layout (password change, permissions
# widgets) with the unfold theme.
@admin.register(User)
class UserAdmin(DjangoUserAdmin, ExportActionMixin, ModelAdmin):
    """
    DjangoUserAdmin's stock fieldsets/list_display only know about the
    built-in auth fields — trust_score, identity_verified, admin_notes etc.
    were invisible in the admin until extended here. Suspending a user
    (is_active=False) with a reason goes through suspend_users_action below
    rather than the plain checkbox, so the reason always gets recorded.
    """
    fieldsets = DjangoUserAdmin.fieldsets + (
        ('الثقة والتحقق', {'fields': (
            'phone', 'phone_verified', 'email_verified', 'identity_verified', 'topups_withdrawable',
            'trust_score', 'total_sales', 'total_purchases', 'admin_notes',
        )}),
        ('الملف الشخصي', {'fields': ('gender', 'date_of_birth')}),
    )
    readonly_fields = DjangoUserAdmin.readonly_fields + ('trust_score', 'total_sales', 'total_purchases')
    list_display = DjangoUserAdmin.list_display + ('is_active', 'identity_verified', 'full_page')
    list_filter = DjangoUserAdmin.list_filter + ('identity_verified', 'phone_verified', 'gender')

    @admin.display(description='الصفحة الكاملة')
    def full_page(self, obj):
        """Wallet, orders, disputes, notes and actions on one screen (core/people)."""
        return format_html('<a href="{}">افتح ←</a>', reverse('admin-person', args=[obj.pk]))
    actions = [
        'verify_identity_action', 'reactivate_users_action', 'suspend_users_action',
        'send_notification_action',
    ]
    resource_classes = [UserExportResource]
    export_form_class = SelectableFieldsExportForm

    # change_user is given to support so they can suspend and verify. Django's
    # own page goes with it: the superuser box, the groups, the password, and
    # here the phone a reset code goes to. Those are the owner's alone, and so
    # is every account that can sign in to this panel.
    OWNER_ONLY = (
        'username', 'password', 'email', 'phone', 'phone_verified', 'email_verified',
        'is_active', 'is_staff', 'is_superuser', 'groups', 'user_permissions',
        'topups_withdrawable', 'last_login', 'date_joined',
    )

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return fields if request.user.is_superuser else tuple(fields) + self.OWNER_ONLY

    def has_change_permission(self, request, obj=None):
        if obj is not None and (obj.is_staff or obj.is_superuser) and not request.user.is_superuser:
            return False
        return super().has_change_permission(request, obj)

    def has_add_permission(self, request):
        return request.user.is_superuser and super().has_add_permission(request)

    def user_change_password(self, request, id, form_url=''):
        if not request.user.is_superuser:
            raise PermissionDenied
        return super().user_change_password(request, id, form_url)

    def _reachable(self, request, queryset):
        """Of the selected, those this admin may act on."""
        return queryset if request.user.is_superuser else queryset.filter(
            is_staff=False, is_superuser=False)

    @admin.action(description='توثيق الهوية للمحددين', permissions=['change'])
    def verify_identity_action(self, request, queryset):
        queryset = self._reachable(request, queryset)
        count = 0
        for user in queryset.filter(identity_verified=False):
            user.identity_verified = True
            user.save(update_fields=['identity_verified'])
            count += 1
        self.message_user(request, f'تم توثيق هوية {count} مستخدم.', level=messages.SUCCESS)

    @admin.action(description='إعادة تفعيل الحسابات المحددة', permissions=['change'])
    def reactivate_users_action(self, request, queryset):
        queryset = self._reachable(request, queryset)
        count = 0
        for user in queryset.filter(is_active=False):
            reactivate_user(user, actor=request.user)
            count += 1
        self.message_user(request, f'أُعيد تفعيل {count} حساب.', level=messages.SUCCESS)

    @admin.action(description='تعليق الحسابات المحددة (بسبب)', permissions=['change'])
    def suspend_users_action(self, request, queryset):
        if 'apply' in request.POST:
            ids = request.POST.getlist(ACTION_CHECKBOX_NAME)
            selected = self._reachable(request, User.objects.filter(pk__in=ids))
            reason = request.POST.get('reason', '').strip()

            if not reason:
                self.message_user(request, 'سبب التعليق إلزامي.', level=messages.ERROR)
                return TemplateResponse(request, 'admin/core/user/suspend_confirmation.html', dict(
                    self.admin_site.each_context(request), title='تعليق الحسابات المحددة',
                    queryset=selected, opts=self.model._meta, action_checkbox_name=ACTION_CHECKBOX_NAME,
                ))

            count = 0
            for user in selected:
                if user.pk == request.user.pk:
                    continue  # never let an admin lock themselves out by accident
                suspend_user(user, reason=reason, actor=request.user)
                count += 1
            self.message_user(request, f'تم تعليق {count} حساب.', level=messages.SUCCESS)
            return None

        context = dict(
            self.admin_site.each_context(request),
            title='تعليق الحسابات المحددة',
            queryset=queryset,
            opts=self.model._meta,
            action_checkbox_name=ACTION_CHECKBOX_NAME,
        )
        return TemplateResponse(request, 'admin/core/user/suspend_confirmation.html', context)

    @admin.action(description='إرسال إشعار للمستخدمين المحددين', permissions=['change'])
    def send_notification_action(self, request, queryset):
        if 'apply' in request.POST:
            ids = request.POST.getlist(ACTION_CHECKBOX_NAME)
            selected = User.objects.filter(pk__in=ids)
            title = request.POST.get('notif_title', '').strip()
            body = request.POST.get('notif_body', '').strip()

            if not title or not body:
                self.message_user(request, 'العنوان والنص إلزاميان.', level=messages.ERROR)
                return TemplateResponse(request, 'admin/core/user/send_notification.html', dict(
                    self.admin_site.each_context(request), title='إرسال إشعار للمستخدمين المحددين',
                    queryset=selected, opts=self.model._meta, action_checkbox_name=ACTION_CHECKBOX_NAME,
                ))

            from .notifications import notify_push

            count = 0
            for user in selected:
                notify_push(user, title, body, data={'type': 'general'})
                count += 1
            self.message_user(request, f'تم إرسال الإشعار إلى {count} مستخدم.', level=messages.SUCCESS)
            return None

        context = dict(
            self.admin_site.each_context(request),
            title='إرسال إشعار للمستخدمين المحددين',
            queryset=queryset,
            opts=self.model._meta,
            action_checkbox_name=ACTION_CHECKBOX_NAME,
        )
        return TemplateResponse(request, 'admin/core/user/send_notification.html', context)


@admin.register(Location)
class LocationAdmin(ModelAdmin):
    list_display = ('name', 'user', 'location_type', 'city', 'state', 'is_primary', 'is_active')
    list_filter = ('location_type', 'state', 'is_active')
    search_fields = ('name', 'city', 'contact_person', 'contact_phone', 'user__username')
    raw_id_fields = ('user',)
    list_select_related = ('user',)


class StoreBadgeInline(TabularInline):
    """Granted badges, history included (revoked rows stay for the audit
    trail). Grant/revoke through the store actions so caps are enforced;
    this inline is for reading and for fixing a note."""
    model = StoreBadge
    extra = 0
    fields = ('kind', 'granted_by', 'granted_at', 'revoked_at', 'revoked_by', 'note')
    readonly_fields = ('kind', 'granted_by', 'granted_at', 'revoked_at', 'revoked_by')
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(UserStore)
class UserStoreAdmin(ModelAdmin):
    list_display = ('name', 'user', 'is_active', 'suspended_by_admin', 'rating', 'level_badge', 'badges_display',
                    'phone_number', 'created_at', 'full_page')

    @admin.display(description='الصفحة الكاملة')
    def full_page(self, obj):
        """Badges with their meaning, products, trust and late orders (core/people)."""
        return format_html('<a href="{}">افتح ←</a>', reverse('admin-store', args=[obj.pk]))
    list_filter = ('is_active', 'suspended_by_admin', 'level', 'badges__kind')
    search_fields = ('name', 'user__username', 'phone_number', 'whatsapp_number')
    raw_id_fields = ('user', 'default_location')
    list_select_related = ('user',)
    readonly_fields = ('level', 'level_updated_at')
    inlines = [StoreBadgeInline]
    actions = [
        'deactivate_stores_action', 'activate_stores_action',
        'grant_wholesale', 'grant_founder', 'grant_pioneer', 'grant_certified',
        'revoke_wholesale', 'revoke_founder', 'revoke_pioneer', 'revoke_certified',
        'recompute_levels_now', 'grant_reward_coupon',
    ]

    @admin.display(description='المستوى', ordering='level')
    def level_badge(self, obj):
        colors = {'bronze': '#A8652A', 'silver': '#7C858C', 'gold': '#D1A626', 'diamond': '#4E6073'}
        if not obj.level:
            return '—'
        return format_html('<span style="color:{};font-weight:700">{}</span>',
                           colors.get(obj.level, '#333'), obj.get_level_display())

    @admin.display(description='الشارات')
    def badges_display(self, obj):
        names = dict(StoreBadge.KIND_CHOICES)
        kinds = [k for k in obj.badge_kinds() if k in names]
        return '، '.join(names[k] for k in kinds) or '—'

    # -- granting (caps enforced in services.store_badges) -----------------
    def _grant(self, request, queryset, kind):
        from .services.store_badges import BadgeError, grant_badge
        done, failed = 0, []
        for store in queryset:
            try:
                before = store.badges.filter(kind=kind, revoked_at__isnull=True).exists()
                grant_badge(store, kind, by=request.user, note='مُنحت من لوحة الإدارة')
                done += 0 if before else 1
            except BadgeError as exc:
                failed.append('%s: %s' % (store.name, exc))
        label = dict(StoreBadge.KIND_CHOICES)[kind]
        if done:
            self.message_user(request, 'مُنحت شارة «%s» لـ%d متجر.' % (label, done), level=messages.SUCCESS)
        for line in failed:
            self.message_user(request, line, level=messages.ERROR)

    def _revoke(self, request, queryset, kind):
        from .services.store_badges import revoke_badge
        count = sum(1 for st in queryset if revoke_badge(st, kind, by=request.user, note='سُحبت من لوحة الإدارة'))
        self.message_user(request, 'سُحبت الشارة من %d متجر.' % count, level=messages.SUCCESS)

    def has_wholesale_permission(self, request):
        """A wholesale store is paid the moment a deal closes instead of
        after the warranty, so turning one on (or off) is a money decision,
        and money decisions belong to whoever approves withdrawals: finance
        and the superuser. Content staff keep the other badges."""
        return request.user.has_perm('core.change_withdrawalrequest')

    @admin.action(description='تحويل إلى «متجر جملة» (يصله ثمن الجملة فوراً)', permissions=['wholesale'])
    def grant_wholesale(self, request, queryset):
        self._grant(request, queryset, StoreBadge.KIND_WHOLESALE)

    @admin.action(description='إلغاء «متجر جملة»', permissions=['wholesale'])
    def revoke_wholesale(self, request, queryset):
        self._revoke(request, queryset, StoreBadge.KIND_WHOLESALE)

    @admin.action(description='منح شارة «مؤسِّس» (الخمسون الأوائل)', permissions=['change'])
    def grant_founder(self, request, queryset):
        self._grant(request, queryset, StoreBadge.KIND_FOUNDER)

    @admin.action(description='منح شارة «رائد» (51–250)', permissions=['change'])
    def grant_pioneer(self, request, queryset):
        self._grant(request, queryset, StoreBadge.KIND_PIONEER)

    @admin.action(description='منح شارة «بائع معتمد» (خرّيج المدرسة)', permissions=['change'])
    def grant_certified(self, request, queryset):
        self._grant(request, queryset, StoreBadge.KIND_CERTIFIED)

    @admin.action(description='سحب شارة «مؤسِّس»', permissions=['change'])
    def revoke_founder(self, request, queryset):
        self._revoke(request, queryset, StoreBadge.KIND_FOUNDER)

    @admin.action(description='سحب شارة «رائد»', permissions=['change'])
    def revoke_pioneer(self, request, queryset):
        self._revoke(request, queryset, StoreBadge.KIND_PIONEER)

    @admin.action(description='سحب شارة «بائع معتمد»', permissions=['change'])
    def revoke_certified(self, request, queryset):
        self._revoke(request, queryset, StoreBadge.KIND_CERTIFIED)

    @admin.action(description='إعادة حساب المستوى الآن', permissions=['change'])
    def recompute_levels_now(self, request, queryset):
        from .services.store_badges import recompute_level, sync_verified_badge
        changed = 0
        for store in queryset.select_related('user'):
            old, new = recompute_level(store)
            sync_verified_badge(store)
            changed += old != new
        self.message_user(request, 'أُعيد الحساب؛ تغيّر مستوى %d متجر.' % changed, level=messages.SUCCESS)

    @admin.action(description='منح كوبون مكافأة لزبائن المتاجر المحددة', permissions=['wholesale'])
    def grant_reward_coupon(self, request, queryset):
        """Creates a coupon on the store's behalf so its customers can collect
        it: the platform's thank-you to a badged store, and the platform pays
        its discount (platform_funded). Spending the platform's money is
        finance's call, like the wholesale badge (has_wholesale_permission)."""
        from .services.coupons import platform_coupon_problem
        from .services.store_badges import REWARD_COUPON, grant_reward_coupon
        # The same line as any coupon the platform pays (StoreCouponAdmin):
        # above the manager's limit, the manager grants it.
        problem = platform_coupon_problem(
            amount=REWARD_COUPON['amount'], max_uses=REWARD_COUPON['max_uses'],
            expires_at=timezone.now() + timedelta(days=REWARD_COUPON['days']),
            finance=True, superuser=request.user.is_superuser)
        if problem:
            self.message_user(request, problem, level=messages.ERROR)
            return
        made = sum(1 for st in queryset if grant_reward_coupon(st, by=request.user))
        self.message_user(request, 'أُنشئ %d كوبون مكافأة (5,000 IQD، حد أدنى 50,000، 30 يوماً).' % made,
                          level=messages.SUCCESS)

    @admin.action(description='تعطيل المتاجر المحددة', permissions=['change'])
    def deactivate_stores_action(self, request, queryset):
        count = 0
        for store in queryset.filter(is_active=True):
            suspend_store(store)  # its stream on air ends; the owner cannot reopen it
            count += 1
        self.message_user(request, f'تم تعطيل {count} متجر.', level=messages.SUCCESS)

    @admin.action(description='تفعيل المتاجر المحددة', permissions=['change'])
    def activate_stores_action(self, request, queryset):
        count = 0
        for store in queryset.filter(Q(is_active=False) | Q(suspended_by_admin=True)):
            lift_store_suspension(store)
            count += 1
        self.message_user(request, f'تم تفعيل {count} متجر.', level=messages.SUCCESS)


@admin.register(StoreFollow)
class StoreFollowAdmin(ModelAdmin):
    list_display = ('follower', 'store', 'created_at')
    search_fields = ('follower__username', 'store__name')
    raw_id_fields = ('follower', 'store')
    list_select_related = ('follower', 'store', 'store__user')


@admin.register(Representative)
class RepresentativeAdmin(ModelAdmin):
    list_display = ('item', 'owner', 'representative', 'status', 'commission_percentage', 'created_at')
    list_filter = ('status',)
    search_fields = ('item__title', 'owner__username', 'representative__username')
    raw_id_fields = ('item', 'owner', 'representative')
    list_select_related = ('item', 'item__owner', 'owner', 'representative')


# =============================================================================
# المنتجات والتصنيفات
# =============================================================================

@admin.register(Category)
class CategoryAdmin(ModelAdmin):
    list_display = ('thumbnail', 'name_ar', 'name', 'parent', 'audience', 'commission_percent',
                    'effective_commission', 'order', 'is_active')
    list_display_links = ('name_ar', 'name')
    # الجمهور يُحرَّر من القائمة: وسم التصنيفات الرجالية والنسائية عمل دفعة
    # واحدة، وفتح كل تصنيف لتغيير حقل واحد يجعله لا يُنجز.
    list_editable = ('audience', 'commission_percent', 'order', 'is_active')

    @admin.display(description='العمولة الفعلية %')
    def effective_commission(self, obj):
        # What a sale in this category is actually charged today — the row's
        # own rate, an ancestor's, or the platform default.
        return obj.effective_commission_percent()
    list_filter = ('is_active', 'audience')
    search_fields = ('name', 'name_ar', 'slug')
    autocomplete_fields = ('parent',)
    prepopulated_fields = {'slug': ('name',)}

    @admin.display(description='الصورة')
    def thumbnail(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="height:32px;width:32px;object-fit:cover;'
                'border-radius:6px;" />',
                obj.image.url,
            )
        return '—'


class ItemImageInline(TabularInline):
    model = ItemImage
    extra = 0
    fields = ('preview', 'image', 'order')
    readonly_fields = ('preview',)

    @admin.display(description='معاينة')
    def preview(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="height:48px;width:48px;object-fit:cover;'
                'border-radius:6px;" />',
                obj.image.url,
            )
        return '—'


class ItemVariantInline(TabularInline):
    """Stock is edited here, per combination — Item.quantity is a derived
    total and is read-only on the parent form for that reason."""
    model = ItemVariant
    extra = 0
    fields = ('attributes', 'sku', 'quantity', 'price', 'cost_price', 'is_active')


@admin.register(Item)
class ItemAdmin(ModelAdmin):
    list_display = ('title', 'owner', 'category', 'audience', 'status', 'condition', 'quantity', 'warranty_days', 'sold_count', 'rating', 'created_at')
    list_filter = ('status', 'condition', 'audience', 'category', 'is_daily_deal', 'ships_from_abroad')
    search_fields = ('title', 'name_ar', 'owner__username')
    raw_id_fields = ('owner', 'current_holder', 'current_location', 'category',
                     'abroad_receiving_location')
    list_select_related = ('owner', 'category')
    inlines = [ItemVariantInline, ItemImageInline]
    readonly_fields = ('quantity',)
    date_hierarchy = 'created_at'
    actions = ['archive_selected_items']

    def save_related(self, request, form, formsets, change):
        # Inline variant edits change the total; recompute after they land.
        super().save_related(request, form, formsets, change)
        form.instance.sync_stock_from_variants()

    @admin.action(description='أرشفة/إخفاء المنتجات المحددة (بسبب)', permissions=['change'])
    def archive_selected_items(self, request, queryset):
        if 'apply' in request.POST:
            ids = request.POST.getlist(ACTION_CHECKBOX_NAME)
            selected = Item.objects.filter(pk__in=ids)
            reason = request.POST.get('reason', '').strip()

            if not reason:
                self.message_user(request, 'سبب الأرشفة إلزامي.', level=messages.ERROR)
                return TemplateResponse(request, 'admin/core/item/archive_confirmation.html', dict(
                    self.admin_site.each_context(request), title='أرشفة المنتجات المحددة',
                    queryset=selected, opts=self.model._meta, action_checkbox_name=ACTION_CHECKBOX_NAME,
                ))

            count = 0
            for item in selected.exclude(status='archived'):
                archive_item(item, reason=reason, actor=request.user)
                count += 1
            self.message_user(request, f'تمت أرشفة {count} منتج.', level=messages.SUCCESS)
            return None

        context = dict(
            self.admin_site.each_context(request),
            title='أرشفة المنتجات المحددة',
            queryset=queryset,
            opts=self.model._meta,
            action_checkbox_name=ACTION_CHECKBOX_NAME,
        )
        return TemplateResponse(request, 'admin/core/item/archive_confirmation.html', context)

    def has_delete_permission(self, request, obj=None):
        # Item is CASCADE-referenced by Reservation, ItemTransfer, Dispute,
        # DeliveryOrder (via Reservation), ProductReview, Chat, etc. — a hard
        # delete from here would silently wipe that history. Use
        # "أرشفة المنتجات المحددة" above instead (same status='archived' path
        # the app's own delete button uses via archive_item()).
        return False


@admin.register(ItemLocationHistory)
class ItemLocationHistoryAdmin(ModelAdmin):
    """Auto-created by Item.update_location() — a history log, not something
    an admin should hand-author, so this stays view-only."""
    list_display = ('item', 'location', 'moved_by', 'moved_at')
    list_filter = ('moved_at',)
    search_fields = ('item__title',)
    raw_id_fields = ('item', 'location', 'moved_by')
    list_select_related = ('item', 'item__owner', 'location', 'moved_by')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Favorite)
class FavoriteAdmin(ModelAdmin):
    list_display = ('user', 'item', 'created_at')
    search_fields = ('user__username', 'item__title')
    raw_id_fields = ('user', 'item')
    list_select_related = ('user', 'item')

    def has_change_permission(self, request, obj=None):
        return False


# =============================================================================
# البيع والمزادات
# =============================================================================

@admin.register(FixedPriceListing)
class FixedPriceListingAdmin(ModelAdmin):
    list_display = ('item', 'price', 'original_price', 'deposit_percentage', 'deposit_amount', 'is_active', 'created_at')
    list_filter = ('is_active',)
    search_fields = ('item__title',)
    raw_id_fields = ('item',)
    list_select_related = ('item', 'item__owner')


class BidInline(TabularInline):
    model = Bid
    extra = 0
    fields = ('bidder', 'amount', 'deposit_paid', 'deposit_refunded', 'is_winning', 'created_at')
    readonly_fields = fields
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(AuctionListing)
class AuctionListingAdmin(ModelAdmin):
    list_display = ('item', 'status', 'starting_price', 'current_price', 'minimum_increment', 'start_time', 'end_time', 'winner')
    list_filter = ('status',)
    search_fields = ('item__title',)
    raw_id_fields = ('item', 'winner')
    list_select_related = ('item', 'item__owner', 'winner')
    inlines = [BidInline]

    def get_readonly_fields(self, request, obj=None):
        # Who won and at what price is decided by the bids.
        return () if request.user.is_superuser else (
            'item', 'winner', 'current_price', 'bid_deposit', 'starting_price', 'minimum_increment')


@admin.register(ItemTransfer)
class ItemTransferAdmin(ModelAdmin):
    list_display = ('item', 'from_user', 'to_user', 'status', 'quantity', 'wholesale_price_per_unit',
                    'held_display', 'refund_requested_at', 'handover_claimed_at', 'initiated_at')
    list_filter = ('status', 'escrow', ('refund_requested_at', admin.EmptyFieldListFilter),
                   'storage_fee_type')
    search_fields = ('item__title', 'from_user__username', 'to_user__username')
    raw_id_fields = ('item', 'from_user', 'to_user', 'resulting_item')
    list_select_related = ('item', 'item__owner', 'from_user', 'to_user')
    # An executed agreement is money: who, how many, at what price. Moved by
    # services/wholesale.py only, whoever is looking.
    EDITABLE = ('notes', 'rejection_reason')
    actions = ['pay_the_seller', 'refund_the_reseller']

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields if f.name not in self.EDITABLE]

    def has_add_permission(self, request):
        return False

    def has_settle_permission(self, request):
        """Deciding who gets held money is the finance team's, as a withdrawal is."""
        return request.user.has_perm('core.change_withdrawalrequest')

    @admin.display(description='المحجوز')
    def held_display(self, obj):
        return '%s (%d)' % ('{:,}'.format(int(obj.held_amount)), obj.held_quantity) if obj.held_quantity else '—'

    def _decide(self, request, queryset, decide, done):
        from .services.wholesale import WholesaleError
        for transfer in queryset:
            try:
                decide(transfer)
                self.message_user(request, '%s — %s' % (done, transfer), level=messages.SUCCESS)
            except WholesaleError as exc:
                self.message_user(request, '%s: %s' % (transfer, exc), level=messages.ERROR)

    @admin.action(description='تحرير المحجوز للبائع (سلّم البضاعة)', permissions=['settle'])
    def pay_the_seller(self, request, queryset):
        from .services.wholesale import confirm_received
        self._decide(request, queryset, confirm_received, 'حُرِّر المحجوز للبائع')

    @admin.action(description='ردّ المحجوز للمشتري (لم تُسلَّم البضاعة)', permissions=['settle'])
    def refund_the_reseller(self, request, queryset):
        from .services.wholesale import refund_rest
        self._decide(request, queryset, refund_rest, 'رُدّ المحجوز للمشتري')


@admin.register(StorageFeePayment)
class StorageFeePaymentAdmin(ModelAdmin):
    list_display = ('transfer', 'amount', 'period_start', 'period_end', 'due_date', 'status', 'paid_at')
    list_filter = ('status',)
    search_fields = ('transfer__item__title',)
    raw_id_fields = ('transfer',)
    list_select_related = ('transfer', 'transfer__item', 'transfer__from_user', 'transfer__to_user')


# =============================================================================
# الحجوزات والمعاملات
# =============================================================================

@admin.register(Reservation)
class ReservationAdmin(ExportActionMixin, ModelAdmin):
    list_display = ('id', 'item', 'buyer', 'quantity', 'total_price', 'status', 'is_deposit_only', 'warranty_days', 'reserved_at', 'expires_at')
    # ships_from_abroad: شاشة المراقبة تربط «طلبات من الخارج تجاوزت موعدها» به.
    list_filter = ('status', 'is_deposit_only', 'ships_from_abroad')
    search_fields = ('item__title', 'buyer__username', 'abroad_tracking_number')
    # حقول الشحن من الخارج editable=False (لكل منها إجراء محروس في التطبيق)،
    # فتُعرض هنا للقراءة: في النزاع يحتاج الموظف رقم التتبع وتاريخ موافقة
    # المشتري على المدة.
    readonly_fields = (
        'ships_from_abroad', 'origin_country', 'abroad_min_days', 'abroad_max_days',
        'abroad_terms_accepted_at', 'abroad_due_at', 'abroad_shipped_at',
        'abroad_tracking_number', 'abroad_carrier', 'abroad_arrived_at', 'abroad_notices',
    )
    raw_id_fields = (
        'item', 'buyer', 'representative', 'representative_assignment',
        'related_transfer', 'delivery_location', 'applied_coupon',
        'applied_offer', 'live_session', 'live_session_item', 'auction',
    )
    date_hierarchy = 'reserved_at'
    list_select_related = ('item', 'item__owner', 'buyer')
    resource_classes = [ReservationExportResource]
    export_form_class = SelectableFieldsExportForm

    def has_delete_permission(self, request, obj=None):
        # Reservation is CASCADE-referenced by Dispute and DeliveryOrder — a
        # hard delete from here would silently wipe that history. Cancel it
        # instead (status='cancelled'), same as ReservationViewSet.cancel.
        return False


@admin.register(Transaction)
class TransactionAdmin(ExportActionMixin, ModelAdmin):
    list_display = ('id', 'user', 'transaction_type', 'amount', 'status', 'created_at', 'completed_at')
    list_filter = ('transaction_type', 'status')
    search_fields = ('user__username',)
    raw_id_fields = ('user', 'item', 'reservation', 'auction', 'transfer')
    date_hierarchy = 'created_at'
    list_select_related = ('user',)
    resource_classes = [TransactionExportResource]
    export_form_class = SelectableFieldsExportForm

    # The record of what moved. Editing a row moves nothing, and hides what did.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# =============================================================================
# مركز حل النزاعات
# =============================================================================

_DISPUTE_BADGE_COLORS = {
    'open': ('#AC3A31', '#AC3A3120'),
    'investigating': ('#9C6216', '#9C621620'),
    'resolved': ('#2E7D57', '#2E7D5720'),
    'closed': ('#6B7280', '#6B728020'),
}


@admin.register(Dispute)
class DisputeAdmin(ExportActionMixin, ModelAdmin):
    """
    Resolution (Dispute.RESOLUTION_CHOICES) only
    happens through resolve_view below, which calls the same
    resolve_dispute() service the DRF API uses — status/resolution/
    resolution_action stay read-only here so a plain field edit can never
    move money without going through that guarded path. admin_notes is
    safe to jot down directly.
    """
    list_display = ('id', 'title', 'item', 'complainant', 'defendant', 'status_badge', 'sla_badge', 'created_at', 'resolve_link')
    list_filter = ('status', 'reason', 'created_at')
    search_fields = ('title', 'item__title', 'complainant__username', 'defendant__username')
    raw_id_fields = ('item', 'reservation', 'complainant', 'defendant')
    list_select_related = ('item', 'item__owner', 'complainant', 'defendant')
    resource_classes = [DisputeExportResource]
    export_form_class = SelectableFieldsExportForm
    readonly_fields = (
        'item', 'reservation', 'complainant', 'defendant', 'title', 'description',
        'reason', 'status', 'resolution', 'resolution_action', 'goods_back', 'refund_amount',
        'outbound_payer', 'return_payer',
        'created_at', 'resolved_at',
    )

    def has_add_permission(self, request):
        return False

    @admin.display(description='الحالة')
    def status_badge(self, obj):
        color, bg = _DISPUTE_BADGE_COLORS.get(obj.status, ('#6B7280', '#6B728020'))
        return format_html(
            '<span style="background:{};color:{};padding:2px 10px;border-radius:999px;'
            'font-size:12px;font-weight:600;white-space:nowrap;">{}</span>',
            bg, color, obj.get_status_display(),
        )

    @admin.display(description='مهلة الاستجابة')
    def sla_badge(self, obj):
        if obj.status not in ('open', 'investigating'):
            return '—'
        age_days = (timezone.now() - obj.created_at).days
        if age_days >= 2:
            color, bg, label = '#AC3A31', '#AC3A3120', f'متأخر — {age_days} يوم'
        elif age_days >= 1:
            color, bg, label = '#9C6216', '#9C621620', 'منذ يوم'
        else:
            color, bg, label = '#2E7D57', '#2E7D5720', 'اليوم'
        return format_html(
            '<span style="background:{};color:{};padding:2px 10px;border-radius:999px;'
            'font-size:12px;font-weight:600;white-space:nowrap;">{}</span>',
            bg, color, label,
        )

    @admin.display(description='')
    def resolve_link(self, obj):
        if obj.status in ('resolved', 'closed'):
            return '—'
        url = reverse('admin:core_dispute_resolve', args=[obj.pk])
        return format_html('<a class="button" href="{}">حسم النزاع</a>', url)

    def get_urls(self):
        custom = [
            path('<int:pk>/resolve/', self.admin_site.admin_view(self.resolve_view), name='core_dispute_resolve'),
        ]
        return custom + super().get_urls()

    def resolve_view(self, request, pk):
        dispute = get_object_or_404(Dispute, pk=pk)
        if not self.has_change_permission(request, dispute):
            raise PermissionDenied

        reservation = dispute.reservation
        chat = Chat.objects.filter(item=dispute.item).filter(
            Q(buyer=dispute.complainant, seller=dispute.defendant) |
            Q(buyer=dispute.defendant, seller=dispute.complainant)
        ).first()
        chat_messages = chat.messages.select_related('sender').order_by('created_at') if chat else Message.objects.none()

        if request.method == 'POST' and dispute.status not in ('resolved', 'closed'):
            resolution_action = request.POST.get('resolution_action')
            resolution_text = request.POST.get('resolution', '')
            admin_notes = request.POST.get('admin_notes', '')
            partial_raw = request.POST.get('partial_refund_amount')
            try:
                partial_refund_amount = Decimal(partial_raw) if partial_raw else None
            except InvalidOperation:
                messages.error(request, 'مبلغ الاسترداد الجزئي غير صالح')
                partial_refund_amount = None
            else:
                try:
                    resolve_dispute(
                        dispute,
                        resolution_action=resolution_action,
                        resolution=resolution_text,
                        admin_notes=admin_notes,
                        partial_refund_amount=partial_refund_amount,
                        goods_back=request.POST.get('goods_back') == 'yes',
                        outbound_payer=request.POST.get('outbound_payer', ''),
                        return_payer=request.POST.get('return_payer', ''),
                        cash_taken={'yes': True, 'no': False}.get(request.POST.get('cash_taken')),
                    )
                    messages.success(
                        request,
                        f'تم حسم النزاع #{dispute.id}: '
                        f'{dict(Dispute.RESOLUTION_CHOICES).get(resolution_action, resolution_action)}'
                    )
                    return redirect('admin:core_dispute_changelist')
                except DisputeResolutionError as e:
                    messages.error(request, str(e))
                except ValueError as e:
                    messages.error(request, f'تعذّر تنفيذ التحويل المالي لهذا القرار: {e}')

        # What sending the goods back would cost in trips, for the admin to say
        # who pays each (services/trip_terms.py), and what each choice leaves
        # each side.
        trips = baseless = None
        untaken = goods_home = False
        choices = Dispute.RESOLUTION_CHOICES
        if reservation and dispute.status not in ('resolved', 'closed') and (
                reservation.status not in ('refunded', 'cancelled')):
            from .delivery_utils import refusal_split
            from .services import trip_terms
            trips = trip_terms.ruled_trips(reservation)
            outbound = trip_terms.outbound_leg(reservation)
            untaken = trip_terms.came_back(outbound)
            back = trip_terms.return_leg(reservation)
            goods_home = back is not None and back.status == 'delivered'
            if untaken:
                to_buyer, to_seller, to_company = refusal_split(reservation)
                baseless = {'buyer': to_buyer, 'seller': to_seller, 'company': to_company,
                            'bearer': outbound.trip_bearer}
                choices = [('refund_buyer', 'كل ما دفعه'),
                           ('refund_less_deposit', 'رفض بلا سبب: كل ما دفعه إلا العربون'),
                           ('partial_refund', 'جزء منه')]
            else:
                choices = [('refund_buyer', 'كل ما دفعه، وتعود البضاعة إلى البائع'),
                           ('refund_less_deposit', 'كل ما دفعه إلا العربون، وتعود البضاعة إلى البائع'),
                           ('partial_refund', 'جزء منه'),
                           ('pay_seller', 'لا شيء: الثمن للبائع'),
                           ('no_action', 'لا شيء: لا إجراء')]

        context = dict(
            self.admin_site.each_context(request),
            title=f'حسم النزاع #{dispute.id}',
            trips=trips,
            untaken=untaken,
            goods_home=goods_home,
            baseless=baseless,
            dues=TripDue.objects.filter(order__reservation=reservation).select_related('user', 'order') if reservation else [],
            payers=Dispute.PAYER_CHOICES,
            posted=request.POST,
            dispute=dispute,
            reservation=reservation,
            chat=chat,
            chat_messages=chat_messages,
            resolution_choices=choices,
            opts=self.model._meta,
        )
        return TemplateResponse(request, 'admin/core/dispute/resolve.html', context)


_REPORT_BADGE_COLORS = {
    'pending': ('#9C6216', '#9C621620'),
    'reviewing': ('#1D4E89', '#1D4E8920'),
    'resolved': ('#2E7D57', '#2E7D5720'),
    'dismissed': ('#6B7280', '#6B728020'),
}


@admin.register(Report)
class ReportAdmin(ModelAdmin):
    """
    Whoever/whatever a report targets is only ever suspended/archived
    through the target's own admin action (Item's "أرشفة المنتجات
    المحددة", User's "تعليق الحسابات المحددة", UserStore's "تعطيل المتاجر
    المحددة") or the DRF resolve action — never a raw field edit here — so
    a report can't silently drift from what those guarded paths do. The
    workflow: open a report, set action_taken + admin_notes to record the
    decision, then use "حسم البلاغات المحددة" below to close it out — that
    action is what actually calls resolve_report() and applies the
    recorded action_taken to the target.
    """
    list_display = ('id', 'target_display', 'reason', 'reporter', 'status_badge', 'action_taken', 'created_at')
    list_filter = ('status', 'reason', 'action_taken', 'created_at')
    search_fields = (
        'reporter__username', 'description',
        'reported_item__title', 'reported_store__name', 'reported_user__username',
    )
    raw_id_fields = ('reporter', 'reported_item', 'reported_store', 'reported_user', 'reported_reel', 'reviewed_by')
    list_select_related = ('reporter', 'reported_item', 'reported_store', 'reported_user', 'reported_reel', 'reviewed_by')
    readonly_fields = (
        'reporter', 'reported_item', 'reported_store', 'reported_user', 'reported_reel',
        'reason', 'description', 'status', 'reviewed_by', 'created_at', 'resolved_at',
    )
    actions = ['resolve_reports_action', 'dismiss_reports_action', 'mark_reviewing_action']

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        # Mirrors ItemAdmin/ReservationAdmin below — a report is the raw
        # record behind a moderation decision; staff shouldn't be able to
        # erase it here when ReportViewSet.destroy blocks the same thing
        # via the API.
        return False

    @admin.display(description='الهدف')
    def target_display(self, obj):
        return str(obj.target)

    @admin.display(description='الحالة')
    def status_badge(self, obj):
        color, bg = _REPORT_BADGE_COLORS.get(obj.status, ('#6B7280', '#6B728020'))
        return format_html(
            '<span style="background:{};color:{};padding:2px 10px;border-radius:999px;'
            'font-size:12px;font-weight:600;white-space:nowrap;">{}</span>',
            bg, color, obj.get_status_display(),
        )

    @admin.action(description='حسم البلاغات المحددة (تنفيذ الإجراء المسجّل)', permissions=['change'])
    def resolve_reports_action(self, request, queryset):
        count, failed = 0, 0
        for report in queryset.filter(status__in=['pending', 'reviewing']):
            try:
                resolve_report(
                    report, new_status='resolved', action_taken=report.action_taken,
                    admin_notes=report.admin_notes, actor=request.user,
                )
                notify_report_reviewed(report)
                count += 1
            except ReportResolutionError as e:
                failed += 1
                self.message_user(request, f'بلاغ #{report.id}: {e}', level=messages.ERROR)
        if count:
            self.message_user(request, f'تم حسم {count} بلاغ.', level=messages.SUCCESS)

    @admin.action(description='رفض البلاغات المحددة (لا إجراء)', permissions=['change'])
    def dismiss_reports_action(self, request, queryset):
        count = 0
        for report in queryset.filter(status__in=['pending', 'reviewing']):
            resolve_report(
                report, new_status='dismissed', action_taken='none',
                admin_notes=report.admin_notes, actor=request.user,
            )
            notify_report_reviewed(report)
            count += 1
        self.message_user(request, f'تم رفض {count} بلاغ.', level=messages.SUCCESS)

    @admin.action(description='وضع علامة "قيد المراجعة" على البلاغات المحددة', permissions=['change'])
    def mark_reviewing_action(self, request, queryset):
        count = queryset.filter(status='pending').update(status='reviewing')
        self.message_user(request, f'تم تحديث {count} بلاغ إلى "قيد المراجعة".', level=messages.SUCCESS)


# =============================================================================
# الثقة والمراسلات
# =============================================================================

class LowScoreFilter(admin.SimpleListFilter):
    """There's no user-facing "report" flag on reviews — a low score is
    the closest signal the data actually has for "this might need a
    moderator's attention", so that's what this surfaces."""
    title = 'مستوى التقييم'
    parameter_name = 'score_level'

    def lookups(self, request, model_admin):
        return [('low', 'منخفض (1-2 نجوم) — يحتاج مراجعة')]

    def queryset(self, request, queryset):
        if self.value() == 'low':
            return queryset.filter(score__lte=2)
        return queryset


@admin.register(Rating)
class RatingAdmin(ModelAdmin):
    list_display = ('rater', 'rated_user', 'rating_type', 'score', 'item', 'created_at')
    list_filter = ('rating_type', 'score', LowScoreFilter)
    search_fields = ('rater__username', 'rated_user__username')
    raw_id_fields = ('rater', 'rated_user', 'item')
    list_select_related = ('rater', 'rated_user', 'item', 'item__owner')


@admin.register(ProductReview)
class ProductReviewAdmin(ModelAdmin):
    list_display = ('reviewer', 'item', 'score', 'created_at')
    list_filter = ('score', LowScoreFilter)
    search_fields = ('reviewer__username', 'item__title')
    raw_id_fields = ('reviewer', 'item')
    list_select_related = ('reviewer', 'item', 'item__owner')


@admin.register(StoreReview)
class StoreReviewAdmin(ModelAdmin):
    list_display = ('reviewer', 'store', 'score', 'created_at')
    list_filter = ('score', LowScoreFilter)
    search_fields = ('reviewer__username', 'store__name')
    raw_id_fields = ('reviewer', 'store')
    list_select_related = ('reviewer', 'store', 'store__user')


class SupportChatFilter(admin.SimpleListFilter):
    title = 'نوع المحادثة'
    parameter_name = 'kind'

    def lookups(self, request, model_admin):
        return [('support', 'محادثات الدعم')]

    def queryset(self, request, queryset):
        if self.value() == 'support':
            return queryset.filter(item__isnull=True, store__isnull=True, seller__username=SUPPORT_USERNAME)
        return queryset


@admin.register(Chat)
class ChatAdmin(ModelAdmin):
    """
    Private buyer/seller conversations — visible to whoever holds view_chat
    (support + superuser, see the permission groups migration), read-only
    so moderating a dispute never doubles as editing evidence.

    The one exception: "التواصل مع الدعم" conversations (seller is the
    fixed support account, see core/services/support.py) get a reply_view
    below — staff answer from here rather than needing a Flutter login of
    their own. Message.sender records the actual staff member; Chat.seller
    stays the fixed support identity either way.
    """
    list_display = ('id', 'item', 'store', 'buyer', 'seller', 'is_active', 'updated_at', 'reply_link')
    list_filter = ('is_active', SupportChatFilter)
    search_fields = ('buyer__username', 'seller__username', 'item__title')
    raw_id_fields = ('item', 'store', 'buyer', 'seller')
    list_select_related = ('item', 'item__owner', 'store', 'store__user', 'buyer', 'seller')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def _is_support_chat(self, obj):
        return obj.item_id is None and obj.store_id is None and obj.seller.username == SUPPORT_USERNAME

    @admin.display(description='')
    def reply_link(self, obj):
        if not self._is_support_chat(obj):
            return '—'
        url = reverse('admin:core_chat_reply', args=[obj.pk])
        return format_html('<a class="button" href="{}">الرد</a>', url)

    def get_urls(self):
        custom = [
            path('<int:pk>/reply/', self.admin_site.admin_view(self.reply_view), name='core_chat_reply'),
        ]
        return custom + super().get_urls()

    def reply_view(self, request, pk):
        chat = get_object_or_404(Chat.objects.select_related('buyer', 'seller'), pk=pk)
        if not self.has_view_permission(request, chat):
            raise PermissionDenied
        if not self._is_support_chat(chat):
            # This view only exists for support conversations — a regular
            # buyer/seller chat stays fully read-only, no exceptions.
            raise PermissionDenied

        if request.method == 'POST':
            content = request.POST.get('content', '').strip()
            if not content:
                messages.error(request, 'لا يمكن إرسال رد فارغ.')
            else:
                message = Message.objects.create(
                    chat=chat, sender=request.user, message_type='user', content=content,
                )
                try:
                    from .consumers import broadcast_chat_message
                    broadcast_chat_message(message)
                except Exception:
                    pass  # best-effort — the reply is saved either way
                messages.success(request, 'تم إرسال الرد.')
                return redirect('admin:core_chat_reply', pk=chat.pk)

        context = dict(
            self.admin_site.each_context(request),
            title=f'محادثة الدعم مع {chat.buyer.username}',
            chat=chat,
            chat_messages=chat.messages.select_related('sender').order_by('created_at'),
            opts=self.model._meta,
        )
        return TemplateResponse(request, 'admin/core/chat/reply.html', context)


@admin.register(Message)
class MessageAdmin(ModelAdmin):
    list_display = ('id', 'chat', 'sender', 'message_type', 'content_preview', 'is_read', 'created_at')
    list_filter = ('message_type', 'is_read')
    search_fields = ('sender__username', 'content')
    raw_id_fields = ('chat', 'sender')
    list_select_related = ('chat', 'chat__buyer', 'chat__seller', 'chat__item', 'chat__store', 'sender')

    @admin.display(description='المحتوى')
    def content_preview(self, obj):
        return obj.content[:60]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


# =============================================================================
# التسويق والعروض
# =============================================================================

@admin.register(StoreCoupon)
class StoreCouponAdmin(ModelAdmin):
    """Content staff moderate store coupons (stop one); a coupon's money is
    finance's. Whoever may not approve withdrawals sees the money fields
    read-only, and a coupon the platform pays for is finance's whole."""
    list_display = ('code', 'store', 'amount', 'min_order_amount', 'platform_funded',
                    'max_uses', 'is_active', 'expires_at', 'created_at')
    list_filter = ('platform_funded', 'is_active', 'created_at')
    search_fields = ('code', 'store__name')
    raw_id_fields = ('store',)
    list_select_related = ('store', 'store__user')
    actions = ['stop_coupons']
    MONEY_FIELDS = ('amount', 'min_order_amount', 'max_uses', 'platform_funded', 'expires_at')

    @staticmethod
    def _finance(request):
        return request.user.has_perm('core.change_withdrawalrequest')

    def get_readonly_fields(self, request, obj=None):
        if self._finance(request):
            return ()
        if obj is not None and obj.platform_funded:
            return tuple(f.name for f in obj._meta.fields)
        return self.MONEY_FIELDS

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        finance, superuser = self._finance(request), request.user.is_superuser

        class CouponForm(form):
            def clean(self):
                from .services.coupons import platform_coupon_problem
                data = super().clean()
                # Read-only for whoever is not finance: then absent here, and
                # the coupon keeps what it was.
                if not data.get('platform_funded'):
                    return data
                problem = platform_coupon_problem(
                    amount=data.get('amount'), max_uses=data.get('max_uses'),
                    expires_at=data.get('expires_at'), finance=finance, superuser=superuser)
                if problem:
                    raise ValidationError(problem)
                return data
        return CouponForm

    def has_delete_permission(self, request, obj=None):
        """Deleting a coupon customers collected wipes their copies with it
        (CASCADE). Stop it instead; only one nobody collected is deleted."""
        if obj is None:
            return False
        return super().has_delete_permission(request, obj) and not obj.collections.exists()

    def save_model(self, request, obj, form, change):
        # Staff turning a coupon back on lift their own stop.
        if obj.is_active:
            obj.stopped_by_staff = False
        super().save_model(request, obj, form, change)

    @admin.action(description='إيقاف الكوبونات المحددة', permissions=['change'])
    def stop_coupons(self, request, queryset):
        from .services.coupons import stop_coupon
        count = sum(1 for c in queryset.filter(is_active=True) if stop_coupon(c, by_staff=True))
        self.message_user(request, 'أُوقف %d كوبون، وأُبلغ من جمعه.' % count, level=messages.SUCCESS)


@admin.register(CouponCollection)
class CouponCollectionAdmin(ModelAdmin):
    """Read-only: a coupon reaches a customer by collecting it (one per
    verified number, within its count). Adding rows here skipped both."""
    list_display = ('user', 'coupon', 'collected_at')
    search_fields = ('user__username', 'coupon__code')
    raw_id_fields = ('user', 'coupon')
    list_select_related = ('user', 'coupon', 'coupon__store')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# =============================================================================
# البث المباشر
# =============================================================================

class LiveSessionItemInline(TabularInline):
    model = LiveSessionItem
    extra = 0


@admin.register(LiveSession)
class LiveSessionAdmin(ModelAdmin):
    list_display = ('title', 'store', 'status', 'current_viewer_count', 'likes_count', 'started_at')
    list_filter = ('status',)
    search_fields = ('title', 'store__name')
    raw_id_fields = ('store', 'pinned_comment')
    list_select_related = ('store', 'store__user')
    inlines = [LiveSessionItemInline]
    actions = ['stop_selected_sessions']

    @admin.action(description='إيقاف طارئ للبث المباشر المحدد', permissions=['change'])
    def stop_selected_sessions(self, request, queryset):
        count = 0
        for session in queryset.filter(status='live'):
            stop_live_session(session)
            count += 1
        if count:
            self.message_user(request, f'تم إيقاف {count} جلسة بث مباشر.', level=messages.SUCCESS)
        else:
            self.message_user(request, 'لا توجد جلسات مباشرة فعليًا ضمن التحديد.', level=messages.WARNING)


@admin.register(LiveSessionLike)
class LiveSessionLikeAdmin(ModelAdmin):
    list_display = ('user', 'session', 'created_at')
    search_fields = ('user__username', 'session__title')
    raw_id_fields = ('user', 'session')
    list_select_related = ('user', 'session', 'session__store')


@admin.register(LiveSessionComment)
class LiveSessionCommentAdmin(ModelAdmin):
    list_display = ('user', 'session', 'content', 'created_at')
    search_fields = ('user__username', 'session__title', 'content')
    raw_id_fields = ('user', 'session')
    list_select_related = ('user', 'session', 'session__store')


# =============================================================================
# الريلز
# =============================================================================

@admin.register(Reel)
class ReelAdmin(ModelAdmin):
    list_display = ('id', 'store', 'item', 'status', 'view_count', 'likes_count', 'comments_count', 'created_at')
    list_filter = ('status',)
    search_fields = ('store__name', 'caption')
    raw_id_fields = ('store', 'item', 'pinned_comment')
    list_select_related = ('store', 'store__user', 'item')
    readonly_fields = ('video_key', 'thumbnail_key', 'file_size_bytes', 'created_at', 'updated_at', 'published_at')
    actions = ['archive_selected_reels']

    @admin.action(description='أرشفة الريلز المحددة', permissions=['change'])
    def archive_selected_reels(self, request, queryset):
        count = 0
        for reel in queryset.exclude(status='archived'):
            archive_reel(reel, reason='أرشفة من لوحة التحكم', actor=request.user)
            count += 1
        if count:
            self.message_user(request, f'تم أرشفة {count} ريل.', level=messages.SUCCESS)
        else:
            self.message_user(request, 'لا توجد ريلز غير مؤرشفة ضمن التحديد.', level=messages.WARNING)


@admin.register(ReelLike)
class ReelLikeAdmin(ModelAdmin):
    list_display = ('user', 'reel', 'created_at')
    search_fields = ('user__username',)
    raw_id_fields = ('user', 'reel')
    list_select_related = ('user', 'reel', 'reel__store')


@admin.register(ReelComment)
class ReelCommentAdmin(ModelAdmin):
    list_display = ('user', 'reel', 'content', 'created_at')
    search_fields = ('user__username', 'content')
    raw_id_fields = ('user', 'reel')
    list_select_related = ('user', 'reel', 'reel__store')


@admin.register(ReelCommentLike)
class ReelCommentLikeAdmin(ModelAdmin):
    list_display = ('user', 'comment', 'created_at')
    search_fields = ('user__username', 'comment__content')
    raw_id_fields = ('user', 'comment')
    list_select_related = ('user', 'comment')


@admin.register(AuctionReminder)
class AuctionReminderAdmin(ModelAdmin):
    """«ذكّرني» على المزادات القادمة: من طلبه، وهل أُرسل."""
    list_display = ('user', 'auction', 'sent_at', 'created_at')
    search_fields = ('user__username',)
    raw_id_fields = ('user', 'auction')
    list_select_related = ('user', 'auction', 'auction__item')


@admin.register(AutoBid)
class AutoBidAdmin(ModelAdmin):
    """الحد الأعلى الذي يزايد عنه النظام — للتشخيص عند نزاع على مزاد."""
    list_display = ('user', 'auction', 'max_amount', 'is_active', 'updated_at')
    list_filter = ('is_active',)
    search_fields = ('user__username',)
    raw_id_fields = ('user', 'auction')
    list_select_related = ('user', 'auction', 'auction__item')


@admin.register(ReelNotInterested)
class ReelNotInterestedAdmin(ModelAdmin):
    """«غير مهتم»: للتشخيص («لماذا لا يظهر ريلي لفلان؟») لا للتعديل."""
    list_display = ('user', 'reel', 'created_at')
    search_fields = ('user__username',)
    raw_id_fields = ('user', 'reel')
    list_select_related = ('user', 'reel', 'reel__store')


@admin.register(SavedReel)
class SavedReelAdmin(ModelAdmin):
    """للقراءة عمليّاً: المحفوظات خاصّة بصاحبها، والإدارة تحتاجها للتشخيص
    («لماذا لا يظهر هذا الريل في مفضلتي؟») لا للتعديل."""
    list_display = ('user', 'reel', 'created_at')
    search_fields = ('user__username',)
    raw_id_fields = ('user', 'reel')
    list_select_related = ('user', 'reel', 'reel__store')


@admin.register(ReelView)
class ReelViewAdmin(ModelAdmin):
    list_display = ('reel', 'user', 'view_count', 'first_viewed_at', 'last_viewed_at')
    search_fields = ('user__username', 'reel__caption')
    raw_id_fields = ('user', 'reel')
    list_select_related = ('user', 'reel', 'reel__store')


# =============================================================================
# التوصيل
# =============================================================================

class DeliveryRateInline(TabularInline):
    """Per-route, per-size prices. Blank = wildcard; the most specific row
    wins, and the two flat fees on the company are the last resort."""
    model = DeliveryRate
    extra = 0
    fields = ('from_governorate', 'to_governorate', 'package_size', 'fee', 'is_active')
    ordering = ('from_governorate', 'to_governorate', 'package_size')


class DeliveryCompanyForm(forms.ModelForm):
    governorates = forms.MultipleChoiceField(
        choices=IRAQ_GOVERNORATE_CHOICES, required=False, widget=UnfoldAdminCheckboxSelectMultipleWidget,
        label=DeliveryCompany._meta.get_field('governorates').verbose_name,
        help_text=DeliveryCompany._meta.get_field('governorates').help_text)
    # A company starts with a login of its own, made here in one step.
    login_name = forms.CharField(
        required=False, max_length=150, label='اسم دخول جديد', widget=UnfoldAdminTextInputWidget,
        help_text='يُنشأ به حساب للشركة تدخل به بوابة التوصيل')
    login_password = forms.CharField(
        required=False, strip=False, label='كلمة سرّه',
        widget=UnfoldAdminPasswordToggleWidget(attrs={'autocomplete': 'new-password'}),
        help_text='أعطها للشركة. لا تظهر بعد الحفظ، وتُبدَّل من صفحة المستخدم')

    class Meta:
        model = DeliveryCompany
        fields = '__all__'

    def clean(self):
        data = super().clean()
        name, password = (data.get('login_name') or '').strip(), data.get('login_password') or ''
        if not name and not password:
            return data
        if data.get('account'):
            self.add_error('login_name', 'اخترت حساباً موجوداً: امسحه لتنشئ حساباً جديداً.')
        elif not name:
            self.add_error('login_name', 'اكتب اسم الدخول.')
        elif User.objects.filter(username__iexact=name).exists():
            self.add_error('login_name', 'هذا الاسم مأخوذ.')
        else:
            try:
                User._meta.get_field('username').run_validators(name)
            except ValidationError as error:
                self.add_error('login_name', error.messages)
            weak = password_error(password, user=User(username=name))
            if weak:
                self.add_error('login_password', weak)
        data['login_name'] = name
        return data


@admin.register(DeliveryCompany)
class DeliveryCompanyAdmin(ModelAdmin):
    form = DeliveryCompanyForm
    inlines = [DeliveryRateInline]
    list_display = (
        'name', 'account', 'primary_contact_phone',
        'intra_governorate_fee', 'inter_governorate_fee', 'platform_commission_percent',
        'outstanding_liability_badge', 'is_active', 'accepts_new', 'created_at',
    )
    list_filter = ('is_active', 'accepts_new')
    fieldsets = (
        ('الشركة', {'fields': (
            'name', 'account', 'primary_contact_name', 'primary_contact_phone', 'is_active')}),
        ('أجورها', {'fields': (
            'intra_governorate_fee', 'inter_governorate_fee', 'platform_commission_percent',
            'max_combined_units')}),
        ('نصيبها من الطلبات', {
            'fields': ('accepts_new', 'priority', 'share', 'daily_capacity', 'governorates'),
            'description': 'تُستعمل مع طريقة التوزيع في صفحة «توزيع التوصيل».'}),
        ('المرفوض والراجع', {
            'fields': ('refused_bearer', 'refused_percent', 'return_percent'),
            'description': 'المرفوض: رفضه الزبون بلا سبب، أو رُدّت شكواه. الراجع: نزاع حُسم بإعادة '
                           'البضاعة إلى البائع، ويُختار في صفحة النزاع من يدفع أجرة الذهاب وأجرة الإرجاع: '
                           'الزبون مما دفعه، أو البائع. المنصة لا تدفع عن أحد. يسري على ما يُسند بعد الحفظ؛ وما أُسند قبله يبقى على شرطه.'}),
        ('حسابها مع المنصة', {'fields': ('cash_limit', 'settle_every_days')}),
    )
    search_fields = ('name', 'account__username', 'primary_contact_phone')
    raw_id_fields = ('account',)
    list_select_related = ('account',)
    # Where its money goes and what the platform takes of it: pointing
    # `account` at another user would send every fee share there. The team
    # that works with the couriers does not change these; the owner does.
    MONEY_FIELDS = ('account', 'platform_commission_percent', 'cash_limit', 'settle_every_days',
                    'refused_bearer', 'refused_percent', 'return_percent')

    def get_readonly_fields(self, request, obj=None):
        return () if request.user.is_superuser else self.MONEY_FIELDS

    def get_fieldsets(self, request, obj=None):
        if not request.user.is_superuser or (obj is not None and obj.account_id):
            return self.fieldsets
        title, options = self.fieldsets[0]
        fields = options['fields']
        at = fields.index('account') + 1
        return ((title, {**options, 'fields': (*fields[:at], 'login_name', 'login_password', *fields[at:])}),
                *self.fieldsets[1:])

    def save_model(self, request, obj, form, change):
        login = form.cleaned_data.get('login_name')
        if login and request.user.is_superuser and not obj.account_id:
            obj.account = User.objects.create_user(username=login, password=form.cleaned_data['login_password'])
        super().save_model(request, obj, form, change)
        if not obj.account_id:
            messages.warning(request, f'«{obj.name}» بلا حساب في البوابة: لن ترى طلباتها. ينشئه لها المدير.')
        from .services import dispatch
        if not change or {'is_active', 'accepts_new', 'share', 'governorates'} & set(form.changed_data):
            dispatch.restart_shares()
        left = 0 if obj.is_active else obj.delivery_orders.filter(status__in=dispatch.OPEN).count()
        if left:
            messages.warning(request, format_html(
                '«{}» موقوفة ومعها طلبات مفتوحة ({}) لن تراها. <a href="{}?company={}#move">انقلها إلى شركة أخرى</a>.',
                obj.name, left, reverse('admin-dispatch'), obj.pk))

    def has_delete_permission(self, request, obj=None):
        # Its orders would lose their company, and its account its entries
        # (PROTECT). Stop it (is_active) instead.
        if obj is None or obj.delivery_orders.exists():
            return False
        return super().has_delete_permission(request, obj)

    @admin.display(description='حسابها مع المنصة')
    def outstanding_liability_badge(self, obj):
        amount = obj.outstanding_cash_liability()
        return format_html(
            '<a href="{}" style="background:#9C621620;color:#9C6216;padding:2px 10px;border-radius:999px;'
            'font-size:12px;font-weight:600;white-space:nowrap;">{}</a>',
            reverse('admin-money-courier', args=[obj.pk]),
            'عليها %s د.ع' % '{:,.0f}'.format(amount) if amount > 0 else 'الحساب',
        )


@admin.register(DeliveryBatch)
class DeliveryBatchAdmin(ModelAdmin):
    """Created only when a seller sends orders to delivery — merged on their
    own by ReservationViewSet.send_to_delivery (views.send_with_siblings), or
    picked by hand by older apps through send_to_delivery_batch; both end in
    delivery_utils.combine_deliveries — a manual add here wouldn't have
    any real delivery orders to tag as one trip."""
    list_display = ('id', 'buyer', 'delivery_location', 'company', 'combined_fee', 'order_count', 'created_at')
    list_filter = ('company',)
    search_fields = ('buyer__username', 'company__name')
    raw_id_fields = ('buyer', 'delivery_location', 'company')
    list_select_related = ('buyer', 'delivery_location', 'company')

    @admin.display(description='عدد الطلبات')
    def order_count(self, obj):
        return obj.delivery_orders.count()

    def has_add_permission(self, request):
        return False


@admin.register(DeliveryOrder)
class DeliveryOrderAdmin(ModelAdmin):
    """
    What the company owes is settled on its account page (core/money/couriers),
    by amount and by finance; cash_settlement here only shows which entry
    covered this order.
    """
    list_display = (
        'id', 'reservation', 'direction', 'status', 'company',
        'to_name', 'cash_to_collect', 'cash_due_to_platform', 'cash_collected',
        'cash_settlement', 'delivery_fee', 'platform_commission_amount', 'assigned_at',
    )
    list_filter = ('direction', 'status', 'company', 'cash_collected')
    search_fields = ('reservation__id', 'item_summary', 'to_name', 'from_name')
    raw_id_fields = ('reservation', 'company', 'dispute')
    list_select_related = ('reservation', 'reservation__item', 'reservation__buyer', 'company', 'cash_settlement')

    # What the courier owes and has handed over. A team that could edit the
    # sums could forgive them; the superuser keeps the way to fix a mistake.
    EDITABLE = ('special_notes', 'failure_reason')
    actions = ('move_to_company',)

    @admin.action(description='نقل إلى شركة توصيل أخرى', permissions=['change'])
    def move_to_company(self, request, queryset):
        # The page asks to whom and why, and the service recomputes what the
        # new company owes (services/dispatch.transfer).
        ids = ','.join(str(pk) for pk in queryset.values_list('pk', flat=True)[:300])
        return redirect(reverse('admin-dispatch') + f'?ids={ids}#move')

    def get_readonly_fields(self, request, obj=None):
        if request.user.is_superuser:
            # Changing the company here would leave the old one's commission
            # and cash on the order: move_to_company does it whole.
            return ('cash_settlement',) if obj is None else ('cash_settlement', 'company')
        return [f.name for f in self.model._meta.fields if f.name not in self.EDITABLE]

    def has_add_permission(self, request):
        return request.user.is_superuser


@admin.register(DeliveryTransfer)
class DeliveryTransferAdmin(ModelAdmin):
    """Orders moved between companies, read-only: written by
    services/dispatch.transfer from the «توزيع التوصيل» page."""
    list_display = ('order', 'from_company', 'to_company', 'reason', 'with_goods', 'moved_by', 'created_at')
    list_filter = ('from_company', 'to_company')
    search_fields = ('order__id', 'reason')
    list_select_related = ('order', 'from_company', 'to_company', 'moved_by')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CashSettlement)
class CashSettlementAdmin(ModelAdmin):
    """The delivery companies' account entries, read-only. They are written on
    the company's account page (core/money/courier_views), which moves the
    wallets and tells the company; editing or deleting one here would change
    what a company owes with no trace."""
    list_display = ('company', 'kind', 'amount', 'method', 'reference', 'status', 'settled_by',
                    'decided_by', 'company_ack', 'order_count', 'created_at')
    list_filter = ('kind', 'status', 'company_ack', 'company')
    search_fields = ('company__name', 'reference', 'notes')
    raw_id_fields = ('company', 'settled_by')
    list_select_related = ('company', 'settled_by', 'decided_by')
    readonly_fields = tuple(f.name for f in CashSettlement._meta.fields)

    @admin.display(description='عدد الطلبات')
    def order_count(self, obj):
        return obj.delivery_orders.count()

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# =============================================================================
# المال والمحافظ
# =============================================================================

class WalletAnomalyFilter(admin.SimpleListFilter):
    """Neither should ever happen given Wallet.debit()/hold() check
    available_balance first — this exists to *notice* if one ever does
    (a bug, a race condition, direct DB surgery), not to explain it away."""
    title = 'حالة الرصيد'
    parameter_name = 'anomaly'

    def lookups(self, request, model_admin):
        return [
            ('negative', 'رصيد سالب'),
            ('overheld', 'محجوز يتجاوز الرصيد'),
        ]

    def queryset(self, request, queryset):
        # The platform's account pays the reward coupons and may go below
        # zero on purpose: not an anomaly.
        from .services.commission import platform_account
        if self.value() == 'negative':
            return queryset.filter(balance__lt=0).exclude(user=platform_account())
        if self.value() == 'overheld':
            return queryset.filter(held_balance__gt=F('balance')).exclude(user=platform_account())
        return queryset


@admin.register(Wallet)
class WalletAdmin(ModelAdmin):
    """balance/held_balance move only through Wallet.credit/debit/hold
    (row-locked F() updates paired with a Transaction row) — editing them
    as plain admin fields would desync the ledger, so this stays read-only.
    Correcting a wallet means creating a Transaction, not editing this."""
    list_display = ('user', 'balance', 'held_balance', 'available_balance', 'anomaly_badge', 'updated_at')
    list_filter = (WalletAnomalyFilter,)
    search_fields = ('user__username',)
    raw_id_fields = ('user',)
    list_select_related = ('user',)
    readonly_fields = ('user', 'balance', 'held_balance', 'created_at', 'updated_at')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.display(description='الرصيد المتاح')
    def available_balance(self, obj):
        return obj.available_balance

    @admin.display(description='')
    def anomaly_badge(self, obj):
        from .services.commission import platform_account
        if obj.user_id == platform_account().pk:
            return format_html(
                '<span style="background:#1F5FA820;color:#1F5FA8;padding:2px 10px;'
                'border-radius:999px;font-size:12px;font-weight:600;">حساب المنصة</span>'
            )
        if obj.balance < 0:
            return format_html(
                '<span style="background:#AC3A3120;color:#AC3A31;padding:2px 10px;'
                'border-radius:999px;font-size:12px;font-weight:600;">⚠ رصيد سالب</span>'
            )
        if obj.held_balance > obj.balance:
            return format_html(
                '<span style="background:#9C621620;color:#9C6216;padding:2px 10px;'
                'border-radius:999px;font-size:12px;font-weight:600;">⚠ محجوز يتجاوز الرصيد</span>'
            )
        return ''


@admin.register(Notification)
class NotificationAdmin(ModelAdmin):
    list_display = ('user', 'notification_type', 'title', 'is_read', 'created_at')
    list_filter = ('notification_type', 'is_read')
    search_fields = ('user__username', 'title')
    raw_id_fields = ('user',)
    list_select_related = ('user',)
    date_hierarchy = 'created_at'


@admin.register(DepositRequest)
class DepositRequestAdmin(ModelAdmin):
    """WalletViewSet.deposit is a simulated card gateway that completes
    synchronously — there's no pending state and nothing for an admin to
    approve. status/completed_at stay read-only so a deposit can't be
    hand-marked 'completed' independently of that one write path."""
    list_display = ('user', 'amount', 'fee', 'status', 'card_last4', 'created_at', 'completed_at')
    list_filter = ('status',)
    search_fields = ('user__username', 'reference')
    raw_id_fields = ('user',)
    list_select_related = ('user',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


_WITHDRAWAL_BADGE_COLORS = {
    'pending': ('#9C6216', '#9C621620'),
    'approved': ('#2E7D57', '#2E7D5720'),
    'rejected': ('#6B7280', '#6B728020'),
}


@admin.register(WithdrawalRequest)
class WithdrawalRequestAdmin(ModelAdmin):
    """
    Approving/rejecting must go through review_view below, which calls the
    same approve_withdrawal()/reject_withdrawal() service the DRF endpoint
    uses — status stays read-only here so a plain field edit can't approve
    a payout without the wallet's held_balance actually settling.
    admin_notes is safe to edit directly.
    """
    list_display = ('user', 'amount', 'fee', 'status_badge', 'risk_badge', 'card_last4', 'reviewed_by', 'created_at', 'review_link')
    list_filter = ('status',)
    search_fields = ('user__username',)
    raw_id_fields = ('user', 'reviewed_by')
    list_select_related = ('user', 'reviewed_by', 'batch')
    readonly_fields = ('user', 'amount', 'fee', 'bank_fee', 'holder_name', 'card_last4', 'status', 'reviewed_by',
                       'reviewed_at', 'created_at', 'batch', 'first_approved_by', 'first_approved_at',
                       'risk_note')
    # Shown on the review page alone, while there is something to pay.
    exclude = ('account_number',)

    def has_add_permission(self, request):
        return False

    @admin.display(description='الحالة')
    def status_badge(self, obj):
        color, bg = _WITHDRAWAL_BADGE_COLORS.get(obj.status, ('#6B7280', '#6B728020'))
        return format_html(
            '<span style="background:{};color:{};padding:2px 10px;border-radius:999px;'
            'font-size:12px;font-weight:600;white-space:nowrap;">{}</span>',
            bg, color, obj.get_status_display(),
        )

    @admin.display(description='تنبيه')
    def risk_badge(self, obj):
        """«شحن ثم سحب» on a pending request (core/money/risk.py); «في قائمة» while the bank pays it."""
        if obj.status != 'pending':
            return ''
        if obj.batch_id and obj.batch.status == 'open':
            return format_html('<span style="font-size:12px;">في قائمة التحويل #{}</span>', obj.batch_id)
        from .money.risk import flags
        found = flags(obj)
        if not found:
            return ''
        return format_html(
            '<span title="{}" style="background:#9C621620;color:#9C6216;padding:2px 10px;border-radius:999px;'
            'font-size:12px;font-weight:600;white-space:nowrap;">⚠ شحن ثم سحب</span>', ' · '.join(found))

    @admin.display(description='')
    def review_link(self, obj):
        if obj.status != 'pending':
            return '—'
        url = reverse('admin:core_withdrawalrequest_review', args=[obj.pk])
        return format_html('<a class="button" href="{}">مراجعة</a>', url)

    def get_urls(self):
        custom = [
            path('<int:pk>/review/', self.admin_site.admin_view(self.review_view), name='core_withdrawalrequest_review'),
        ]
        return custom + super().get_urls()

    def review_view(self, request, pk):
        withdrawal = get_object_or_404(WithdrawalRequest, pk=pk)
        if not self.has_change_permission(request, withdrawal):
            raise PermissionDenied

        wallet = Wallet.objects.filter(user=withdrawal.user).first()
        from .money.risk import flags as risk_flags
        flags = risk_flags(withdrawal) if withdrawal.status == 'pending' else []

        if request.method == 'POST' and withdrawal.status == 'pending':
            decision = request.POST.get('decision')
            admin_notes = request.POST.get('admin_notes', '').strip()

            if decision == 'reject' and not admin_notes:
                messages.error(request, 'سبب الرفض إلزامي.')
            elif decision == 'approve' and flags and not admin_notes:
                # «شحن ثم سحب» (core/money/risk.py): it may go, with a reason.
                messages.error(request, 'على هذا السحب تنبيه «شحن ثم سحب»: اكتب سبب موافقتك في الملاحظات.')
            elif decision == 'first':
                try:
                    first_approve(withdrawal, by=request.user)
                    messages.success(request, 'سُجّلت موافقتك الأولى. يعتمده ويحوّله زميل غيرك.')
                except WithdrawalReviewError as e:
                    messages.error(request, str(e))
                return redirect('admin:core_withdrawalrequest_review', pk=withdrawal.pk)
            elif decision not in ('approve', 'reject'):
                messages.error(request, 'إجراء غير معروف.')
            else:
                try:
                    if decision == 'approve':
                        approve_withdrawal(withdrawal, reviewed_by=request.user, admin_notes=admin_notes,
                                           risk_note=admin_notes if flags else '',
                                           bank_fee=request.POST.get('bank_fee'))
                        messages.success(request, f'تم اعتماد طلب السحب #{withdrawal.id} وصرف المبلغ.')
                    else:
                        reject_withdrawal(withdrawal, reviewed_by=request.user, admin_notes=admin_notes)
                        messages.success(request, f'تم رفض طلب السحب #{withdrawal.id} وإعادة المبلغ إلى الرصيد المتاح.')
                    return redirect('admin:core_withdrawalrequest_changelist')
                except WithdrawalReviewError as e:
                    messages.error(request, str(e))

        context = dict(
            self.admin_site.each_context(request),
            title=f'مراجعة طلب السحب #{withdrawal.id}',
            withdrawal=withdrawal,
            wallet=wallet,
            flags=flags,
            second_person=withdrawal.status == 'pending' and needs_second_person(withdrawal, request.user),
            in_open_batch=bool(withdrawal.batch_id and withdrawal.batch.status == 'open'),
            opts=self.model._meta,
        )
        return TemplateResponse(request, 'admin/core/withdrawalrequest/review.html', context)


# =============================================================================
# صفحات المال (core/money): الجداول للقراءة فقط
# =============================================================================
# Each is written on its own page, where the reason, the limit and the two
# people are checked: corrections at admin-money-corrections, bank checks at
# admin-money-day, transfer lists at admin-money-transfers. Here they are read.
from .models import DispatchSettings  # noqa: E402
from .money.models import MoneySnapshot, TransferBatch, TripDue, WalletCorrection, WithdrawalFee


class _MoneyRecordAdmin(ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(WalletCorrection)
class WalletCorrectionAdmin(_MoneyRecordAdmin):
    list_display = ('id', 'user', 'direction', 'amount', 'source', 'status', 'created_by', 'decided_by', 'created_at')
    list_filter = ('status', 'direction', 'source')
    search_fields = ('user__username', 'reason')
    list_select_related = ('user', 'created_by', 'decided_by')


@admin.register(MoneySnapshot)
class MoneySnapshotAdmin(_MoneyRecordAdmin):
    list_display = ('day', 'kind', 'expected', 'actual', 'open_difference', 'entered_by', 'taken_at')
    list_filter = ('kind', 'open_difference')
    date_hierarchy = 'taken_at'
    list_select_related = ('entered_by',)


@admin.register(TransferBatch)
class TransferBatchAdmin(_MoneyRecordAdmin):
    list_display = ('id', 'status', 'created_by', 'paid_by', 'bank_reference', 'bank_fee', 'created_at', 'paid_at')
    list_filter = ('status',)
    list_select_related = ('created_by', 'paid_by')


# Each of these is worked from its own page: admin-money-dues,
# admin-money-transfers and admin-dispatch.
@admin.register(TripDue)
class TripDueAdmin(_MoneyRecordAdmin):
    list_display = ('id', 'user', 'order', 'amount', 'paid', 'cash', 'waived', 'created_at', 'settled_at')
    list_filter = (('settled_at', admin.EmptyFieldListFilter),)
    search_fields = ('user__username',)
    list_select_related = ('user', 'order')


@admin.register(WithdrawalFee)
class WithdrawalFeeAdmin(_MoneyRecordAdmin):
    list_display = ('fixed', 'percent', 'updated_at')


@admin.register(DispatchSettings)
class DispatchSettingsAdmin(_MoneyRecordAdmin):
    list_display = ('method', 'updated_at')


# =============================================================================
# سجل التدقيق (Phase 7)
# =============================================================================
# django-auditlog already registers a filterable LogEntryAdmin (Phase 0) —
# this re-registers it with the unfold theme and adds an actor filter, so
# "who changed what" is answerable without leaving the admin's visual
# language. The underlying LogEntryAdminMixin (has_add/change/delete
# permission overrides, msg/resource_url helpers) is unchanged.
from auditlog.admin import LogEntryAdmin as BaseLogEntryAdmin
from auditlog.models import LogEntry

admin.site.unregister(LogEntry)


@admin.register(LogEntry)
class LogEntryAdmin(BaseLogEntryAdmin, ModelAdmin):
    list_filter = BaseLogEntryAdmin.list_filter + ['actor']


# =============================================================================
# النظام القانوني — الوثائق والموافقات
# =============================================================================
from .models import LegalDocument, LegalAcceptance


@admin.register(LegalDocument)
class LegalDocumentAdmin(ModelAdmin):
    list_display = ('title', 'doc_type', 'language', 'version',
                    'is_published', 'requires_reacceptance', 'effective_at')
    list_display_links = ('title',)
    list_filter = ('doc_type', 'language', 'is_published', 'requires_reacceptance')
    list_editable = ('is_published',)
    search_fields = ('title', 'summary', 'content')
    ordering = ('doc_type', 'language', '-version')
    readonly_fields = ('created_at', 'updated_at')
    fieldsets = (
        (None, {
            'fields': ('doc_type', 'language', 'version', 'title', 'summary'),
        }),
        ('المحتوى', {
            'fields': ('content',),
            'description': 'محتوى HTML — يُعرض كما هو في التطبيق والصفحة العلنية.',
        }),
        ('النشر', {
            'fields': ('is_published', 'requires_reacceptance', 'effective_at',
                       'created_at', 'updated_at'),
        }),
    )
    formfield_overrides = {
        # محرّر أعرض للمحتوى (HTML) بدل الصندوق الصغير الافتراضي.
        LegalDocument._meta.get_field('content').__class__: {
            'widget': forms.Textarea(attrs={'rows': 26, 'style': 'font-family:monospace;width:100%;'}),
        },
    }


@admin.register(LegalAcceptance)
class LegalAcceptanceAdmin(ModelAdmin):
    """سجلّ موافقات المستخدمين — للقراءة فقط (دليل إثبات لا يُعدّل يدوياً)."""
    list_display = ('user', 'document', 'accepted_at', 'ip_address', 'app_version')
    list_filter = ('document__doc_type', 'document__language', 'document__version')
    search_fields = ('user__username', 'user__email', 'ip_address', 'app_version')
    date_hierarchy = 'accepted_at'
    readonly_fields = ('user', 'document', 'accepted_at', 'ip_address',
                       'app_version', 'user_agent')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


# =============================================================================
# Product variants & payments
# =============================================================================
@admin.register(ItemVariant)
class ItemVariantAdmin(ModelAdmin):
    list_display = ('item', 'label', 'sku', 'quantity', 'price', 'is_active')
    list_filter = ('is_active',)
    search_fields = ('item__title', 'sku')
    raw_id_fields = ('item', 'image')
    list_select_related = ('item',)

    @admin.display(description='المتغيّر')
    def label(self, obj):
        return obj.label or 'افتراضي'


@admin.register(PaymentIntent)
class PaymentIntentAdmin(ModelAdmin):
    """Money records are for looking at, not editing: every field that would
    matter is set by the gateway flow, and a hand-edit here would desync the
    row from what the gateway holds."""
    list_display = ('reference', 'user', 'provider', 'purpose', 'amount', 'fee', 'currency',
                    'state', 'applied_at', 'reversed_at', 'created_at')
    list_filter = ('provider', 'state', 'purpose', ('reversed_at', admin.EmptyFieldListFilter))
    search_fields = ('reference', 'provider_payment_id', 'user__username')
    raw_id_fields = ('user', 'deposit')
    list_select_related = ('user',)
    date_hierarchy = 'created_at'
    readonly_fields = tuple(f.name for f in PaymentIntent._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class InstallmentCollectionInline(TabularInline):
    model = InstallmentCollection
    extra = 0
    can_delete = False
    readonly_fields = ('sequence', 'amount', 'collected_at', 'provider_reference')
    fields = readonly_fields


@admin.register(InstallmentPlan)
class InstallmentPlanAdmin(ModelAdmin):
    """خطط التقسيط وطلباته.

    في المسار اليدوي هذا هو مكان العمل: كل سطر «بانتظار مراجعة الإدارة»
    مشترٍ ينتظر مكالمة. زرّ «مراجعة» يفتح رقم الحساب وتفاصيل الحجز ورقم
    الهاتف، والموافقة أو الرفض يمرّان من services.installments.service
    وحدها — لا تعديل حقول، لأن الموافقة هي التي تُكمل الحجز وتحرّك المال.
    """
    list_display = ('reference', 'reservation_link', 'buyer', 'state',
                    'principal', 'qi_amount', 'monthly_amount', 'months', 'card_mask',
                    'created_at', 'review_link')
    list_filter = ('state', 'provider', 'settlement_mode')
    search_fields = ('reference', 'provider_plan_id', 'buyer__username',
                     'buyer__phone', 'card_last4', 'reservation__id')
    raw_id_fields = ('reservation', 'buyer', 'reviewed_by')
    list_select_related = ('buyer', 'reservation')
    date_hierarchy = 'created_at'
    # The full account number is shown on the review page only, while the
    # request is open — never in the generic change form.
    exclude = ('account_number', 'card_token')
    readonly_fields = tuple(f.name for f in InstallmentPlan._meta.fields
                            if f.name not in ('account_number', 'card_token'))
    inlines = [InstallmentCollectionInline]
    actions = ['sync_with_provider']

    @admin.display(description='الحساب')
    def card_mask(self, obj):
        return obj.account_mask

    @admin.display(description='الحجز')
    def reservation_link(self, obj):
        url = reverse('admin:core_reservation_change', args=[obj.reservation_id])
        return format_html('<a href="{}">#{}</a>', url, obj.reservation_id)

    @admin.display(description='')
    def review_link(self, obj):
        if obj.state != InstallmentPlan.STATE_REQUESTED:
            return '—'
        url = reverse('admin:core_installmentplan_review', args=[obj.pk])
        return format_html('<a class="button" href="{}">مراجعة</a>', url)

    def get_urls(self):
        custom = [
            path('<int:pk>/review/', self.admin_site.admin_view(self.review_view),
                 name='core_installmentplan_review'),
        ]
        return custom + super().get_urls()

    def review_view(self, request, pk):
        from .delivery_utils import compute_delivery_fee
        from .services.installments.service import (
            InstallmentReviewError, approve_request, financed_amount, hold_stock, reject_request,
        )
        plan = get_object_or_404(
            InstallmentPlan.objects.select_related(
                'buyer', 'reservation', 'reservation__item',
                'reservation__delivery_location', 'reviewed_by'),
            pk=pk)
        if not request.user.has_perm('core.change_installmentplan'):
            raise PermissionDenied

        if request.method == 'POST' and plan.state == InstallmentPlan.STATE_REQUESTED:
            decision = request.POST.get('decision')
            notes = request.POST.get('admin_notes', '').strip()
            try:
                if decision == 'hold_stock':
                    if hold_stock(plan.pk, reviewed_by=request.user) == 'held':
                        messages.success(request, 'المنتج متوفّر وحُجزت %d قطعة لهذا الطلب. '
                                         'تحقّق الآن من قبول المشتري في كي كارد.'
                                         % plan.reservation.quantity)
                        return redirect('admin:core_installmentplan_review', pk=plan.pk)
                    messages.warning(request, 'نفد المنتج — رُفض الطلب وأُبلغ المشتري.')
                    return redirect('admin:core_installmentplan_changelist')
                elif decision == 'approve':
                    approve_request(plan.pk, reviewed_by=request.user,
                                    provider_reference=request.POST.get('provider_reference', ''),
                                    notes=notes)
                    messages.success(request, 'فُعّل التقسيط واكتمل الحجز #%d.'
                                     % plan.reservation_id)
                    return redirect('admin:core_installmentplan_changelist')
                elif decision == 'reject':
                    reject_request(plan.pk, reviewed_by=request.user, notes=notes)
                    messages.success(request, 'رُفض طلب التقسيط للحجز #%d وأُبلغ المشتري.'
                                     % plan.reservation_id)
                    return redirect('admin:core_installmentplan_changelist')
                else:
                    messages.error(request, 'إجراء غير معروف.')
            except InstallmentReviewError as exc:
                messages.error(request, str(exc))
            plan.refresh_from_db()

        reservation = plan.reservation
        variant = reservation.stock_variant
        stock = variant.quantity if variant is not None else None

        # تفصيل المبلغ للمراجع. كله من الخطة والحجز لا من حساب جديد:
        # الأرقام مجمَّدة لحظة الطلب، وأي اختلاف عن الواقع اليوم يظهر في
        # تحذير amount_changed لا في اختلاف صامت بين سطر وسطر.
        #
        # وأجرة التوصيل تُقرأ **كما مُوِّلت** (principal ناقص ثمن الطلب) لا
        # كما تُحسب الآن: التفصيل يجب أن يجمع إلى المبلغ المكتوب في كي
        # كارد، وسعر المسار قد يكون تغيّر منذ الطلب.
        financed_fee = plan.principal - reservation.total_price
        rep_commission = ((reservation.commission_amount or Decimal('0.00'))
                          if reservation.representative_id else Decimal('0.00'))
        seller_net = max(reservation.total_price
                         - reservation.platform_commission_amount
                         - rep_commission, Decimal('0.00'))
        context = dict(
            self.admin_site.each_context(request),
            title='مراجعة طلب تقسيط — حجز #%d' % reservation.id,
            plan=plan,
            reservation=reservation,
            location=reservation.delivery_location,
            delivery_fee=compute_delivery_fee(reservation),
            current_amount=financed_amount(reservation),
            amount_changed=financed_amount(reservation) != plan.principal,
            device_amount=reservation.total_price,
            financed_delivery_fee=financed_fee,
            # المكتوب في كي كارد يُدوَّر لأعلى دينار، فيُعرض الكسر صريحاً
            # ليجمع العمود بالضبط بدل أن يبقى فرق لا يُفسَّر.
            qi_rounding=(plan.amount_at_qi - plan.principal
                         - plan.platform_fee_amount - plan.merchant_fee_amount),
            qi_total=plan.merchant_fee_amount + plan.customer_fee_amount,
            platform_total=(plan.platform_fee_amount
                            + reservation.platform_commission_amount),
            sale_commission=reservation.platform_commission_amount,
            sale_commission_percent=reservation.platform_commission_percent,
            rep_commission=rep_commission,
            seller_net=seller_net,
            stock=stock,
            stock_short=(stock is not None and not reservation.stock_held
                         and stock < reservation.quantity),
            stock_held=bool(plan.stock_held_at or reservation.stock_held),
            opts=self.model._meta,
        )
        return TemplateResponse(request, 'admin/core/installmentplan/review.html', context)

    @admin.display(description='إعادة السؤال عن الحالة من المموّل (المسار الآلي)')
    def sync_with_provider(self, request, queryset):
        from .services.installments.base import InstallmentError
        from .services.installments.service import sync_plan
        done, failed = 0, 0
        for plan in queryset:
            try:
                sync_plan(plan)
                done += 1
            except InstallmentError:
                failed += 1
        self.message_user(request, 'تمّت مزامنة %d خطة، وفشلت %d' % (done, failed))

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(InstallmentCollection)
class InstallmentCollectionAdmin(ModelAdmin):
    """الأقساط التي أبلغ المموّل عن استقطاعها — للقراءة فقط. تُعرض أيضاً
    داخل صفحة الخطة؛ التسجيل هنا للبحث بها مباشرة."""
    list_display = ('plan', 'sequence', 'amount', 'collected_at', 'provider_reference')
    search_fields = ('plan__reference', 'provider_reference')
    raw_id_fields = ('plan',)
    list_select_related = ('plan',)
    readonly_fields = tuple(f.name for f in InstallmentCollection._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(InstallmentReversal)
class InstallmentReversalAdmin(ModelAdmin):
    """طابور التسوية اليدوية.

    كل سطر غير مؤكَّد هنا يعني: طلب أُلغي أو استُرد، والمموّل ما زال يستقطع
    من راتب المشتري. في المسار اليدوي يبقى السطر «بانتظار التنفيذ» إلى أن
    تُلغى الخطة (أو جزؤها) في منصة كي كارد بمرجعها، ثم يُعلَّم «تمّ يدوياً».
    في المسار الآلي سطر `failed` يُعاد إرساله.
    """
    list_display = ('plan', 'qi_reference', 'amount', 'state', 'reason',
                    'failure_reason', 'created_at')

    @admin.display(description='مرجع كي كارد')
    def qi_reference(self, obj):
        return obj.plan.provider_plan_id or '—'
    list_filter = ('state',)
    search_fields = ('plan__reference', 'provider_reference')
    raw_id_fields = ('plan',)
    list_select_related = ('plan',)
    readonly_fields = tuple(f.name for f in InstallmentReversal._meta.fields)
    actions = ['mark_done_manually', 'retry_reversal']

    @admin.display(description='تمّ الإلغاء يدوياً في منصة كي كارد')
    def mark_done_manually(self, request, queryset):
        from .models import InstallmentReversal as Reversal
        from .services.installments.service import mark_reversal_done
        done = 0
        for row in queryset.exclude(state=Reversal.STATE_CONFIRMED):
            mark_reversal_done(row.pk, reviewed_by=request.user)
            done += 1
        self.message_user(request, 'سُجّل %d إرجاع كمُنفَّذ يدوياً' % done)

    @admin.display(description='إعادة إرسال الإرجاع للمموّل')
    def retry_reversal(self, request, queryset):
        from .models import InstallmentReversal as Reversal
        from .services.installments.service import _is_manual, execute_reversal
        retried = 0
        for row in queryset.filter(state=Reversal.STATE_FAILED).select_related('plan'):
            if _is_manual(row.plan):
                continue  # no API to resend to — use mark_done_manually
            # Back to pending so the same guard that protects a first attempt
            # protects the retry: execute_reversal only acts on pending rows.
            Reversal.objects.filter(pk=row.pk).update(state=Reversal.STATE_PENDING)
            execute_reversal(row.pk)
            retried += 1
        self.message_user(request, 'أُعيد إرسال %d إرجاع' % retried)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


# Live-session bookkeeping rows. Registered so the "every model has an admin"
# rule holds and support can look them up; nothing here is authored by hand.
@admin.register(LiveSessionViewer)
class LiveSessionViewerAdmin(ModelAdmin):
    list_display = ('session', 'user', 'is_watching', 'joined_at', 'last_seen_at')
    raw_id_fields = ('session', 'user')
    list_select_related = ('session', 'user')


@admin.register(LiveSessionBan)
class LiveSessionBanAdmin(ModelAdmin):
    list_display = ('session', 'user', 'banned_by', 'created_at')
    raw_id_fields = ('session', 'user', 'banned_by')
    list_select_related = ('session', 'user', 'banned_by')


@admin.register(LiveSessionModerator)
class LiveSessionModeratorAdmin(ModelAdmin):
    list_display = ('session', 'user', 'added_by', 'created_at')
    raw_id_fields = ('session', 'user', 'added_by')
    list_select_related = ('session', 'user', 'added_by')


@admin.register(UserCategoryAffinity)
class UserCategoryAffinityAdmin(ModelAdmin):
    list_display = ('user', 'category', 'score', 'updated_at')
    raw_id_fields = ('user', 'category')
    list_select_related = ('user', 'category')

    def has_add_permission(self, request):
        return False


@admin.register(ListingView)
class ListingViewAdmin(ModelAdmin):
    """«شاهدتها مؤخراً» and the dashboard's visit counts. Written by the app,
    read here only."""
    list_display = ('user', 'item', 'viewed_at')
    raw_id_fields = ('user', 'item')
    list_select_related = ('user', 'item')
    date_hierarchy = 'viewed_at'

    def has_add_permission(self, request):
        return False


@admin.register(StoreBadge)
class StoreBadgeAdmin(ModelAdmin):
    list_display = ('store', 'kind', 'granted_by', 'granted_at', 'revoked_at')
    list_filter = ('kind', ('revoked_at', admin.EmptyFieldListFilter))
    search_fields = ('store__name', 'store__user__username')
    raw_id_fields = ('store', 'granted_by', 'revoked_by')
    list_select_related = ('store', 'granted_by')
    readonly_fields = ('granted_at',)

    def has_add_permission(self, request):
        # Grant through the store actions so the caps apply.
        return False


class DeliveryRateResource(resources.ModelResource):
    """Excel in / Excel out for the whole tariff: columns company, from,
    to, size, fee. Lets the company hand you a sheet instead of typing
    18×18 governorate pairs by hand."""
    class Meta:
        model = DeliveryRate
        fields = ('id', 'company', 'from_governorate', 'to_governorate', 'package_size', 'fee', 'is_active')
        import_id_fields = ('id',)


@admin.register(DeliveryRate)
class DeliveryRateAdmin(ImportExportModelAdmin, ModelAdmin):
    resource_class = DeliveryRateResource
    import_form_class = ImportForm
    export_form_class = ExportForm
    list_display = ('company', 'from_governorate', 'to_governorate', 'package_size', 'fee', 'is_active', 'updated_at')
    list_filter = ('company', 'is_active', 'package_size', 'from_governorate', 'to_governorate')
    list_editable = ('fee', 'is_active')
    search_fields = ('company__name',)
    raw_id_fields = ('company',)
    list_select_related = ('company',)


@admin.register(Campaign)
class CampaignAdmin(ModelAdmin):
    """أيّ كتيّب ينجح: من فتح، ومن ضغط التحميل، وكم لكل نسخة موزّعة."""
    list_display = ('code', 'name', 'audience', 'visitors', 'opens', 'clicks',
                    'click_rate', 'per_copy', 'last_week', 'printed_copies', 'is_active')
    list_filter = ('audience', 'is_active')
    list_editable = ('printed_copies',)
    search_fields = ('code', 'name')

    def get_readonly_fields(self, request, obj=None):
        # الرمز مطبوع على الورق؛ تغييره يُميت كل نسخة وُزّعت.
        return ('code',) if obj else ()

    def has_delete_permission(self, request, obj=None):
        # الحذف يمحو أرقام الكتيّب ويُضيّع المقارنة؛ is_active يكفي للإيقاف.
        return False

    def get_queryset(self, request):
        week = timezone.now() - timedelta(days=7)
        new_scan = Q(events__kind=CampaignEvent.SCAN, events__is_new=True)
        click = Q(events__kind=CampaignEvent.CLICK)
        return super().get_queryset(request).annotate(
            n_opens=Count('events', filter=Q(events__kind=CampaignEvent.SCAN)),
            n_visitors=Count('events', filter=new_scan),
            n_print=Count('events', filter=new_scan & Q(events__source=CampaignEvent.QR)),
            n_week=Count('events', filter=new_scan & Q(events__created_at__gte=week)),
            n_clicks=Count('events', filter=click),
            n_android=Count('events', filter=click & Q(events__platform=CampaignEvent.ANDROID)),
            n_ios=Count('events', filter=click & Q(events__platform=CampaignEvent.IOS)),
        )

    @admin.display(description='زوّار', ordering='n_visitors')
    def visitors(self, obj):
        return obj.n_visitors

    @admin.display(description='مرات الفتح', ordering='n_opens')
    def opens(self, obj):
        return obj.n_opens

    @admin.display(description='ضغط التحميل', ordering='n_clicks')
    def clicks(self, obj):
        return f'{obj.n_clicks} (أندرويد {obj.n_android} · آيفون {obj.n_ios})'

    @admin.display(description='ضغط لكل ١٠٠ زائر')
    def click_rate(self, obj):
        return f'{obj.n_clicks * 100 / obj.n_visitors:.0f}' if obj.n_visitors else '—'

    @admin.display(description='مسح لكل ١٠٠ نسخة')
    def per_copy(self, obj):
        # كتيّب وُزّعت منه ألف نسخة لا يُقارَن بعدد مسحاته بكتيّب من مئة.
        return f'{obj.n_print * 100 / obj.printed_copies:.1f}' if obj.printed_copies else '—'

    @admin.display(description='زوّار آخر ٧ أيام', ordering='n_week')
    def last_week(self, obj):
        return obj.n_week


@admin.register(CampaignEvent)
class CampaignEventAdmin(ModelAdmin):
    """سجلّ للقراءة: رقم يُعدَّل باليد لا يُبنى عليه قرار."""
    list_display = ('created_at', 'campaign', 'kind', 'platform', 'source', 'is_new')
    list_filter = ('campaign', 'kind', 'platform', 'source')
    list_select_related = ('campaign',)
    date_hierarchy = 'created_at'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(UserBlock)
class UserBlockAdmin(ModelAdmin):
    """Who blocked whom in the chats. Theirs to lift, so only to read here."""
    list_display = ('blocker', 'blocked', 'created_at')
    search_fields = ('blocker__username', 'blocked__username')
    list_select_related = ('blocker', 'blocked')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class _ReadOnlyAdmin(ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DisputeReply)
class DisputeReplyAdmin(_ReadOnlyAdmin):
    """Read in the dispute's own page (resolve_view); here for searching."""
    list_display = ('dispute', 'author', 'text', 'created_at')
    search_fields = ('author__username', 'text')
    list_select_related = ('dispute', 'author')


@admin.register(DisputeImage)
class DisputeImageAdmin(_ReadOnlyAdmin):
    list_display = ('reply', 'image')
    list_select_related = ('reply',)
