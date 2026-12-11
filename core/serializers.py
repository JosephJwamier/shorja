"""
ReSell Trust - Django REST Framework Serializers
ENHANCED: Updated to support new Location tracking, Storage Fees, and Transfer features
"""
from datetime import timedelta
from django.conf import settings
from django.utils import timezone
from decimal import Decimal
from rest_framework import serializers
from django.contrib.auth import get_user_model
import re
import uuid

from .phone_utils import to_e164
from django.db.models import Q
from .uploads import validate_image
from .models import (
    Item, ItemImage, ItemVariant, FixedPriceListing, AuctionListing,
    Bid, Reservation, Representative, ItemTransfer, Category,
    UserStore, Rating, Transaction, Chat, Message, Dispute, Report,
    Location, ItemLocationHistory, StorageFeePayment, Notification,
    ProductReview, StoreReview, StoreFollow, StoreCoupon, CouponCollection,
    LiveSession, LiveSessionItem, LiveSessionComment, LiveSessionViewer,
    LiveSessionModerator, LiveSessionBan,
    Reel, ReelLike, ReelComment, ReelView,
    InstallmentPlan,
)
from .services.open_sellers import is_open
from .services.support import SUPPORT_USERNAME

User = get_user_model()


def viewer_of(context):
    """Who this payload is being built for.

    An explicit context['viewer'] wins: a sign-in response is the user's own
    data, but its request is still anonymous (the tokens are in the response
    being built). Otherwise it is the request's user. None means nobody, and
    every privacy check below treats nobody as a stranger.
    """
    viewer = context.get('viewer')
    if viewer is not None:
        return viewer
    return getattr(context.get('request'), 'user', None)


def _is_self_or_staff(viewer, owner_id):
    """The person themself, or staff allowed to look people up."""
    if viewer is None or not getattr(viewer, 'is_authenticated', False):
        return False
    from .permissions import staff_may
    return viewer.id == owner_id or staff_may(viewer, 'view_user')


def store_badges_of(user):
    """Badge kinds of the user's store, [] when they have none. Used wherever
    a seller is shown next to something they sell."""
    store = getattr(user, 'store', None) if user is not None else None
    if store is None:
        return []
    return store.badge_kinds()


def store_name_of(user):
    """The name a seller trades under, '' without an active store."""
    store = getattr(user, 'store', None) if user is not None else None
    return store.name if store is not None and store.is_active else ''


def check_display_name(value, field=None):
    from .reserved_names import poses_as_platform
    if poses_as_platform(value):
        message = 'هذا الاسم محجوز للمنصة'
        raise serializers.ValidationError({field: message} if field else message)
    return value


def check_username(value):
    from .reserved_names import is_reserved_username
    if is_reserved_username(value):
        raise serializers.ValidationError('هذا الاسم محجوز')
    return value


def auction_starting_price_floor(value):
    """An auction opens at no less than settings.AUCTION_MIN_STARTING_PRICE
    (and never under the price floor of any sale)."""
    value = at_least_min_price(value)
    floor = Decimal(str(settings.AUCTION_MIN_STARTING_PRICE))
    if value is not None and value < floor:
        raise serializers.ValidationError('أقل سعر افتتاحي للمزاد %s د.ع' % '{:,.0f}'.format(floor))
    return value


def auction_increment_floor(value):
    """Every bid adds at least settings.AUCTION_MIN_INCREMENT."""
    floor = Decimal(str(settings.AUCTION_MIN_INCREMENT))
    if value is not None and value < floor:
        raise serializers.ValidationError('أقل زيادة للمزايدة %s د.ع' % '{:,.0f}'.format(floor))
    return value


def at_least_min_price(value):
    """No sale below settings.MIN_ITEM_PRICE (see store_badges.store_stats)."""
    floor = Decimal(str(settings.MIN_ITEM_PRICE))
    if value is not None and value < floor:
        raise serializers.ValidationError('أقل سعر مسموح %s د.ع' % '{:,.0f}'.format(floor))
    return value


class UserSerializer(serializers.ModelSerializer):
    """User serializer"""
    avatar_url = serializers.SerializerMethodField()
    store_badges = serializers.SerializerMethodField()
    store_name = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ['id', 'username', 'first_name', 'last_name', 'email', 'phone', 'trust_score',
                  'total_sales', 'total_purchases', 'email_verified',
                  'phone_verified', 'identity_verified', 'date_joined',
                  'avatar', 'avatar_url', 'bio', 'date_of_birth', 'gender', 'store_badges',
                  'store_name']
        read_only_fields = ['trust_score', 'total_sales', 'total_purchases',
                            'email_verified', 'phone_verified', 'identity_verified',
                            'store_badges', 'date_joined']

    def validate(self, attrs):
        if self.instance is not None and ('first_name' in attrs or 'last_name' in attrs):
            first = attrs.get('first_name', self.instance.first_name)
            last = attrs.get('last_name', self.instance.last_name)
            if (first, last) != (self.instance.first_name, self.instance.last_name) \
                    and not self.instance.is_staff:
                check_display_name('%s %s' % (first or '', last or ''), 'first_name')
        # Where a reset would go, so adding one counts as changing it.
        # See identity_proof.
        request = self.context.get('request')
        if self.instance is not None and request is not None:
            for field in ('phone', 'email'):
                before = getattr(self.instance, field) or ''
                if field in attrs and (attrs[field] or '').lower() != before.lower():
                    from .identity_proof import require_proof
                    require_proof(request)
                    break
        return attrs

    def validate_phone(self, value):
        # As at sign-up: canonical, and a taken number is a field error, not
        # the database's.
        if not value:
            return None
        canonical = to_e164(value)
        if not canonical:
            raise serializers.ValidationError(
                'رقم هاتف عراقي غير صالح — يجب أن يبدأ بـ 075 أو 077 أو 078 أو 079')
        taken = User.objects.filter(phone=canonical)
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError('هذا الرقم مسجّل في حساب آخر')
        return canonical

    def validate_username(self, value):
        # Someone already holding the name may still save the rest of a form.
        if self.instance is not None and value == self.instance.username:
            return value
        return check_username(value)

    # Fields that identify or reach the person. Shown only to the account
    # itself and to staff; stripped for everyone else, because this serializer
    # is nested read-only inside ~30 public views (items, stores, auctions,
    # chats, reviews...). A single GET /api/items/ used to return every
    # seller's email and phone to an anonymous caller.
    _PRIVATE_FIELDS = ('email', 'phone', 'date_of_birth', 'gender')

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not _is_self_or_staff(viewer_of(self.context), getattr(instance, 'id', None)):
            for field in self._PRIVATE_FIELDS:
                data.pop(field, None)
        return data

    def get_store_badges(self, obj):
        try:
            return store_badges_of(obj)
        except Exception:  # the store relation can be missing on stubs/fakes
            return []

    def get_store_name(self, obj):
        try:
            return store_name_of(obj)
        except Exception:  # same stubs/fakes as above
            return ''

    def get_avatar_url(self, obj):
        """Get full URL for avatar"""
        if obj.avatar:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.avatar.url)
            return obj.avatar.url
        return None

    def update(self, instance, validated_data):
        # Changing the verified address means the old verification no longer
        # vouches for it — require re-verification.
        if 'email' in validated_data and validated_data['email'] != instance.email:
            instance.email_verified = False
        if 'phone' in validated_data and validated_data['phone'] != instance.phone:
            instance.phone_verified = False
            # A first number is not a swap.
            if instance.phone:
                instance.phone_changed_at = timezone.now()
        gender_changed = ('gender' in validated_data
                          and validated_data['gender'] != instance.gender)
        user = super().update(instance, validated_data)
        if gender_changed:
            # The home page was ordered for who they were a minute ago.
            from .models import forget_home_ranking
            forget_home_ranking(user)
        return user


# NEW: Location Serializers
class LocationSerializer(serializers.ModelSerializer):
    """Location serializer"""
    user = UserSerializer(read_only=True)
    full_address = serializers.SerializerMethodField()

    class Meta:
        model = Location
        fields = [
            'id', 'user', 'location_type', 'name', 'address_line1',
            'address_line2', 'city', 'state', 'postal_code', 'country',
            'latitude', 'longitude', 'contact_person', 'contact_phone',
            'notes', 'is_primary', 'is_active', 'full_address',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['user', 'created_at', 'updated_at']

    def get_full_address(self, obj):
        return obj.get_full_address()

    # What a stranger may not see. The default is an item's location — often
    # the seller's home: the street address, its label and the on-site
    # contact are dropped. The exact pin stays: the "near me" map places each
    # item where it is, by the owner's decision (2026-11-15). Owners and
    # staff see everything; so do a reservation's own parties for its
    # delivery address (see party_location), and the delivery company reads
    # its own serializer.
    _PRIVATE_FIELDS = (
        'name', 'address_line1', 'address_line2', 'postal_code',
        'contact_person', 'contact_phone', 'notes', 'full_address',
    )

    def _sees_everything(self, obj):
        if self.context.get('show_full_location'):
            return True
        return _is_self_or_staff(viewer_of(self.context), getattr(obj, 'user_id', None))

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if not self._sees_everything(instance):
            for field in self._PRIVATE_FIELDS:
                data.pop(field, None)
        return data


class StoreLocationSerializer(LocationSerializer):
    """A store's location is its shop front, and the store page exists to
    show it: the address stays public too. Only the on-site contact and the
    owner's private notes are withheld from visitors."""
    _PRIVATE_FIELDS = ('contact_person', 'contact_phone', 'notes')


def party_location(reservation, context):
    """A reservation's delivery address, in full for the reservation's own
    parties — the buyer typed it, and the selling side (owner, current holder,
    representative) has to know where the order goes — and the stranger's
    view for anyone else."""
    location = reservation.delivery_location
    if location is None:
        return None
    viewer = viewer_of(context)
    item = reservation.item
    parties = {reservation.buyer_id, reservation.representative_id,
               item.owner_id, item.current_holder_id} - {None}
    is_party = (viewer is not None and getattr(viewer, 'is_authenticated', False)
                and viewer.id in parties)
    return LocationSerializer(
        location, context={**context, 'show_full_location': is_party}).data


class LocationCreateUpdateSerializer(serializers.ModelSerializer):
    """Serializer for creating/updating locations"""

    class Meta:
        model = Location
        fields = [
            'location_type', 'name', 'address_line1', 'address_line2',
            'city', 'state', 'postal_code', 'country', 'latitude',
            'longitude', 'contact_person', 'contact_phone', 'notes',
            'is_primary', 'is_active'
        ]

    def validate(self, data):
        """Ensure only one primary location per user"""
        user = self.context.get('request').user
        is_primary = data.get('is_primary', False)

        # A paid order still waiting to be sent was priced to this governorate.
        # Moving the saved address under it would ship across the country for
        # the price of across town; the order's own address change re-prices.
        state = data.get('state')
        if self.instance is not None and state and state != self.instance.state:
            if Reservation.objects.filter(
                    delivery_location=self.instance, status='completed').exclude(
                    delivery_orders__direction='outbound').exists():
                raise serializers.ValidationError({
                    'state': 'هذا العنوان مستعمل في طلب مدفوع لم يُرسل بعد — أضف عنواناً جديداً '
                             'وغيّر عنوان الطلب منه'})

        if is_primary:
            # If setting as primary, check if updating existing or creating new
            instance = self.instance
            if instance:
                # Updating - unset other primary locations
                Location.objects.filter(
                    user=user,
                    is_primary=True
                ).exclude(id=instance.id).update(is_primary=False)
            else:
                # Creating new - unset all other primary locations
                Location.objects.filter(
                    user=user,
                    is_primary=True
                ).update(is_primary=False)

        return data


class ItemLocationHistorySerializer(serializers.ModelSerializer):
    """Item location history serializer"""
    location = LocationSerializer(read_only=True)
    moved_by = UserSerializer(read_only=True)

    class Meta:
        model = ItemLocationHistory
        fields = ['id', 'item', 'location', 'moved_by', 'moved_at', 'notes']
        read_only_fields = ['item', 'location', 'moved_by', 'moved_at']


class CategorySerializer(serializers.ModelSerializer):
    """Category serializer"""
    image_url = serializers.SerializerMethodField()
    has_products = serializers.SerializerMethodField()

    class Meta:
        model = Category
        fields = [
            'id', 'name', 'name_ar', 'slug', 'parent', 'icon',
            'image', 'image_url', 'order', 'is_active', 'has_products',
            # Its own tag, not the inherited one: an item embeds its category,
            # and walking up to the parent there is a query per item. The app
            # has both levels in hand when it needs the inherited one.
            'audience',
        ]
        extra_kwargs = {'image': {'write_only': True}}

    def get_image_url(self, obj):
        if obj.image:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.image.url)
            return obj.image.url
        return None

    def get_has_products(self, obj):
        # يعتمد على `active_category_ids`/`children_map` اللذين يحقنهما
        # CategoryViewSet.get_serializer_context دفعة واحدة للقائمة كاملة
        # (بدل استعلام لكل تصنيف). عند غياب السياق — مثل تضمين هذا الـ
        # serializer داخل category التابعة لعنصر (Item) — نرجّع None بدل
        # تنفيذ استعلام إضافي لكل عنصر.
        active_ids = self.context.get('active_category_ids')
        if active_ids is None:
            return None
        if obj.id in active_ids:
            return True
        children_map = self.context.get('children_map') or {}
        return any(child_id in active_ids for child_id in children_map.get(obj.id, []))


class ItemImageSerializer(serializers.ModelSerializer):
    """Item image serializer"""

    class Meta:
        model = ItemImage
        fields = ['id', 'image', 'order', 'created_at']


class ItemVariantSerializer(serializers.ModelSerializer):
    """One sellable combination. `effective_price` resolves the override so
    the app never has to know the fallback rule."""
    effective_price = serializers.SerializerMethodField()
    image_url = serializers.SerializerMethodField()

    class Meta:
        model = ItemVariant
        fields = ['id', 'attributes', 'sku', 'quantity', 'price', 'cost_price',
                  'effective_price', 'image', 'image_url', 'is_active']
        read_only_fields = ['id', 'effective_price', 'image_url']
        extra_kwargs = {'price': {'min_value': Decimal('0.01'), 'validators': [at_least_min_price]},
                        'cost_price': {'min_value': Decimal('0')}}

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Cost is the seller's business: strip it for anyone who isn't the
        # owner (this serializer also feeds the public product page).
        request = self.context.get('request')
        user_id = getattr(getattr(request, 'user', None), 'id', None)
        if user_id is None or instance.item.owner_id != user_id:
            data.pop('cost_price', None)
        return data

    def get_effective_price(self, obj):
        return obj.effective_price

    def get_image_url(self, obj):
        if not obj.image_id or not obj.image.image:
            return None
        request = self.context.get('request')
        url = obj.image.image.url
        return request.build_absolute_uri(url) if request else url


MAX_VARIANTS = 100
MAX_DESCRIPTION = 5000


def check_description(value):
    if len(value or '') > MAX_DESCRIPTION:
        raise serializers.ValidationError('الوصف %d حرف كحد أقصى' % MAX_DESCRIPTION)
    return value


def validate_options_and_variants(options, variants):
    """Shared by create and update.

    Guarantees the invariant the stock code relies on: every variant's
    attributes name exactly the option axes, with values the option actually
    offers. A variant for a colour the seller never declared would be
    unreachable from the picker and its stock silently unsellable."""
    options = options or []
    if len(options) > 5 or len(variants or []) > MAX_VARIANTS:
        raise serializers.ValidationError(
            {'variants': 'المنتج يقبل %d تركيبة و5 خيارات كحد أقصى' % MAX_VARIANTS})
    names = []
    for opt in options:
        if not isinstance(opt, dict) or not str(opt.get('name', '')).strip():
            raise serializers.ValidationError({'options': 'كل خيار يحتاج اسماً'})
        values = [str(v).strip() for v in opt.get('values', []) if str(v).strip()]
        if not values:
            raise serializers.ValidationError(
                {'options': 'الخيار "%s" بلا قيم' % opt['name']})
        if len(values) > MAX_VARIANTS or any(len(v) > 100 for v in values):
            raise serializers.ValidationError({'options': 'قيم الخيار كثيرة أو طويلة جداً'})
        if len(set(values)) != len(values):
            raise serializers.ValidationError(
                {'options': 'قيم مكرّرة في الخيار "%s"' % opt['name']})
        opt['name'] = str(opt['name']).strip()
        opt['values'] = values
        names.append(opt['name'])
    if len(set(names)) != len(names):
        raise serializers.ValidationError({'options': 'أسماء خيارات مكرّرة'})

    allowed = {o['name']: set(o['values']) for o in options}
    seen = set()
    for v in variants or []:
        attrs = v.get('attributes') or {}
        if set(attrs.keys()) != set(allowed.keys()):
            msg = ('كل متغيّر يجب أن يحدّد قيمة لكل خيار: ' + '، '.join(allowed)
                   if allowed else 'المنتج بلا خيارات فلا يقبل صفات')
            raise serializers.ValidationError({'variants': msg})
        for k, val in attrs.items():
            if str(val) not in allowed[k]:
                raise serializers.ValidationError(
                    {'variants': 'القيمة "%s" ليست من قيم الخيار "%s"' % (val, k)})
        key = tuple(sorted((k, str(val)) for k, val in attrs.items()))
        if key in seen:
            raise serializers.ValidationError({'variants': 'متغيّر مكرّر: %s' % dict(attrs)})
        seen.add(key)
    return options


def decode_json_form_fields(data, keys=('options', 'variants')):
    """Multipart can only carry strings, so a form-based client sends the
    nested structures JSON-encoded. Decode before field validation runs."""
    import json
    if hasattr(data, 'dict'):
        data = data.dict()
    else:
        data = dict(data)
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            try:
                data[key] = json.loads(value)
            except ValueError:
                raise serializers.ValidationError({key: 'JSON غير صالح'})
    return data


def _variant_key(attrs):
    return tuple(sorted((k, str(v)) for k, v in (attrs or {}).items()))


def apply_variant_set(item, variants):
    """Makes the item's variants match `variants` (the seller's full table).

    Rows are matched by attributes, not id, so an edit screen can resend the
    whole grid. A combination that disappears is deleted when nothing refers
    to it and deactivated otherwise — reservations and transfers PROTECT the
    row, and a sold combination must stay readable in order history. A
    deactivated row that comes back is simply reactivated."""
    existing = {_variant_key(v.attributes): v for v in item.variants.all()}
    keep = set()
    for data in variants:
        key = _variant_key(data.get('attributes'))
        keep.add(key)
        current = existing.get(key)
        if current is None:
            ItemVariant.objects.create(item=item, **data)
            continue
        for field in ('quantity', 'price', 'cost_price', 'sku', 'image'):
            if field in data:
                setattr(current, field, data[field])
        current.is_active = data.get('is_active', True)
        current.save()
    for key, current in existing.items():
        if key in keep:
            continue
        if current.reservations.exists() or current.transfers.exists():
            current.is_active = False
            current.quantity = 0
            current.save(update_fields=['is_active', 'quantity'])
        else:
            current.delete()
    item.sync_stock_from_variants()


def abroad_brief(item):
    """What a card or product page needs to say «من الصين ✈ 20–45 يوماً».
    None for an item that is already in Iraq."""
    if not item.ships_from_abroad:
        return None
    return {
        'country': item.origin_country,
        'min_days': item.abroad_min_days,
        'max_days': item.abroad_max_days,
    }


