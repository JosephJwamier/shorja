

from django.urls import path, include

from . import app_version_views, map_views

from rest_framework.routers import DefaultRouter


# Import your viewsets (assuming they're in views.py)
from .views import (
    UserViewSet,
    ItemViewSet,
    FixedPriceListingViewSet,
    AuctionViewSet,
    ReservationViewSet,
    RepresentativeViewSet,
    ItemTransferViewSet,
    ChatViewSet,
    MessageViewSet,
    RatingViewSet,
    DisputeViewSet,
    ReportViewSet,
    TransactionViewSet,
    CategoryViewSet,
    UserStoreViewSet, AdminWithdrawalViewSet, WalletViewSet,
    LocationViewSet,
    NotificationViewSet,
    ProductReviewViewSet,
    StoreReviewViewSet,
    LiveSessionViewSet,
    DeliveryOrderViewSet,
    ReelViewSet,
)
from .delivery_company_views import DeliveryCompanyAccountViewSet
from .legal_api import LegalDocumentViewSet


# Router for API endpoints
router = DefaultRouter()
router.register(r'users', UserViewSet, basename='user')
router.register(r'items', ItemViewSet, basename='item')
router.register(r'listings/fixed', FixedPriceListingViewSet, basename='fixed-listing')
router.register(r'auctions', AuctionViewSet, basename='auction')
router.register(r'reservations', ReservationViewSet, basename='reservation')
router.register(r'representatives', RepresentativeViewSet, basename='representative')
router.register(r'transfers', ItemTransferViewSet, basename='transfer')
router.register(r'chats', ChatViewSet, basename='chat')
router.register(r'messages', MessageViewSet, basename='message')
router.register(r'ratings', RatingViewSet, basename='rating')
router.register(r'disputes', DisputeViewSet, basename='dispute')
router.register(r'reports', ReportViewSet, basename='report')
router.register(r'transactions', TransactionViewSet, basename='transaction')
router.register(r'categories', CategoryViewSet, basename='category')
router.register(r'stores', UserStoreViewSet, basename='store')
router.register(r'wallet', WalletViewSet, basename='wallet')
router.register(r'admin/withdrawals', AdminWithdrawalViewSet, basename='admin-withdrawals')
router.register(r'locations', LocationViewSet, basename='location')
router.register(r'notifications', NotificationViewSet, basename='notification')
router.register(r'product-reviews', ProductReviewViewSet, basename='product-review')
router.register(r'store-reviews', StoreReviewViewSet, basename='store-review')
router.register(r'live-sessions', LiveSessionViewSet, basename='live-session')
router.register(r'reels', ReelViewSet, basename='reel')
router.register(r'delivery-orders', DeliveryOrderViewSet, basename='delivery-order')
# The company's account with the platform, for its portal (delivery_portal/).
router.register(r'delivery-company', DeliveryCompanyAccountViewSet, basename='delivery-company')
router.register(r'legal/documents', LegalDocumentViewSet, basename='legal-document')

from . import installment_views, live_hooks, payment_views

urlpatterns = [

    path('', include(router.urls)),

    path('app/version/', app_version_views.app_version, name='app-version'),

    # The map: what is in view, and the list behind a circle of one spot.
    path('map/', map_views.map_area, name='map-area'),
    path('map/items/', map_views.map_items, name='map-items'),
    path('map/stores/', map_views.map_stores, name='map-stores'),

    # Payments. Not a ViewSet: the webhook and the browser-return endpoint are
    # unauthenticated and have nothing to do with a resource's CRUD surface,
    # and routing them by provider name keeps adding a gateway to a settings
    # entry rather than a new URL block.
    path('payments/methods/', payment_views.payment_methods, name='payment-methods'),
    path('payments/create/', payment_views.create_payment, name='payment-create'),
    path('payments/return/', payment_views.payment_return, name='payment-return'),
    path('payments/sync-pending/', payment_views.sync_pending_payments,
         name='payment-sync-pending'),
    path('payments/webhook/<str:provider_name>/',
         payment_views.PaymentWebhookView.as_view(), name='payment-webhook'),
    path('payments/<str:reference>/', payment_views.payment_detail,
         name='payment-detail'),

    # التقسيط. نفس شكل الدفع أعلاه ولنفس السبب: الـ webhook يأتي من
    # المموّل لا من مستخدم، فلا سطح CRUD يُعلّق عليه. والفحص والتأكيد
    # نداءان لا واحد عن قصد — رقم البطاقة يعبر مرّة في الفحص، والتأكيد
    # يحمل مرجع العرض فقط. انظر installment_views.
    path('installments/options/', installment_views.installment_options,
         name='installment-options'),
    path('installments/request/', installment_views.request_installment,
         name='installment-request'),
    path('installments/<str:reference>/cancel/',
         installment_views.cancel_installment_request,
         name='installment-cancel'),
    path('installments/check/', installment_views.check_installment,
         name='installment-check'),
    path('installments/confirm/', installment_views.confirm_installment,
         name='installment-confirm'),
    path('installments/webhook/<str:provider_name>/',
         installment_views.InstallmentWebhookView.as_view(),
         name='installment-webhook'),

    # Live media-server callbacks. Same reasoning as the payment webhook
    # above: the caller is our own SRS box, not a user, so there is no
    # resource CRUD surface to hang it off. One path for every event — the
    # box is configured with these URLs in infra/live/srs.conf and proves
    # it is ours with ?secret=.
    path('live/srs/<str:event>/', live_hooks.SrsHookView.as_view(), name='srs-hook'),

    # HLS. Not SRS hooks — SRS has none for HLS, which is exactly the hole
    # these fill. Caddy sends the playlist here to be written for one
    # viewer (every segment URI in it signed), and asks the second one
    # about each segment through forward_auth. Both prove they came from
    # our Caddy with the same ?secret=. See HlsPlaylistView.
    path('live/hls-playlist/', live_hooks.HlsPlaylistView.as_view(), name='srs-hls-playlist'),
    path('live/hls-auth/', live_hooks.HlsAuthView.as_view(), name='srs-hls-auth'),

]