"""
ReSell Trust Django Settings
"""

import os
from pathlib import Path
from datetime import timedelta
from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_env_file(path):
    """Populate os.environ from a simple KEY=value .env file. Every setting
    below reads via os.environ.get(...), but nothing previously loaded .env
    into the process environment — it only worked by coincidence where a
    hardcoded default happened to match .env (e.g. the DB_* defaults).
    Real env vars (already set by the OS/IDE) take precedence and are not
    overwritten."""
    if not path.exists():
        return
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, value = line.partition('=')
        os.environ.setdefault(key.strip(), value.strip())


_load_env_file(BASE_DIR / '.env')

STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'  # or os.path.join(BASE_DIR, 'staticfiles')

_INSECURE_SECRET_KEY_PLACEHOLDER = 'your-secret-key-here-change-in-production'
SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY', _INSECURE_SECRET_KEY_PLACEHOLDER)

# Fails closed: an unset/misconfigured DEBUG env var now serves Django's
# production error pages (safe) instead of the full debug page (unsafe).
DEBUG = os.environ.get('DEBUG', 'False') == 'True'

ALLOWED_HOSTS = [
    host.strip()
    for host in os.environ.get('ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',')
    if host.strip()
]

# Hard-stop a production deploy that still carries dev-only defaults —
# these previously shipped silently (placeholder SECRET_KEY signs every JWT;
# a wildcard host defeats Host-header validation entirely).
if not DEBUG:
    if SECRET_KEY == _INSECURE_SECRET_KEY_PLACEHOLDER:
        raise ImproperlyConfigured(
            'DJANGO_SECRET_KEY must be set to a real, unique secret when DEBUG=False.'
        )
    if '*' in ALLOWED_HOSTS:
        raise ImproperlyConfigured(
            'ALLOWED_HOSTS must not contain "*" when DEBUG=False — set it to your real domain(s).'
        )


def _check_reels_storage_config():
    """Fail-closed check for the reel storage settings below (R2 endpoint,
    bucket, public base URL). Called once at import time when DEBUG=False,
    after those settings are defined — see the call site near
    REELS_PUBLIC_BASE_URL. Raise ImproperlyConfigured with a message that
    names the offending variable; return None when everything is sane.

    Settings-only — no network call at boot. An empty S3_ENDPOINT_URL is
    deliberately allowed: it means plain AWS S3, which is a valid (if no
    longer preferred) backend, not a half-migrated one."""
    from urllib.parse import urlparse

    if not AWS_STORAGE_BUCKET_NAME:
        raise ImproperlyConfigured(
            'AWS_STORAGE_BUCKET_NAME must be set when DEBUG=False — reels have nowhere to upload.'
        )
    if not REELS_PUBLIC_BASE_URL:
        raise ImproperlyConfigured(
            'REELS_PUBLIC_BASE_URL must be set when DEBUG=False — every reel would be served '
            'with an empty video_url. Connect a custom domain to the R2 bucket and put it here.'
        )
    public = urlparse(REELS_PUBLIC_BASE_URL)
    if public.scheme != 'https':
        # Android 9+ and iOS refuse cleartext media, so an http:// base
        # fails on the device, not in the server logs.
        raise ImproperlyConfigured(
            f'REELS_PUBLIC_BASE_URL must start with https:// (got {REELS_PUBLIC_BASE_URL!r}).'
        )
    if public.hostname and public.hostname.endswith('.r2.dev'):
        # The r2.dev subdomain is rate-limited and bypasses the cache —
        # fine for a manual check, not for serving video to users.
        raise ImproperlyConfigured(
            'REELS_PUBLIC_BASE_URL points at an r2.dev subdomain — connect a custom domain '
            'to the bucket (R2 > Settings > Custom Domains) and use that instead.'
        )
    if S3_ENDPOINT_URL and urlparse(S3_ENDPOINT_URL).scheme != 'https':
        raise ImproperlyConfigured(
            f'S3_ENDPOINT_URL must be an https:// URL (got {S3_ENDPOINT_URL!r}).'
        )
    return None

# Admin panel is served at a non-default path so it isn't the first thing a
# scanner tries. Must end with '/'. Override per environment via .env.
ADMIN_URL_PATH = os.environ.get('ADMIN_URL_PATH', 'admin/')

# An OTP-verified session before any admin page. Off — the owner's decision
# (2026-11-15), so the panel opens with the password alone. To turn it on:
# enrol a device on the server first (`manage.py enroll_admin_2fa
# <username>`; enrolment is never offered on the web, see
# core/admin_site.py), then set ADMIN_REQUIRE_2FA=True in .env and recreate
# web. In that order: switched on before enrolling, it locks the panel.
ADMIN_REQUIRE_2FA = os.environ.get('ADMIN_REQUIRE_2FA', 'False') == 'True'
# The name the authenticator app shows next to the code.
OTP_TOTP_ISSUER = 'Shorjeh Admin'

# Application definition
INSTALLED_APPS = [
    # Must be first: without 'daphne' registered, `manage.py runserver`
    # falls back to Django's plain WSGI command (no WebSocket support at
    # all) even though channels/ASGI_APPLICATION are configured below, and
    # running `daphne balla.asgi:application` directly skips static-file
    # serving entirely. Registering it here makes daphne's own runserver
    # override take effect, which wraps the ASGI app in
    # ASGIStaticFilesHandler in DEBUG — WebSockets and static files both
    # work through the one ordinary `manage.py runserver` command.
    'daphne',

    # Must precede django.contrib.admin: Django's app_directories template
    # loader takes the first match by INSTALLED_APPS order, and unfold
    # overrides admin/*.html to theme the panel.
    'unfold',
    'unfold.contrib.import_export',

    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',  # intcomma في صفحة المراقبة

    # Third party
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
    'django_filters',
    'drf_yasg',  # API documentation
    'channels',  # WebSocket support for chat
    'django_celery_beat',  # Scheduled tasks
    'django_celery_results',  # Store task results in DB

    # Admin panel security & auditing (Phase 0)
    'django_otp',
    'django_otp.plugins.otp_static',
    'django_otp.plugins.otp_totp',
    'two_factor',
    'axes',
    'auditlog',

    # Admin reports & exports (Phase 7)
    'import_export',

    # Your apps
    'core',
    'ledger',

]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # مباشرة بعد SecurityMiddleware كما توثّق whitenoise. Caddy يخدم
    # /static/ في الإنتاج، لكن هذه تضمن أن لوحة الإدارة تعمل حتى لو شُغّل
    # الحاوية خلف وكيل آخر أو بلا وكيل أصلاً.
    'whitenoise.middleware.WhiteNoiseMiddleware',
    # بعد هذين لا قبلهما: الأمان أولاً دائماً، وwhitenoise لا يخدم /api/.
    # ما زال يقيس كل ما بعده (الجلسات، والمصادقة، والعرض نفسه).
    # لا يلمس إلا /api/ (core/monitoring/middleware.py).
    'core.monitoring.middleware.MonitoringMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    # Arabic for the admin (RTL) and for /api/, so DRF's and Django's own
    # error messages reach the app in Arabic (core/middleware.py).
    'core.middleware.AdminLocaleMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django_otp.middleware.OTPMiddleware',  # after auth: needs request.user
    'auditlog.middleware.AuditlogMiddleware',  # after auth: records request.user as actor
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'axes.middleware.AxesMiddleware',  # must stay last
]

# axes checks credentials via the auth backend chain, so its backend must
# run first — otherwise a locked-out account could still authenticate.
AUTHENTICATION_BACKENDS = [
    'axes.backends.AxesStandaloneBackend',
    'django.contrib.auth.backends.ModelBackend',
]


ROOT_URLCONF = 'balla.urls'  # NOT 'resell_trust.urls'
# settings.py
FRONTEND_URL = os.environ.get('FRONTEND_URL', 'http://localhost:3000')

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                # Feeds LANGUAGE_BIDI into templates — what the admin theme
                # uses to switch dir="rtl" (see AdminLocaleMiddleware).
                'django.template.context_processors.i18n',
            ],
        },
    },
]

WSGI_APPLICATION = 'balla.wsgi.application'
ASGI_APPLICATION = 'balla.asgi.application'

