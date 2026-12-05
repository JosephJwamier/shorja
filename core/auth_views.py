"""
ReSell Trust - Authentication Views (core/auth_views.py)
UPDATED: Added default location creation during registration
"""

from rest_framework import status, generics
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework_simplejwt.tokens import RefreshToken, TokenError
from rest_framework.throttling import ScopedRateThrottle
from .throttling import LoginUsernameAddressThrottle, LoginUsernameThrottle, PasswordResetEmailThrottle
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.core.cache import cache
from django.db import transaction  # NEW
from django.utils import timezone
import logging
import re

from .serializers import (
    UserRegistrationSerializer,
    UserLoginSerializer,
    UserSerializer,
    ChangePasswordSerializer,
    ResetPasswordSerializer,
    LogoutSerializer,
)
from .auth_tokens import fresh_token_pair, revoke_refresh_tokens
from .notifications import NotificationService
from .password_rules import (
    WEAK_PASSWORD_CODE, WEAK_PASSWORD_MESSAGE, password_error,
)
from .login_identifier import account_for
from .identity_proof import ProofRequired, check_own_password, take_attempt
from .phone_utils import to_e164
from .reserved_names import poses_as_platform, random_username
from .models import Location  # NEW: Import Location

User = get_user_model()
logger = logging.getLogger(__name__)


class RegisterView(generics.CreateAPIView):
    """User registration endpoint"""
    serializer_class = UserRegistrationSerializer
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_register'

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # NEW: Use transaction to ensure all objects are created together
        with transaction.atomic():
            user = serializer.save()

            # Create default location for user (if address provided during registration)
            default_location = None
            if request.data.get('address_line1'):
                default_location = Location.objects.create(
                    user=user,
                    location_type='user_address',
                    name=f"{user.username}'s Primary Address",
                    address_line1=request.data.get('address_line1', ''),
                    address_line2=request.data.get('address_line2', ''),
                    city=request.data.get('city', ''),
                    state=request.data.get('state', ''),
                    postal_code=request.data.get('postal_code', ''),
                    country=request.data.get('country', 'Iraq'),  # Default country
                    contact_person=user.get_full_name() or user.username,
                    contact_phone=user.phone or '',
                    is_primary=True,
                    is_active=True
                )

        # Only when the user gave one: email is optional now, and
        # send_email_verification_code() on a NULL address would raise.
        if user.email:
            send_email_verification_code(user)

        # Generate JWT tokens
        refresh = RefreshToken.for_user(user)

        return Response({
            # viewer=user: the request is still anonymous, but this is the
            # user's own record — without it their email and phone are
            # stripped as if a stranger were asking (UserSerializer).
            'user': UserSerializer(user, context={'viewer': user}).data,
            'tokens': {
                'refresh': str(refresh),
                'access': str(refresh.access_token),
            },
            'message': (
                'تم إنشاء الحساب. أكّد بريدك الإلكتروني'
                if user.email else
                'تم إنشاء الحساب. أكّد رقم هاتفك'
            ),
            'has_default_location': default_location is not None,  # NEW
            'location_id': default_location.id if default_location else None  # NEW
        }, status=status.HTTP_201_CREATED)