ABROAD_WRITE_KEYS = ('ships_from_abroad', 'origin_country', 'abroad_min_days',
                     'abroad_max_days', 'abroad_receiving_location_id')


def validate_abroad_terms(attrs, instance, owner):
    """The «يُشحن من الخارج» fields, checked as a whole.

    Shared by item create and edit. An edit that does not touch any of them
    is left alone: a receiving address the seller later deleted must not
    block renaming the product. Turning the flag off clears the rest, so an
    item is never half-abroad. Turned on, every piece the buyer is shown or
    the courier needs has to be there — a pre-order with no receiving point
    in Iraq can be paid for and never delivered."""
    if not any(k in attrs for k in ABROAD_WRITE_KEYS):
        return attrs

    def current(name):
        if name in attrs:
            return attrs[name]
        return getattr(instance, name, None) if instance is not None else None

    location_given = 'abroad_receiving_location_id' in attrs
    location_id = attrs.pop('abroad_receiving_location_id', None)

    if not current('ships_from_abroad'):
        attrs.update(ships_from_abroad=False, origin_country='', abroad_min_days=None,
                     abroad_max_days=None, abroad_receiving_location=None)
        return attrs

    errors = {}
    if instance is not None and getattr(instance, 'auction_listing', None) is not None:
        errors['ships_from_abroad'] = 'المنتج معروض بالمزاد، والمزاد لا يشمل الشحن من الخارج'

    country = (current('origin_country') or '').strip()
    if not country:
        errors['origin_country'] = 'اختر البلد الذي يُشحن منه المنتج'

    low, high = current('abroad_min_days'), current('abroad_max_days')
    if not low or low < 1:
        errors['abroad_min_days'] = 'أقل مدة للوصول يوم واحد على الأقل'
    elif not high or high < low:
        errors['abroad_max_days'] = 'أقصى مدة للوصول لا تكون أقل من أقل مدة'
    elif high > settings.ABROAD_MAX_DAYS:
        errors['abroad_max_days'] = 'أقصى مدة للوصول %d يوماً' % settings.ABROAD_MAX_DAYS

    if location_given:
        location = (Location.objects.filter(id=location_id, user=owner, is_active=True).first()
                    if location_id else None)
    else:
        location = getattr(instance, 'abroad_receiving_location', None) if instance else None
    if location is None or not location.is_active:
        errors['abroad_receiving_location_id'] = 'اختر عنوان استلام البضاعة داخل العراق'

    if errors:
        raise serializers.ValidationError(errors)
    attrs.update(ships_from_abroad=True, origin_country=country,
                 abroad_receiving_location=location)
    return attrs


class ItemListSerializer(serializers.ModelSerializer):
    """Lightweight serializer for home screen item cards"""
    name = serializers.CharField(source='title')
    image = serializers.SerializerMethodField()
    price = serializers.SerializerMethodField()
    original_price = serializers.SerializerMethodField()
    discount_percentage = serializers.SerializerMethodField()
    currency = serializers.SerializerMethodField()
    has_options = serializers.SerializerMethodField()
    abroad = serializers.SerializerMethodField()

    class Meta:
        model = Item
        fields = [
            'id', 'name', 'image', 'price', 'original_price', 'discount_percentage',
            'sold_count', 'rating', 'currency', 'has_options', 'abroad',
        ]

    def get_abroad(self, obj):
        return abroad_brief(obj)

    def get_has_options(self, obj):
        # Lets the card say 'يبدأ من' when price varies by combination.
        return bool(obj.options)

    def get_image(self, obj):
        first_image = min(obj.images.all(), key=lambda i: i.order, default=None)
        if not first_image:
            return None
        request = self.context.get('request')
        url = first_image.image.url
        return request.build_absolute_uri(url) if request else url

    def get_price(self, obj):
        fixed_listing = getattr(obj, 'fixed_listing', None)
        if fixed_listing:
            return fixed_listing.price
        auction_listing = getattr(obj, 'auction_listing', None)
        if auction_listing:
            return auction_listing.current_price
        return None

    def get_original_price(self, obj):
        fixed_listing = getattr(obj, 'fixed_listing', None)
        return fixed_listing.original_price if fixed_listing else None

    def get_discount_percentage(self, obj):
        fixed_listing = getattr(obj, 'fixed_listing', None)
        return fixed_listing.discount_percentage if fixed_listing else 0

    def get_currency(self, obj):
        return 'IQD'


def largest_order(attrs, instance):
    """The most one order could take once `attrs` are saved. One order is one
    combination, so with options it is the fullest variant's stock."""
    if attrs.get('variants'):
        return max(int(v.get('quantity') or 0) for v in attrs['variants'])
    if 'quantity' in attrs and not (instance is not None and instance.options
                                    and 'options' not in attrs):
        return attrs['quantity']
    if instance is None:
        return 1
    from django.db.models import Max
    return instance.variants.filter(is_active=True).aggregate(m=Max('quantity'))['m'] or 0


def check_min_order(minimum, largest):
    """The seller's minimum order may not ask for more than one order can get."""
    if minimum > max(largest, 1):
        raise serializers.ValidationError(
            {'min_order_quantity': f'أقل كمية للطلب أكبر من المتوفّر ({largest})'})


class ItemSerializer(serializers.ModelSerializer):
    """Item serializer - ENHANCED with location tracking"""
    owner = UserSerializer(read_only=True)
    current_holder = UserSerializer(read_only=True)
    images = ItemImageSerializer(many=True, read_only=True)
    category = CategorySerializer(read_only=True)
    category_id = serializers.PrimaryKeyRelatedField(
        queryset=Category.objects.all(),
        source='category',
        write_only=True
    )
    current_location = LocationSerializer(read_only=True)
    location_history = ItemLocationHistorySerializer(many=True, read_only=True)
    distance_km = serializers.SerializerMethodField()
    price = serializers.SerializerMethodField()
    original_price = serializers.SerializerMethodField()
    discount_percentage = serializers.SerializerMethodField()
    # 'fixed' / 'auction' / null: the app's «منتجاتي» offers the price editor
    # for a fixed-price item only — on an auction it could only fail.
    listing_type = serializers.SerializerMethodField()
    total_reviews = serializers.SerializerMethodField()
    representative_info = serializers.SerializerMethodField()
    is_favorited = serializers.SerializerMethodField()
    variants = ItemVariantSerializer(many=True, required=False)
    abroad = serializers.SerializerMethodField()
    abroad_receiving_location_id = serializers.IntegerField(
        write_only=True, required=False, allow_null=True)
    abroad_receiving_location = serializers.SerializerMethodField()
    # Moving the item from the edit screen. Read-only `current_location`
    # answers where it is; this is the way to change it.
    current_location_id = serializers.IntegerField(write_only=True, required=False)

    class Meta:
        model = Item
        fields = [
            'id', 'owner', 'current_holder', 'title', 'name_ar', 'description',
            'category', 'category_id', 'condition', 'quantity', 'min_order_quantity', 'status',
            'audience',
            'options', 'variants',
            'ships_from_abroad', 'origin_country', 'abroad_min_days', 'abroad_max_days',
            'abroad_receiving_location_id', 'abroad_receiving_location', 'abroad',
            'package_size', 'warranty_days',
            'price', 'original_price', 'discount_percentage', 'listing_type',
            'rating', 'sold_count', 'total_reviews',
            'is_daily_deal', 'is_favorited',
            'current_location', 'current_location_id', 'location_history', 'images',
            'distance_km', 'created_at', 'updated_at', 'representative_info'
        ]
        # is_daily_deal is the platform's pick, made in the admin.
        read_only_fields = ['owner', 'current_holder', 'status', 'current_location',
                            'rating', 'sold_count', 'is_daily_deal']

    def to_internal_value(self, data):
        data = decode_json_form_fields(data)
        # The app's edit screen sends the section as `category`, as the add
        # screen does. Here `category` is the nested read-only answer, so the
        # value was dropped without a word and the seller told it was saved.
        # Builds already in people's hands still send it that way.
        if 'category_id' not in data and isinstance(data.get('category'), (str, int)):
            data['category_id'] = data.pop('category')
        return super().to_internal_value(data)

    def validate_description(self, value):
        return check_description(value)

    def validate_current_location_id(self, value):
        """The seller's own saved places only: an item shows its location's pin
        to everyone, so someone else's id would publish where they live."""
        request = self.context.get('request')
        if not Location.objects.filter(
                id=value, user=getattr(request, 'user', None), is_active=True).exists():
            raise serializers.ValidationError('العنوان غير موجود')
        return value

    def validate(self, attrs):
        # Options and the variant table travel together: changing the axes
        # without the rows would leave stock on combinations that no longer
        # exist, so a request that touches one must carry both.
        if 'options' in attrs or 'variants' in attrs:
            options = attrs.get('options') or []
            variants = attrs.get('variants')
            if 'options' not in attrs:
                raise serializers.ValidationError({'options': 'أرسل الخيارات مع المتغيّرات'})
            if options and not variants:
                raise serializers.ValidationError(
                    {'variants': 'منتج بخيارات يحتاج متغيّراً واحداً على الأقل'})
            attrs['options'] = validate_options_and_variants(options, variants or [])
            attrs['variants'] = variants or []
        # Only a new minimum is checked against the stock: an untouched one
        # may sit above what is left after sales (Item.order_floor).
        minimum = attrs.get('min_order_quantity')
        if minimum is not None and (self.instance is None
                                    or minimum != self.instance.min_order_quantity):
            check_min_order(minimum, largest_order(attrs, self.instance))
        owner = self.instance.owner if self.instance is not None else None
        return validate_abroad_terms(attrs, self.instance, owner)

    def get_abroad(self, obj):
        return abroad_brief(obj)

    def get_abroad_receiving_location(self, obj):
        """The receiving point is the seller's business — their agent's or
        warehouse's address. Only the owner (to edit it) sees it; the courier
        gets it on the delivery order."""
        user = viewer_of(self.context)
        if (not obj.ships_from_abroad or obj.abroad_receiving_location_id is None
                or user is None or user.id != obj.owner_id):
            return None
        loc = obj.abroad_receiving_location
        return {'id': loc.id, 'name': loc.name, 'city': loc.city, 'state': loc.state}

    def update(self, instance, validated_data):
        """Item.quantity is derived, so a quantity edit is really a stock
        edit on the item's single default variant — the seller's edit screen
        has always sent it and must keep working. With options the total
        comes from the table and a bare `quantity` is ignored."""
        variants = validated_data.pop('variants', None)
        options_given = 'options' in validated_data
        quantity = validated_data.pop('quantity', None)
        moved_to = validated_data.pop('current_location_id', None)
        item = super().update(instance, validated_data)

        if moved_to is not None and item.current_location_id != moved_to:
            # Kept in the item's trail like a move from «تحديث الموقع».
            request = self.context.get('request')
            ItemLocationHistory.objects.create(
                item=item, location_id=moved_to, moved_by=getattr(request, 'user', None))
            item.current_location_id = moved_to
            item.save(update_fields=['current_location'])

        if options_given:
            if not item.options:
                # Back to a plain item: one default row holding the stock.
                total = quantity if quantity is not None else item.quantity
                variants = [{'attributes': {}, 'quantity': total}]
            apply_variant_set(item, variants)
        elif quantity is not None and not item.options:
            default = item.default_variant
            if default is None:
                ItemVariant.objects.create(item=item, attributes={}, quantity=quantity)
            else:
                default.quantity = quantity
                default.save(update_fields=['quantity'])
            item.sync_stock_from_variants()
        return item

    def get_representative_info(self, obj):
        """
        Populated only when the view passes a `representative_by_item_id` map
        in context (e.g. a store's public item listing) — lets the buyer's
        app route the reservation through the representative so the
        commission gets attributed. None everywhere else.
        """
        rep_map = self.context.get('representative_by_item_id')
        if not rep_map:
            return None
        rep = rep_map.get(obj.id)
        if not rep:
            return None
        return {
            'representative_assignment_id': rep.id,
            'representative_username': rep.representative.username,
            'commission_percentage': str(rep.commission_percentage),
        }

    def get_price(self, obj):
        fixed_listing = getattr(obj, 'fixed_listing', None)
        if fixed_listing:
            return fixed_listing.price
        auction_listing = getattr(obj, 'auction_listing', None)
        if auction_listing:
            return auction_listing.current_price
        return None

    def get_listing_type(self, obj):
        if getattr(obj, 'fixed_listing', None) is not None:
            return 'fixed'
        if getattr(obj, 'auction_listing', None) is not None:
            return 'auction'
        return None

    def get_original_price(self, obj):
        fixed_listing = getattr(obj, 'fixed_listing', None)
        return fixed_listing.original_price if fixed_listing else None

    def get_discount_percentage(self, obj):
        fixed_listing = getattr(obj, 'fixed_listing', None)
        return fixed_listing.discount_percentage if fixed_listing else 0

    def get_total_reviews(self, obj):
        # One item can appear many times on a page (an order, its dispute...).
        counts = self.context.setdefault('_item_reviews', {})
        if obj.pk not in counts:
            counts[obj.pk] = obj.product_reviews.count()
        return counts[obj.pk]

    def get_distance_km(self, obj):
        return getattr(obj, 'distance_km', None)

    def get_is_favorited(self, obj):
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        favorites = self.context.get('_favorite_item_ids')
        if favorites is None:
            favorites = set(request.user.favorites.values_list('item_id', flat=True))
            self.context['_favorite_item_ids'] = favorites
        return obj.pk in favorites


class ItemCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating items.

    `options` + `variants` are optional. Omit both and the item gets a single
    default variant carrying `quantity`, exactly like every item did before
    variants existed — so the existing add-item flow keeps working untouched."""
    current_location_id = serializers.IntegerField(required=False, allow_null=True)
    options = serializers.JSONField(required=False)
    variants = ItemVariantSerializer(many=True, required=False)
    abroad_receiving_location_id = serializers.IntegerField(required=False, allow_null=True)

    class Meta:
        model = Item
        fields = ['title', 'description', 'category', 'condition', 'quantity',
                  'min_order_quantity', 'audience',
                  'package_size', 'warranty_days', 'current_location_id',
                  'options', 'variants',
                  'ships_from_abroad', 'origin_country', 'abroad_min_days',
                  'abroad_max_days', 'abroad_receiving_location_id']

    def to_internal_value(self, data):
        return super().to_internal_value(decode_json_form_fields(data))

    def validate(self, attrs):
        options = attrs.get('options') or []
        variants = attrs.get('variants') or []
        if options and not variants:
            raise serializers.ValidationError(
                {'variants': 'منتج بخيارات يحتاج متغيّراً واحداً على الأقل'})
        attrs['options'] = validate_options_and_variants(options, variants)
        check_min_order(attrs.get('min_order_quantity', 1), largest_order(attrs, None))
        request = self.context.get('request')
        return validate_abroad_terms(attrs, None, getattr(request, 'user', None))

    def validate_description(self, value):
        return check_description(value)

    def validate_current_location_id(self, value):
        if value:
            request = self.context.get('request')
            try:
                Location.objects.get(id=value, user=request.user, is_active=True)
                return value
            except Location.DoesNotExist:
                raise serializers.ValidationError('العنوان غير موجود')
        return value

    def create(self, validated_data):
        current_location_id = validated_data.pop('current_location_id', None)
        variants = validated_data.pop('variants', None)
        item = super().create(validated_data)
        if current_location_id:
            location = Location.objects.get(id=current_location_id)
            item.current_location = location
            item.save(update_fields=['current_location'])

        # The post_save signal already gave the item a default variant (see
        # signals.py). With real options supplied, that placeholder is replaced
        # by the combinations the seller defined; without them it is exactly
        # the single variant a plain item should have.
        if variants:
            item.variants.all().delete()
            for v in variants:
                ItemVariant.objects.create(item=item, **v)
        item.sync_stock_from_variants()
        return item


class ItemUpdateLocationSerializer(serializers.Serializer):
    """Serializer for updating item location"""
    current_location_id = serializers.IntegerField()
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate_current_location_id(self, value):
        request = self.context.get('request')
        try:
            Location.objects.get(id=value, user=request.user, is_active=True)
            item = self.context.get('item')
            if item and request.user not in [item.owner, item.current_holder]:
                raise serializers.ValidationError('لا يمكنك نقل هذا المنتج')
            return value
        except Location.DoesNotExist:
            raise serializers.ValidationError('العنوان غير موجود')


class FixedPriceListingSerializer(serializers.ModelSerializer):
    """Fixed price listing serializer — full detail"""
    item = ItemSerializer(read_only=True)
    discount_percentage = serializers.SerializerMethodField()

    class Meta:
        model = FixedPriceListing
        fields = ['id', 'item', 'price', 'original_price', 'discount_percentage',
                  'deposit_percentage', 'deposit_amount', 'is_active', 'created_at']
        read_only_fields = ['deposit_amount', 'item']

    def get_discount_percentage(self, obj):
        return obj.discount_percentage

    def validate_price(self, value):
        """Ensure price is positive"""
        if value <= 0:
            raise serializers.ValidationError('السعر أكبر من صفر')
        return at_least_min_price(value)

    def validate_original_price(self, value):
        """Ensure the reference price (if set) is positive"""
        if value is not None and value <= 0:
            raise serializers.ValidationError('السعر الأصلي أكبر من صفر')
        return value

    def validate(self, attrs):
        """When a discount reference price is set, the actual price must be lower than it.
        Falls back to the existing instance values for fields not present in a partial update.

        A new price sent without an original price, at or above the stored one,
        ends that old discount instead of being refused: the seller changed
        the price, and a reference left from a past discount is not a reason
        to say no. (The app never sends the original price once the discount
        is switched off, so every raise used to fail.)"""
        if ('price' in attrs and 'original_price' not in attrs and self.instance is not None
                and self.instance.original_price is not None
                and attrs['price'] >= self.instance.original_price):
            attrs['original_price'] = None
        price = attrs.get('price', getattr(self.instance, 'price', None))
        original_price = attrs.get('original_price', getattr(self.instance, 'original_price', None))
        if original_price is not None and price is not None and price >= original_price:
            raise serializers.ValidationError({
                'price': 'السعر بعد الخصم يجب أن يكون أقل من السعر قبل الخصم'
            })
        return attrs


class FixedPriceListingCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating/updating fixed price listings"""

    class Meta:
        model = FixedPriceListing
        fields = ['price', 'original_price', 'deposit_percentage']
        extra_kwargs = {'original_price': {'required': False, 'allow_null': True}}

    def validate_deposit_percentage(self, value):
        """Ensure deposit percentage is between 0 and 100"""
        if value < 0 or value > 100:
            raise serializers.ValidationError('نسبة العربون بين 0 و 100')
        return value

    def validate_price(self, value):
        """Ensure price is positive"""
        if value <= 0:
            raise serializers.ValidationError('السعر أكبر من صفر')
        return at_least_min_price(value)

    def validate_original_price(self, value):
        """Ensure the reference price (if set) is positive"""
        if value is not None and value <= 0:
            raise serializers.ValidationError('السعر الأصلي أكبر من صفر')
        return value

    def validate(self, attrs):
        """When a discount reference price is set, the actual price must be lower than it"""
        price = attrs.get('price')
        original_price = attrs.get('original_price')
        if original_price is not None and price is not None and price >= original_price:
            raise serializers.ValidationError({
                'price': 'يجب أن يكون السعر أقل من السعر الأصلي عند وضع خصم'
            })
        return attrs