# Database - MySQL Configuration
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.mysql',
        'NAME': os.environ.get('DB_NAME', 'balla'),
        'USER': os.environ.get('DB_USER', 'root'),
        'PASSWORD': os.environ.get('DB_PASSWORD', '1234'),
        'HOST': os.environ.get('DB_HOST', 'localhost'),
        'PORT': os.environ.get('DB_PORT', '3306'),
        'OPTIONS': {
            'init_command': "SET sql_mode='STRICT_TRANS_TABLES'",
            'charset': 'utf8mb4',
        },
    }
}

# Redis Cache & Celery
REDIS_URL = os.environ.get('REDIS_URL', 'redis://localhost:6379')

# ── Wevlix (رسائل التحقّق عبر واتساب) ────────────────────────────────────
# يُستدعى من الخادم بمفتاح سرّي، لا من التطبيق — فكل رسالة تمرّ بنا
# ويمكن خنقها وتسجيلها. (Firebase Phone Auth كانت تُرسل من الجهاز.)
#
# فارغ = الميزة معطّلة: نقاط التوثيق تردّ 503 برسالة واضحة بدل أن تنهار.
WEVLIX_API_KEY = os.environ.get('WEVLIX_API_KEY', '')
WEVLIX_BASE_URL = os.environ.get('WEVLIX_BASE_URL', 'https://api.wevlix.com')

# لغة قالب رمز التحقّق. Wevlix تختار قالب AUTHENTICATION معتمداً بهذه اللغة،
# وبلا لغة تفترض الإنجليزية — فإن لم يكن في الحساب قالب إنجليزي رُفض كل
# إرسال بـ 404 «No approved ... template available for locale en». مستخدمونا
# عراقيون، فالعربية هي الافتراضي؛ ويجب أن يكون في حساب Wevlix قالب
# مصادقة معتمد بها.
WEVLIX_OTP_LOCALE = os.environ.get('WEVLIX_OTP_LOCALE', 'ar').strip()

# مهلة صلاحية الرمز عندنا. Wevlix لها مهلتها أيضاً؛ هذه تحدّ عمر الربط
# بين الرقم و messageId في الذاكرة المؤقتة.
OTP_TTL_SECONDS = int(os.environ.get('OTP_TTL_SECONDS', '600'))

# سقف رسائل التحقّق على المنصة كلها في اليوم (بتوقيت بغداد). خنق
# otp_send يوقف عنواناً واحداً، أما مهاجم بعناوين كثيرة يرسل رموزاً لأرقام
# عشوائية فلا يوقفه إلا سقف للمجموع — وكل رسالة تُدفع من رصيد Wevlix.
# عند 80% منه يصل تنبيه إلى Sentry؛ ارفعه من .env قبل حملة إعلانية.
# حصة من السقف لا تمسّها إلا أرقام لها حساب: من يستنفد الباقي بأرقام عشوائية
# لا يمنع أصحاب الحسابات من استعادتها. ولكل عنوان حدّ يومي لتلك الأرقام.
OTP_MEMBERS_SHARE = float(os.environ.get('OTP_MEMBERS_SHARE', '0.4'))
OTP_STRANGERS_PER_IP_PER_DAY = int(os.environ.get('OTP_STRANGERS_PER_IP_PER_DAY', '40'))
OTP_DAILY_SEND_CAP = int(os.environ.get('OTP_DAILY_SEND_CAP', '500'))

CACHES = {
    'default': {
        'BACKEND': 'django_redis.cache.RedisCache',
        'LOCATION': f'{REDIS_URL}/1',
        'OPTIONS': {
            'CLIENT_CLASS': 'django_redis.client.DefaultClient',
        }
    }
}

# Celery Configuration
CELERY_BROKER_URL = f'{REDIS_URL}/0'
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_RESULT_BACKEND = 'django-db'  # Store results in database
CELERY_CACHE_BACKEND = 'django-cache'  # Use Django cache
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
# Same zone as TIME_ZONE so the crontab hours in CELERY_BEAT_SCHEDULE
# ('daily at 1 AM', 'weekly Sunday 3 AM') mean Baghdad night, not UTC.
CELERY_TIMEZONE = 'Asia/Baghdad'
CELERY_BEAT_SCHEDULER = 'django_celery_beat.schedulers:DatabaseScheduler'
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 30 * 60  # 30 minutes
CELERY_TASK_SOFT_TIME_LIMIT = 25 * 60  # 25 minutes

# اسم يبدأ بـ '=' يعمل معادلةً عند فتح التصدير في Excel.
IMPORT_EXPORT_ESCAPE_FORMULAE_ON_EXPORT = True

OFFER_VALID_HOURS = int(os.environ.get('OFFER_VALID_HOURS', '48'))
# «حذف للجميع» في المحادثة: خلال هذه المدة من الإرسال فقط.
CHAT_DELETE_FOR_EVERYONE_MINUTES = int(os.environ.get('CHAT_DELETE_FOR_EVERYONE_MINUTES', '60'))
COUPON_MAX_PERCENT = int(os.environ.get('COUPON_MAX_PERCENT', '70'))
# The smallest price anything can be sold at (the smallest note in use). A
# 1-dinar "sale" was a confirmed sale and a review for nothing.
MIN_ITEM_PRICE = int(os.environ.get('MIN_ITEM_PRICE', '250'))
# A sale counts toward a store's level, and earns its buyer a review, only
# from this much: two friends otherwise built a diamond store of cheap sales.
MIN_TRUSTED_SALE = int(os.environ.get('MIN_TRUSTED_SALE', '5000'))
# An auction opens at no less than this, and every bid adds at least this
# much: a 1-dinar step was a hundred bids that said nothing, and a push each.
AUCTION_MIN_STARTING_PRICE = int(os.environ.get('AUCTION_MIN_STARTING_PRICE', '1000'))
AUCTION_MIN_INCREMENT = int(os.environ.get('AUCTION_MIN_INCREMENT', '250'))
WITHDRAWAL_MIN = int(os.environ.get('WITHDRAWAL_MIN', '5000'))
WITHDRAWALS_MAX_PENDING = int(os.environ.get('WITHDRAWALS_MAX_PENDING', '2'))
# من رفض الاستلام هذا العدد خلال هذه الأيام يدفع كاملاً قبل الشحن.
REFUSALS_BEFORE_FULL_PAYMENT = int(os.environ.get('REFUSALS_BEFORE_FULL_PAYMENT', '3'))
REFUSALS_WINDOW_DAYS = int(os.environ.get('REFUSALS_WINDOW_DAYS', '90'))
# The one cap on a reel's video size, checked when the presigned upload is
# asked for and again on the object itself at finalize.
REEL_MAX_VIDEO_BYTES = int(os.environ.get('REEL_MAX_VIDEO_BYTES', str(100 * 1024 * 1024)))
REEL_MAX_UPLOADS_PER_DAY = int(os.environ.get('REEL_MAX_UPLOADS_PER_DAY', '30'))

# ---------------------------------------------------------------- Monitoring
# core/monitoring/. صفحة في الإدارة (/admin/monitoring/) وتنبيهات تيليجرام.
# بلا TELEGRAM_* تعمل الصفحة وحدها ولا يُرسَل شيء.
TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '')
TELEGRAM_ALERT_CHAT_ID = os.environ.get('TELEGRAM_ALERT_CHAT_ID', '')
# ساعة تقرير الصباح بتوقيت بغداد.
MONITOR_DAILY_REPORT_HOUR = int(os.environ.get('MONITOR_DAILY_REPORT_HOUR', '9'))
# تذكير بعطلٍ لم يُصلَح، كل كم ساعة.
MONITOR_REMIND_HOURS = int(os.environ.get('MONITOR_REMIND_HOURS', '6'))
MONITOR_DISK_WARN_PCT = int(os.environ.get('MONITOR_DISK_WARN_PCT', '80'))
MONITOR_DISK_FAIL_PCT = int(os.environ.get('MONITOR_DISK_FAIL_PCT', '90'))
# سرعة منفذ خادم البث بالميغابت: منها تُحسب نسبة امتلاء شبكته.
LIVE_UPLINK_MBPS = int(os.environ.get('LIVE_UPLINK_MBPS', '1000'))
# نطاقات تُفحص شهاداتها، مفصولة بفواصل. فارغ = ALLOWED_HOSTS ونطاق البث.
MONITOR_TLS_HOSTS = os.environ.get('MONITOR_TLS_HOSTS', '')
# روابط تظهر في الصفحة (اختيارية).
MONITOR_SENTRY_URL = os.environ.get('MONITOR_SENTRY_URL', '')
MONITOR_CRASHLYTICS_URL = os.environ.get('MONITOR_CRASHLYTICS_URL', '')

