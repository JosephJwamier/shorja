"""
ReSell Trust - URL Configuration
Main urls.py file for single-app structure
"""

from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import (
    TokenObtainPairView,
    TokenRefreshView,
    TokenVerifyView
)
from drf_yasg.views import get_schema_view
from drf_yasg import openapi
from rest_framework import permissions
from two_factor.urls import urlpatterns as tf_urls
from core.account_deletion_views import delete_account_page
from core.legal_views import legal_document_page
from core import campaign_views, share_views
from core.admin_site import enrol_on_server
from core.monitoring.views import monitoring_view
from core.inbox import views as inbox_views
from core.people import views as people_views
from core import dispatch_views
from core.money import courier_views, views as money_views
from core.auth_tokens import PolicyTokenObtainPairSerializer
from core.throttling import LoginUsernameAddressThrottle, LoginUsernameThrottle
from rest_framework.throttling import ScopedRateThrottle


class ThrottledTokenObtainPairView(TokenObtainPairView):
    """/api/auth/token/ is a second login door (username+password -> JWT),
    used by the delivery portal. It carries every control /api/auth/login/
    has: the same per-IP + per-username budget, and the same refusal of a
    password the policy no longer accepts."""
    serializer_class = PolicyTokenObtainPairSerializer
    throttle_classes = [ScopedRateThrottle, LoginUsernameAddressThrottle, LoginUsernameThrottle]
    throttle_scope = 'auth_login'

schema_view = get_schema_view(
    openapi.Info(
        title="ReSell Trust API",
        default_version='v1',
        description="""
        API documentation for ReSell Trust platform.

        ## Authentication
        Use the **Authorize** button to add your JWT token.
        Format: Bearer <your_token>

        ## Getting a Token
        1. Register or login via `/api/auth/login/`
        2. Copy the access token from the response
        3. Click **Authorize** and enter: Bearer <token>
        """,
        terms_of_service="https://shorjeh.com/legal/terms/",
        contact=openapi.Contact(email="support@shorjeh.com"),
        license=openapi.License(name="BSD License"),
    ),
    public=True,
    permission_classes=(permissions.AllowAny,),
)