class BidSerializer(serializers.ModelSerializer):
    """Auction bid serializer"""
    bidder = UserSerializer(read_only=True)

    class Meta:
        model = Bid
        fields = ['id', 'auction', 'bidder', 'amount', 'deposit_paid',
                  'is_winning', 'created_at']
        read_only_fields = ['deposit_paid', 'is_winning']

    def validate_amount(self, value):
        """Validate bid amount"""
        auction = self.context.get('auction')
        if not auction:
            return value

        if value < auction.current_price + auction.minimum_increment:
            raise serializers.ValidationError(
                f"أقل مزايدة {auction.current_price + auction.minimum_increment} د.ع"
            )

        return value


class CreateBidSerializer(serializers.Serializer):
    """Serializer for creating a bid"""
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError('المزايدة أكبر من صفر')
        return value


class AuctionListingSerializer(serializers.ModelSerializer):
    """Auction listing serializer"""
    item = ItemSerializer(read_only=True)
    winner = UserSerializer(read_only=True)
    bids = BidSerializer(many=True, read_only=True)
    bid_count = serializers.SerializerMethodField()
    time_remaining = serializers.SerializerMethodField()
    is_reminder_set = serializers.SerializerMethodField()
    my_auto_bid = serializers.SerializerMethodField()

    class Meta:
        model = AuctionListing
        fields = ['id', 'item', 'starting_price', 'current_price',
                  'minimum_increment', 'bid_deposit', 'start_time',
                  'end_time', 'status', 'winner', 'bids', 'bid_count',
                  'time_remaining', 'created_at', 'is_reminder_set', 'my_auto_bid']

    def _viewer(self):
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        return user if user is not None and user.is_authenticated else None

    def get_is_reminder_set(self, obj):
        """«ذكّرني» already asked, and not yet sent."""
        user = self._viewer()
        if user is None:
            return False
        if hasattr(obj, '_reminder_set'):  # annotated by AuctionViewSet
            return obj._reminder_set
        return obj.reminders.filter(user=user, sent_at__isnull=True).exists()

    def get_my_auto_bid(self, obj):
        """The viewer's own auto-bid ceiling, if one is still bidding."""
        user = self._viewer()
        if user is None:
            return None
        if hasattr(obj, '_my_auto_bids'):  # prefetched by AuctionViewSet
            row = obj._my_auto_bids[0] if obj._my_auto_bids else None
        else:
            row = obj.auto_bids.filter(user=user, is_active=True).first()
        return {'max_amount': str(row.max_amount), 'is_active': True} if row else None

    def get_bid_count(self, obj):
        return len(obj.bids.all())

    def get_time_remaining(self, obj):
        if obj.status == 'active':
            remaining = obj.end_time - timezone.now()
            return int(remaining.total_seconds())
        return 0


def _check_bid_deposit(attrs, auction=None):
    """The deposit is the first part of the price: one larger than the lowest
    possible win cannot be."""
    deposit = attrs.get('bid_deposit', getattr(auction, 'bid_deposit', None))
    starting = attrs.get('starting_price', getattr(auction, 'starting_price', None))
    if deposit > starting:
        raise serializers.ValidationError(
            {'bid_deposit': 'عربون المزايدة لا يمكن أن يتجاوز السعر الافتتاحي.'})


MAX_AUCTION_LENGTH = timedelta(days=30)


class AuctionListingCreateSerializer(serializers.ModelSerializer):
    """Create auction listing serializer"""

    class Meta:
        model = AuctionListing
        fields = [
            'starting_price',
            'minimum_increment',
            'bid_deposit',
            'start_time',
            'end_time',
        ]

    def validate_starting_price(self, value):
        if value <= Decimal('0'):
            raise serializers.ValidationError('السعر الافتتاحي أكبر من صفر')
        return auction_starting_price_floor(value)

    def validate_minimum_increment(self, value):
        if value <= Decimal('0'):
            raise serializers.ValidationError('الحد الأدنى للزيادة أكبر من صفر')
        return auction_increment_floor(value)

    def validate_bid_deposit(self, value):
        if value < Decimal('0'):
            raise serializers.ValidationError('العربون لا يكون سالباً')
        return value

    def validate(self, attrs):
        now = timezone.now()
        # A partial update sends only what changed; the rest is the auction's.
        start_time = attrs.get('start_time') or getattr(self.instance, 'start_time', None)
        end_time = attrs.get('end_time') or getattr(self.instance, 'end_time', None)

        if start_time >= end_time:
            raise serializers.ValidationError(
                {"end_time": "يجب أن يكون وقت الانتهاء بعد وقت البدء"}
            )

        if end_time <= now:
            raise serializers.ValidationError(
                {"end_time": "يجب أن يكون وقت الانتهاء في المستقبل"}
            )

        # Bidders' deposits sit for as long as it runs.
        if end_time > max(start_time, now) + MAX_AUCTION_LENGTH or start_time > now + MAX_AUCTION_LENGTH:
            raise serializers.ValidationError(
                {'end_time': 'مدة المزاد %d يوماً كحد أقصى' % MAX_AUCTION_LENGTH.days})

        _check_bid_deposit(attrs, self.instance)

        return attrs

    def create(self, validated_data):
        """Status is derived automatically"""
        now = timezone.now()
        start_time = validated_data['start_time']
        end_time = validated_data['end_time']

        if start_time > now:
            status = 'upcoming'
        elif start_time <= now < end_time:
            status = 'active'
        else:
            raise serializers.ValidationError('انتهى وقت المزاد')

        validated_data['status'] = status
        validated_data['current_price'] = validated_data['starting_price']

        return super().create(validated_data)


# NEW: Storage Fee Payment Serializer
class StorageFeePaymentSerializer(serializers.ModelSerializer):
    """Storage fee payment serializer"""
    transfer = serializers.PrimaryKeyRelatedField(read_only=True)
    is_overdue = serializers.SerializerMethodField()
    days_until_due = serializers.SerializerMethodField()

    class Meta:
        model = StorageFeePayment
        fields = [
            'id', 'transfer', 'amount', 'period_start', 'period_end',
            'due_date', 'status', 'paid_at', 'is_overdue', 'days_until_due',
            'created_at'
        ]
        read_only_fields = ['transfer', 'created_at', 'paid_at']

    def get_is_overdue(self, obj):
        return obj.is_overdue()

    def get_days_until_due(self, obj):
        if obj.status == 'paid':
            return None
        delta = obj.due_date - timezone.now()
        return delta.days if delta.days > 0 else 0


def _latest_leg(reservation, direction=None):
    """The newest delivery leg, off the prefetched list when there is one."""
    return max((o for o in reservation.delivery_orders.all()
                if direction is None or o.direction == direction),
               key=lambda o: (o.assigned_at, o.pk), default=None)


def _active_company(context):
    """One answer for the whole response, not one query per row."""
    if '_active_company' not in context:
        from .delivery_utils import get_active_delivery_company
        context['_active_company'] = get_active_delivery_company()
    return context['_active_company']