CELERY_BEAT_SCHEDULE = {
    # تذكير البائع بالتسليم — داخل نافذة الدوام وحدها.
    #
    # مرّتان في اليوم لا كل ساعة: التذكير عن مهلة يوم كامل، وتكراره
    # أكثر من ذلك إلحاحٌ لا فائدة فيه. والمهمّة نفسها ترفض العمل خارج
    # النافذة، فهذه الساعات والحارس يقولان الشيء نفسه مرّتين عن قصد —
    # تغيير النافذة في .env لا يجب أن يتطلّب تعديل جدولة.
    'remind-sellers-to-hand-over': {
        'task': 'core.tasks.remind_sellers_to_hand_over',
        'schedule': crontab(hour='10,17', minute=0),
    },

    # تنبيهات الطلبات من الخارج: سجّل الشحن، تجاوز الوعد، صار الاسترداد
    # متاحاً. مرّة يومياً تكفي — المهل بالأيام لا بالساعات.
    'abroad-order-notices': {
        'task': 'core.tasks.send_abroad_order_notices',
        'schedule': crontab(hour=11, minute=0),
    },

    # شحنات المحفظة التي لم يصل خبرها من البوّابة
    'sync-pending-payments': {
        'task': 'core.tasks.sync_pending_payments',
        'schedule': crontab(minute='*/20'),
    },

    # دفعات بطاقة أُعيدت لصاحبها بعد أن صارت رصيداً
    'recheck-settled-payments': {
        'task': 'core.tasks.recheck_settled_payments',
        'schedule': crontab(hour=4, minute=30),
    },

    # رسوم التخزين في اتفاقيات الجملة
    'collect-storage-fees': {
        'task': 'core.tasks.collect_storage_fees',
        'schedule': crontab(hour=9, minute=0),
    },

    # ثمن جملة أعلن البائع تسليمه ولم يعترض المشتري
    'settle-wholesale-handovers': {
        'task': 'core.tasks.settle_wholesale_handovers',
        'schedule': crontab(hour=10, minute=30),
    },

    # Reservation Management
    'process-expired-reservations': {
        'task': 'core.tasks.process_expired_reservations',
        'schedule': crontab(minute='*/15'),  # Every 15 minutes
    },
    'check-cancellation-eligibility': {
        'task': 'core.tasks.check_cancellation_eligibility',
        'schedule': crontab(minute='*/15'),  # Every 15 minutes
    },
    'release-payments-after-week': {
        'task': 'core.tasks.release_payments_after_week',
        'schedule': crontab(hour='*/6', minute=0),  # Every 6 hours
    },
    'send-pending-reservation-reminders': {
        'task': 'core.tasks.send_pending_reservation_reminders',
        'schedule': crontab(hour='*/4', minute=0),  # Every 4 hours
    },

    # Auction Management
    'activate-upcoming-auctions': {
        'task': 'core.tasks.activate_upcoming_auctions',
        'schedule': crontab(minute='*/1'),  # Every minute
    },
    'remind-auctions-ending-soon': {
        'task': 'core.tasks.remind_auctions_ending_soon',
        'schedule': crontab(minute='*/5'),
    },
    'process-ended-auctions': {
        'task': 'core.tasks.process_ended_auctions',
        'schedule': crontab(minute='*/1'),  # Every minute
    },
    'auto-complete-unclaimed-auction-reservations': {
        'task': 'core.tasks.auto_complete_unclaimed_auction_reservations',
        'schedule': crontab(minute='*/15'),  # Every 15 minutes
    },

    # Dispute Management
    'auto-close-resolved-disputes': {
        'task': 'core.tasks.auto_close_resolved_disputes',
        'schedule': crontab(hour=1, minute=0),  # Daily at 1 AM
    },

    # User Trust & Reputation
    'calculate-trust-scores': {
        'task': 'core.tasks.calculate_user_trust_scores',
        'schedule': crontab(hour=2, minute=0),  # Daily at 2 AM
    },
    # Store levels and the 'verified' badge. These three lived only in the
    # setup_celery_tasks command: a server where nobody ran it never
    # recomputed a level.
    'recompute-store-levels': {
        'task': 'core.tasks.recompute_store_levels',
        'schedule': crontab(hour=2, minute=15),
    },

    # Cleanup Tasks
    'purge-archived-items': {
        'task': 'core.tasks.purge_archived_items',
        'schedule': crontab(hour=3, minute=15, day_of_week=0),  # Weekly on Sunday
    },
    'decay-category-affinities': {
        'task': 'core.tasks.decay_category_affinities',
        'schedule': crontab(hour=3, minute=45, day_of_week=0),  # Weekly on Sunday
    },
    'cleanup-old-records': {
        'task': 'core.tasks.cleanup_old_notifications_and_tokens',
        'schedule': crontab(hour=3, minute=30),
    },
    'cleanup-old-messages': {
        'task': 'core.tasks.cleanup_old_messages',
        'schedule': crontab(hour=3, minute=0, day_of_week=0),  # Weekly on Sunday at 3 AM
    },

    # Live Shopping
    'end-abandoned-live-sessions': {
        'task': 'core.tasks.end_abandoned_live_sessions',
        'schedule': crontab(minute='*/1'),
    },
    'auto-end-stale-live-sessions': {
        'task': 'core.tasks.auto_end_stale_live_sessions',
        'schedule': crontab(minute='*/15'),  # Every 15 minutes
    },

    # Monitoring (core/monitoring/tasks.py): the per-minute check is also
    # the heartbeat that monitor_watchdog reads from the host's cron.
    'monitor-tick': {
        'task': 'core.monitoring.tasks.monitor_tick',
        'schedule': crontab(minute='*'),
    },
    'monitor-daily-report': {
        'task': 'core.monitoring.tasks.send_daily_report',
        'schedule': crontab(hour=MONITOR_DAILY_REPORT_HOUR, minute=0),
    },

    # Reels
    'cleanup-orphaned-reel-uploads': {
        'task': 'core.tasks.cleanup_orphaned_reel_uploads',
        'schedule': crontab(minute='*/30'),  # Every 30 minutes
    },
}

# Channels (WebSocket)
CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',

        'CONFIG': {
            'hosts': [REDIS_URL],
        },
    },
}

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    # 'phone' on top of Django's defaults: the 2026-11 pentest found accounts
    # whose password was their own number, and a "+964..." number is not
    # caught by NumericPasswordValidator because of the '+'.
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
     'OPTIONS': {'user_attributes': ('username', 'first_name', 'last_name',
                                     'email', 'phone')}},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# Internationalization
LANGUAGE_CODE = 'en-us'
# Storage stays UTC (USE_TZ=True); this only decides how times are
# rendered in the admin/templates and how Celery reads its crontabs.
# MySQL REQUIREMENT: any non-UTC zone makes Django wrap date lookups in
# CONVERT_TZ(), which needs MySQL's time zone tables loaded
# (`mysql_tzinfo_to_sql /usr/share/zoneinfo | mysql -u root -p mysql`).
# core/checks.py refuses `migrate` when they are missing.
TIME_ZONE = 'Asia/Baghdad'
USE_I18N = True
USE_TZ = True

# Static files
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
# ضغط الملفات الثابتة وتسميتها ببصمة محتواها، فيُخزّنها المتصفح للأبد
# بأمان ويُبطلها أي تغيير تلقائياً.
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage'},
}

# Project-level static dir is optional (the admin theme ships its own);
# listing a missing path is a permanent staticfiles.W004 on every command.
STATICFILES_DIRS = [d for d in [BASE_DIR / 'static'] if d.exists()]

# Media files
MEDIA_URL = 'media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Custom User Model
AUTH_USER_MODEL = 'core.User'

# سقف عام لكل الطلبات (core.throttling): سخيّ، فهو لإيقاف سيل لا لتقنين
# مستخدم. العنوان الواحد في العراق قد يحمل آلاف الأجهزة، فله سقف أعلى من الجهاز.
REQUEST_RATES = {
    'visitor_device': os.environ.get('RATE_VISITOR_DEVICE', '300/min'),
    'visitor_address': os.environ.get('RATE_VISITOR_ADDRESS', '1500/min'),
    'member': os.environ.get('RATE_MEMBER', '400/min'),
}