class LoginView(generics.GenericAPIView):
    """User login endpoint"""
    permission_classes = [AllowAny]
    serializer_class = UserLoginSerializer
    # Per-IP (scope) AND per-username: see core/throttling.py for why both.
    throttle_classes = [ScopedRateThrottle, LoginUsernameAddressThrottle, LoginUsernameThrottle]
    throttle_scope = 'auth_login'

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        identifier = (serializer.validated_data['username'] or '').strip()
        password = serializer.validated_data['password']

        match = account_for(identifier)
        username = match.username if match else identifier

        user = authenticate(request, username=username, password=password)

        if user is None:
            return Response({
                'error': 'اسم المستخدم أو كلمة المرور غير صحيحة'
            }, status=status.HTTP_401_UNAUTHORIZED)

        if not user.is_active:
            return Response({
                'error': 'هذا الحساب موقوف'
            }, status=status.HTTP_403_FORBIDDEN)

        # A correct password that today's policy rejects no longer opens the
        # account. Accounts made before the policy was enforced still carry
        # "12345678"-type passwords (7 of 11 at the 2026-11 pentest), and
        # with usernames and phones on display those fall to a few guesses.
        # The owner resets it by WhatsApp code, which applies the policy.
        # What a guesser learns is only that a password they cannot use was
        # right — the trade every "your password must be changed" makes.
        if password_error(password, user=user):
            return Response({
                'error': WEAK_PASSWORD_MESSAGE,
                'code': WEAK_PASSWORD_CODE,
            }, status=status.HTTP_403_FORBIDDEN)

        # Generate tokens
        refresh = RefreshToken.for_user(user)

        # Baseline "last seen" for a user who never opens a chat — the live
        # updates during a session come from ChatConsumer instead.
        User.objects.filter(pk=user.pk).update(last_seen_at=timezone.now())

        # NEW: Check if user has locations
        has_locations = Location.objects.filter(user=user).exists()
        primary_location = Location.objects.filter(user=user, is_primary=True).first()

        return Response({
            'user': UserSerializer(user, context={'viewer': user}).data,
            'tokens': {
                'refresh': str(refresh),
                'access': str(refresh.access_token),
            },
            'has_locations': has_locations,  # NEW
            'primary_location_id': primary_location.id if primary_location else None,  # NEW
            'needs_location_setup': not has_locations  # NEW: Flag to show location setup wizard
        })