class ReservationSerializer(serializers.ModelSerializer):
    """Reservation serializer - ENHANCED with transfer support"""
    item = ItemSerializer(read_only=True)
    buyer = UserSerializer(read_only=True)
    representative = UserSerializer(read_only=True)
    delivery_location = serializers.SerializerMethodField()
    related_transfer = serializers.PrimaryKeyRelatedField(read_only=True)
    time_remaining = serializers.SerializerMethodField()
    has_dispute = serializers.SerializerMethodField()
    dispute_status = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()
    can_approve = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    coupon_code = serializers.SerializerMethodField()
    coupon_paid_by = serializers.SerializerMethodField()
    is_negotiated_price = serializers.SerializerMethodField()
    live_session = serializers.PrimaryKeyRelatedField(read_only=True)
    live_session_item = serializers.PrimaryKeyRelatedField(read_only=True)
    auction = serializers.PrimaryKeyRelatedField(read_only=True)
    seller_net = serializers.SerializerMethodField()
    proof_screenshot = serializers.SerializerMethodField()
    delivery_order = serializers.SerializerMethodField()
    can_send_to_delivery = serializers.SerializerMethodField()
    can_request_payment_release = serializers.SerializerMethodField()
    installment = serializers.SerializerMethodField()

    can_pay_deposit = serializers.SerializerMethodField()
    can_hand_over = serializers.SerializerMethodField()
    can_mark_goods_returned = serializers.SerializerMethodField()
    abroad = serializers.SerializerMethodField()
    merge_key = serializers.SerializerMethodField()

    class Meta:
        model = Reservation
        fields = [
            'abroad', 'merge_key', 'ship_separately',
            'can_pay_deposit', 'can_hand_over', 'handed_over_at',
            'can_mark_goods_returned', 'goods_returned_at',
            'id', 'item', 'buyer', 'quantity', 'deposit_amount', 'total_price',
            'status', 'reserved_at', 'expires_at', 'completed_at',
            'is_deposit_only', 'amount_charged',
            'buyer_approved', 'buyer_approved_at', 'seller_cancellation_approved',
            'payment_released_to_seller', 'payment_released_at',
            'representative', 'representative_assignment', 'commission_amount',
            'commission_paid', 'commission_paid_at',
            'is_transfer_resale', 'related_transfer', 'original_owner_commission',
            'delivery_location', 'delivery_fee', 'warranty_days',
            'platform_commission_percent', 'platform_commission_amount', 'seller_net',
            'coupon_discount', 'coupon_code', 'platform_subsidy', 'coupon_paid_by',
            'is_negotiated_price',
            'live_session', 'live_session_item', 'auction', 'proof_screenshot',
            'time_remaining', 'has_dispute', 'dispute_status',
            'can_cancel', 'can_approve', 'payment_status',
            'delivery_order', 'can_send_to_delivery', 'can_request_payment_release',
            'installment',
        ]
        # Every one of these transitions has its own guarded action
        # (create_reservation/complete/cancel/approve_and_release_payment/...);
        # none of it should be settable through a plain PATCH.
        read_only_fields = [
            'quantity', 'deposit_amount', 'total_price', 'status',
            'reserved_at', 'expires_at', 'completed_at', 'is_deposit_only',
            'buyer_approved', 'buyer_approved_at', 'seller_cancellation_approved',
            'payment_released_to_seller', 'payment_released_at',
            'representative_assignment', 'commission_amount',
            'commission_paid', 'commission_paid_at',
            'is_transfer_resale', 'original_owner_commission',
            'coupon_discount', 'platform_subsidy', 'delivery_fee', 'warranty_days',
            'platform_commission_percent', 'platform_commission_amount', 'seller_net',
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # The product as it was ordered, not as its seller rewrote it since.
        if data.get('item') and instance.item_snapshot:
            data['item'].update({f: instance.item_snapshot[f] for f in instance.SNAPSHOT_FIELDS
                                 if f in instance.item_snapshot and f in data['item']})
        return data

    def get_installment(self, obj):
        return _reservation_installment(obj)

    def get_abroad(self, obj):
        """Everything the order's timeline and its buttons need for an order
        shipped from abroad; None for any other order.

        The expected window counts from payment once there is one, and from
        now before it — so the pending order shows the same dates the product
        page did when the buyer tapped «احجز»."""
        if not obj.ships_from_abroad:
            return None
        start = obj.completed_at or timezone.now()
        user = viewer_of(self.context)
        is_seller = user is not None and user.id in (obj.item.owner_id, obj.item.current_holder_id)
        paid_and_open = obj.status == 'completed' and not obj.payment_released_to_seller
        return {
            'country': obj.origin_country,
            'min_days': obj.abroad_min_days,
            'max_days': obj.abroad_max_days,
            'expected_from': timezone.localdate(
                start + timedelta(days=obj.abroad_min_days or 0)).isoformat(),
            'expected_to': timezone.localdate(
                start + timedelta(days=obj.abroad_max_days or 0)).isoformat(),
            'stage': obj.abroad_stage,
            'shipped_at': obj.abroad_shipped_at,
            'tracking_number': obj.abroad_tracking_number or None,
            'carrier': obj.abroad_carrier or None,
            'arrived_at': obj.abroad_arrived_at,
            'ship_by': obj.abroad_ship_by,
            'refund_from': obj.abroad_refund_from,
            'is_late': obj.abroad_is_late(),
            'terms_accepted_at': obj.abroad_terms_accepted_at,
            # Tracking can be corrected until the goods reach Iraq.
            'can_mark_shipped': is_seller and paid_and_open and not obj.abroad_arrived_at,
            'can_mark_arrived': (is_seller and paid_and_open and bool(obj.abroad_shipped_at)
                                 and not obj.abroad_arrived_at),
        }

    def get_can_pay_deposit(self, obj):
        """Only with a courier to collect the rest at the door."""
        from .delivery_utils import get_active_delivery_company
        if obj.status != 'pending':
            return False
        return get_active_delivery_company() is not None

    def get_delivery_location(self, obj):
        return party_location(obj, self.context)

    def get_seller_net(self, obj):
        """What the seller will receive: price minus the platform's cut and
        the representative's commission. The seller's own figure (and staff's),
        so the buyer's payload carries no number here."""
        user = viewer_of(self.context)
        if user is not None and not (
                getattr(user, 'is_staff', False)
                or user.id in (obj.item.owner_id, obj.item.current_holder_id)):
            return None
        net = obj.total_price - obj.platform_commission_amount
        if obj.representative_id and obj.commission_amount:
            net -= obj.commission_amount
        # The platform pays its own coupon's discount to the seller at
        # release (wallet_utils.pay_coupon_subsidy): it is the seller's too.
        net += obj.platform_subsidy or Decimal('0')
        return str(max(net, Decimal('0')).quantize(Decimal('0.01')))

    def get_coupon_paid_by(self, obj):
        """Whose money the coupon's discount is, for the order card:
        'platform', 'representative' (a coupon from their own store, out of
        their commission) or 'seller'. None without a coupon."""
        if not obj.coupon_discount:
            return None
        if obj.platform_subsidy:
            return 'platform'
        collection = obj.applied_coupon
        if (obj.representative_id and collection is not None
                and collection.coupon.store.user_id == obj.representative_id):
            return 'representative'
        return 'seller'

    def get_coupon_code(self, obj):
        if obj.applied_coupon_id:
            return obj.applied_coupon.coupon.code
        return None

    def get_proof_screenshot(self, obj):
        if not obj.proof_screenshot:
            return None
        request = self.context.get('request')
        return request.build_absolute_uri(obj.proof_screenshot.url) if request else obj.proof_screenshot.url

    def get_is_negotiated_price(self, obj):
        return obj.applied_offer_id is not None

    def get_time_remaining(self, obj):
        if obj.status == 'pending':
            remaining = obj.expires_at - timezone.now()
            return int(remaining.total_seconds()) if remaining.total_seconds() > 0 else 0
        return 0

    def get_has_dispute(self, obj):
        return bool(obj.disputes.all())

    def get_dispute_status(self, obj):
        dispute = max(obj.disputes.all(), key=lambda d: d.created_at, default=None)
        if dispute:
            return {
                'id': dispute.id,
                'status': dispute.status,
                'reason': dispute.reason,
                'title': dispute.title
            }
        return None

    def get_can_cancel(self, obj):
        """Mirrors ReservationViewSet.cancel's actual eligibility rules for
        whichever role (buyer or seller) the requesting user plays on this
        reservation, so the client can gate the cancel button per-user."""
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        if user is None or not user.is_authenticated:
            return False
        # 'confirmed' is the final settled state — no longer cancellable by
        # either side, matching ReservationViewSet.cancel.
        if obj.status not in ('pending', 'completed'):
            return False
        if obj.buyer_id == user.id:
            return obj.can_buyer_cancel()
        if obj.item.owner_id == user.id or obj.item.current_holder_id == user.id:
            # Not once the delivery company has already picked the item up
            # from the seller — matches ReservationViewSet.cancel.
            outbound = _latest_leg(obj, 'outbound')
            if outbound and outbound.status != 'assigned':
                return False
            return True
        return False

    def get_can_approve(self, obj):
        """Only the buyer may confirm receipt and release payment, and only
        while there's still something to release.

        Requires the buyer to have actually confirmed physical receipt of
        the item first — the outbound DeliveryOrder must have reached
        'confirmed' via DeliveryOrderViewSet.confirm_receipt — unless there's
        no active delivery company at all (the old direct hand-off flow,
        where paying is the only fulfilment step; same distinction as
        get_can_request_payment_release below). Without this, a reservation
        the seller hasn't even shipped yet (no outbound DeliveryOrder
        exists) would fall through to the plain 'completed' check and offer
        approval the moment payment clears, before the buyer has anything
        in hand.
        """
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        if user is None or obj.buyer_id != user.id:
            return False
        outbound = _latest_leg(obj, 'outbound')
        if outbound:
            if outbound.status != 'confirmed':
                # Once a delivery company is handling this sale, the buyer must
                # first confirm physical receipt via the delivery order itself
                # (DeliveryOrderViewSet.confirm_receipt) before payment release
                # becomes an available choice — releasing money before the buyer
                # has even confirmed they hold the item defeats the escrow.
                return False
        elif obj.is_deposit_only:
            # The rest is cash at the door: approve_and_release_payment refuses
            # it until a courier has collected that (code needs_delivery).
            return False
        elif _active_company(self.context) is not None and not obj.handed_over_at:
            # A delivery company is available and will eventually carry this
            # sale — the seller just hasn't sent it off yet (send_to_delivery
            # not called), so the buyer has nothing in hand to confirm. Handed
            # over in person, they have.
            return False
        return (
            obj.status == 'completed'
            and not obj.buyer_approved
            and not obj.payment_released_to_seller
        )

    def get_delivery_order(self, obj):
        """The most recent delivery leg (outbound or a return) for this
        reservation, if the seller ever sent it to the delivery company."""
        delivery_order = _latest_leg(obj)
        if not delivery_order:
            return None
        # With the context: what the seller owes the courier is not the buyer's to see.
        return DeliveryOrderSerializer(delivery_order, context=self.context).data

    def get_can_send_to_delivery(self, obj):
        """Mirrors ReservationViewSet.send_to_delivery's eligibility rules —
        seller-only, while paid and not already handed off, and only if
        there's actually an active delivery company to hand it to."""
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        if user is None:
            return False
        is_seller = obj.item.owner_id == user.id or obj.item.current_holder_id == user.id
        if not is_seller or obj.status != 'completed' or not obj.delivery_location_id:
            return False
        if not _active_company(self.context):
            return False
        if obj.abroad_dispatch_refusal():
            return False
        return _latest_leg(obj, 'outbound') is None

    def get_merge_key(self, obj):
        """Orders with the same key leave in one delivery trip with one fee —
        the buyer's paid orders from one seller to one address, while none has
        left yet (delivery_utils.merge_key). The app groups them by it; a
        split-off order keeps its key so the seller can put it back."""
        if obj.status != 'completed':
            return None
        from .delivery_utils import merge_key
        return merge_key(obj, self.context.setdefault('_pickup_cache', {}))

    def get_can_mark_goods_returned(self, obj):
        """Mirrors ReservationViewSet.goods_returned — the seller's."""
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        if user is None or user.id not in (obj.item.owner_id, obj.item.current_holder_id):
            return False
        return obj.goods_return_refusal() is None

    def get_can_hand_over(self, obj):
        """Mirrors ReservationViewSet.hand_over — the seller's, while
        Reservation.hand_over_refusal has nothing to say."""
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        if user is None or user.id not in (obj.item.owner_id, obj.item.current_holder_id):
            return False
        return obj.hand_over_refusal() is None

    def get_can_request_payment_release(self, obj):
        """
        Mirrors ReservationViewSet.request_payment_release's eligibility
        rules — seller-only, while payment is still held. This is just a
        notification nudge, not a money movement (the buyer still has to
        explicitly approve, or 7 days have to pass) — can_approve is what
        actually gates the money.

        Visibility still tracks the delivery hand-off though: once a
        delivery company is in the picture, nudging the buyer before the
        seller has even sent the item off is premature — the seller's own
        fulfilment step is send_to_delivery, not payment itself. So this
        stays hidden until an outbound DeliveryOrder exists, unless there's
        no active delivery company to send it to in the first place (the
        old direct hand-off flow, where paying is the only fulfilment step).
        """
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        if user is None:
            return False
        is_seller = obj.item.owner_id == user.id or (
            obj.item.current_holder_id == user.id and obj.is_transfer_resale
        )
        if not is_seller or obj.status != 'completed' or obj.payment_released_to_seller:
            return False
        if _latest_leg(obj, 'outbound') is not None or obj.handed_over_at:
            return True
        return _active_company(self.context) is None

    def get_payment_status(self, obj):
        if obj.payment_released_to_seller:
            return {
                'status': 'released',
                'released_at': obj.payment_released_at,
                'message': 'حُرّرت الدفعة للبائع'
            }
        elif obj.buyer_approved:
            return {
                'status': 'approved_pending_release',
                'approved_at': obj.buyer_approved_at,
                'message': 'وافق المشتري، والدفعة قيد التحرير'
            }
        elif obj.status == 'completed' and obj.received_at:
            days_remaining = obj.warranty_days - (timezone.now() - obj.received_at).days
            return {
                'status': 'held',
                'days_remaining': max(0, days_remaining),
                'message': f'الدفعة محجوزة، وتُحرَّر تلقائياً بعد {max(0, days_remaining)} يوماً أو بموافقتك الآن'
            }
        elif obj.status == 'completed' and obj.completed_at:
            return {
                'status': 'held',
                'days_remaining': None,
                'message': 'الدفعة محجوزة، وتبدأ مدة تحريرها عند وصول المنتج أو بموافقتك'
            }
        elif obj.status == 'refunded':
            return {
                'status': 'refunded',
                'message': 'رُدّت الدفعة للمشتري'
            }
        else:
            return {
                'status': 'pending',
                'message': 'لم تُدفع بعد'
            }


class CreateReservationSerializer(serializers.Serializer):
    """Serializer for creating a reservation"""
    item_id = serializers.IntegerField()
    # Required when the item has options; resolved to the default variant
    # otherwise. Older clients that never send it keep working for plain
    # items and get a clear error — not silently the wrong colour — for
    # items that do have options.
    variant_id = serializers.IntegerField(required=False, allow_null=True)
    quantity = serializers.IntegerField(default=1, min_value=1)
    delivery_location_id = serializers.IntegerField(required=False, allow_null=True)
    coupon_collection_id = serializers.IntegerField(required=False, allow_null=True)
    offer_message_id = serializers.IntegerField(required=False, allow_null=True)
    # The buyer ticked «أعرف أن هذا طلب مسبق يصل خلال…». Required for an item
    # shipped from abroad (see abroad_consent_refusal in views).
    abroad_terms_accepted = serializers.BooleanField(required=False, default=False)

    def validate_item_id(self, value):
        try:
            item = Item.objects.get(id=value)
            if item.status not in ['active', 'reserved'] or not is_open(item.owner):
                raise serializers.ValidationError('المنتج غير متاح للحجز')
            return value
        except Item.DoesNotExist:
            raise serializers.ValidationError('المنتج غير موجود')

    def validate_quantity(self, value):
        if value < 1:
            raise serializers.ValidationError('الكمية واحد على الأقل')
        return value

    def validate_delivery_location_id(self, value):
        if value:
            request = self.context.get('request')
            try:
                Location.objects.get(id=value, user=request.user, is_active=True)
                return value
            except Location.DoesNotExist:
                raise serializers.ValidationError('عنوان التوصيل غير موجود')
        return value


class DisputeSerializer(serializers.ModelSerializer):
    """Dispute serializer"""
    item = ItemSerializer(read_only=True)
    reservation = ReservationSerializer(read_only=True)
    complainant = UserSerializer(read_only=True)
    defendant = UserSerializer(read_only=True)
    can_resolve = serializers.SerializerMethodField()
    replies = serializers.SerializerMethodField()
    can_reply = serializers.SerializerMethodField()

    class Meta:
        model = Dispute
        fields = [
            'id', 'item', 'reservation', 'complainant', 'defendant',
            'title', 'description', 'reason', 'status', 'admin_notes',
            'resolution', 'resolution_action', 'goods_back', 'refund_amount', 'outbound_payer', 'return_payer',
            'created_at', 'resolved_at', 'can_resolve', 'replies', 'can_reply',
        ]
        # Output only: the decision and the admin's notes are written by
        # DisputeViewSet.resolve, never by either party.
        read_only_fields = fields

    def get_replies(self, obj):
        request = self.context.get('request')

        def url(image):
            return request.build_absolute_uri(image.url) if request else image.url
        return [{
            'id': r.id, 'author': r.author_id, 'text': r.text, 'created_at': r.created_at,
            'is_complainant': r.author_id == obj.complainant_id,
            'images': [url(i.image) for i in r.images.all()],
        } for r in obj.replies.all()]

    def get_can_reply(self, obj):
        user = viewer_of(self.context)
        return obj.status in ('open', 'investigating') and getattr(user, 'id', None) in (
            obj.complainant_id, obj.defendant_id)

    def get_can_resolve(self, obj):
        return obj.status in ['open', 'investigating']


from .models import DeliveryOrder


class DeliveryOrderSerializer(serializers.ModelSerializer):
    """
    Delivery order serializer. Intentionally exposes only what the company
    needs to fulfil the leg (contact/address, item summary, cash to
    collect) — no buyer/seller wallet or pricing data.
    """
    reservation = serializers.PrimaryKeyRelatedField(read_only=True)
    batch = serializers.PrimaryKeyRelatedField(read_only=True)
    from_maps_url = serializers.SerializerMethodField()
    to_maps_url = serializers.SerializerMethodField()

    class Meta:
        model = DeliveryOrder
        fields = [
            'id', 'reservation', 'batch', 'direction', 'status',
            'from_name', 'from_phone', 'from_address', 'from_lat', 'from_lng', 'from_maps_url',
            'from_governorate',
            'to_name', 'to_phone', 'to_address', 'to_lat', 'to_lng', 'to_maps_url',
            'item_summary', 'quantity', 'special_notes', 'cash_to_collect',
            'cash_collected', 'cash_collected_at', 'delivery_fee',
            # What the company actually keeps and what it must hand over:
            # it nets its own share out of the collected cash, so showing
            # only the gross cash_to_collect would misstate both.
            'platform_commission_amount', 'company_fee_share', 'cash_due_to_platform',
            'collect_from_seller', 'failure_reason', 'fee_kept_on_refusal', 'company_name',
            'assigned_at', 'picked_up_at', 'delivered_at', 'confirmed_at', 'refused_at',
        ]
        read_only_fields = fields

    company_fee_share = serializers.SerializerMethodField()
    fee_kept_on_refusal = serializers.SerializerMethodField()
    collect_from_seller = serializers.SerializerMethodField()
    # Whose courier comes, now that there may be several companies.
    company_name = serializers.CharField(source='company.name', read_only=True, default='')

    def get_collect_from_seller(self, obj):
        """On goods coming back: what the courier should take from the seller
        when handing them over, as their wallet did not cover the trips
        (core/money/dues.py). Not the buyer's to see."""
        if obj.direction != 'return' or obj.status not in ('picked_up', 'delivered'):
            return '0.00'
        request = self.context.get('request')
        if request is not None and request.user == obj.reservation.buyer:
            return '0.00'
        from .money import dues
        return str(dues.total(dues.at_handover(obj)))

    @staticmethod
    def get_fee_kept_on_refusal(obj):
        """What refusing with no complaint costs a buyer who prepaid, beside
        the deposit: the app says it before they refuse. Nothing unless the
        company's terms put its trip on the buyer, and nothing with a deposit
        only, where the trip comes out of the deposit itself."""
        from .services.trip_terms import kept_on_refusal
        return '0.00' if obj.reservation.is_deposit_only else str(kept_on_refusal(obj))

    @staticmethod
    def get_company_fee_share(obj):
        """The company's own earnings for this trip: the gross fee minus
        الشورجة's frozen cut. On COD this is what it keeps out of the cash
        on the spot; on a prepaid order it is credited to its wallet when
        the sale is released. A trip back earns only when a dispute sent the
        goods: its fee waits (trip_held) until they reach the seller."""
        if obj.direction == 'return':
            if obj.trip_paid is not None:
                return str(obj.trip_paid)
            from .services.trip_terms import after_cut
            return str(after_cut(obj, obj.trip_held or Decimal('0.00')))
        return str(obj.delivery_fee - obj.platform_commission_amount)

    @staticmethod
    def _maps_url(lat, lng, address):
        """
        A link any maps app/site can open — coordinates when we have them
        (precise pin), otherwise the free-text address as a search query.
        The `q=` format works universally (Google Maps, and most map apps
        register as a handler for it too) without needing a native SDK.
        """
        import urllib.parse
        if lat is not None and lng is not None:
            query = f'{lat},{lng}'
        elif address:
            query = address
        else:
            return None
        return f'https://www.google.com/maps/search/?api=1&query={urllib.parse.quote(query)}'

    def get_from_maps_url(self, obj):
        return self._maps_url(obj.from_lat, obj.from_lng, obj.from_address)

    def get_to_maps_url(self, obj):
        return self._maps_url(obj.to_lat, obj.to_lng, obj.to_address)


class CreateDisputeSerializer(serializers.Serializer):
    """Serializer for creating a dispute"""
    item_id = serializers.IntegerField()
    reservation_id = serializers.IntegerField(required=False, allow_null=True)
    title = serializers.CharField(max_length=200)
    description = serializers.CharField(max_length=5000)
    reason = serializers.CharField(max_length=100, required=False, allow_blank=True)

    def validate_item_id(self, value):
        try:
            Item.objects.get(id=value)
            return value
        except Item.DoesNotExist:
            raise serializers.ValidationError('المنتج غير موجود')

    def validate_reservation_id(self, value):
        if value is not None:
            try:
                Reservation.objects.get(id=value)
                return value
            except Reservation.DoesNotExist:
                raise serializers.ValidationError('الطلب غير موجود')
        return value

    def validate(self, data):
        item_id = data.get('item_id')
        reservation_id = data.get('reservation_id')

        if reservation_id:
            try:
                reservation = Reservation.objects.get(id=reservation_id)
                if reservation.item.id != item_id:
                    raise serializers.ValidationError(
                        'الطلب لا يخص هذا المنتج'
                    )
            except Reservation.DoesNotExist:
                raise serializers.ValidationError('الطلب غير موجود')

        return data


class ResolveDisputeSerializer(serializers.Serializer):
    """Serializer for resolving a dispute"""
    resolution = serializers.CharField()
    resolution_action = serializers.ChoiceField(
        choices=[
            ('refund_buyer', 'Refund to Buyer'),
            ('refund_less_deposit', 'Refund Less the Deposit'),
            ('partial_refund', 'Partial Refund'),
            ('pay_seller', 'Pay Seller'),
            ('no_action', 'No Action'),
        ]
    )
    admin_notes = serializers.CharField(required=False, allow_blank=True)
    partial_refund_amount = serializers.DecimalField(
        max_digits=14,
        decimal_places=2,
        required=False,
        allow_null=True
    )
    # partial_refund: whether the goods go back to the seller.
    goods_back = serializers.BooleanField(required=False, default=False)
    # The goods go back: who pays the delivery company for each trip, and
    # whether cash changed hands at the door (services.disputes.resolve_dispute
    # says which of them the order needs).
    outbound_payer = serializers.ChoiceField(choices=Dispute.PAYER_CHOICES, required=False, allow_blank=True, default='')
    return_payer = serializers.ChoiceField(choices=Dispute.PAYER_CHOICES, required=False, allow_blank=True, default='')
    cash_taken = serializers.BooleanField(required=False, allow_null=True, default=None)

    def validate(self, data):
        if data.get('resolution_action') == 'partial_refund':
            if not data.get('partial_refund_amount'):
                raise serializers.ValidationError(
                    "اكتب مبلغ الاسترداد الجزئي"
                )
            if data['partial_refund_amount'] <= 0:
                raise serializers.ValidationError(
                    'مبلغ الاسترداد أكبر من صفر'
                )
        return data


class DisputeUpdateSerializer(serializers.Serializer):
    """Serializer for updating dispute status"""
    status = serializers.ChoiceField(
        choices=[
            ('open', 'Open'),
            ('investigating', 'Investigating'),
            ('resolved', 'Resolved'),
            ('closed', 'Closed'),
        ]
    )
    admin_notes = serializers.CharField(required=False, allow_blank=True)


class SellerReservationSerializer(serializers.ModelSerializer):
    """Serializer for sellers to view their item reservations"""
    item = ItemSerializer(read_only=True)
    buyer = UserSerializer(read_only=True)
    delivery_location = serializers.SerializerMethodField()
    time_remaining = serializers.SerializerMethodField()
    can_approve_cancellation = serializers.SerializerMethodField()

    class Meta:
        model = Reservation
        fields = [
            'id', 'item', 'buyer', 'quantity', 'deposit_amount', 'total_price',
            'status', 'reserved_at', 'expires_at', 'completed_at',
            'seller_cancellation_approved', 'payment_released_to_seller',
            'payment_released_at', 'delivery_location',
            'time_remaining', 'can_approve_cancellation'
        ]

    def get_time_remaining(self, obj):
        if obj.status == 'pending':
            remaining = obj.expires_at - timezone.now()
            return int(remaining.total_seconds()) if remaining.total_seconds() > 0 else 0
        return 0

    def get_can_approve_cancellation(self, obj):
        return obj.status == 'pending' and not obj.seller_cancellation_approved

    def get_delivery_location(self, obj):
        return party_location(obj, self.context)


class RepresentativeSerializer(serializers.ModelSerializer):
    """Full representative serializer"""
    item = ItemSerializer(read_only=True)
    owner = UserSerializer(read_only=True)
    representative = UserSerializer(read_only=True)
    can_accept = serializers.SerializerMethodField()
    can_reject = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()

    class Meta:
        model = Representative
        fields = [
            'id', 'item', 'owner', 'representative',
            'commission_percentage', 'status',
            'can_list', 'can_negotiate', 'can_complete_sale',
            'request_message', 'rejection_reason',
            'created_at', 'accepted_at', 'rejected_at',
            'completed_at', 'cancelled_at',
            'can_accept', 'can_reject', 'can_cancel'
        ]
        # Output only. Status, commission and permissions decide who gets paid
        # from a sale, so they are written by the views' own actions and never
        # through this serializer, even if a generic endpoint is reopened.
        read_only_fields = fields

    def get_can_accept(self, obj):
        request = self.context.get('request')
        if not request:
            return False
        return obj.owner == request.user and obj.status == 'pending'

    def get_can_reject(self, obj):
        request = self.context.get('request')
        if not request:
            return False
        return obj.owner == request.user and obj.status == 'pending'

    def get_can_cancel(self, obj):
        request = self.context.get('request')
        if not request:
            return False
        return (
                (obj.representative == request.user and obj.status == 'pending') or
                (obj.owner == request.user and obj.status in ['accepted', 'active'])
        )


class RepresentativeCreateSerializer(serializers.Serializer):
    """Serializer for creating a representative request"""
    item_id = serializers.IntegerField()
    commission_percentage = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=0,
        max_value=100
    )
    can_list = serializers.BooleanField(default=True)
    can_negotiate = serializers.BooleanField(default=True)
    can_complete_sale = serializers.BooleanField(default=True)
    request_message = serializers.CharField(required=False, allow_blank=True)

    def validate_item_id(self, value):
        try:
            item = Item.objects.get(id=value)
            if item.status not in ['active', 'reserved']:
                raise serializers.ValidationError('المنتج غير متاح للمندوبية')
            return value
        except Item.DoesNotExist:
            raise serializers.ValidationError('المنتج غير موجود')

    def validate(self, data):
        item_id = data.get('item_id')
        request = self.context.get('request')

        if not request:
            raise serializers.ValidationError("تعذّر التحقق من الطلب")

        try:
            item = Item.objects.get(id=item_id)

            if item.owner == request.user:
                raise serializers.ValidationError('لا يمكنك أن تكون مندوباً لمنتجك')

            from .services.blocking import NOT_FOR_YOU, seller_refuses
            if seller_refuses(item.owner_id, request.user.id):
                raise serializers.ValidationError(NOT_FOR_YOU)

            # One link per person and item: a second, at another rate, let
            # the owner accept twice without noticing.
            current = Representative.objects.filter(
                item=item, representative=request.user,
                status__in=('pending', 'accepted', 'active'),
            ).values_list('status', flat=True).first()
            if current == 'pending':
                raise serializers.ValidationError('لديك طلب قيد الانتظار لهذا المنتج')
            if current:
                raise serializers.ValidationError(
                    'أنت مندوب لهذا المنتج بالفعل — لتغيير العمولة اطلب ذلك من صاحبه')

            active = Representative.objects.filter(
                item=item,
                representative=request.user,
                status__in=['accepted', 'active']
            ).exists()

            if active:
                raise serializers.ValidationError(
                    'أنت مندوب لهذا المنتج مسبقاً'
                )

        except Item.DoesNotExist:
            raise serializers.ValidationError('المنتج غير موجود')

        return data


class RepresentativeAcceptSerializer(serializers.Serializer):
    """Serializer for accepting a representative request"""
    pass


class RepresentativeRejectSerializer(serializers.Serializer):
    """Serializer for rejecting a representative request"""
    rejection_reason = serializers.CharField(required=False, allow_blank=True)


class RepresentativeUpdatePermissionsSerializer(serializers.Serializer):
    """Serializer for updating representative permissions"""
    can_list = serializers.BooleanField(required=False)
    can_negotiate = serializers.BooleanField(required=False)
    can_complete_sale = serializers.BooleanField(required=False)
    commission_percentage = serializers.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=0,
        max_value=100,
        required=False
    )