# REST Framework
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'core.auth_tokens.SessionJWTAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_FILTER_BACKENDS': [
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.SearchFilter',
        'rest_framework.filters.OrderingFilter',
    ],
    'EXCEPTION_HANDLER': 'core.api_errors.handler',
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 20,
    # The browsable HTML API is a dev convenience only: it is the surface
    # behind DRF's CVE-2024-21520 (XSS) and it leaks endpoint shapes, so
    # production answers JSON and nothing else.
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
    ] + (['rest_framework.renderers.BrowsableAPIRenderer'] if DEBUG else []),
    # No global throttle: the app is IsAuthenticated by default and Iraqi
    # carriers CGNAT thousands of users behind one IP, so a blanket per-IP
    # limit would hit real users first. Only the auth endpoints are
    # throttled (core/throttling.py, core/auth_views.py) — per IP *and* per
    # target account, since the second is what actually stops credential
    # stuffing and reset-code guessing when the first must stay generous.
    # Caddy is the one proxy: the last X-Forwarded-For entry is the caller, and
    # whatever a client writes before it does not buy a fresh bucket.
    'NUM_PROXIES': 1,
    'DEFAULT_THROTTLE_CLASSES': [
        'core.throttling.VisitorDeviceThrottle', 'core.throttling.VisitorAddressThrottle',
        'core.throttling.MemberThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'auth_login': '60/min',           # per IP: login/, token/, social-login/
        'auth_login_account': '5/min',    # per account and address
        'auth_login_account_total': '20/min',  # per account, all addresses
        'payments': '20/hour',            # per user: opening a card payment
        'auth_register': '30/hour',       # per IP
        'auth_reset': '30/hour',          # per IP: reset-password[-confirm]/
        'auth_reset_email': '5/hour',
        # رسائل التحقّق تكلّف مالاً حقيقياً لكل نداء ناجح، فالحدّ هنا
        # حماية من فاتورة لا من إساءة فقط. والتحقّق أرخص بكثير فيُترك
        # أوسع — وإلا حُبس من أخطأ الرمز مرّة.
        'otp_send': '10/hour',
        'otp_verify': '30/hour',     # per email — a 6-digit code needs this
        # فحص التقسيط يُجيب «هذه بطاقة كي كارد حقيقية» لأي رقم؛ بلا حدّ يصير
        # أداة لتجربة الأرقام. عشرة في الساعة أكثر مما يحتاجه مشترٍ أخطأ.
        'installments': '10/hour',   # per user: installments/check|request
    },
}

# JWT Settings
# 30 minutes: the app's ApiClient silently refreshes on 401 (one in-flight
# refresh, then the original request is replayed), so a short access token
# costs users nothing and bounds how long a leaked one is replayable.
# Refresh tokens rotate and the old one is blacklisted on every use.
SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=30),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'UPDATE_LAST_LOGIN': True,
    'ALGORITHM': 'HS256',
    'SIGNING_KEY': SECRET_KEY,
    'AUTH_HEADER_TYPES': ('Bearer',),
}


SWAGGER_SETTINGS = {
    'SECURITY_DEFINITIONS': {
        'Bearer': {
            'type': 'apiKey',
            'name': 'Authorization',
            'in': 'header',
            'description': 'JWT Authorization header using the Bearer scheme. Example: "Bearer {token}"'
        }
    },
    'USE_SESSION_AUTH': False,  # Disable session auth
    'JSON_EDITOR': True,
    'SUPPORTED_SUBMIT_METHODS': [
        'get',
        'post',
        'put',
        'delete',
        'patch'
    ],
}

# django-unfold: admin panel theme (Phase 1) + full sidebar (Phase 2).
# Sidebar groups link to specific model changelists, so every model
# registered in core/admin.py needs an entry here too — one not registered
# in core/admin.py yet stays reachable only by direct URL, not the sidebar.
from django.urls import reverse_lazy  # noqa: E402

UNFOLD = {
    'SITE_TITLE': 'بلة · الإدارة',
    'SITE_HEADER': 'لوحة تحكم بلة',
    'SITE_SUBHEADER': 'ReSell Trust',
    'SITE_SYMBOL': 'storefront',
    'SHOW_HISTORY': True,
    'SHOW_VIEW_ON_SITE': False,
    'BORDER_RADIUS': '6px',
    'DASHBOARD_CALLBACK': 'core.dashboard.dashboard_callback',
    'COLORS': {
        'primary': {
            '50': 'oklch(98% .012 200)',
            '100': 'oklch(95% .03 200)',
            '200': 'oklch(90% .055 200)',
            '300': 'oklch(82% .085 200)',
            '400': 'oklch(70% .105 200)',
            '500': 'oklch(58% .105 200)',
            '600': 'oklch(48% .095 200)',
            '700': 'oklch(40% .085 200)',
            '800': 'oklch(32% .065 200)',
            '900': 'oklch(24% .05 200)',
            '950': 'oklch(16% .035 200)',
        },
    },
    'SIDEBAR': {
        'show_search': True,
        'show_all_applications': False,
        'navigation': [
            {
                'title': 'المراقبة',
                'items': [
                    {'title': 'صحة النظام والنمو', 'icon': 'monitor_heart',
                     'link': reverse_lazy('admin-monitoring'),
                     'permission': 'core.monitoring.views.sidebar_permission'},
                ],
            },
            {
                'title': 'النزاعات',
                'items': [
                    {'title': 'مركز حل النزاعات', 'icon': 'balance', 'link': reverse_lazy('admin:core_dispute_changelist'),
                     'badge': 'core.admin_site.open_disputes', 'badge_variant': 'danger'},
                    {'title': 'البلاغات', 'icon': 'flag', 'link': reverse_lazy('admin:core_report_changelist'),
                     'badge': 'core.admin_site.pending_reports', 'badge_variant': 'warning'},
                ],
            },
            {
                'title': 'المستخدمون والمتاجر',
                'items': [
                    {'title': 'المستخدمون', 'icon': 'person', 'link': reverse_lazy('admin:core_user_changelist')},
                    {'title': 'المتاجر', 'icon': 'storefront', 'link': reverse_lazy('admin:core_userstore_changelist')},
                    {'title': 'متابعة المتاجر', 'icon': 'favorite', 'link': reverse_lazy('admin:core_storefollow_changelist')},
                    {'title': 'المواقع والعناوين', 'icon': 'location_on', 'link': reverse_lazy('admin:core_location_changelist')},
                    {'title': 'المندوبون', 'icon': 'badge', 'link': reverse_lazy('admin:core_representative_changelist')},
                ],
            },
            {
                'title': 'المنتجات والتصنيفات',
                'items': [
                    {'title': 'التصنيفات', 'icon': 'category', 'link': reverse_lazy('admin:core_category_changelist')},
                    {'title': 'المنتجات', 'icon': 'inventory_2', 'link': reverse_lazy('admin:core_item_changelist')},
                    {'title': 'سجل تنقّل المنتجات', 'icon': 'route', 'link': reverse_lazy('admin:core_itemlocationhistory_changelist')},
                ],
            },
            {
                'title': 'البيع والمزادات',
                'items': [
                    {'title': 'قوائم السعر الثابت', 'icon': 'sell', 'link': reverse_lazy('admin:core_fixedpricelisting_changelist')},
                    {'title': 'المزادات', 'icon': 'gavel', 'link': reverse_lazy('admin:core_auctionlisting_changelist')},
                    {'title': 'اتفاقيات إعادة البيع', 'icon': 'swap_horiz', 'link': reverse_lazy('admin:core_itemtransfer_changelist')},
                    {'title': 'رسوم التخزين', 'icon': 'warehouse', 'link': reverse_lazy('admin:core_storagefeepayment_changelist')},
                ],
            },
            {
                'title': 'الحجوزات والمعاملات',
                'items': [
                    {'title': 'الحجوزات', 'icon': 'shopping_cart', 'link': reverse_lazy('admin:core_reservation_changelist')},
                    {'title': 'المعاملات المالية', 'icon': 'receipt_long', 'link': reverse_lazy('admin:core_transaction_changelist')},
                ],
            },
            {
                'title': 'الثقة والمراسلات',
                'items': [
                    {'title': 'التقييمات', 'icon': 'star', 'link': reverse_lazy('admin:core_rating_changelist')},
                    {'title': 'مراجعات المنتجات', 'icon': 'rate_review', 'link': reverse_lazy('admin:core_productreview_changelist')},
                    {'title': 'مراجعات المتاجر', 'icon': 'reviews', 'link': reverse_lazy('admin:core_storereview_changelist')},
                    {'title': 'المحادثات', 'icon': 'forum', 'link': reverse_lazy('admin:core_chat_changelist')},
                    {'title': 'الرسائل', 'icon': 'chat', 'link': reverse_lazy('admin:core_message_changelist')},
                ],
            },
            {
                'title': 'التسويق والعروض',
                'items': [
                    {'title': 'الكتيّبات والباركود', 'icon': 'qr_code_2', 'link': reverse_lazy('admin:core_campaign_changelist')},
                    {'title': 'كوبونات المتاجر', 'icon': 'confirmation_number', 'link': reverse_lazy('admin:core_storecoupon_changelist')},
                    {'title': 'الكوبونات المُجمَّعة', 'icon': 'redeem', 'link': reverse_lazy('admin:core_couponcollection_changelist')},
                ],
            },
            {
                'title': 'البث المباشر',
                'items': [
                    {'title': 'الجلسات الحية', 'icon': 'live_tv', 'link': reverse_lazy('admin:core_livesession_changelist')},
                    {'title': 'الإعجابات', 'icon': 'thumb_up', 'link': reverse_lazy('admin:core_livesessionlike_changelist')},
                    {'title': 'التعليقات', 'icon': 'chat_bubble', 'link': reverse_lazy('admin:core_livesessioncomment_changelist')},
                ],
            },
            {
                'title': 'الريلز',
                'items': [
                    {'title': 'الريلز', 'icon': 'movie', 'link': reverse_lazy('admin:core_reel_changelist')},
                    {'title': 'الإعجابات', 'icon': 'thumb_up', 'link': reverse_lazy('admin:core_reellike_changelist')},
                    {'title': 'التعليقات', 'icon': 'chat_bubble', 'link': reverse_lazy('admin:core_reelcomment_changelist')},
                ],
            },
            {
                'title': 'التوصيل',
                'items': [
                    {'title': 'شركات التوصيل', 'icon': 'local_shipping', 'link': reverse_lazy('admin:core_deliverycompany_changelist')},
                    {'title': 'طلبات التوصيل', 'icon': 'package_2', 'link': reverse_lazy('admin:core_deliveryorder_changelist')},
                    {'title': 'دفعات التوصيل المجمّعة', 'icon': 'merge_type', 'link': reverse_lazy('admin:core_deliverybatch_changelist')},
                    {'title': 'التسويات النقدية', 'icon': 'price_check', 'link': reverse_lazy('admin:core_cashsettlement_changelist')},
                ],
            },
            {
                'title': 'التقسيط',
                'items': [
                    # الشارة = عدد الطلبات المنتظِرة، فتُرى من أي صفحة في
                    # اللوحة (core.admin_site.pending_installment_requests).
                    {'title': 'طلبات وخطط التقسيط', 'icon': 'credit_card',
                     'link': reverse_lazy('admin:core_installmentplan_changelist'),
                     'badge': 'core.admin_site.pending_installment_requests',
                     'badge_variant': 'warning'},
                    {'title': 'الأقساط المحصَّلة', 'icon': 'event_repeat',
                     'link': reverse_lazy('admin:core_installmentcollection_changelist')},
                    {'title': 'إرجاعات التمويل', 'icon': 'undo',
                     'link': reverse_lazy('admin:core_installmentreversal_changelist')},
                ],
            },
            {
                'title': 'المال والمحافظ',
                'items': [
                    {'title': 'المحافظ', 'icon': 'account_balance_wallet', 'link': reverse_lazy('admin:core_wallet_changelist')},
                    {'title': 'طلبات الإيداع', 'icon': 'add_card', 'link': reverse_lazy('admin:core_depositrequest_changelist')},
                    {'title': 'طلبات السحب', 'icon': 'payments', 'link': reverse_lazy('admin:core_withdrawalrequest_changelist'),
                     'badge': 'core.admin_site.pending_withdrawals', 'badge_variant': 'warning'},
                    {'title': 'عمليات الدفع (البوابة)', 'icon': 'receipt', 'link': reverse_lazy('admin:core_paymentintent_changelist')},
                    {'title': 'الإشعارات', 'icon': 'notifications', 'link': reverse_lazy('admin:core_notification_changelist')},
                ],
            },
            {
                'title': 'الأمان والوصول',
                'items': [
                    {'title': 'مجموعات الصلاحيات', 'icon': 'shield_person', 'link': reverse_lazy('admin:auth_group_changelist')},
                    {'title': 'محاولات الدخول', 'icon': 'lock_clock', 'link': reverse_lazy('admin:axes_accessattempt_changelist')},
                    {'title': 'أجهزة التحقق بخطوتين', 'icon': 'verified_user', 'link': reverse_lazy('admin:otp_totp_totpdevice_changelist')},
                    {'title': 'سجل التدقيق', 'icon': 'history', 'link': reverse_lazy('admin:auditlog_logentry_changelist')},
                ],
            },
        ],
    },
}

