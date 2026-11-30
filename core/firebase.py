"""
Firebase Admin SDK integration for push notifications (FCM)
"""
import logging
from django.conf import settings

logger = logging.getLogger(__name__)

_firebase_app = None
FIREBASE_AVAILABLE = False

try:
    import firebase_admin
    from firebase_admin import credentials, messaging
    FIREBASE_AVAILABLE = True
except ImportError:
    logger.warning("firebase-admin not installed. Push notifications disabled. Run: pip install firebase-admin")


def get_firebase_app():
    """Initialize Firebase app (singleton)"""
    global _firebase_app

    if not FIREBASE_AVAILABLE:
        return None

    if _firebase_app is not None:
        return _firebase_app

    try:
        cred_path = getattr(settings, 'FIREBASE_CREDENTIALS_PATH', None)
        if not cred_path:
            logger.warning("FIREBASE_CREDENTIALS_PATH not set in settings.")
            return None

        cred = credentials.Certificate(cred_path)
        _firebase_app = firebase_admin.initialize_app(cred)
        logger.info("Firebase app initialized successfully.")
        return _firebase_app

    except Exception as e:
        logger.error(f"Firebase initialization failed: {e}")
        return None


# Google refuses the whole message over one of these keys, and over 4 KB.
_RESERVED_KEYS = ('from', 'message_type', 'collapse_key', 'notification')
MAX_DATA_BYTES = 2500
MAX_BODY = 500


def fcm_data(data):
    """Strings, without a key FCM keeps for itself, and small enough to send.
    The whole text is in the database; a push only has to say it is there."""
    out = {k: str(v) for k, v in (data or {}).items()
           if k not in _RESERVED_KEYS and not k.startswith(('google', 'gcm'))}
    while sum(len(k) + len(v.encode()) for k, v in out.items()) > MAX_DATA_BYTES:
        longest = max(out, key=lambda k: len(out[k].encode()))
        out[longest] = out[longest][:len(out[longest]) // 2]
    return out


def send_push_notification(fcm_token, title, body, data=None, data_only=False, group=None):
    """
    Send a push notification to a single device.

    Args:
        fcm_token (str): The FCM device token
        title (str): Notification title
        body (str): Notification body text
        data (dict): Optional key-value payload (values must be strings)
        data_only (bool): أرسل بلا كتلة notification.
        group (str): إشعار واحد يتحدّث بدل تكدّس إشعارات: إشعار يحمل نفس
            المجموعة يحلّ محلّ سابقه على أندرويد (tag)، ويُجمع معه على iOS
            (thread-id). تستعمله المحادثة: إشعار واحد لكل محادثة.

            أزرار الإشعار يرسمها التطبيق لا الخادم. وما دامت الرسالة تحمل
            كتلة `notification` يرسم أندرويد الإشعار بنفسه حين يكون
            التطبيق في الخلفية — بلا أزرار، ولا سبيل لإضافتها. فالإشعار
            التفاعلي يُرسل بيانات فقط، ويبنيه معالج الخلفية في التطبيق.

            الثمن حقيقي: رسائل البيانات أقلّ ضماناً في التسليم من رسائل
            الإشعار — قد يؤجّلها وضع Doze أو تقييدات الشركات المصنّعة على
            الأجهزة الاقتصادية. لذا تُستعمل للتذكيرات لا للعاجل.

    Returns:
        bool: True if sent successfully, False otherwise
    """
    if not FIREBASE_AVAILABLE:
        return False

    if not fcm_token:
        return False

    app = get_firebase_app()
    if app is None:
        # The key is missing or broken: every push fails here, silently.
        # Counted, because that is exactly how push stayed dead in
        # production for weeks before anyone noticed.
        _count('push.failed')
        return False

    try:
        # Ensure all data values are strings (FCM requirement)
        title, body = str(title)[:200], str(body)[:MAX_BODY]
        str_data = fcm_data(data)

        if data_only:
            # العنوان والنصّ داخل data: بلا كتلة notification لا يعرفهما
            # أندرويد، والتطبيق هو من سيبني الإشعار منهما.
            str_data = {**str_data, 'title': title, 'body': body}

        message = messaging.Message(
            notification=None if data_only
            else messaging.Notification(title=title, body=body),
            data=str_data,
            token=fcm_token,
            android=messaging.AndroidConfig(
                priority='high',
                notification=None if data_only
                else messaging.AndroidNotification(
                    sound='default',
                    click_action='FLUTTER_NOTIFICATION_CLICK',
                    tag=group,
                )
            ),
            apns=messaging.APNSConfig(
                payload=messaging.APNSPayload(
                    # content_available يوقظ تطبيق iOS لرسالة بيانات؛
                    # بدونه لا يصل شيء وهو في الخلفية.
                    aps=messaging.Aps(content_available=True) if data_only
                    else messaging.Aps(sound='default', thread_id=group)
                )
            ),
        )

        response = messaging.send(message)
        logger.info(f"FCM notification sent: {response}")
        _count('push.sent')
        return True

    except messaging.UnregisteredError:
        logger.warning(f"FCM token unregistered, clearing token.")
        _clear_invalid_token(fcm_token)
        # Not a failure of ours: the app was uninstalled.
        _count('push.unregistered')
        return False

    except Exception as e:
        logger.error(f"FCM send error: {e}")
        _count('push.failed')
        return False


def send_push_to_multiple(fcm_tokens, title, body, data=None):
    """
    Send push notification to multiple devices.

    Args:
        fcm_tokens (list): List of FCM device tokens
        title (str): Notification title
        body (str): Notification body text
        data (dict): Optional key-value payload

    Returns:
        int: Number of successfully sent notifications
    """
    if not FIREBASE_AVAILABLE or not fcm_tokens:
        return 0

    app = get_firebase_app()
    if app is None:
        _count('push.failed', len(fcm_tokens))
        return 0

    try:
        title, body = str(title)[:200], str(body)[:MAX_BODY]
        str_data = fcm_data(data)

        message = messaging.MulticastMessage(
            notification=messaging.Notification(title=title, body=body),
            data=str_data,
            tokens=fcm_tokens,
            android=messaging.AndroidConfig(priority='high'),
        )

        response = messaging.send_each_for_multicast(message)
        logger.info(f"FCM multicast: {response.success_count} sent, {response.failure_count} failed")
        _count('push.sent', response.success_count)
        _count('push.failed', response.failure_count)
        return response.success_count

    except Exception as e:
        logger.error(f"FCM multicast error: {e}")
        _count('push.failed', len(fcm_tokens))
        return 0


def _count(key, n=1):
    """Monitoring's daily push counters (core/monitoring). Never raises."""
    if n <= 0:
        return
    try:
        from .monitoring.metrics import bump
        bump(key, n)
    except Exception:
        pass


def _clear_invalid_token(fcm_token):
    """Remove invalid FCM token from the user's record"""
    try:
        from django.contrib.auth import get_user_model
        User = get_user_model()
        User.objects.filter(fcm_token=fcm_token).update(fcm_token=None)
    except Exception as e:
        logger.error(f"Failed to clear invalid FCM token: {e}")