class ItemTransferSerializer(serializers.ModelSerializer):
    """Wholesale ownership transfer — full detail view"""
    item = ItemListSerializer(read_only=True)
    owner = UserSerializer(source='from_user', read_only=True)
    reseller = UserSerializer(source='to_user', read_only=True)
    resulting_item = ItemListSerializer(read_only=True)
    storage_fee_payments = StorageFeePaymentSerializer(many=True, read_only=True)
    days_remaining = serializers.SerializerMethodField()
    is_expired = serializers.SerializerMethodField()
    total_wholesale_price = serializers.SerializerMethodField()
    owner_net_amount = serializers.SerializerMethodField()
    due_storage_fee = serializers.SerializerMethodField()
    is_storage_fee_due = serializers.SerializerMethodField()
    # Permissions for the requesting user
    can_approve = serializers.SerializerMethodField()
    can_reject = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()
    # The money being held, and who may do what about it.
    held_quantity = serializers.IntegerField(read_only=True)
    held_amount = serializers.FloatField(read_only=True)
    escrow_notice = serializers.SerializerMethodField()
    pays_immediately = serializers.SerializerMethodField()
    can_confirm_received = serializers.SerializerMethodField()
    can_request_refund = serializers.SerializerMethodField()
    can_accept_refund = serializers.SerializerMethodField()
    can_claim_handover = serializers.SerializerMethodField()

    class Meta:
        model = ItemTransfer
        fields = [
            'id', 'item', 'owner', 'reseller', 'status',
            'request_message', 'rejection_reason', 'notes',
            # Agreement duration
            'duration_days', 'agreement_start_date', 'agreement_end_date',
            'days_remaining', 'is_expired',
            # Wholesale purchase
            'quantity', 'wholesale_price_per_unit', 'total_wholesale_price', 'resulting_item',
            'platform_commission_percent', 'platform_commission_amount', 'owner_net_amount',
            # Storage fees
            'storage_fee_type', 'storage_fee_amount', 'storage_fee_period_days',
            'total_storage_fees_paid', 'next_storage_fee_due',
            'due_storage_fee', 'is_storage_fee_due', 'storage_fee_payments',
            # Timestamps
            'initiated_at', 'approved_at', 'rejected_at', 'completed_at', 'cancelled_at',
            # Permissions
            'can_approve', 'can_reject', 'can_cancel',
            # Held money
            'escrow', 'held_quantity', 'held_amount', 'released_quantity', 'refunded_quantity',
            'refund_requested_at', 'handover_claimed_at', 'escrow_notice', 'pays_immediately',
            'can_confirm_received', 'can_request_refund', 'can_accept_refund', 'can_claim_handover',
        ]
        # Output only. Status, quantity, price and storage fees decide what is
        # charged to whose wallet, so only the views' actions write them.
        read_only_fields = fields

    def get_days_remaining(self, obj):
        return obj.days_remaining()

    def get_owner_net_amount(self, obj):
        # ما وصل البائع فعلاً: الثمن ناقص عمولة المنصة. فارغ قبل الموافقة
        # لأن الثمن نفسه لم يُثبَّت بعد. وفي المحجوز: ما حُرِّر وحده.
        total = obj.total_wholesale_price
        if total is None or obj.approved_at is None:
            return None
        net = total - (obj.platform_commission_amount or 0)
        if obj.escrow:
            net = net * obj.released_quantity / obj.quantity
        return float(round(net, 2))

    def _viewer(self, obj, side):
        req = self.context.get('request')
        return bool(req) and getattr(obj, side) == req.user.id

    def _held_for(self, obj, side):
        return self._viewer(obj, side) and obj.status == 'active' and obj.held_quantity > 0

    def get_pays_immediately(self, obj):
        from .services.wholesale import is_wholesale_store
        if obj.status != 'pending' or not self._viewer(obj, 'from_user_id'):
            return None
        return is_wholesale_store(obj.from_user)

    def get_escrow_notice(self, obj):
        from .services.wholesale import NOTICE, needs_notice
        if obj.status != 'pending' or not self._viewer(obj, 'from_user_id'):
            return None
        return NOTICE if needs_notice(obj.from_user) else None

    def get_can_confirm_received(self, obj):
        return self._held_for(obj, 'to_user_id')

    def get_can_request_refund(self, obj):
        return self._held_for(obj, 'to_user_id') and obj.refund_requested_at is None

    def get_can_accept_refund(self, obj):
        return self._held_for(obj, 'from_user_id') and obj.refund_requested_at is not None

    def get_can_claim_handover(self, obj):
        return (self._held_for(obj, 'from_user_id') and obj.refund_requested_at is None
                and obj.handover_claimed_at is None)

    def get_is_expired(self, obj):
        return obj.is_expired()

    def get_total_wholesale_price(self, obj):
        total = obj.total_wholesale_price
        return float(total) if total is not None else None

    def get_due_storage_fee(self, obj):
        return float(obj.calculate_due_storage_fee())

    def get_is_storage_fee_due(self, obj):
        return obj.is_storage_fee_due()

    def get_can_approve(self, obj):
        req = self.context.get('request')
        return req and obj.from_user == req.user and obj.status == 'pending'

    def get_can_reject(self, obj):
        req = self.context.get('request')
        return req and obj.from_user == req.user and obj.status == 'pending'

    def get_can_cancel(self, obj):
        req = self.context.get('request')
        if not req:
            return False
        return (
            (obj.to_user == req.user and obj.status == 'pending') or
            (obj.from_user == req.user and obj.status == 'active' and not obj.held_quantity)
        )


class ResaleAgreementCreateSerializer(serializers.Serializer):
    """Reseller requests a quantity of the owner's item for wholesale ownership transfer"""
    item_id = serializers.IntegerField()
    quantity = serializers.IntegerField(min_value=1, default=1)
    # Required when the item has options — see views._resolve_variant.
    variant_id = serializers.IntegerField(required=False, allow_null=True)
    storage_fee_type = serializers.ChoiceField(
        choices=ItemTransfer.STORAGE_FEE_TYPE_CHOICES, default='none'
    )
    storage_fee_amount = serializers.DecimalField(
        max_digits=14, decimal_places=2, required=False, allow_null=True, min_value=0
    )
    storage_fee_period_days = serializers.IntegerField(default=30, min_value=1, max_value=365)
    duration_days = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=730)
    request_message = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=2000)

    def validate_item_id(self, value):
        try:
            item = Item.objects.get(id=value)
            if item.status not in ['active', 'reserved'] or not is_open(item.owner):
                raise serializers.ValidationError('المنتج غير متاح')
            fixed_listing = getattr(item, 'fixed_listing', None)
            if not fixed_listing or not fixed_listing.price or fixed_listing.price <= 0:
                raise serializers.ValidationError('المنتج غير معروض بسعر ثابت')
            return value
        except Item.DoesNotExist:
            raise serializers.ValidationError('المنتج غير موجود')

    def validate(self, data):
        request = self.context.get('request')
        item = Item.objects.get(id=data['item_id'])
        if item.owner == request.user:
            raise serializers.ValidationError('لا يمكنك طلب منتجك')
        if data['quantity'] > item.quantity:
            raise serializers.ValidationError('الكمية المطلوبة أكبر من المتوفّر')
        already_active = ItemTransfer.objects.filter(
            item=item, to_user=request.user, status__in=['pending', 'active']
        ).exists()
        if already_active:
            raise serializers.ValidationError('لديك اتفاقية قائمة على هذا المنتج')
        if data['storage_fee_type'] != 'none' and not data.get('storage_fee_amount'):
            raise serializers.ValidationError('اكتب قيمة رسوم التخزين')
        return data


class ResaleRejectSerializer(serializers.Serializer):
    rejection_reason = serializers.CharField(required=False, allow_blank=True)


class TransactionSerializer(serializers.ModelSerializer):
    """Transaction serializer - ENHANCED"""
    user = UserSerializer(read_only=True)
    item = ItemSerializer(read_only=True)
    transfer = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = Transaction
        fields = [
            'id', 'user', 'transaction_type', 'amount', 'status',
            'item', 'reservation', 'auction', 'transfer',
            'created_at', 'completed_at'
        ]


class MessageSerializer(serializers.ModelSerializer):
    """Chat message serializer"""
    sender = UserSerializer(read_only=True)
    sender_name = serializers.SerializerMethodField()
    attachment_url = serializers.SerializerMethodField()
    can_edit = serializers.SerializerMethodField()
    can_delete = serializers.SerializerMethodField()
    can_delete_for_everyone = serializers.SerializerMethodField()
    is_redeemed = serializers.SerializerMethodField()
    reply_to = serializers.SerializerMethodField()
    offer_expires_at = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = [
            'id', 'chat', 'sender', 'sender_name', 'message_type',
            'content', 'offer_amount', 'offer_quantity', 'offer_variant', 'offer_status',
            'offer_expires_at', 'attachment_url',
            'is_read', 'is_deleted_by_sender', 'is_deleted_by_receiver', 'is_deleted_for_everyone',
            'created_at', 'edited_at', 'can_edit', 'can_delete', 'can_delete_for_everyone',
            'is_redeemed', 'reply_to',
        ]
        read_only_fields = ['sender', 'message_type', 'offer_variant', 'created_at', 'edited_at']

    def get_reply_to(self, obj):
        from .chat_utils import reply_preview
        return reply_preview(obj)

    def get_offer_expires_at(self, obj):
        from .chat_utils import offer_expires_at
        return offer_expires_at(obj)

    def get_can_delete_for_everyone(self, obj):
        request = self.context.get('request')
        if not request or not obj.sender_id or obj.sender_id != request.user.id:
            return False
        if obj.is_deleted_for_everyone or obj.message_type not in ('user', 'image'):
            return False
        window = timezone.timedelta(minutes=settings.CHAT_DELETE_FOR_EVERYONE_MINUTES)
        return obj.created_at > timezone.now() - window

    def get_is_redeemed(self, obj):
        return hasattr(obj, 'redeemed_in_reservation')

    def get_sender_name(self, obj):
        return obj.sender.username if obj.sender else "System"

    def get_attachment_url(self, obj):
        if not obj.attachment:
            return None
        request = self.context.get('request')
        return request.build_absolute_uri(obj.attachment.url) if request else obj.attachment.url

    def get_can_edit(self, obj):
        request = self.context.get('request')
        if not request or not obj.sender:
            return False
        time_limit = timezone.now() - timezone.timedelta(minutes=15)
        return (
                obj.sender == request.user and
                obj.message_type == 'user' and
                not obj.is_deleted_for_everyone and
                obj.created_at > time_limit
        )

    def get_can_delete(self, obj):
        request = self.context.get('request')
        if not request or not obj.sender:
            return False
        return obj.sender == request.user


class MessageCreateSerializer(serializers.Serializer):
    """Serializer for creating messages"""
    MAX_LENGTH = 4000
    content = serializers.CharField(required=False, allow_blank=True, default='',
                                    max_length=MAX_LENGTH)
    # ImageField, not FileField: Pillow has to open the bytes as a picture.
    # The old check read `content_type`, which is whatever the sender typed,
    # so an HTML page sent as "image/png" was stored as chat_attachments/x.html
    # and Caddy served it as text/html on api.shorjeh.com, the admin's origin.
    attachment = serializers.ImageField(required=False, allow_null=True)
    # «ردّ على»: a message of the same chat (checked in the view).
    reply_to = serializers.IntegerField(required=False, allow_null=True)

    # Formats Pillow decoded, mapped to the only extensions we will write.
    # The extension is what Caddy picks the Content-Type from, so it must
    # come from the decoded image, never from the sender's filename.
    ATTACHMENT_EXTENSIONS = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp', 'GIF': 'gif'}

    def validate_attachment(self, value):
        if not value:
            return value
        if value.size > 5 * 1024 * 1024:
            raise serializers.ValidationError('الصورة 5 ميغابايت كحد أقصى')
        image_format = getattr(getattr(value, 'image', None), 'format', None)
        extension = self.ATTACHMENT_EXTENSIONS.get(image_format)
        if extension is None:
            raise serializers.ValidationError('المرفق صورة JPEG أو PNG أو WebP أو GIF')
        value.name = '%s.%s' % (uuid.uuid4().hex, extension)
        return value

    def validate(self, data):
        if not data.get('content', '').strip() and not data.get('attachment'):
            raise serializers.ValidationError('اكتب رسالة أو أرفق صورة')
        return data


class MessageOfferSerializer(serializers.Serializer):
    """Serializer for sending price offers"""
    offer_amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('1'),
                                            validators=[at_least_min_price])
    # Required when the item has options — see views._resolve_variant.
    variant_id = serializers.IntegerField(required=False, allow_null=True)
    quantity = serializers.IntegerField(default=1, min_value=1)
    message = serializers.CharField(required=False, allow_blank=True, max_length=1000)


class ChatSerializer(serializers.ModelSerializer):
    """Chat serializer"""
    item = ItemSerializer(read_only=True)
    buyer = UserSerializer(read_only=True)
    seller = UserSerializer(read_only=True)
    store = serializers.SerializerMethodField()
    latest_message = serializers.SerializerMethodField()
    unread_count = serializers.SerializerMethodField()
    other_user = serializers.SerializerMethodField()
    is_archived = serializers.SerializerMethodField()
    is_support = serializers.SerializerMethodField()
    is_own_store = serializers.SerializerMethodField()

    class Meta:
        model = Chat
        fields = [
            'id', 'item', 'store', 'buyer', 'seller', 'other_user',
            'latest_message', 'unread_count', 'is_active', 'is_archived',
            'is_support', 'is_own_store', 'created_at', 'updated_at'
        ]

    def get_store(self, obj):
        if not obj.store:
            return None
        request = self.context.get('request')
        logo_url = None
        if obj.store.logo:
            logo_url = request.build_absolute_uri(obj.store.logo.url) if request else obj.store.logo.url
        return {'id': obj.store.id, 'name': obj.store.name, 'logo_url': logo_url}

    def _latest_by_id(self):
        """The latest messages of every chat on this page, fetched once.
        ChatViewSet.get_queryset annotates each chat with `latest_message_id`
        (the last one this viewer can see); without it (a single chat), the
        row reads its own."""
        cache = self.context.setdefault('_latest_messages', {})
        if cache:
            return cache
        rows = getattr(self.parent, 'instance', None) if self.parent is not None else None
        ids = [getattr(c, 'latest_message_id', None) for c in (rows or [])]
        ids = [i for i in ids if i]
        if ids:
            cache.update({m.id: m for m in Message.objects.filter(id__in=ids).select_related('sender')})
        return cache

    def get_latest_message(self, obj):
        from .chat_utils import preview_text
        latest_id = getattr(obj, 'latest_message_id', None)
        if latest_id is not None:
            latest = self._latest_by_id().get(latest_id) or Message.objects.filter(
                id=latest_id).select_related('sender').first()
        else:
            request = self.context.get('request')
            qs = obj.messages.select_related('sender')
            if request and request.user.is_authenticated:
                qs = qs.exclude(sender=request.user, is_deleted_by_sender=True)
            latest = qs.order_by('-created_at', '-id').first()
        if latest:
            return {
                'id': latest.id,
                'content': preview_text(latest),
                'type': latest.message_type,
                'sender': latest.sender.username if latest.sender else 'System',
                'created_at': latest.created_at,
                'is_read': latest.is_read
            }
        return None

    def get_unread_count(self, obj):
        annotated = getattr(obj, 'unread_count_for_viewer', None)
        if annotated is not None:
            return annotated
        request = self.context.get('request')
        if not request or not request.user:
            return 0
        return obj.get_unread_count(request.user)

    def get_other_user(self, obj):
        request = self.context.get('request')
        if not request or not request.user:
            return None
        other = obj.get_other_user(request.user)
        return UserSerializer(other, context=self.context).data

    def get_is_archived(self, obj):
        request = self.context.get('request')
        if not request or not request.user:
            return False
        if request.user == obj.buyer:
            return obj.is_archived_by_buyer
        elif request.user == obj.seller:
            return obj.is_archived_by_seller
        return False

    def get_is_own_store(self, obj):
        # `store` above is always the contacted store's own info regardless
        # of who's asking — a store-level chat's `seller` is always that
        # store's owner (see ChatViewSet.create_or_get_store), so this tells
        # the client whether *this* viewer IS that owner. Without it, the
        # store owner's inbox would show their own store's name/logo as the
        # conversation's identity instead of the customer's.
        request = self.context.get('request')
        if not request or not request.user or not obj.store:
            return False
        return request.user == obj.seller

    def get_is_support(self, obj):
        # The fixed support account is always the seller (see
        # core/services/support.py:start_support_chat) and a support chat
        # has neither an item nor a store attached.
        return (
            obj.item_id is None and obj.store_id is None
            and obj.seller.username == SUPPORT_USERNAME
        )


# A long-running chat (e.g. a store relationship spanning months) can grow
# an unbounded message history — ChatDetailSerializer only ships the latest
# page inline; ChatViewSet.messages fetches earlier pages as the user
# scrolls up. Shared so both stay in lockstep on what "a page" means.
MESSAGES_PAGE_SIZE = 30


class ChatDetailSerializer(serializers.ModelSerializer):
    """Detailed chat serializer with messages"""
    item = ItemSerializer(read_only=True)
    buyer = UserSerializer(read_only=True)
    seller = UserSerializer(read_only=True)
    store = serializers.SerializerMethodField()
    messages = serializers.SerializerMethodField()
    has_more_messages = serializers.SerializerMethodField()
    unread_count = serializers.SerializerMethodField()
    other_user = serializers.SerializerMethodField()
    other_user_online = serializers.SerializerMethodField()
    other_user_last_seen = serializers.SerializerMethodField()
    blocked_by_me = serializers.SerializerMethodField()
    can_message = serializers.SerializerMethodField()
    is_support = serializers.SerializerMethodField()
    is_own_store = serializers.SerializerMethodField()

    class Meta:
        model = Chat
        fields = [
            'id', 'item', 'store', 'buyer', 'seller', 'other_user',
            'other_user_online', 'other_user_last_seen', 'messages', 'has_more_messages',
            'unread_count', 'is_active',
            'is_support', 'is_own_store', 'blocked_by_me', 'can_message', 'created_at', 'updated_at'
        ]

    def get_blocked_by_me(self, obj):
        from .services.blocking import has_blocked
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        return has_blocked(request.user.id, obj.get_other_user(request.user).id)

    def get_can_message(self, obj):
        from .services.blocking import blocked_between
        return not blocked_between(obj.buyer_id, obj.seller_id)

    # مكرّرة عمداً من ChatSerializer (نفس نمط other_user/unread_count أدناه) —
    # الشاشة التي تفتح محادثة عبر chatId فقط (مثلاً من إشعار push) تحتاج هذه
    # الحقول أيضاً لتحديد عنوان الشاشة بشكل صحيح دون تمريره من القائمة أولاً.
    def get_store(self, obj):
        if not obj.store:
            return None
        request = self.context.get('request')
        logo_url = None
        if obj.store.logo:
            logo_url = request.build_absolute_uri(obj.store.logo.url) if request else obj.store.logo.url
        return {'id': obj.store.id, 'name': obj.store.name, 'logo_url': logo_url}

    def get_is_support(self, obj):
        return (
            obj.item_id is None and obj.store_id is None
            and obj.seller.username == SUPPORT_USERNAME
        )

    def get_is_own_store(self, obj):
        request = self.context.get('request')
        if not request or not request.user or not obj.store:
            return False
        return request.user == obj.seller

    def _visible_messages(self, obj):
        request = self.context.get('request')
        messages = obj.messages.select_related('sender', 'reply_to__sender', 'redeemed_in_reservation')

        if request and request.user:
            if request.user == obj.buyer:
                messages = messages.exclude(sender=obj.seller, is_deleted_by_receiver=True)
            elif request.user == obj.seller:
                messages = messages.exclude(
                    sender=obj.buyer,
                    is_deleted_by_receiver=True
                )
            # A message the viewer sent and then deleted (destroy() sets
            # is_deleted_by_sender) must stay hidden from their own view.
            messages = messages.exclude(sender=request.user, is_deleted_by_sender=True)

        return messages

    def get_messages(self, obj):
        latest = list(
            self._visible_messages(obj).order_by('-created_at', '-id')[:MESSAGES_PAGE_SIZE]
        )
        latest.reverse()  # صعوداً زمنياً، كما كانت قبل تفعيل الترقيم
        return MessageSerializer(latest, many=True, context=self.context).data

    def get_has_more_messages(self, obj):
        return self._visible_messages(obj).count() > MESSAGES_PAGE_SIZE

    def get_unread_count(self, obj):
        request = self.context.get('request')
        if not request or not request.user:
            return 0
        return obj.get_unread_count(request.user)

    def get_other_user(self, obj):
        request = self.context.get('request')
        if not request or not request.user:
            return None
        other = obj.get_other_user(request.user)
        return UserSerializer(other, context=self.context).data

    def get_other_user_last_seen(self, obj):
        """When the other side last opened or left a chat — «آخر ظهور»."""
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return None
        return obj.get_other_user(request.user).last_seen_at

    def get_other_user_online(self, obj):
        """Whether the other participant currently has this exact chat open
        over a WebSocket — reuses the presence cache ChatConsumer already
        maintains to skip redundant push notifications."""
        request = self.context.get('request')
        if not request or not request.user:
            return False
        other = obj.get_other_user(request.user)
        if not other:
            return False
        from .consumers import is_user_present_in_chat
        return is_user_present_in_chat(obj.id, other.id)