# CORS Settings
# الأصول الإنتاجية تُضاف من البيئة (بوابة التوصيل، صفحات المشاركة) بدل
# تعديل الكود لكل نطاق جديد. المحلية تبقى للتطوير.
CORS_ALLOWED_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:63342",  # Your IDE's built-in server
    "http://127.0.0.1:8000",
    "http://localhost:8000",
] + [o.strip() for o in os.environ.get('CORS_EXTRA_ORIGINS', '').split(',') if o.strip()]

# لوحة الإدارة ونماذج 2FA ترسل طلبات POST عبر HTTPS خلف وكيل؛ بدون هذه
# يرفض Django الطلب بـ CSRF verification failed.
CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in os.environ.get('CSRF_TRUSTED_ORIGINS', '').split(',') if o.strip()
]

# Allow all origins in development only (Flutter Web uses random ports).
# Safe now that DEBUG defaults to False — this can only activate via an
# explicit DEBUG=True in the environment, never by omission.
if DEBUG:
    CORS_ALLOW_ALL_ORIGINS = True

CORS_ALLOW_CREDENTIALS = True

# =============================================================================
# Live media provider (live shopping video).
#
# Media never passes through this server: Django hands the app the
# credentials to publish or watch a stream, and answers the media server's
# "may this be published/played?" hooks. The server is our own SRS box —
# see infra/live/ for the stack and core/services/live_media/ for the
# provider. Every value below has to be set for live to work at all; the
# provider raises rather than hand out credentials it cannot honour.
# =============================================================================
LIVE_MEDIA_PROVIDER = os.environ.get('LIVE_MEDIA_PROVIDER', 'srs')
SRS_PUBLIC_BASE_URL = os.environ.get('SRS_PUBLIC_BASE_URL', '')      # https://live.example.com
SRS_APP = os.environ.get('SRS_APP', 'live')
SRS_HOOK_SECRET = os.environ.get('SRS_HOOK_SECRET', '')              # same value as infra/live/.env
# SRS's own http_server, where Django reads a stream's real playlist before
# signing the segment URIs in it (core/live_hooks.HlsPlaylistView). It must
# point at SRS directly: the public live domain routes .m3u8 back into that
# same view, which would recurse. On the shared host SRS runs on the host's
# network while Django is in a compose container, hence host.docker.internal
# there — the same way Caddy reaches it.
SRS_HLS_ORIGIN = os.environ.get('SRS_HLS_ORIGIN', 'http://127.0.0.1:8080')
# SRS's own HTTP API, on the same box: used to drop open connections.
SRS_API_ORIGIN = os.environ.get('SRS_API_ORIGIN', SRS_HLS_ORIGIN.replace(':8080', ':1985'))
LIVE_TOKEN_SECRET = os.environ.get('LIVE_TOKEN_SECRET', '')          # signs publish/play tokens
LIVE_TOKEN_TTL_SECONDS = int(os.environ.get('LIVE_TOKEN_TTL_SECONDS', '3600'))
TURN_HOST = os.environ.get('TURN_HOST', '')                          # live.example.com
# Plain STUN/TURN and TURN-over-TLS are separate listeners on separate
# ports, so one number cannot describe both: handing a client
# turns://host:3478 points TLS at a plaintext port and the relay simply
# never connects — silently, since ICE just reports no candidate.
TURN_PORT = int(os.environ.get('TURN_PORT', '3478'))
TURN_TLS_PORT = int(os.environ.get('TURN_TLS_PORT', '5349'))
TURN_SECRET = os.environ.get('TURN_SECRET', '')                      # same value as infra/live/.env