urlpatterns = [
    # No device enrolment on the web: there the password is the only proof
    # of identity, so whoever knew it first could bind their own phone.
    # Staff enrol on the server (manage.py enroll_admin_2fa). Listed before
    # tf_urls so these match first and shadow two_factor's setup wizard.
    path('account/two_factor/setup/', enrol_on_server),
    path('account/two_factor/qrcode/', enrol_on_server),

    # Two-factor login (also the admin's LOGIN_URL — see settings.LOGIN_URL)
    # and the verified-only pages (backup tokens, disable). tf_urls already
    # bakes in its own 'account/' prefix on every path, so it's included at
    # the root here, not nested under an extra one.
    path('', include(tf_urls)),

    # Admin — path is env-configurable so it isn't sitting at the
    # well-known /admin/ every scanner tries first (see ADMIN_URL_PATH).
    # Before admin.site.urls, whose catch-all would otherwise read
    # "monitoring" as an app label and 404 it.
    path(settings.ADMIN_URL_PATH + 'monitoring/',
         admin.site.admin_view(monitoring_view), name='admin-monitoring'),
    # «ما ينتظرك» (core/inbox): زرّ «خذها»، والرسوم التي كانت في الصفحة الرئيسية.
    path(settings.ADMIN_URL_PATH + 'inbox/claim/',
         admin.site.admin_view(inbox_views.claim_view), name='admin-inbox-claim'),
    path(settings.ADMIN_URL_PATH + 'reports/',
         admin.site.admin_view(inbox_views.reports_view), name='admin-reports'),
    # صفحة الشخص وصفحة المتجر والبحث الموحّد (core/people).
    path(settings.ADMIN_URL_PATH + 'find/',
         admin.site.admin_view(people_views.search_view), name='admin-search'),
    path(settings.ADMIN_URL_PATH + 'people/<int:pk>/',
         admin.site.admin_view(people_views.person_view), name='admin-person'),
    path(settings.ADMIN_URL_PATH + 'people/<int:pk>/act/',
         admin.site.admin_view(people_views.person_act), name='admin-person-act'),
    path(settings.ADMIN_URL_PATH + 'stores/<int:pk>/',
         admin.site.admin_view(people_views.store_view), name='admin-store'),
    path(settings.ADMIN_URL_PATH + 'stores/<int:pk>/badge/',
         admin.site.admin_view(people_views.store_badge), name='admin-store-badge'),
    # المال (core/money): التسوية اليومية، قائمة تحويل اليوم، قيود التصحيح،
    # التقرير الشهري، و«من فعل ماذا».
    path(settings.ADMIN_URL_PATH + 'money/day/',
         admin.site.admin_view(money_views.day_view), name='admin-money-day'),
    path(settings.ADMIN_URL_PATH + 'money/transfers/',
         admin.site.admin_view(money_views.transfers_view), name='admin-money-transfers'),
    path(settings.ADMIN_URL_PATH + 'money/corrections/',
         admin.site.admin_view(money_views.corrections_view), name='admin-money-corrections'),
    path(settings.ADMIN_URL_PATH + 'money/couriers/',
         admin.site.admin_view(courier_views.couriers_view), name='admin-money-couriers'),
    path(settings.ADMIN_URL_PATH + 'money/couriers/<int:pk>/',
         admin.site.admin_view(courier_views.courier_view), name='admin-money-courier'),
    # أي شركة تحمل الطلب، ونقله من شركة إلى أخرى (core/services/dispatch).
    path(settings.ADMIN_URL_PATH + 'delivery/dispatch/',
         admin.site.admin_view(dispatch_views.dispatch_view), name='admin-dispatch'),
    path(settings.ADMIN_URL_PATH + 'money/dues/',
         admin.site.admin_view(money_views.dues_view), name='admin-money-dues'),
    path(settings.ADMIN_URL_PATH + 'money/month/',
         admin.site.admin_view(money_views.month_view), name='admin-money-month'),
    path(settings.ADMIN_URL_PATH + 'log/',
         admin.site.admin_view(money_views.log_view), name='admin-money-log'),
    path(settings.ADMIN_URL_PATH, admin.site.urls),

    # Authentication - JWT
    path('api/auth/token/', ThrottledTokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('api/auth/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('api/auth/token/verify/', TokenVerifyView.as_view(), name='token_verify'),

    # Public legal pages — علنية (رابط لمتاجر التطبيقات والإعلانات المدفوعة)
    # صفحات المشاركة على shorjeh.com. المسارات قصيرة عمداً: الرابط يُلصق
    # في واتساب ويُقرأ بالعين، و/p/123 أقصر من /share/product/123.
    #
    # تُخدم من نفس تطبيق Django لأن Caddy يوجّه النطاقين إلى web:8000؛
    # وهي عامة بلا مصادقة، فجالب واتساب لا يملك حساباً ولا يستطيع تسجيل
    # الدخول ليرسم بطاقة.
    # جذر shorjeh.com. يأتي بعد tf_urls في الترتيب، وهي لا تعرّف مساراً
    # فارغاً — فلولا ذلك لحجبته.
    path('', share_views.home, name='share-home'),
    path('get', share_views.get_app, name='share-get-app'),
    path('p/<int:listing_id>', share_views.product, name='share-product'),
    path('s/<int:store_id>', share_views.store, name='share-store'),
    path('a/<int:auction_id>', share_views.auction, name='share-auction'),
    path('l/<int:session_id>', share_views.live, name='share-live'),
    # الكتيّبات المطبوعة. الرابط في الباركود، وكل حرف أقلّ يجعله أسهل مسحاً.
    path('f/<slug:code>', campaign_views.campaign_landing, name='campaign-landing'),
    path('f/<slug:code>/book', campaign_views.campaign_book, name='campaign-book'),
    path('f/<slug:code>/get/<slug:target>', campaign_views.campaign_download, name='campaign-download'),

    path('legal/privacy/', legal_document_page, {'doc_type': 'privacy'}, name='legal-privacy'),
    path('legal/terms/', legal_document_page, {'doc_type': 'terms'}, name='legal-terms'),
    # Google Play: رابط ويب لحذف الحساب لمن لم يعد التطبيق على هاتفه.
    path('delete-account/', delete_account_page, name='delete-account'),

    # API Routes
    path('api/', include('core.urls')),
    path('api/ledger/', include('ledger.urls')),

    # Additional custom endpoints
    path('api/auth/', include('core.auth_urls')),  # Custom auth endpoints
]

# Development only: media/static served by Django, and the public API
# explorer. In production the reverse proxy serves files, and the schema
# (a complete map of every endpoint, wallet and admin routes included) is
# not published to anonymous callers at all.
if settings.DEBUG:
    urlpatterns += [
        path('swagger/', schema_view.with_ui('swagger', cache_timeout=0), name='schema-swagger-ui'),
        path('redoc/', schema_view.with_ui('redoc', cache_timeout=0), name='schema-redoc'),
        path('swagger.json', schema_view.without_ui(cache_timeout=0), name='schema-json'),
    ]
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