class ChatCreateSerializer(serializers.Serializer):
    """Serializer for creating/getting a chat"""
    item_id = serializers.IntegerField()
    initial_message = serializers.CharField(required=False, allow_blank=True, default='',
                                            max_length=MessageCreateSerializer.MAX_LENGTH)

    def validate_item_id(self, value):
        try:
            Item.objects.get(id=value)
            return value
        except Item.DoesNotExist:
            raise serializers.ValidationError('المنتج غير موجود')

    def validate(self, data):
        request = self.context.get('request')
        item_id = data.get('item_id')

        try:
            item = Item.objects.get(id=item_id)

            if item.owner == request.user:
                raise serializers.ValidationError('لا يمكنك مراسلة نفسك')

        except Item.DoesNotExist:
            raise serializers.ValidationError('المنتج غير موجود')

        return data


def has_bought(user, *, item=None, owner=None):
    """Did `user` buy this item, or anything from this seller, and did it reach
    the point of having an opinion: received, or paid for and fought over."""
    # A token sale is not a purchase to judge by (MIN_TRUSTED_SALE).
    sales = Reservation.objects.filter(buyer=user, total_price__gte=settings.MIN_TRUSTED_SALE)
    if item is not None:
        sales = sales.filter(item=item)
    if owner is not None:
        sales = sales.filter(item__owner=owner)
    return sales.filter(
        Q(status='confirmed')
        | Q(status__in=['disputed', 'refunded'], completed_at__isnull=False)
        | Q(status='completed', delivery_orders__direction='outbound',
            delivery_orders__status__in=['delivered', 'confirmed'])
        | Q(status='completed', handed_over_at__isnull=False)
    ).exists()


class RatingSerializer(serializers.ModelSerializer):
    """Rating serializer"""
    rater = UserSerializer(read_only=True)
    rated_user = UserSerializer(read_only=True)
    item = ItemSerializer(read_only=True)

    class Meta:
        model = Rating
        fields = ['id', 'rater', 'rated_user', 'rating_type', 'score',
                  'comment', 'item', 'created_at']
        read_only_fields = ['rater']


class RatingCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating ratings"""
    rated_user_id = serializers.IntegerField(write_only=True)
    item_id = serializers.IntegerField(write_only=True, required=False)

    class Meta:
        model = Rating
        fields = ['rated_user_id', 'item_id', 'rating_type', 'score', 'comment']

    def validate_score(self, value):
        if value < 1 or value > 5:
            raise serializers.ValidationError('التقييم بين 1 و 5')
        return value

    def validate(self, data):
        try:
            rated_user = User.objects.get(id=data['rated_user_id'])

            request = self.context.get('request')
            if rated_user == request.user:
                raise serializers.ValidationError('لا يمكنك تقييم نفسك')
            # A rating is about a deal: one of the two sold to the other.
            if not (has_bought(request.user, owner=rated_user)
                    or has_bought(rated_user, owner=request.user)):
                raise serializers.ValidationError("التقييم متاح بعد إتمام بيع بينكما")

            return data
        except User.DoesNotExist:
            raise serializers.ValidationError('المستخدم غير موجود')

    def create(self, validated_data):
        rated_user_id = validated_data.pop('rated_user_id')
        item_id = validated_data.pop('item_id', None)

        rated_user = User.objects.get(id=rated_user_id)
        item = Item.objects.get(id=item_id) if item_id else None

        return Rating.objects.create(
            rated_user=rated_user,
            item=item,
            **validated_data
        )


class UserRegistrationSerializer(serializers.ModelSerializer):
    """User registration serializer"""
    # first_name/last_name are blank=True on the model (Django's default),
    # but the real name is required at signup so it's available immediately
    # for display instead of staying empty until the user visits settings.
    first_name = serializers.CharField(required=True, allow_blank=False, max_length=150)
    last_name = serializers.CharField(required=True, allow_blank=False, max_length=150)
    # The phone carries identity and recovery, so it is the one contact
    # detail that must be present. Email is kept for those who want it —
    # many Iraqi traders have no address they check.
    phone = serializers.CharField(required=True, allow_blank=False, max_length=20)
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)
    password = serializers.CharField(write_only=True, min_length=8)
    password2 = serializers.CharField(write_only=True, min_length=8)
    # لم يعد يُطلب من المستخدم: الاسم الأول والأخير يُعرّفانه، والرقم
    # يُدخله للحساب. كان حقلاً إضافياً يُجبر التاجر على ابتكار معرّف
    # إنجليزي فريد ثم تذكّره — وأشهر سبب للتعثّر عند أول خطوة.
    #
    # يبقى عموداً في قاعدة البيانات: USERNAME_FIELD في جانغو، وتعتمد
    # عليه لوحة الإدارة والبحث فيها في ٢٧٠ موضعاً. يُولَّد صامتاً هنا
    # ولا يظهر في أي شاشة — كـ id تماماً.
    username = serializers.CharField(required=False, allow_blank=True, max_length=150)

    def validate_username(self, value):
        if value and User.objects.filter(username=value).exists():
            raise serializers.ValidationError('اسم المستخدم محجوز لحساب آخر')
        return check_username(value)

    # The app asks for it; the API does not insist, so a build from before it
    # existed can still sign people up.
    gender = serializers.ChoiceField(choices=User.GENDER_CHOICES, required=False,
                                     allow_blank=True, default='')

    class Meta:
        model = User
        fields = ['username', 'first_name', 'last_name', 'email', 'phone', 'password', 'password2',
                  'gender']

    def validate_phone(self, value):
        """Reject early and in the caller's own terms. The model would also
        refuse this, but a serializer error reaches the app as a field
        message the signup form can show under the phone box."""
        canonical = to_e164(value)
        if not canonical:
            raise serializers.ValidationError(
                'رقم هاتف عراقي غير صالح — يجب أن يبدأ بـ 075 أو 077 أو 078 أو 079'
            )
        # Compare canonically: the number may already exist under another
        # spelling, and a UNIQUE violation at save() would surface as a 500
        # rather than a field error.
        if User.objects.filter(phone=canonical).exists():
            raise serializers.ValidationError('هذا الرقم مسجّل في حساب آخر')
        return canonical

    def validate_email(self, value):
        normalised = (value or '').strip().lower()
        if not normalised:
            return None          # stored as NULL, not ''
        if User.objects.filter(email=normalised).exists():
            raise serializers.ValidationError('هذا البريد مسجّل في حساب آخر')
        return normalised

    def validate(self, data):
        if data['password'] != data['password2']:
            raise serializers.ValidationError('كلمتا المرور غير متطابقتين')

        check_display_name('%s %s' % (data.get('first_name') or '', data.get('last_name') or ''),
                           'first_name')

        # AUTH_PASSWORD_VALIDATORS كانت مُعلَنة ولا تُنفَّذ: min_length=8
        # على الحقل كان كل ما يُفرض، فـ`12345678` و`password` مقبولتان.
        # ويُمرَّر مستخدم غير محفوظ كي يعمل مُدقِّق التشابه — فلا يجعل
        # أحدهم كلمة مروره اسمه أو رقمه.
        from .models import User as _User
        from .password_rules import password_error

        error = password_error(data['password'], user=_User(
            username=data.get('username') or '',
            first_name=data.get('first_name') or '',
            last_name=data.get('last_name') or '',
            email=data.get('email') or '',
            phone=data.get('phone') or '',
        ))
        if error:
            raise serializers.ValidationError({'password': [error]})
        return data

    def create(self, validated_data):
        validated_data.pop('password2')
        if not validated_data.get('username'):
            validated_data['username'] = new_username()
        user = User.objects.create_user(**validated_data)
        return user


def new_username():
    """اسم عشوائي لا يدلّ على صاحبه.

    كان يُصنع من الرقم، واسم المستخدم ظاهر لكل زائر: كل من سجّل برقمه كان رقمه
    معلناً وإن أخفاه الحقل phone.
    """
    from .reserved_names import random_username
    return random_username(lambda name: User.objects.filter(username=name).exists())


class UserLoginSerializer(serializers.Serializer):
    """User login serializer"""
    username = serializers.CharField()
    password = serializers.CharField(write_only=True)


class LogoutSerializer(serializers.Serializer):
    refresh_token = serializers.CharField(
        help_text="The refresh token to blacklist",
        required=True
    )


class ChangePasswordSerializer(serializers.Serializer):
    """Change password serializer"""
    old_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, min_length=8)
    new_password2 = serializers.CharField(write_only=True, min_length=8)

    def validate(self, data):
        if data['new_password'] != data['new_password2']:
            raise serializers.ValidationError('كلمتا المرور غير متطابقتين')
        return data


class ResetPasswordSerializer(serializers.Serializer):
    """Reset password serializer"""
    email = serializers.EmailField()
    code = serializers.CharField(max_length=6)
    new_password = serializers.CharField(write_only=True, min_length=8)
    new_password2 = serializers.CharField(write_only=True, min_length=8)

    def validate(self, data):
        if data['new_password'] != data['new_password2']:
            raise serializers.ValidationError('كلمتا المرور غير متطابقتين')
        return data


def _store_contact(value, *, whatsapp=False):
    from .phone_utils import clean_store_contact
    try:
        return clean_store_contact(value, whatsapp=whatsapp)
    except ValueError as exc:
        raise serializers.ValidationError(str(exc))


class UserStoreCreateSerializer(serializers.Serializer):
    """Serializer for creating a user store"""
    name = serializers.CharField(
        max_length=200,
        help_text="Your store name (e.g., 'John's Electronics')"
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Brief description of your store"
    )
    logo = serializers.ImageField(
        validators=[validate_image],
        required=False,
        allow_null=True,
        help_text="Store logo image"
    )
    cover_image = serializers.ImageField(
        validators=[validate_image],
        required=False,
        allow_null=True,
        help_text="Store cover/banner image"
    )
    default_location_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        help_text="Default location for items in this store"
    )
    phone_number = serializers.CharField(
        max_length=20,
        required=False,
        allow_blank=True,
        help_text="Store contact phone number"
    )
    whatsapp_number = serializers.CharField(
        max_length=20,
        required=False,
        allow_blank=True,
        help_text="Store WhatsApp number"
    )

    def validate_name(self, value):
        """Ensure store name is not empty"""
        if not value.strip():
            raise serializers.ValidationError('اسم المتجر مطلوب')
        return check_display_name(value.strip())

    def validate_phone_number(self, value):
        return _store_contact(value)

    def validate_whatsapp_number(self, value):
        return _store_contact(value, whatsapp=True)


class UserStoreUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating store details"""
    default_location_id = serializers.IntegerField(
        required=False,
        allow_null=True,
        write_only=True,
        help_text="Update default location"
    )

    class Meta:
        model = UserStore
        fields = [
            'name', 'description', 'logo', 'cover_image', 'default_location_id',
            'phone_number', 'whatsapp_number',
        ]
        # No is_active: opening and closing go through toggle_active, which
        # refuses a store the platform suspended. Older app builds still send
        # it with every edit; it is ignored.
        extra_kwargs = {
            'name': {'required': False},
            'description': {'required': False},
            'logo': {'required': False},
            'cover_image': {'required': False},
            'phone_number': {'required': False},
            'whatsapp_number': {'required': False},
        }

    def validate_phone_number(self, value):
        return _store_contact(value)

    def validate_whatsapp_number(self, value):
        return _store_contact(value, whatsapp=True)

    def validate_name(self, value):
        """Ensure store name is not empty"""
        if value and not value.strip():
            raise serializers.ValidationError('اسم المتجر مطلوب')
        # Someone already holding the name may still save the rest of a form.
        if value and not (self.instance is not None and value.strip() == self.instance.name):
            check_display_name(value)
        return value.strip() if value else value

    def validate_description(self, value):
        return check_description(value)

    def validate_default_location_id(self, value):
        """Validate location belongs to user"""
        if value:
            request = self.context.get('request')
            try:
                Location.objects.get(id=value, user=request.user, is_active=True)
                return value
            except Location.DoesNotExist:
                raise serializers.ValidationError(
                    'العنوان غير موجود'
                )
        return value

    def update(self, instance, validated_data):
        """Handle location update separately"""
        location_id = validated_data.pop('default_location_id', None)

        if location_id is not None:
            if location_id:
                location = Location.objects.get(id=location_id)
                instance.default_location = location
            else:
                instance.default_location = None

        # Update other fields
        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        instance.save()
        return instance


class UserStoreSerializer(serializers.ModelSerializer):
    """Full UserStore serializer with all details"""
    user = UserSerializer(read_only=True)
    default_location = StoreLocationSerializer(read_only=True)
    total_items = serializers.SerializerMethodField()
    total_active_items = serializers.SerializerMethodField()
    logo_url = serializers.SerializerMethodField()
    cover_image_url = serializers.SerializerMethodField()
    distance_km = serializers.SerializerMethodField()
    total_reviews = serializers.SerializerMethodField()
    # --- follow / storefront stats ---
    is_following = serializers.SerializerMethodField()
    followers_count = serializers.SerializerMethodField()
    positive_review_percent = serializers.SerializerMethodField()
    communication_rating = serializers.SerializerMethodField()
    total_sold = serializers.SerializerMethodField()
    live_session_id = serializers.SerializerMethodField()
    badges = serializers.SerializerMethodField()

    class Meta:
        model = UserStore
        fields = [
            'id', 'user', 'name', 'description', 'logo', 'logo_url',
            'cover_image', 'cover_image_url',
            'is_active', 'default_location', 'created_at',
            'total_items', 'total_active_items', 'distance_km',
            'rating', 'total_reviews',
            'is_following', 'followers_count', 'positive_review_percent',
            'communication_rating', 'total_sold', 'live_session_id',
            'phone_number', 'whatsapp_number', 'level', 'badges',
            'suspended_by_admin',
        ]
        read_only_fields = ['user', 'created_at', 'rating', 'level', 'badges',
                            'suspended_by_admin']

    def get_badges(self, obj):
        # Granted badges then the performance level, in display order —
        # the app maps each kind to its SVG (assets/badges/<kind>.svg).
        return obj.badge_kinds()

    def get_cover_image_url(self, obj):
        if obj.cover_image:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.cover_image.url)
            return obj.cover_image.url
        return None

    def get_distance_km(self, obj):
        return getattr(obj, 'distance_km', None)

    def get_total_items(self, obj):
        """Count total items owned by this user"""
        if hasattr(obj, 'n_items'):
            return obj.n_items
        # Deleted (archived) items are gone from the owner's list too.
        return Item.objects.filter(owner=obj.user).exclude(status='archived').count()

    def get_total_active_items(self, obj):
        """Count active items (including those being resold)"""
        if hasattr(obj, 'n_owned_active'):
            return obj.n_owned_active + obj.n_held_active
        from django.db.models import Q
        return Item.objects.filter(
            Q(owner=obj.user) | Q(current_holder=obj.user)
        ).filter(status__in=['active', 'reserved']).count()

    def get_logo_url(self, obj):
        """Get full URL for logo"""
        if obj.logo:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.logo.url)
            return obj.logo.url
        return None

    def get_total_reviews(self, obj):
        return obj.n_reviews if hasattr(obj, 'n_reviews') else obj.store_reviews.count()

    def get_is_following(self, obj):
        """Whether the current user follows this store"""
        request = self.context.get('request')
        if not request or not request.user or not request.user.is_authenticated:
            return False
        if hasattr(obj, 'n_following'):
            return obj.n_following
        return obj.followers.filter(follower=request.user).exists()

    def get_followers_count(self, obj):
        return obj.n_followers if hasattr(obj, 'n_followers') else obj.followers.count()

    def get_positive_review_percent(self, obj):
        """Percent of store reviews rated 4 stars or higher"""
        if hasattr(obj, 'n_reviews'):
            return round(obj.n_positive * 100.0 / obj.n_reviews, 1) if obj.n_reviews else 0.0
        reviews = obj.store_reviews.all()
        total = reviews.count()
        if not total:
            return 0.0
        positive = reviews.filter(score__gte=4).count()
        return round(positive * 100.0 / total, 1)

    def get_communication_rating(self, obj):
        """Communication score, derived from the store owner's trust score (0-5)"""
        return float(obj.user.trust_score or 0)

    def get_total_sold(self, obj):
        """Total number of items the store owner has sold"""
        return obj.user.total_sales

    def get_live_session_id(self, obj):
        """ID of this store's currently-live session, if any (drives the
        pulsing "مباشر" indicator on the store's avatar in the app)."""
        if hasattr(obj, 'n_live_id'):
            return obj.n_live_id
        live_session = obj.live_sessions.filter(status='live').only('id').first()
        return live_session.id if live_session else None


class ReportSerializer(serializers.ModelSerializer):
    """Report serializer"""
    reporter = UserSerializer(read_only=True)
    reported_item = ItemSerializer(read_only=True)
    reported_store = UserStoreSerializer(read_only=True)
    reported_user = UserSerializer(read_only=True)
    # SerializerMethodField (not a nested ReelCardSerializer field) so this
    # class doesn't have to be defined after ReelCardSerializer in the file —
    # the name is only resolved when the method runs, not at class-body time.
    reported_reel = serializers.SerializerMethodField()
    reviewed_by = UserSerializer(read_only=True)
    target_type = serializers.CharField(read_only=True)

    class Meta:
        model = Report
        fields = [
            'id', 'reporter', 'reported_item', 'reported_store', 'reported_user', 'reported_reel',
            'target_type', 'reason', 'description', 'status', 'action_taken',
            'admin_notes', 'reviewed_by', 'created_at', 'resolved_at',
        ]
        read_only_fields = fields

    def get_reported_reel(self, obj):
        if not obj.reported_reel_id:
            return None
        return ReelCardSerializer(obj.reported_reel, context=self.context).data


class CreateReportSerializer(serializers.Serializer):
    """Serializer for filing a report against an item, a store, a user, or a reel"""
    target_type = serializers.ChoiceField(choices=['item', 'store', 'user', 'reel'])
    target_id = serializers.IntegerField()
    reason = serializers.ChoiceField(choices=Report.REASON_CHOICES)
    description = serializers.CharField(required=False, allow_blank=True)

    def validate(self, data):
        request = self.context['request']
        target_type = data['target_type']
        model = {'item': Item, 'store': UserStore, 'user': User, 'reel': Reel}[target_type]

        try:
            target = model.objects.get(id=data['target_id'])
        except model.DoesNotExist:
            raise serializers.ValidationError({'target_id': 'لم يُعثر على ما تبلّغ عنه'})

        if target_type == 'user':
            target_owner = target
        elif target_type == 'item':
            target_owner = target.owner
        elif target_type == 'reel':
            target_owner = target.store.user
        else:
            target_owner = target.user
        if target_owner == request.user:
            raise serializers.ValidationError('لا يمكنك الإبلاغ عن نفسك أو عن منتجك/متجرك الخاص')

        data['target'] = target
        return data