# Live Shopping
LIVE_SESSION_MAX_DURATION_HOURS = int(os.environ.get('LIVE_SESSION_MAX_DURATION_HOURS', '6'))
# How long a seller's stream may be gone (phone dropped) before the session
# ends by itself; coming back within it carries on.
LIVE_PUBLISHER_GRACE_MINUTES = int(os.environ.get('LIVE_PUBLISHER_GRACE_MINUTES', '5'))

# Reels (short vertical video) — Cloudflare R2 object storage.
# Video/thumbnail bytes never pass through Django: the app PUTs directly to
# the bucket via presigned URLs (core/aws_utils.py), and playback is served
# from the bucket's custom domain on Cloudflare's CDN — zero egress fees,
# which is what made R2 win over S3 + BunnyCDN for an all-Iraq audience
# (BunnyCDN bills the Middle East at $0.06/GB, CloudFront at $0.11/GB).
# Django only makes control-plane boto3 calls (presign/head_object/
# copy_object/delete_object).
#
# R2 speaks the S3 API, so the credential names stay boto3's own. Leaving
# S3_ENDPOINT_URL empty falls back to plain AWS S3 (region-based endpoint).
AWS_ACCESS_KEY_ID = os.environ.get('AWS_ACCESS_KEY_ID', '')
AWS_SECRET_ACCESS_KEY = os.environ.get('AWS_SECRET_ACCESS_KEY', '')
# R2 ignores the region but boto3 insists on one; 'auto' is what Cloudflare documents.
AWS_S3_REGION_NAME = os.environ.get('AWS_S3_REGION_NAME', 'auto')
AWS_STORAGE_BUCKET_NAME = os.environ.get('AWS_STORAGE_BUCKET_NAME', '')
# https://<ACCOUNT_ID>.r2.cloudflarestorage.com — from R2 > Manage API Tokens.
S3_ENDPOINT_URL = os.environ.get('S3_ENDPOINT_URL', '')
# Public playback base, no trailing slash: the R2 bucket's custom domain
# (e.g. https://media.example.com). Never the r2.dev subdomain in
# production — it is rate-limited and bypasses the cache. Falls back to the
# old BunnyCDN variable so a not-yet-migrated .env keeps serving.
# بريد المنصّة إلى العملاء: مُطفأ حتى يُضبط مُرسِل حقيقي.
#
# كل بريد يخرج من المنصّة يمرّ بـNotificationService.send_email، وهذه الراية
# توقفه هناك: الإشعارات، والحجوزات، والمزادات، والمحفظة، وتفعيل البريد،
# واستعادة كلمة المرور بالبريد. الإشعارات الفورية (FCM) لا تتأثّر — وهي
# الناقل الفعلي للمعاملات، فالحجز يبلّغ صاحبه كما كان.
#
# مُطفأة افتراضياً لا مُشعلة: بلا SMTP كان send_mail يرمي استثناءً يُلتقط
# ويُسجّل كخطأ عند كل حجز ومزايدة، فتمتلئ السجلات بعطبٍ ليس عطباً. والإطفاء
# الصريح يقول ذلك بدل أن يبدو خللاً.
EMAIL_NOTIFICATIONS_ENABLED = (
    os.environ.get('EMAIL_NOTIFICATIONS_ENABLED', 'false').strip().lower()
    in ('1', 'true', 'yes', 'on')
)

# ---------------------------------------------------------------------------
# تذكير البائع بتسليم الطلب لشركة التوصيل
# ---------------------------------------------------------------------------
# بعد كم ساعة من **دفع المشتري** (لا من الحجز): مهلة البائع تبدأ حين تصير
# عليه مسؤولية، لا حين ضغط المشتري «احجز».
SELLER_HANDOVER_REMINDER_HOURS = int(
    os.environ.get('SELLER_HANDOVER_REMINDER_HOURS', '24'))

# نافذة الإرسال بتوقيت بغداد. رسالة واتساب الثالثة فجراً توقظ التاجر،
# ومن أيقظناه مرّة يُسكت الرقم — فنخسر معه إشعارات الحجز والمزاد.
SELLER_REMINDER_WINDOW_START = int(
    os.environ.get('SELLER_REMINDER_WINDOW_START', '9'))
SELLER_REMINDER_WINDOW_END = int(
    os.environ.get('SELLER_REMINDER_WINDOW_END', '21'))

# اسم قالب واتساب المعتمد عند Meta. فارغاً يُرسَل الإشعار الفوري وحده —
# الميزة تعمل منقوصةً لا أن تتعطّل.
WEVLIX_TEMPLATE_HANDOVER_REMINDER = os.environ.get(
    'WEVLIX_TEMPLATE_HANDOVER_REMINDER', '')

# رابط التطبيق على Google Play. فارغ قبل النشر: صفحات المشاركة تُظهر
# «قادم قريباً» بدل زرّ يقود إلى 404. يُضبط في .env يوم النشر بلا تعديل كود.
PLAY_STORE_URL = os.environ.get('PLAY_STORE_URL', '')
APP_STORE_URL = os.environ.get('APP_STORE_URL', '')
# تحميل مباشر لملف APK في صفحات الكتيّبات (core/campaign_views.py). فارغ = لا زرّ.
APK_DOWNLOAD_URL = os.environ.get('APK_DOWNLOAD_URL', '')

# أقدم رقم بنية (`+N` في pubspec) ما زال يُخدم. أقدم منه يرى «حدّث
# التطبيق» عند الإقلاع — انظر core/app_version_views.py. صفر = لا منع.
# يُرفع بعد وصول النسخة الجديدة إلى المتجر، لا قبله.
APP_MIN_BUILD_ANDROID = int(os.environ.get('APP_MIN_BUILD_ANDROID', '0'))
APP_MIN_BUILD_IOS = int(os.environ.get('APP_MIN_BUILD_IOS', '0'))

REELS_PUBLIC_BASE_URL = (
    os.environ.get('REELS_PUBLIC_BASE_URL')
    or os.environ.get('BUNNYCDN_PULL_ZONE_BASE_URL', '')
)
REEL_PRESIGNED_URL_TTL_SECONDS = int(os.environ.get('REEL_PRESIGNED_URL_TTL_SECONDS', '900'))
REEL_PENDING_UPLOAD_CLEANUP_HOURS = int(os.environ.get('REEL_PENDING_UPLOAD_CLEANUP_HOURS', '2'))

if not DEBUG:
    _check_reels_storage_config()

# Firebase Configuration
# Download your service account key from:
# Firebase Console -> Project Settings -> Service Accounts -> Generate new private key
FIREBASE_CREDENTIALS_PATH = os.environ.get(
    'FIREBASE_CREDENTIALS_PATH',
    BASE_DIR / 'firebase-credentials.json'
)

# Firestore-based chat sync is paused (Firebase billing disabled) — live chat uses
# the WebSocket transport instead. Flip to 'True' to reactivate Firestore chat sync.
FIRESTORE_CHAT_SYNC_ENABLED = os.environ.get('FIRESTORE_CHAT_SYNC_ENABLED', 'False') == 'True'