class LogoutView(generics.GenericAPIView):
    """User logout endpoint"""
    permission_classes = [IsAuthenticated]
    serializer_class = LogoutSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            refresh_token = serializer.validated_data['refresh_token']
            token = RefreshToken(refresh_token)
            token.blacklist()

            return Response(
                {'message': 'تم تسجيل الخروج'},
                status=status.HTTP_205_RESET_CONTENT
            )

        except TokenError:
            return Response(
                {'error': 'انتهت صلاحية الجلسة أو أنها غير صالحة'},
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            return Response(
                {'error': 'تعذّر تسجيل الخروج'},
                status=status.HTTP_400_BAD_REQUEST
            )


def send_email_verification_code(user):
    """Generate a 6-digit code and email it to the user (used by register + resend).
    Returns whether the email actually went out."""
    code = user.generate_verification_code('email')
    message = f"""
    مرحباً {user.username}،

    رمز تفعيل بريدك الإلكتروني في سوقي هو: {code}

    ينتهي صلاحية هذا الرمز خلال 15 دقيقة.

    فريق سوقي
    """
    return NotificationService.send_email(
        to_email=user.email,
        subject="تفعيل بريدك الإلكتروني - سوقي",
        message=message
    )


class VerifyEmailView(generics.GenericAPIView):
    """Email verification endpoint — checks a 6-digit code sent to the user's email"""
    permission_classes = [IsAuthenticated]
    swagger_schema = None

    def post(self, request):
        user = request.user
        code = request.data.get('code', '')

        if user.email_verified:
            return Response({'message': 'البريد الإلكتروني مؤكَّد مسبقاً'})

        # Counted before it is judged, so parallel guesses are counted too.
        key = self._failures_key(user)
        if not take_attempt(key, self.MAX_FAILURES, 15 * 60):
            user.clear_verification_code()
            return Response({'error': 'الرمز غير صحيح أو انتهت صلاحيته'},
                            status=status.HTTP_400_BAD_REQUEST)

        if user.check_verification_code('email', code):
            user.email_verified = True
            user.save(update_fields=['email_verified'])
            user.clear_verification_code()
            cache.delete(self._failures_key(user))
            return Response({'message': 'تم تأكيد البريد الإلكتروني'})

        # A six-digit code with no limit is a code anyone can find: the caller
        # is signed in, so nothing else slows them down, and a verified email
        # is what lets a Google sign-in attach to this account. Same rule as
        # the WhatsApp code (otp_views.OTP_MAX_FAILURES): five wrong tries and
        # the code is gone.
        if user.verification_code and user.verification_code_purpose == 'email':
            if (cache.get(key) or 0) >= self.MAX_FAILURES:
                # The count stays until a new code: dropping it here would
                # let in requests that loaded the code before it was cleared.
                user.clear_verification_code()

        return Response({
            'error': 'الرمز غير صحيح أو انتهت صلاحيته'
        }, status=status.HTTP_400_BAD_REQUEST)

    MAX_FAILURES = 5

    @staticmethod
    def _failures_key(user):
        return f'email-code-fail:{user.pk}'


class ResendVerificationView(APIView):
    """Resend email verification"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user

        if user.email_verified:
            return Response({
                'message': 'البريد الإلكتروني مؤكَّد مسبقاً'
            }, status=status.HTTP_400_BAD_REQUEST)

        # 503 لا 502 حين تكون الراية مطفأة: «حاول لاحقاً» وعدٌ كاذب — لن
        # يعمل لاحقاً اليوم ولا غداً حتى يُضبط المُرسِل.
        if not getattr(settings, 'EMAIL_NOTIFICATIONS_ENABLED', False):
            return Response({
                'success': False,
                'code': 'email_disabled',
                'message': 'تفعيل البريد غير متاح حالياً',
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        cache.delete(VerifyEmailView._failures_key(user))  # new code, new count
        sent = send_email_verification_code(user)
        if not sent:
            return Response({
                'error': 'تعذّر إرسال رسالة التأكيد — حاول لاحقاً'
            }, status=status.HTTP_502_BAD_GATEWAY)

        return Response({'message': 'أُرسلت رسالة التأكيد'})


class ChangePasswordView(APIView):
    """Change password for authenticated user"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = request.user
        old_password = serializer.validated_data['old_password']
        new_password = serializer.validated_data['new_password']

        try:
            right = check_own_password(user, old_password)
        except ProofRequired as exc:
            return Response({'error': str(exc.detail['message'])},
                            status=status.HTTP_429_TOO_MANY_REQUESTS)
        if not right:
            return Response({
                'error': 'كلمة المرور الحالية غير صحيحة'
            }, status=status.HTTP_400_BAD_REQUEST)

        error = password_error(new_password, user=user)
        if error:
            return Response({'error': error},
                            status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            user.set_password(new_password)
            user.save()
            # Every other device is signed out; this one gets a new pair so the
            # person who just changed the password stays signed in here.
            revoke_refresh_tokens(user)
            tokens = fresh_token_pair(user)

        return Response({'message': 'تم تغيير كلمة المرور', **tokens})


class ResetPasswordView(APIView):
    """Request password reset — emails a 6-digit code (no web link needed)"""
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle, PasswordResetEmailThrottle]
    throttle_scope = 'auth_reset'

    def post(self, request):
        # بريد المنصّة مُطفأ: الجواب العامّ أدناه كان سيقول «ستصلك رسالة»
        # فينتظر المستخدم بريداً لا يأتي، ويظنّ حسابه مفقوداً. الاسترجاع
        # بواتساب يعمل — فنقوله صريحاً.
        #
        # وهذا الجواب لا يكشف شيئاً عن الحساب: هو عن قدرة المنصّة لا عن
        # وجود البريد، ويُردّ قبل لمس قاعدة البيانات أصلاً.
        if not getattr(settings, 'EMAIL_NOTIFICATIONS_ENABLED', False):
            return Response(
                {'success': False,
                 'code': 'email_disabled',
                 'message': 'الاسترجاع بالبريد غير متاح حالياً — استخدم رقم هاتفك'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE)

        # Normalised and required: email is NULL for most accounts now, and
        # a blank request must not resolve to one of them. (`.get(email='')`
        # on the old non-unique column would have matched every phone-only
        # account at once and raised MultipleObjectsReturned — a 500 on an
        # empty form field.)
        email = (request.data.get('email') or '').strip().lower()

        try:
            if not email:
                raise User.DoesNotExist
            user = User.objects.get(email=email)
            code = user.generate_verification_code('password_reset')

            message = f"""
            مرحباً {user.username}،

            لقد طلبت إعادة تعيين كلمة المرور. رمزك هو: {code}

            ينتهي صلاحية هذا الرمز خلال 15 دقيقة. إذا لم تطلب ذلك، يرجى تجاهل هذه الرسالة.

            فريق سوقي
            """

            NotificationService.send_email(
                to_email=user.email,
                subject="إعادة تعيين كلمة المرور - سوقي",
                message=message
            )

        except User.DoesNotExist:
            # Don't reveal if user exists
            pass

        return Response({
            'message': 'إن كان بريدك مسجّلاً فستصلك رسالة فيها رمز إعادة تعيين كلمة المرور'
        })


class ResetPasswordConfirmView(APIView):
    """Confirm password reset with the emailed code"""
    permission_classes = [AllowAny]
    # Same per-email bucket as the request step: 6-digit code, so the
    # confirm endpoint is the one an attacker would actually brute-force.
    throttle_classes = [ScopedRateThrottle, PasswordResetEmailThrottle]
    throttle_scope = 'auth_reset'

    def post(self, request):
        serializer = ResetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = (serializer.validated_data['email'] or '').strip().lower()
        code = serializer.validated_data['code']

        try:
            if not email:
                raise User.DoesNotExist
            user = User.objects.get(email=email)
        except User.DoesNotExist:
            return Response({
                'error': 'الرمز غير صحيح أو انتهت صلاحيته'
            }, status=status.HTTP_400_BAD_REQUEST)

        if not user.check_verification_code('password_reset', code):
            return Response({
                'error': 'الرمز غير صحيح أو انتهت صلاحيته'
            }, status=status.HTTP_400_BAD_REQUEST)

        new_password = serializer.validated_data['new_password']
        error = password_error(new_password, user=user)
        if error:
            return Response({'error': error},
                            status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            user.set_password(new_password)
            user.save()
            user.clear_verification_code()
            # A reset means the old password may be in someone else's hands:
            # sign every device out, including whoever is using it.
            revoke_refresh_tokens(user)

        return Response({'message': 'تمت إعادة تعيين كلمة المرور'})


class UserProfileView(generics.RetrieveAPIView):
    """Get current user profile"""
    serializer_class = UserSerializer
    permission_classes = [IsAuthenticated]

    def get_object(self):
        return self.request.user


class UpdateProfileView(generics.UpdateAPIView):
    """Update user profile"""
    serializer_class = UserSerializer
    permission_classes = [IsAuthenticated]

    def get_object(self):
        return self.request.user


def verify_firebase_token(id_token):
    """(decoded, error_response). Shared by every endpoint that trusts a
    Firebase ID token, so they all fail the same way."""
    from .firebase import get_firebase_app, FIREBASE_AVAILABLE

    if not FIREBASE_AVAILABLE or get_firebase_app() is None:
        return None, Response({'error': 'تسجيل الدخول بهذه الطريقة غير متاح حالياً'},
                              status=status.HTTP_503_SERVICE_UNAVAILABLE)
    from firebase_admin import auth as firebase_auth
    try:
        return firebase_auth.verify_id_token(id_token), None
    except Exception as e:
        logger.warning(f"Firebase token verification failed: {e}")
        return None, Response({'error': 'انتهت صلاحية الجلسة أو أنها غير صالحة'},
                              status=status.HTTP_401_UNAUTHORIZED)


def resolve_social_user(uid, email, decoded=None):
    """The account behind a Google identity, or None.

    Matches on firebase_uid first, then on the email — the second case is
    someone who registered with a password and later signed in with Google
    on the same address; linking the uid keeps it one account rather than
    silently starting a second.

    Linking by email is only safe when the token proves the email: it must
    be marked verified and come from Google. A Firebase token for an
    address nobody verified says nothing about who owns that address, so
    it never attaches to an existing account.
    """
    user = User.objects.filter(firebase_uid=uid).first()
    if user is not None:
        return user

    email = (email or '').strip().lower()
    if not email or not _email_is_proven(decoded):
        return None
    # Both sides have to be proven. Google proving the address says who is
    # signing in; it says nothing about who typed that address into the
    # account already holding it. Registration never checks an email, so
    # anyone can sign up as victim@gmail.com with a password of their own and
    # wait: the day the real owner taps "Sign in with Google" they would be
    # dropped into that account, and the person who made it still has its
    # password. An unverified address therefore never attracts a Google
    # identity. (The honest version of this - same person, password first,
    # Google later - is finished in SocialAttachPhoneView, where the phone
    # proves it.)
    user = User.objects.filter(email=email, email_verified=True).first()
    if user is not None:
        user.firebase_uid = uid
        user.save(update_fields=['firebase_uid'])
    return user


def _email_is_proven(decoded):
    """True only for a Google sign-in whose email Google has verified."""
    if not decoded:
        return False
    provider = (decoded.get('firebase') or {}).get('sign_in_provider')
    return decoded.get('email_verified') is True and provider == 'google.com'


from .reserved_names import is_reserved_username  # noqa: E402


def unique_username(email, name):
    """A username derived from the email local-part, falling back to the
    display name, with a numeric suffix on collision."""
    base = (email.split('@')[0] if email else name) or 'user'
    base = re.sub(r'[^a-zA-Z0-9_]', '', base).lower() or 'user'
    base = base[:25]
    if base.isdigit():
        # All digits: most likely their phone number, and usernames are public.
        return random_username(lambda n: User.objects.filter(username=n).exists())

    username = base
    suffix = 1
    while is_reserved_username(username) or User.objects.filter(username=username).exists():
        suffix += 1
        username = f"{base}{suffix}"
    return username


def issue_session(user, is_new_user):
    """The one success shape for every sign-in route, so the app has a
    single branch to handle rather than one per provider."""
    refresh = RefreshToken.for_user(user)
    has_locations = Location.objects.filter(user=user).exists()
    primary_location = Location.objects.filter(user=user, is_primary=True).first()

    return Response({
        'user': UserSerializer(user, context={'viewer': user}).data,
        'tokens': {
            'refresh': str(refresh),
            'access': str(refresh.access_token),
        },
        'is_new_user': is_new_user,
        'has_locations': has_locations,
        'primary_location_id': primary_location.id if primary_location else None,
        'needs_location_setup': not has_locations,
    })


class SocialLoginView(APIView):
    """
    Sign in (or register) via Google/Facebook. The client signs in to Firebase
    Auth with the native Google/Facebook credential and sends us Firebase's own
    ID token — we verify it with firebase_admin (already configured for the
    firebase-token bridge above) instead of talking to Google/Facebook directly.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_login'

    def post(self, request):
        id_token = request.data.get('id_token')
        if not id_token:
            return Response({'error': 'تعذّر التحقق من الحساب، حاول مرة أخرى'},
                            status=status.HTTP_400_BAD_REQUEST)

        decoded, error = verify_firebase_token(id_token)
        if error:
            return error

        uid = decoded['uid']
        name = decoded.get('name', '')

        user = resolve_social_user(uid, decoded.get('email'), decoded)

        # Every account must carry a verified phone, so this endpoint can
        # only finish for someone who already has one. Google will not tell
        # us the number — a Google ID token has no phone_number claim, and
        # reading it from the People API needs a scope the user must have
        # set up and granted, which usually comes back empty. So the client
        # collects it instead: enter the number, receive Firebase's SMS, and
        # come back to SocialAttachPhoneView with both tokens.
        #
        # Nothing is written here. Creating the account now and chasing the
        # phone afterwards would leave unreachable rows behind every
        # abandoned signup — accounts whose owner can never recover them.
        if user is None or not user.phone_verified:
            return Response({
                'status': 'phone_required',
                'detail': 'يلزم توثيق رقم الهاتف لإكمال تسجيل الدخول',
                'email': decoded.get('email') or '',
                'name': name,
                'is_new_user': user is None,
            })

        return issue_session(user, is_new_user=False)



class SocialAttachPhoneView(APIView):
    """Second half of a Google sign-in: attach a verified phone, then finish.

    SocialLoginView answers `phone_required` and writes nothing. The client
    collects the number, lets Firebase Phone Auth send and check the SMS,
    and posts both tokens here:

      id_token        the Google token from the first step — still the proof
                      of *which* Google identity is signing in
      phone_id_token  a phone token, proof that this device holds the number

    Both are required. The Google token alone would let anyone attach any
    number; the phone token alone would not say whose account to attach it
    to. The account is created here, not earlier, so an abandoned signup
    leaves nothing behind.
    """
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'auth_login'

    def post(self, request):
        id_token = request.data.get('id_token')
        phone_id_token = request.data.get('phone_id_token')
        if not id_token or not phone_id_token:
            return Response(
                {'error': 'يجب التحقق من الحساب ومن رقم الهاتف معاً'},
                status=status.HTTP_400_BAD_REQUEST)

        social, error = verify_firebase_token(id_token)
        if error:
            return error
        phone_token, error = verify_firebase_token(phone_id_token)
        if error:
            return error

        # Only a phone sign-in carries this claim, so a second Google token
        # cannot stand in for the SMS step.
        canonical = to_e164(phone_token.get('phone_number'))
        if not canonical:
            return Response({'error': 'لم يُتحقَّق من رقم الهاتف'},
                            status=status.HTTP_400_BAD_REQUEST)

        uid = social['uid']
        email = (social.get('email') or '').strip().lower() or None
        name = social.get('name', '')

        user = resolve_social_user(uid, email, social)

        # The number may already belong to an account reached another way —
        # a password signup, or a different Google identity. Refusing is the
        # only safe answer: silently moving the number would hand this
        # caller the other account's recovery route.
        holder = User.objects.filter(phone=canonical).first()
        if user is None and self._is_the_same_person(holder, email, social):
            # A password account, now signing in with Google for the first
            # time. resolve_social_user would not link it (its email was
            # never verified), but here the caller has shown both halves:
            # Google vouches for the email and the SMS for the phone.
            user = holder
            user.firebase_uid = uid
            user.email_verified = True
            user.save(update_fields=['firebase_uid', 'email_verified'])
        if holder is not None and (user is None or holder.pk != user.pk):
            return Response({'error': 'هذا الرقم مسجّل في حساب آخر'},
                            status=status.HTTP_409_CONFLICT)

        is_new_user = user is None
        with transaction.atomic():
            if is_new_user:
                user = User(
                    username=unique_username(email, name),
                    # An unproven address, or one another account holds,
                    # is not written: it would claim an inbox nobody showed
                    # they own (and email is unique, so the second would 500).
                    email=email if (_email_is_proven(social)
                                    and not User.objects.filter(email=email).exists()) else None,
                    first_name='' if poses_as_platform(name) else name,
                    email_verified=bool(social.get('email_verified')),
                    firebase_uid=uid,
                    phone=canonical,
                    phone_verified=True,
                )
                # No password: this account signs in through Google, and an
                # unusable hash cannot be guessed or brute-forced.
                user.set_unusable_password()
                user.save()
            else:
                if user.phone and user.phone != canonical:
                    user.phone_changed_at = timezone.now()
                user.phone = canonical
                user.phone_verified = True
                if not user.firebase_uid:
                    user.firebase_uid = uid
                user.save(update_fields=['phone', 'phone_verified', 'phone_changed_at', 'firebase_uid'])

        logger.info(f"Phone attached to social account {user.id} (new={is_new_user})")
        return issue_session(user, is_new_user=is_new_user)

    @staticmethod
    def _is_the_same_person(holder, email, social):
        """True when the account holding this phone is the caller's own.

        All of it is required: the account's phone was verified before today
        (so whoever set its password also held the phone - an account someone
        opened on a number they do not own never passes), it has no Google
        identity yet, and its email is the one Google just proved.
        """
        return (holder is not None
                and holder.phone_verified
                and not holder.firebase_uid
                and bool(email) and holder.email == email
                and _email_is_proven(social))


class FirebaseCustomTokenView(APIView):
    """
    Mint a Firebase Auth custom token for the current (JWT-authenticated) user,
    so mobile/web clients can sign in to Firebase Auth with the same identity
    and talk directly to Firestore (realtime chat) under Security Rules.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .firebase import get_firebase_app, FIREBASE_AVAILABLE

        if not FIREBASE_AVAILABLE or get_firebase_app() is None:
            return Response({
                'error': 'تسجيل الدخول بهذه الطريقة غير متاح حالياً'
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        try:
            from firebase_admin import auth as firebase_auth
            token = firebase_auth.create_custom_token(str(request.user.id))
            return Response({'firebase_token': token.decode('utf-8')})
        except Exception as e:
            logger.error(f"Failed to mint Firebase custom token for user {request.user.id}: {e}")
            return Response({
                'error': 'تعذّر إكمال تسجيل الدخول، حاول مرة أخرى'
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)