class ResolveReportSerializer(serializers.Serializer):
    """Serializer for an admin resolving a report"""
    status = serializers.ChoiceField(choices=[('resolved', 'Resolved'), ('dismissed', 'Dismissed')])
    action_taken = serializers.ChoiceField(choices=Report.ACTION_CHOICES, required=False, default='none')
    admin_notes = serializers.CharField(required=False, allow_blank=True)


class PublicUserStoreSerializer(serializers.ModelSerializer):
    """Public-facing store serializer (limited info)"""
    owner_username = serializers.CharField(source='user.username', read_only=True)
    owner_trust_score = serializers.DecimalField(
        source='user.trust_score',
        read_only=True,
        max_digits=3,
        decimal_places=2
    )
    logo_url = serializers.SerializerMethodField()
    total_active_items = serializers.SerializerMethodField()

    class Meta:
        model = UserStore
        fields = [
            'id', 'owner_username', 'owner_trust_score', 'name',
            'description', 'logo_url', 'created_at', 'total_active_items',
            'phone_number', 'whatsapp_number',
        ]

    def get_logo_url(self, obj):
        """Get full URL for logo"""
        if obj.logo:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.logo.url)
            return obj.logo.url
        return None

    def get_total_active_items(self, obj):
        """Count active items in store"""
        from django.db.models import Q
        return Item.objects.filter(
            Q(owner=obj.user) | Q(current_holder=obj.user)
        ).filter(status__in=['active', 'reserved']).count()


class StoreCouponSerializer(serializers.ModelSerializer):
    """Coupon a store offers to customers"""
    is_collected = serializers.SerializerMethodField()
    store_name = serializers.CharField(source='store.name', read_only=True)
    remaining = serializers.SerializerMethodField()
    collect_blocker = serializers.SerializerMethodField()
    max_uses = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    # The most of a line this coupon takes off, in percent: the app computes
    # the discount it shows with the server's own cap (views.coupon_discount_for).
    max_discount_percent = serializers.SerializerMethodField()

    class Meta:
        model = StoreCoupon
        fields = [
            'id', 'store', 'store_name', 'code', 'amount', 'min_order_amount',
            'description', 'is_active', 'expires_at', 'created_at',
            'is_collected', 'max_uses', 'remaining', 'platform_funded',
            'collect_blocker', 'max_discount_percent',
        ]
        # platform_funded is the platform's grant, never the store's to set.
        read_only_fields = ['store', 'created_at', 'platform_funded']

    def get_remaining(self, obj):
        return obj.remaining()

    def get_max_discount_percent(self, obj):
        from django.conf import settings
        return 100 if obj.platform_funded else settings.COUPON_MAX_PERCENT

    def get_collect_blocker(self, obj):
        """Why the viewer cannot collect it, before they tap, or None (they
        can, or already have). The same rules as services.coupons.collect."""
        from django.utils import timezone
        from .services.coupons import PLATFORM_COUPON_ACCOUNT_AGE

        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if user is None or not user.is_authenticated or self.get_is_collected(obj):
            return None
        if obj.store.user_id == user.id:
            return 'own_coupon'
        if not user.phone_verified:
            return 'phone_unverified'
        if obj.platform_funded and user.date_joined > timezone.now() - PLATFORM_COUPON_ACCOUNT_AGE:
            return 'account_too_new'
        if user.phone and obj.collections.filter(phone=user.phone).exists():
            return 'taken_by_number'
        if obj.remaining() == 0:
            return 'exhausted'
        return None

    def validate_amount(self, value):
        if value is None or value <= 0:
            raise serializers.ValidationError('قيمة الخصم أكبر من صفر')
        return value

    def validate_expires_at(self, value):
        from django.utils import timezone
        # The date it already has is not a new choice: editing an ended
        # coupon's description resends it, and must not be refused for it.
        if self.instance is not None and value == self.instance.expires_at:
            return value
        if value is not None and value <= timezone.now():
            raise serializers.ValidationError('تاريخ الانتهاء في الماضي')
        return value

    def validate(self, attrs):
        """Once customers hold a coupon, it may only change in their favour:
        what they collected is what they were promised. To end it, stop it
        (they are told)."""
        coupon = self.instance
        if coupon is not None and coupon.stopped_by_staff and attrs.get('is_active'):
            raise serializers.ValidationError(
                {'is_active': 'أوقفته الشورجة — لا يُعاد تشغيله إلا من الإدارة'})
        if coupon is None or not coupon.collections.exists():
            return attrs
        errors = {}
        if 'code' in attrs and attrs['code'] != coupon.code:
            errors['code'] = 'جمعه زبائن بهذا الكود — لا يتغيّر'
        if 'amount' in attrs and attrs['amount'] < coupon.amount:
            errors['amount'] = 'جمعه زبائن — ارفع قيمته إن شئت، ولا تخفّضها'
        if 'min_order_amount' in attrs and attrs['min_order_amount'] > coupon.min_order_amount:
            errors['min_order_amount'] = 'جمعه زبائن — اخفض الحد الأدنى إن شئت، ولا ترفعه'
        if 'expires_at' in attrs:
            new, old = attrs['expires_at'], coupon.expires_at
            if new is not None and (old is None or new < old):
                errors['expires_at'] = 'جمعه زبائن — مدّد مدته إن شئت، ولا تقصّرها. لإنهائه أوقفه'
        if errors:
            raise serializers.ValidationError(errors)
        return attrs

    def validate_max_uses(self, value):
        # A platform coupon's count is the platform's to set.
        if self.instance is not None and self.instance.platform_funded \
                and value != self.instance.max_uses:
            raise serializers.ValidationError('عدد هذا الكوبون تحدّده المنصة')
        if self.instance is not None and value is not None \
                and value < self.instance.collections.count():
            raise serializers.ValidationError(
                'جمعه %d زبوناً بالفعل — لا يقلّ العدد عن ذلك' % self.instance.collections.count())
        return value

    def get_is_collected(self, obj):
        request = self.context.get('request')
        if not request or not request.user or not request.user.is_authenticated:
            return False
        ids = self.context.get('collected_ids')
        if ids is not None:
            return obj.pk in ids
        return obj.collections.filter(user=request.user).exists()


class CouponCollectionSerializer(serializers.ModelSerializer):
    """A coupon the current user has collected (كوبوناتي - محفظة الزبون)"""
    coupon = StoreCouponSerializer(read_only=True)
    is_used = serializers.SerializerMethodField()
    is_expired = serializers.SerializerMethodField()
    held_by_reservation = serializers.SerializerMethodField()

    class Meta:
        model = CouponCollection
        fields = [
            'id', 'coupon', 'collected_at', 'is_used', 'is_expired', 'held_by_reservation',
        ]

    def _order(self, obj):
        return getattr(obj, 'used_in_reservation', None)

    def get_is_used(self, obj):
        """On an order. One still waiting for payment only holds it
        (held_by_reservation says which): cancelling it gives it back. Still
        «used» here, so builds that read no held_by_reservation do not offer
        it, and get a refusal, at checkout."""
        return self._order(obj) is not None

    def get_held_by_reservation(self, obj):
        order = self._order(obj)
        return order.pk if order is not None and order.status == 'pending' else None

    def get_is_expired(self, obj):
        return not obj.coupon.is_valid


class ReelCardSerializer(serializers.ModelSerializer):
    """Lightweight card for the reels feed and for a store's own reel grid
    (`?store=<id>`) — mirrors LiveSessionCardSerializer's shape."""
    store = PublicUserStoreSerializer(read_only=True)
    item = serializers.SerializerMethodField()
    video_url = serializers.SerializerMethodField()
    thumbnail_url = serializers.SerializerMethodField()
    is_liked_by_me = serializers.SerializerMethodField()
    is_saved_by_me = serializers.SerializerMethodField()
    # The ➕ on the store's avatar: annotated by ReelViewSet.annotate_viewer_flags.
    is_following_store = serializers.SerializerMethodField()
    # One comment under the caption («سارة: كم السعر؟»): the pinned one,
    # else the most liked. Set by the views that show the feed; null elsewhere.
    top_comment = serializers.SerializerMethodField()

    def get_is_following_store(self, obj):
        return bool(getattr(obj, 'is_following_store', False))

    def get_top_comment(self, obj):
        c = getattr(obj, 'top_comment_obj', None)
        if c is None:
            return None
        return {'username': c.user.username, 'content': c.content,
                'is_store_owner': c.user_id == obj.store.user_id}

    # A reel outlives what it advertises. Sold, handed over or archived: no
    # card at all, it only led to a dead page. Still on sale but no stock
    # left: the card stays, marked sold out, so the viewer is not sent to
    # reserve what cannot be reserved.
    _GONE_ITEM_STATUSES = ('draft', 'sold', 'transferred', 'archived')

    def get_item(self, obj):
        item = obj.item
        if item is None:
            return None
        gone = item.status in self._GONE_ITEM_STATUSES
        request = self.context.get('request')
        # The store's owner still sees it, so the edit screen shows what is
        # tagged (and that it is gone) instead of an untagged reel.
        is_owner = bool(request and request.user.is_authenticated
                        and request.user.id == obj.store.user_id)
        if gone and not is_owner:
            return None
        data = ItemListSerializer(item, context=self.context).data
        data['sold_out'] = gone or item.status == 'reserved' or item.quantity == 0
        return data

    class Meta:
        model = Reel
        fields = [
            'id', 'store', 'item', 'caption', 'video_url', 'thumbnail_url',
            'duration_seconds', 'view_count', 'likes_count', 'comments_count',
            'is_liked_by_me', 'is_saved_by_me', 'status', 'created_at',
            'published_at', 'is_following_store', 'top_comment',
        ]
        # Everything here is set by request_upload_url/finalize or by the
        # like/comment/view actions — never directly writable through
        # ReelViewSet.update()/partial_update(). ReelDetailSerializer below
        # adds the one field (caption) a store owner can actually PATCH.
        read_only_fields = [
            'duration_seconds', 'view_count', 'likes_count', 'comments_count',
            'status', 'created_at', 'published_at',
        ]

    def get_video_url(self, obj):
        return obj.video_url

    def get_thumbnail_url(self, obj):
        return obj.thumbnail_url

    def get_is_liked_by_me(self, obj):
        # ReelViewSet.annotate_viewer_flags puts an Exists() subquery on the
        # queryset, so a whole page resolves in the page's own SELECT. The
        # lookup below is the fallback for reels serialized outside that
        # queryset — finalize and my_reels build their own, and the
        # notify_* paths serialize a bare instance.
        annotated = getattr(obj, 'is_liked_by_me', None)
        if annotated is not None:
            return annotated
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        return obj.likes.filter(user=request.user).exists()

    def get_is_saved_by_me(self, obj):
        # No counter equivalent: a save is private, so unlike
        # likes_count there is nothing to read off the Reel row — the
        # saver's own row in SavedReel is the whole truth, and a guest
        # has none by definition.
        #
        # Annotated by the viewset for list pages, same as is_liked_by_me.
        annotated = getattr(obj, 'is_saved_by_me', None)
        if annotated is not None:
            return annotated
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        return obj.saved_by.filter(user=request.user).exists()


class ReelDetailSerializer(ReelCardSerializer):
    """Full reel detail — adds the write-only `item_id` a store owner PATCHes
    to change or clear the tagged product.

    The caption used to live here alone, which meant the list endpoint — and
    therefore the public feed and every per-store reel grid — rendered an
    empty caption for every reel. It is a short TextField on the same row
    already being read, so it now belongs to the card.

    Read and write use two different fields on purpose, the same split
    FinalizeReelSerializer uses: `item` stays the nested read-only product
    card the app renders, while `item_id` is what's accepted on write.
    Everything else about a published reel is immutable — the video's S3
    object is written once at finalize, so "editing the video" means deleting
    the reel and posting a new one.
    """
    item_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    # Of the views recorded, the share watched to the end: the number that
    # tells a seller whether the video holds people, which a view count does
    # not. Only my_reels annotates it; anywhere else it is null.
    completion_rate = serializers.SerializerMethodField()

    class Meta(ReelCardSerializer.Meta):
        fields = ReelCardSerializer.Meta.fields + ['item_id', 'completion_rate']

    def get_completion_rate(self, obj):
        recorded = getattr(obj, 'recorded_views', None)
        if not recorded:
            return None
        return round(100 * (obj.completed_views or 0) / recorded)

    def validate_item_id(self, value):
        # Same ownership rule as FinalizeReelSerializer.validate_item_id: a
        # reel may only tag a product its own owner listed.
        if value is None:
            return value
        request = self.context.get('request')
        try:
            item = Item.objects.get(id=value)
        except Item.DoesNotExist:
            raise serializers.ValidationError('المنتج غير موجود')
        if not request or item.owner_id != request.user.id:
            raise serializers.ValidationError('اربط منتجاتك فقط')
        return value


class RequestReelUploadSerializer(serializers.Serializer):
    """Validates the request for presigned S3 upload URLs. No file field
    here — the actual bytes go straight from the app to S3 and never pass
    through Django (see ReelViewSet.request_upload_url)."""
    content_type = serializers.CharField()
    has_thumbnail = serializers.BooleanField(default=False)
    content_length = serializers.IntegerField(
        required=False, min_value=1, max_value=settings.REEL_MAX_VIDEO_BYTES)
    thumbnail_length = serializers.IntegerField(required=False, min_value=1, max_value=5 * 1024 * 1024)

    def validate_content_type(self, value):
        if not value.startswith('video/'):
            raise serializers.ValidationError('الملف يجب أن يكون فيديو')
        return value


class FinalizeReelSerializer(serializers.Serializer):
    """Validates the payload that turns a pending_upload Reel into a
    published one, once the bytes have actually landed in S3 (verified by
    ReelViewSet.finalize via aws_utils.head_object, not by this serializer)."""
    caption = serializers.CharField(required=False, allow_blank=True, default='')
    item_id = serializers.IntegerField(required=False, allow_null=True)
    duration_seconds = serializers.IntegerField(min_value=1, max_value=180)

    def validate_item_id(self, value):
        if value is None:
            return value
        request = self.context.get('request')
        try:
            item = Item.objects.get(id=value)
        except Item.DoesNotExist:
            raise serializers.ValidationError('المنتج غير موجود')
        if not request or item.owner_id != request.user.id:
            raise serializers.ValidationError('اربط منتجاتك فقط')
        return value


class ReelCommentSerializer(serializers.ModelSerializer):
    """Public reel comment. Deliberately exposes only id/username — never
    the full UserSerializer (email/phone), same convention as
    LiveSessionCommentSerializer since comments are visible to any viewer.

    is_store_owner يعلّم ردّ البائع بشارة: سؤال عن البضاعة يجيب عنه زبون
    آخر يختلف وزنه عن جواب صاحب المتجر نفسه. يُمرَّر store_owner_id في
    السياق كي لا يكلّف كل تعليق استعلاماً عن متجر الريل."""
    username = serializers.CharField(source='user.username', read_only=True)
    user_id = serializers.IntegerField(source='user.id', read_only=True)
    parent_id = serializers.IntegerField(read_only=True)
    reply_to_username = serializers.SerializerMethodField()
    is_store_owner = serializers.SerializerMethodField()
    # Annotated by the comments view (Exists); False for a guest.
    is_liked_by_me = serializers.SerializerMethodField()
    is_pinned = serializers.SerializerMethodField()

    class Meta:
        model = ReelComment
        fields = ['id', 'user_id', 'username', 'content', 'created_at',
                  'parent_id', 'reply_to_username', 'is_store_owner',
                  'likes_count', 'is_liked_by_me', 'is_pinned']

    def get_is_liked_by_me(self, obj):
        return bool(getattr(obj, 'is_liked_by_me', False))

    def get_is_pinned(self, obj):
        pinned_id = self.context.get('pinned_comment_id')
        return pinned_id is not None and obj.id == pinned_id

    def get_reply_to_username(self, obj):
        return obj.reply_to.username if obj.reply_to_id else None

    def get_is_store_owner(self, obj):
        owner_id = self.context.get('store_owner_id')
        return owner_id is not None and obj.user_id == owner_id


class ReelCommentThreadSerializer(ReelCommentSerializer):
    """تعليق رئيسي مع ردوده، الأقدم أولاً كمحادثة.

    الردود تأتي مُحمَّلة مسبقاً في thread_replies (Prefetch بـ to_attr)،
    فالقائمة كلها استعلامان مهما كثرت الردود."""
    replies = serializers.SerializerMethodField()

    class Meta(ReelCommentSerializer.Meta):
        fields = ReelCommentSerializer.Meta.fields + ['replies']

    def get_replies(self, obj):
        replies = getattr(obj, 'thread_replies', None)
        if replies is None:
            replies = obj.replies.select_related('user', 'reply_to').order_by('created_at', 'id')
        return ReelCommentSerializer(replies, many=True, context=self.context).data


class ReelCommentCreateSerializer(serializers.Serializer):
    content = serializers.CharField(max_length=300, trim_whitespace=True)
    # التعليق الذي يُردّ عليه، رئيسياً كان أو ردّاً. غيابه = تعليق جديد.
    parent_id = serializers.IntegerField(required=False, allow_null=True)

    def validate_content(self, value):
        if not value.strip():
            raise serializers.ValidationError('اكتب تعليقاً')
        return value.strip()


class LiveSessionItemSerializer(serializers.ModelSerializer):
    """A queued/shown product during a live session, with its live-only price/deposit"""
    item = ItemListSerializer(read_only=True)
    pay_in_full = serializers.SerializerMethodField()
    available_quantity = serializers.SerializerMethodField()
    # The reserve sheet starts at it (Item.order_floor with available_quantity).
    min_order_quantity = serializers.IntegerField(source='item.min_order_quantity', read_only=True)

    class Meta:
        model = LiveSessionItem
        fields = ['id', 'item', 'price', 'deposit_amount', 'pay_in_full', 'available_quantity',
                  'min_order_quantity', 'order', 'status', 'shown_at', 'created_at']
        read_only_fields = ['status', 'shown_at', 'created_at']

    def get_available_quantity(self, obj):
        """The most the reserve sheet lets a viewer ask for (views.live_stock)."""
        from .views import live_stock
        return live_stock(obj.item)

    def get_pay_in_full(self, obj):
        """No courier to collect the rest at the door: the price is paid now."""
        from .delivery_utils import get_active_delivery_company
        return get_active_delivery_company() is None


class LiveSessionItemCreateSerializer(serializers.Serializer):
    """Add a product to a live session's queue with a live-only price/deposit"""
    item_id = serializers.IntegerField()
    price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.01'),
                                     validators=[at_least_min_price])
    deposit_amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.00'))
    order = serializers.IntegerField(required=False, default=0)

    def validate_item_id(self, value):
        try:
            Item.objects.get(id=value)
        except Item.DoesNotExist:
            raise serializers.ValidationError('المنتج غير موجود')
        return value

    def validate(self, data):
        if data['deposit_amount'] > data['price']:
            raise serializers.ValidationError('لا يتجاوز العربون السعر')
        return data