# Email Configuration
EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
EMAIL_HOST = os.environ.get('EMAIL_HOST', 'smtp.gmail.com')
EMAIL_PORT = int(os.environ.get('EMAIL_PORT', '587'))
EMAIL_USE_TLS = True
EMAIL_HOST_USER = os.environ.get('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.environ.get('EMAIL_HOST_PASSWORD', '')
# reselltrust.com اسم قديم للمشروع ولا يملكه أحد منّا — رسالة تخرج
# منه تُعامَل كمنتحِلة وتسقط في البريد المزعج.
DEFAULT_FROM_EMAIL = os.environ.get('DEFAULT_FROM_EMAIL', 'noreply@shorjeh.com')
# بريد الدعم الذي يُعرض للمستخدمين (صفحة حذف الحساب /delete-account/).
# يجب أن يستقبل فعلاً: shorjeh.com يمرّ بريده عبر Cloudflare Email Routing،
# فيُضاف له مسار هناك. (سياسة الخصوصية كتبت support@shorja.com، ونطاق
# shorja.com ليس لنا.)
SUPPORT_EMAIL = os.environ.get('SUPPORT_EMAIL', 'support@shorjeh.com')

# Application Settings
RESERVATION_EXPIRY_HOURS = int(os.environ.get('RESERVATION_EXPIRY_HOURS', '48'))
MINIMUM_DEPOSIT_PERCENTAGE = int(os.environ.get('MINIMUM_DEPOSIT_PERCENTAGE', '10'))
MAXIMUM_DEPOSIT_PERCENTAGE = int(os.environ.get('MAXIMUM_DEPOSIT_PERCENTAGE', '50'))

# Auction Settings
AUCTION_BID_EXTENSION_MINUTES = int(os.environ.get('AUCTION_BID_EXTENSION_MINUTES', '5'))
AUCTION_MINIMUM_DURATION_HOURS = int(os.environ.get('AUCTION_MINIMUM_DURATION_HOURS', '24'))

# Security Settings (Production)
if not DEBUG:
    # إلزامي خلف وكيل عكسي (Caddy/nginx): الوكيل ينهي TLS ويمرّر الطلب
    # إلى daphne عبر HTTP، فيظنّه Django غير آمن ويعيد توجيهه إلى HTTPS
    # إلى ما لا نهاية. هذه الترويسة هي ما يكسر الحلقة.
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SECURE_SSL_REDIRECT = True
    # خطّافات SRS تُستثنى من إعادة التوجيه إلى HTTPS.
    #
    # SRS ينادي Django على الحلقة المحلية بـHTTP مباشرةً، لا عبر Caddy —
    # وهذا مقصود (انظر تعليق ports في deploy/docker-compose.yml): المرور
    # عبر api.shorjeh.com والعودة كان سيضع رحلة عامة كاملة في مسار كل
    # مشاهد. لكنه يعني أن الترويسة التي تكسر حلقة التوجيه أعلاه غائبة،
    # فيردّ Django 301 — وSRS يقرأ أي جواب غير {"code": 0} رفضاً، فيمنع
    # **كل** نشر و**كل** مشاهدة. ولا يظهر ذلك في أي سجل إلا سجل SRS.
    #
    # ولا يُضعِف هذا شيئاً: المسار غير منشور للعالم (daphne على
    # 127.0.0.1:8000 وحدها)، وحجّته سرٌّ مشترك لا هيئة النقل.
    SECURE_REDIRECT_EXEMPT = [r'^api/live/srs/']
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = 'DENY'
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True

# django-axes: lock out repeated failed admin-login attempts instead of
# allowing unlimited password guessing against staff accounts.
AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = timedelta(minutes=30)
# One list inside the list = lock on the (username AND ip_address) pair, not
# on either alone. Behind Caddy every request shares one proxy IP, so locking
# on ip_address by itself froze login for the whole platform after any five
# failures anywhere; locking on username alone let one attacker lock a victim
# out at will. The pair locks only the account being guessed from the address
# guessing it.
AXES_LOCKOUT_PARAMETERS = [['username', 'ip_address']]
# Read the real client IP from the X-Forwarded-For that Caddy appends, not
# REMOTE_ADDR (which is Caddy's container address, the same for everyone).
# core.axes_ip.client_ip takes the right-most entry — the one Caddy appends and
# a client cannot spoof. Without it the IP half of the pair above would be one
# value for the whole platform and the lock would still be global.
AXES_CLIENT_IP_CALLABLE = 'core.axes_ip.client_ip'
AXES_RESET_ON_SUCCESS = True

# django-two-factor-auth: route the admin's login redirect through the
# 2FA-aware login wizard instead of Django's plain admin login page. Staff
# who haven't enrolled a device still get an ordinary username/password
# login — the wizard only adds a token step once a confirmed device exists
# — so installing this does not lock anyone out by itself. The actual hard
# requirement is a separate opt-in: ADMIN_REQUIRE_2FA above.
LOGIN_URL = 'two_factor:login'
LOGIN_REDIRECT_URL = f'/{ADMIN_URL_PATH}'
TWO_FACTOR_PATCH_ADMIN = True

# django-auditlog: which sensitive models get a "who changed what, when"
# trail. Registered in core/apps.py so it applies regardless of whether the
# model is exposed in core/admin.py yet.
AUDITLOG_INCLUDE_ALL_MODELS = False

# Logging
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'file': {
            'level': 'INFO',
            # 10 MB x 5 — a plain FileHandler had grown past 100k lines in
            # dev alone; in production it would eventually fill the disk.
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': BASE_DIR / 'logs' / 'django.log',
            'maxBytes': 10 * 1024 * 1024,
            'backupCount': 5,
            'formatter': 'verbose',
        },
        'console': {
            'level': 'DEBUG',
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console', 'file'],
        'level': 'INFO',
    },
    'loggers': {
        'django': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
            'propagate': False,
        },
        'celery': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}

# =============================================================================
# Error monitoring (Sentry). Silent no-op until SENTRY_DSN is set, so dev
# and tests never ship events. Django + Celery integrations cover both the
# request path and the beat/worker tasks (auctions, payouts, cleanups),
# which is where a silent failure would otherwise cost real money.
# =============================================================================
SENTRY_DSN = os.environ.get('SENTRY_DSN', '')
def _scrub_card_numbers(event, hint):
    """يُمرَّر إلى Sentry كـ before_send — انظر
    core/services/installments/cards.py. يُستورَد هنا بتأخير لأن settings
    تُقرأ قبل تحميل التطبيقات."""
    from core.services.installments.cards import scrub_sentry_event
    return scrub_sentry_event(event, hint)


if SENTRY_DSN:
    import sentry_sdk
    from sentry_sdk.integrations.celery import CeleryIntegration
    from sentry_sdk.integrations.django import DjangoIntegration

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[DjangoIntegration(), CeleryIntegration()],
        environment=os.environ.get('SENTRY_ENVIRONMENT', 'development' if DEBUG else 'production'),
        release=os.environ.get('SENTRY_RELEASE', ''),
        # Performance tracing is opt-in — errors are the point at launch.
        traces_sample_rate=float(os.environ.get('SENTRY_TRACES_SAMPLE_RATE', '0')),
        # Never attach usernames/emails/IPs to events by default.
        send_default_pii=False,
        # ولا أرقام بطاقات: جسم الطلب يُرفَق مع الخطأ، ونداء فحص التقسيط
        # يحمل رقم بطاقة كي كارد — فأي 500 بعده كان سيشحن الرقم إلى متتبّع
        # الأخطاء، وهو آخر مكان يفكّر أحد بالبحث فيه عنه.
        before_send=_scrub_card_numbers,
    )

# =============================================================================
# بوابات الدفع
# -----------------------------------------------------------------------------
# كل مزوّد مدخل واحد هنا؛ إضافة بوابة جديدة = صنف في core/services/payments/
# وسطر في هذا القاموس. المزوّد بلا بيانات اعتماد لا يظهر للمستخدم أصلاً
# (enabled_providers)، فلا تُعرض طريقة دفع تفشل عند الضغط عليها.
#
# الأسرار من البيئة فقط. القيم الافتراضية هنا هي بيانات الاختبار المنشورة
# علناً في وثائق القاصة، وتصلح للـ sandbox لا غير.
# =============================================================================
PAYMENT_PROVIDERS = {
    'alqaseh': {
        'BASE_URL': os.environ.get('ALQASEH_BASE_URL', 'https://api-test.alqaseh.com/v1'),
        'CHECKOUT_BASE_URL': os.environ.get('ALQASEH_CHECKOUT_BASE_URL',
                                            'https://pay-test.alqaseh.com'),
        'CLIENT_ID': os.environ.get('ALQASEH_CLIENT_ID', ''),
        'CLIENT_SECRET': os.environ.get('ALQASEH_CLIENT_SECRET', ''),
        'TIMEOUT': int(os.environ.get('ALQASEH_TIMEOUT', '30')),
        'TOKEN_EXPIRY_HOURS': int(os.environ.get('ALQASEH_TOKEN_EXPIRY_HOURS', '2')),
    },
}

# مخطّط الرابط العميق الذي يعيد المتصفّح إلى التطبيق بعد الدفع.
APP_DEEP_LINK_SCHEME = os.environ.get('APP_DEEP_LINK_SCHEME', 'balla')