class LiveSessionCardSerializer(serializers.ModelSerializer):
    """Lightweight card for the live-shopping discovery/browse feed"""
    store = PublicUserStoreSerializer(read_only=True)
    thumbnail = serializers.SerializerMethodField()
    is_liked_by_me = serializers.SerializerMethodField()

    class Meta:
        model = LiveSession
        fields = [
            'id', 'store', 'title', 'thumbnail', 'status',
            'current_viewer_count', 'peak_viewer_count', 'total_views', 'likes_count',
            'is_liked_by_me', 'scheduled_at', 'started_at', 'created_at',
        ]
        # A stream starts and ends by its own actions; its numbers are counted.
        read_only_fields = [
            'status', 'current_viewer_count', 'peak_viewer_count', 'total_views',
            'likes_count', 'started_at', 'ended_at', 'created_at',
        ]

    def get_thumbnail(self, obj):
        if not obj.thumbnail:
            return None
        request = self.context.get('request')
        return request.build_absolute_uri(obj.thumbnail.url) if request else obj.thumbnail.url

    def get_is_liked_by_me(self, obj):
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        return obj.likes.filter(user=request.user).exists()


class LiveSessionSerializer(LiveSessionCardSerializer):
    """Full live session detail — includes the queue and the current now_showing item.
    Deliberately never exposes stream_name (only join_token does)."""
    queue_items = LiveSessionItemSerializer(source='items', many=True, read_only=True)
    current_now_showing = serializers.SerializerMethodField()
    current_live_auction = serializers.SerializerMethodField()
    # Whether the requesting user is a session moderator — never true for
    # the store owner, who has full control regardless of this flag; the
    # app uses it to decide whether to show a viewer moderation controls.
    is_moderator = serializers.SerializerMethodField()
    # The seller's video stopped and has not come back (yet): a viewer who
    # joins now is told so, not shown a frozen frame.
    seller_away = serializers.SerializerMethodField()

    class Meta(LiveSessionCardSerializer.Meta):
        fields = LiveSessionCardSerializer.Meta.fields + [
            'description', 'ended_at', 'queue_items', 'current_now_showing', 'current_live_auction',
            'is_moderator', 'seller_away', 'pinned_comment', 'hearts_count',
        ]

    pinned_comment = serializers.SerializerMethodField()

    def get_pinned_comment(self, obj):
        if obj.pinned_comment_id is None:
            return None
        return LiveSessionCommentSerializer(obj.pinned_comment).data

    def get_seller_away(self, obj):
        return obj.status == 'live' and obj.publisher_left_at is not None

    def get_current_now_showing(self, obj):
        now_showing = obj.items.filter(status='now_showing').first()
        return LiveSessionItemSerializer(now_showing, context=self.context).data if now_showing else None

    def get_is_moderator(self, obj):
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        return obj.moderators.filter(user_id=request.user.id).exists()

    def get_current_live_auction(self, obj):
        auction = obj.auctions.filter(status='active').first()
        return LiveAuctionSerializer(auction, context=self.context).data if auction else None


class LiveSessionCreateSerializer(serializers.Serializer):
    """Validates input for starting/scheduling a new live session"""
    title = serializers.CharField(max_length=200)
    description = serializers.CharField(required=False, allow_blank=True, default='')
    thumbnail = serializers.ImageField(required=False, allow_null=True, validators=[validate_image])
    scheduled_at = serializers.DateTimeField(required=False, allow_null=True)
    start_immediately = serializers.BooleanField(default=False)


class ReserveLiveItemSerializer(serializers.Serializer):
    """Validates input for the one-tap 'reserve' action during a live session"""
    queue_item_id = serializers.IntegerField()
    quantity = serializers.IntegerField(default=1, min_value=1)
    screenshot = serializers.ImageField(validators=[validate_image])
    delivery_location_id = serializers.IntegerField(required=False, allow_null=True)
    # The app showed the full price as what is paid now (LiveSessionItem
    # pay_in_full). An older one showed only the deposit.
    pay_in_full = serializers.BooleanField(required=False, default=False)

    def validate_delivery_location_id(self, value):
        if value:
            request = self.context.get('request')
            try:
                Location.objects.get(id=value, user=request.user, is_active=True)
                return value
            except Location.DoesNotExist:
                raise serializers.ValidationError('عنوان التوصيل غير موجود')
        return value


class LiveSessionCommentSerializer(serializers.ModelSerializer):
    """Public live comment. Deliberately exposes only id/username — never
    nests the full UserSerializer here, since comments are visible to every
    (possibly anonymous) viewer and UserSerializer includes email/phone."""
    username = serializers.CharField(source='user.username', read_only=True)
    user_id = serializers.IntegerField(source='user.id', read_only=True)
    # The seller's own words stand out from the crowd's (gold, «التاجر»).
    is_host = serializers.SerializerMethodField()

    class Meta:
        model = LiveSessionComment
        fields = ['id', 'user_id', 'username', 'content', 'created_at', 'is_host']

    def get_is_host(self, obj):
        return obj.user_id == obj.session.store.user_id


class LiveSessionCommentCreateSerializer(serializers.Serializer):
    content = serializers.CharField(max_length=300, trim_whitespace=True)

    def validate_content(self, value):
        if not value.strip():
            raise serializers.ValidationError('اكتب تعليقاً')
        return value.strip()


class LiveSessionViewerSerializer(serializers.ModelSerializer):
    """A moderation-only listing row — store owner use, so username/id is
    enough (unlike LiveSessionCommentSerializer this never reaches anonymous
    viewers)."""
    username = serializers.CharField(source='user.username', read_only=True)
    user_id = serializers.IntegerField(source='user.id', read_only=True)
    # Populated by the view's queryset annotation (Exists() subqueries) —
    # not real model fields, so no source= needed as long as the attribute
    # name matches the annotation.
    is_moderator = serializers.BooleanField(read_only=True, default=False)
    is_banned = serializers.BooleanField(read_only=True, default=False)

    class Meta:
        model = LiveSessionViewer
        fields = ['user_id', 'username', 'is_watching', 'is_moderator', 'is_banned', 'joined_at', 'last_seen_at']


class LiveSessionModeratorSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    user_id = serializers.IntegerField(source='user.id', read_only=True)
    added_by_username = serializers.CharField(source='added_by.username', read_only=True)

    class Meta:
        model = LiveSessionModerator
        fields = ['user_id', 'username', 'added_by_username', 'created_at']


class AddLiveSessionModeratorSerializer(serializers.Serializer):
    user_id = serializers.IntegerField()

    def validate_user_id(self, value):
        if not User.objects.filter(id=value).exists():
            raise serializers.ValidationError('المستخدم غير موجود')
        return value


class LiveSessionBanSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)
    user_id = serializers.IntegerField(source='user.id', read_only=True)
    banned_by_username = serializers.CharField(source='banned_by.username', read_only=True)

    class Meta:
        model = LiveSessionBan
        fields = ['user_id', 'username', 'banned_by_username', 'reason', 'created_at']


class BanLiveSessionViewerSerializer(serializers.Serializer):
    user_id = serializers.IntegerField()
    reason = serializers.CharField(max_length=200, required=False, allow_blank=True, default='')

    def validate_user_id(self, value):
        if not User.objects.filter(id=value).exists():
            raise serializers.ValidationError('المستخدم غير موجود')
        return value


class ShowLiveItemSerializer(serializers.Serializer):
    """One-tap 'show this product now' for the store owner. price/deposit_amount
    are optional overrides — if omitted, the item's existing FixedPriceListing
    price/deposit are used automatically so nothing needs to be typed for an
    item that's already listed for sale."""
    item_id = serializers.IntegerField()
    price = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=Decimal('0.01'),
        required=False, allow_null=True, validators=[at_least_min_price],
    )
    deposit_amount = serializers.DecimalField(
        max_digits=14, decimal_places=2, min_value=Decimal('0.00'),
        required=False, allow_null=True
    )


class QuickShowItemSerializer(serializers.Serializer):
    """Show a product that was never added to the catalog before — the
    seller just holds it up on camera and types a title + price + deposit
    right here; a minimal backing Item is created transparently so the
    seller never has to visit a separate 'add product' screen first."""
    title = serializers.CharField(max_length=200)
    price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.01'),
                                     validators=[at_least_min_price])
    deposit_amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.00'))
    quantity = serializers.IntegerField(default=1, min_value=1)
    category_id = serializers.IntegerField(required=False, allow_null=True)
    condition = serializers.ChoiceField(choices=Item.CONDITION_CHOICES, required=False, default='unknown')
    description = serializers.CharField(required=False, allow_blank=True, default='')

    def validate_category_id(self, value):
        if value:
            try:
                Category.objects.get(id=value)
            except Category.DoesNotExist:
                raise serializers.ValidationError('التصنيف غير موجود')
        return value

    def validate(self, data):
        if data['deposit_amount'] > data['price']:
            raise serializers.ValidationError('لا يتجاوز العربون السعر')
        return data


class QuickLiveAuctionSerializer(serializers.Serializer):
    """Start a 2-minute live auction for a product — same one-tap spirit as
    QuickShowItemSerializer, but viewers bid instead of instantly reserving.
    A minimal backing Item is created the same way (see _create_quick_live_item)."""
    title = serializers.CharField(max_length=200)
    starting_price = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.01'),
                                              validators=[auction_starting_price_floor])
    minimum_increment = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.01'),
                                                 validators=[auction_increment_floor])
    bid_deposit = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('0.00'))
    quantity = serializers.IntegerField(default=1, min_value=1)
    category_id = serializers.IntegerField(required=False, allow_null=True)
    condition = serializers.ChoiceField(choices=Item.CONDITION_CHOICES, required=False, default='unknown')
    description = serializers.CharField(required=False, allow_blank=True, default='')

    def validate(self, attrs):
        _check_bid_deposit(attrs)
        return attrs

    def validate_category_id(self, value):
        if value:
            try:
                Category.objects.get(id=value)
            except Category.DoesNotExist:
                raise serializers.ValidationError('التصنيف غير موجود')
        return value


class LiveAuctionSerializer(serializers.ModelSerializer):
    """Lightweight live-auction state for the broadcast/viewer overlay —
    current price, minimum next bid, deposit, and time left. Full bid
    history/detail still goes through the regular AuctionListingSerializer
    and /auctions/{id}/bids/ if a client wants it."""
    item_title = serializers.CharField(source='item.title', read_only=True)
    item_image = serializers.SerializerMethodField()
    total_bids = serializers.SerializerMethodField()
    minimum_next_bid = serializers.SerializerMethodField()

    class Meta:
        model = AuctionListing
        fields = [
            'id', 'item_title', 'item_image', 'starting_price', 'current_price',
            'minimum_increment', 'minimum_next_bid', 'bid_deposit', 'status',
            'end_time', 'total_bids',
        ]

    def get_item_image(self, obj):
        first = obj.item.images.order_by('order').first()
        if not first:
            return None
        request = self.context.get('request')
        return request.build_absolute_uri(first.image.url) if request else first.image.url

    def get_total_bids(self, obj):
        return obj.bids.count()

    def get_minimum_next_bid(self, obj):
        return obj.current_price + obj.minimum_increment


class StoreChatCreateSerializer(serializers.Serializer):
    """Create or get a direct (store-level) chat with a store"""
    store_id = serializers.IntegerField()
    initial_message = serializers.CharField(required=False, allow_blank=True, default='',
                                            max_length=MessageCreateSerializer.MAX_LENGTH)

    def validate_store_id(self, value):
        try:
            UserStore.objects.get(id=value)
            return value
        except UserStore.DoesNotExist:
            raise serializers.ValidationError('المتجر غير موجود')

    def validate(self, data):
        request = self.context.get('request')
        store = UserStore.objects.get(id=data['store_id'])
        if store.user == request.user:
            raise serializers.ValidationError('لا يمكنك مراسلة متجرك')
        return data


class SupportChatCreateSerializer(serializers.Serializer):
    """Create or get the current user's one support conversation — no id
    needed, there's exactly one fixed counterparty (core/services/support.py)."""
    initial_message = serializers.CharField(required=False, allow_blank=True)


from .models import Wallet, DepositRequest, WithdrawalRequest


class WalletSerializer(serializers.ModelSerializer):
    available_balance = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)
    withdrawable_balance = serializers.SerializerMethodField()
    # Delivery fees they have yet to pay: in cash to the company, or out of
    # their next top-up or sale.
    trip_due = serializers.SerializerMethodField()

    class Meta:
        model = Wallet
        fields = ['balance', 'held_balance', 'available_balance', 'withdrawable_balance',
                  'trip_due', 'withdrawal_fee', 'updated_at']

    # Qi Card's fee on a withdrawal, for the app to show before it is asked for.
    withdrawal_fee = serializers.SerializerMethodField()

    def get_withdrawal_fee(self, obj):
        from .money.models import WithdrawalFee
        rates = WithdrawalFee.current()
        return {'fixed': str(rates.fixed), 'percent': str(rates.percent)}

    def get_trip_due(self, obj):
        from .money import dues
        return str(dues.owed(obj.user))

    def get_withdrawable_balance(self, obj):
        from .services.withdrawals import withdrawable_balance
        return str(withdrawable_balance(obj.user))


class DepositCreateSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal('1.00'))
    card_last4 = serializers.CharField(max_length=4, required=False, allow_blank=True)


class DepositRequestSerializer(serializers.ModelSerializer):
    class Meta:
        model = DepositRequest
        fields = ['id', 'amount', 'fee', 'status', 'card_last4', 'reference', 'created_at', 'completed_at']


class WithdrawalCreateSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=14, decimal_places=2)
    account_number = serializers.CharField(max_length=40, write_only=True)
    holder_name = serializers.CharField(max_length=120)
    # The fee the app showed them. Absent from versions that show none.
    fee = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)

    def validate_amount(self, value):
        if value < settings.WITHDRAWAL_MIN:
            raise serializers.ValidationError('أقل مبلغ للسحب %s د.ع' % '{:,}'.format(settings.WITHDRAWAL_MIN))
        return value

    def validate_account_number(self, value):
        from .services.installments.cards import InvalidCardNumber, validate_account
        try:
            return validate_account(value)
        except InvalidCardNumber as exc:
            raise serializers.ValidationError(str(exc))


class WithdrawalRequestSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source='user.username', read_only=True)

    class Meta:
        model = WithdrawalRequest
        fields = ['id', 'username', 'amount', 'fee', 'net', 'status', 'card_last4', 'holder_name',
                  'admin_notes', 'created_at', 'reviewed_at']

    net = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True)


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = ['id', 'notification_type', 'title', 'body', 'data', 'is_read', 'created_at']


# ─── Product Reviews ────────────────────────────────────────────────────────

class ProductReviewSerializer(serializers.ModelSerializer):
    """Read serializer for product reviews"""
    reviewer = UserSerializer(read_only=True)
    image_url = serializers.SerializerMethodField()

    class Meta:
        model = ProductReview
        fields = ['id', 'reviewer', 'item', 'score', 'comment', 'image', 'image_url', 'created_at', 'updated_at']
        read_only_fields = ['reviewer', 'created_at', 'updated_at']

    def get_image_url(self, obj):
        if obj.image:
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(obj.image.url)
            return obj.image.url
        return None


class ProductReviewCreateSerializer(serializers.ModelSerializer):
    """Write serializer for creating/updating product reviews"""

    class Meta:
        model = ProductReview
        fields = ['item', 'score', 'comment', 'image']

    def validate_score(self, value):
        if not (1 <= value <= 5):
            raise serializers.ValidationError("يجب أن يكون التقييم بين 1 و 5")
        return value

    def validate(self, data):
        request = self.context.get('request')
        item = data.get('item')
        if item and item.owner == request.user:
            raise serializers.ValidationError("لا يمكنك تقييم منتجك الخاص")
        if self.instance is None and item and not has_bought(request.user, item=item):
            raise serializers.ValidationError("يمكنك تقييم المنتج بعد شرائه واستلامه")
        return data

    def update(self, instance, validated_data):
        # An edit changes what was said, not what it was said about.
        validated_data.pop('item', None)
        return super().update(instance, validated_data)

    def create(self, validated_data):
        return ProductReview.objects.create(reviewer=self.context['request'].user, **validated_data)


# ─── Store Reviews ───────────────────────────────────────────────────────────

class StoreReviewSerializer(serializers.ModelSerializer):
    """Read serializer for store reviews"""
    reviewer = UserSerializer(read_only=True)

    class Meta:
        model = StoreReview
        fields = ['id', 'reviewer', 'store', 'score', 'comment', 'created_at', 'updated_at']
        read_only_fields = ['reviewer', 'created_at', 'updated_at']


class StoreReviewCreateSerializer(serializers.ModelSerializer):
    """Write serializer for creating/updating store reviews"""

    class Meta:
        model = StoreReview
        fields = ['store', 'score', 'comment']

    def validate_score(self, value):
        if not (1 <= value <= 5):
            raise serializers.ValidationError("يجب أن يكون التقييم بين 1 و 5")
        return value

    def validate(self, data):
        request = self.context.get('request')
        store = data.get('store')
        if store and store.user == request.user:
            raise serializers.ValidationError("لا يمكنك تقييم متجرك الخاص")
        if self.instance is None and store and not has_bought(request.user, owner=store.user):
            raise serializers.ValidationError("يمكنك تقييم المتجر بعد الشراء منه")
        return data

    def update(self, instance, validated_data):
        validated_data.pop('store', None)
        return super().update(instance, validated_data)

    def create(self, validated_data):
        return StoreReview.objects.create(reviewer=self.context['request'].user, **validated_data)
        read_only_fields = ['id', 'notification_type', 'title', 'body', 'data', 'created_at']


class InstallmentPlanSerializer(serializers.ModelSerializer):
    """What the buyer is agreeing to, or already agreed to.

    `card_last4` is all the app is ever told about the card or account. The
    holder's name is not returned: the eligibility check answers for any
    number typed in, so echoing the name would let anyone with a pending
    reservation look up who owns a Qi card. The financier's token and the
    manual path's full account number are never exposed either.
    """

    collected_count = serializers.SerializerMethodField()
    state_label = serializers.CharField(source='get_state_display', read_only=True)
    # Everything the buyer pays above the order total: Qi's two fees and the
    # platform's, shown to them as one "رسوم التقسيط" line.
    fees_amount = serializers.DecimalField(max_digits=14, decimal_places=2,
                                           read_only=True)

    class Meta:
        model = InstallmentPlan
        fields = [
            'reference', 'provider', 'state', 'state_label',
            'principal', 'months', 'monthly_amount', 'total_payable',
            'customer_fee_percent', 'customer_fee_amount', 'fees_amount',
            'collected_amount', 'collected_count',
            'card_last4', 'failure_reason',
            'expires_at', 'applied_at', 'created_at',
        ]
        read_only_fields = fields

    def get_collected_count(self, obj):
        return obj.collections.count()


def _reservation_installment(obj):
    """The live plan behind a reservation, flattened for the order card.

    A nested serializer would have been the obvious move, but this runs inside
    the reservations list: one more related read per row, for four values the
    card actually shows (مقسّطة، القسط الشهري، عدد الأقساط، آخر أربعة أرقام).
    """
    # 'requested' too: between "سيتم الاتصال بك" and the admin's decision the
    # order card has to say the request is in, or the buyer pays twice.
    plan = next(
        (p for p in obj.installment_plans.all()
         if p.state in ('active', 'settled', 'requested')),
        None,
    )
    if plan is None:
        return None
    return {
        'reference': plan.reference,
        'state': plan.state,
        'months': plan.months,
        'monthly_amount': str(plan.monthly_amount),
        'total_payable': str(plan.total_payable),
        'card_last4': plan.card_last4,
        'collected_count': plan.collections.count(),
    }