# =============================================================================
# التقسيط — مموّلون خارجيون (كي كارد)
# -----------------------------------------------------------------------------
# مموّل لا بوابة: هو من يدفع ثمن الطلب للمنصة، ثم يستقطع من راتب المشتري
# عشرة أشهر. النموذجان المتّفَق عليهما مع كي كارد يختلفان بحقل واحد:
#
#   upfront  (الافتراضي) تدفع كي كارد كامل المبلغ للمنصة الآن ناقص نسبة
#            التاجر، وتتابع هي الاستقطاع. لا مخاطرة ائتمانية ولا تمويل علينا.
#   monthly  تستقطع شهرياً وتودع في حساب المنصة، وتأخذ نسبة المشتري فقط —
#            لكن المنصة هي من يموّل البائع حتى آخر قسط. الحساب الذي رجّح
#            upfront في QICARD_INSTALLMENTS_README.md.
#
# النسب هنا هي ما عُرض علينا (10% من المشتري تُضاف على سعره، 5% من التاجر
# تُخصم من التسوية)؛ أي إعادة تفاوض تغيير متغيّر بيئة لا تغيير كود.
#
# المزوّد بلا بيانات اعتماد لا يظهر للمشتري أصلاً، و SANDBOX يجيب محلياً
# بلا شبكة (ولا يعمل إلا مع DEBUG) حتى تصل بيانات كي كارد الحقيقية.
# =============================================================================
INSTALLMENT_PROVIDERS = {
    'qicard': {
        # manual (الافتراضي): المشتري يرسل رقم حسابه، والإدارة تتحقّق وتتصل
        # به وتفعّل الخطة في منصة كي كارد ثم توافق من لوحة الإدارة.
        # api: الفحص والتأكيد الآلي عبر API كي كارد — بانتظار وثيقتهم.
        'MODE': os.environ.get('QICARD_MODE', 'manual'),
        # 0 يُخفي التقسيط من التطبيق كلياً.
        'ENABLED': os.environ.get('QICARD_ENABLED', '1'),
        'BASE_URL': os.environ.get('QICARD_BASE_URL', ''),
        'MERCHANT_ID': os.environ.get('QICARD_MERCHANT_ID', ''),
        'CLIENT_ID': os.environ.get('QICARD_CLIENT_ID', ''),
        'CLIENT_SECRET': os.environ.get('QICARD_CLIENT_SECRET', ''),
        'API_KEY': os.environ.get('QICARD_API_KEY', ''),
        'WEBHOOK_SECRET': os.environ.get('QICARD_WEBHOOK_SECRET', ''),
        'TIMEOUT': int(os.environ.get('QICARD_TIMEOUT', '30')),
        'MONTHS': int(os.environ.get('QICARD_MONTHS', '10')),
        'CUSTOMER_FEE_PERCENT': os.environ.get('QICARD_CUSTOMER_FEE_PERCENT', '10'),
        'MERCHANT_FEE_PERCENT': os.environ.get('QICARD_MERCHANT_FEE_PERCENT', '5'),
        'SETTLEMENT_MODE': os.environ.get('QICARD_SETTLEMENT_MODE', 'upfront'),
        # حدّان لا تجميل: خطة عشرة أشهر على مبلغ صغير كلّها رسوم بلا فائدة
        # لأحد، وسقفٌ يمنع خطأً مطبعياً من تمويل طلب بمليارات.
        'MIN_AMOUNT': os.environ.get('QICARD_MIN_AMOUNT', '250000'),
        'MAX_AMOUNT': os.environ.get('QICARD_MAX_AMOUNT', '5000000'),
        'CARD_LENGTHS': os.environ.get('QICARD_CARD_LENGTHS', '16'),
        'REQUIRE_LUHN': os.environ.get('QICARD_REQUIRE_LUHN', '1'),
        'SANDBOX': os.environ.get('QICARD_SANDBOX', '0'),
    },
}

# الزبون يحمل كل رسوم التقسيط، والبائع يتقاضى ثمن طلبه كاملاً:
#   - نسبة كي كارد من المشتري (CUSTOMER_FEE_PERCENT) تُضاف فوق المبلغ المكتوب.
#   - نسبة كي كارد من التاجر (MERCHANT_FEE_PERCENT) تُخصم من المبلغ المكتوب،
#     فيُرفع المبلغ المكتوب ليغطّيها.
#   - ورسم المنصة هذا، نسبةً من ثمن الطلب (السعر + التوصيل).
# مثال: جهاز بمليون ← يُكتب في كي كارد 1,073,685 ← الزبون يدفع 1,181,054
# (118,106 × 10) ← كي كارد تسدّد للمنصة 1,020,001: مليون للبائع و20 ألفاً للمنصة.
INSTALLMENT_PLATFORM_FEE_PERCENT = os.environ.get('INSTALLMENT_PLATFORM_FEE_PERCENT', '2')

# المدّة المتوقّعة لمراجعة طلب تقسيط يدوي (اتصال الإدارة بالمشتري). للعرض
# فقط: الحجز لا ينتهي ما دام طلبه مفتوحاً، والرفض يمنحه يوماً بعدها.
INSTALLMENT_REVIEW_HOURS = int(os.environ.get('INSTALLMENT_REVIEW_HOURS', '72'))

# المبلغ المكتوب في كي كارد يُدوَّر لأعلى مضاعف لهذا الرقم.
#
# 500 لأن الرقم يُملى في الهاتف ويُكتب بيد موظّف في منصة كي كارد: مبلغ
# ينتهي بـ 500 أو 000 يُقال ويُراجَع بلا خطأ، و1,073,685 لا. والفرق
# (أقلّ من 500) يبقى للمنصة كما يبقى كسر التدوير الحالي.
#
# يُدوَّر المكتوب وحده: القسط الشهري ناتج قسمةِ المكتوب + نسبة كي كارد على
# عدد الأشهر، وكي كارد هي من يصدره — فتدويره هنا كان يعرض على المشتري رقماً
# غير الذي سيُستقطع من راتبه.
INSTALLMENT_ROUNDING_STEP = os.environ.get('INSTALLMENT_ROUNDING_STEP', '500')

# =============================================================================
# How long after the warranty ends a settled sale can still be disputed.
DISPUTE_GRACE_DAYS = int(os.environ.get('DISPUTE_GRACE_DAYS', '3'))

# =============================================================================
# «يُشحن من الخارج» — الطلب المسبق
# -----------------------------------------------------------------------------
# كم يوماً بعد الدفع يُتوقَّع أن يسجّل البائع الشحن برقم تتبع. قبل الشحن
# يلغي المشتري مجاناً في أي وقت؛ هذه المهلة لتنبيه الطرفين فقط.
ABROAD_SHIP_DAYS = int(os.environ.get('ABROAD_SHIP_DAYS', '7'))
# بعد أقصى مدة وعد بها البائع، كم يوماً قبل أن يحق للمشتري الاسترداد ولو
# بعد الشحن. أسبوع: الجمارك والشحن الجوي يتأخّران أياماً، وطلب تأخّر يومين
# عن وعده ليس احتيالاً.
ABROAD_LATE_GRACE_DAYS = int(os.environ.get('ABROAD_LATE_GRACE_DAYS', '7'))
# أطول مدة يقبلها المنتج. مال المشتري محجوز طوال المدة، وأربعة أشهر حدّ
# الشحن البحري من الصين مع التخليص.
ABROAD_MAX_DAYS = int(os.environ.get('ABROAD_MAX_DAYS', '120'))

# Platform commission — what الشورجة keeps from each sale, taken from the
# SELLER when escrow is released (never added on top of what the buyer pays).
#
# One rate covers every sale channel: fixed price, live shopping and
# auctions alike. The auction path freezes it on the winner's reservation in
# auction_utils.create_winner_reservation, using the winning bid as the base.
# There is deliberately no auction-specific rate — auctions and fixed-price
# listings share a category, so per-category overrides
# (Category.commission_percent, inherited up the tree) are the only knob.
#
# This is the fallback for categories that set no rate of their own.
# See core/services/commission.py for the full rule set.
# =============================================================================
PLATFORM_COMMISSION_PERCENT = os.environ.get('PLATFORM_COMMISSION_PERCENT', '3')
PLATFORM_ACCOUNT_USERNAME = os.environ.get('PLATFORM_ACCOUNT_USERNAME', 'platform')

# العنوان العام الذي تصل إليه البوابة (بلا شرطة أخيرة).
#
# ضروري لأن الـ webhook يأتي من خوادم البوابة لا من التطبيق: العنوان الذي
# يستعمله التطبيق في التطوير هو 10.0.2.2:8000 وهو اسم داخلي للمحاكي، ولو
# أرسلناه للبوابة لأطلقت النداء في العدم. في التطوير يوضع هنا رابط النفق
# (ngrok/cloudflared)، وفي الإنتاج نطاق الـ API الحقيقي.
#
# إن تُرك فارغاً يُشتقّ العنوان من الطلب — يصحّ فقط لخادم معنوَن عاماً أصلاً.
PAYMENT_PUBLIC_BASE_URL = os.environ.get('PAYMENT_PUBLIC_BASE_URL', '')
