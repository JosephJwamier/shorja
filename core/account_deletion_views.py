"""صفحة حذف الحساب على الويب: https://shorjeh.com/delete-account/

يشترط Google Play طريقين لحذف الحساب: من داخل التطبيق، ورابط ويب يطلب منه
الحذف من لم يعد التطبيق على هاتفه. هذه الصفحة هي الرابط، وهي تحذف فعلاً لا
تسجّل طلباً ينتظر موظفاً: الشروط نفسها التي يطبّقها زرّ التطبيق
(services/account_deletion)، وإثبات الملكية نفسه — كلمة المرور أو رمز
واتساب إلى رقم الحساب.

ما يختلف عن التطبيق أن الصفحة بلا جلسة. التطبيق يعرف صاحب الطلب ثم يطلب
الإثبات؛ هنا الإثبات هو كل ما يعرّف به الطالب نفسه. لذلك:
- حساب بلا كلمة مرور ولا رقم (دخل بـ Google فقط) لا يُحذف من هنا، وإلا
  حذفه كل من يعرف اسم مستخدمه. يحذفه صاحبه من التطبيق أو يراسلنا.
- كلمة مرور صحيحة لكن ضعيفة («12345678») لا تكفي، كما لا تكفي للدخول:
  تخمينها لا يجوز أن يحذف حساب أحد. الرمز يكفي.
- كل خطأ يُقال بالعبارة نفسها، فلا تكشف الصفحة أيّ الأسماء والأرقام لها
  حسابات.
"""
import logging

from django.conf import settings
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from rest_framework.throttling import ScopedRateThrottle

from .identity_proof import ProofRequired, check_own_password, take_attempt
from .login_identifier import account_for
from .password_rules import password_error
from .services.account_deletion import delete_account, deletion_blocker

logger = logging.getLogger(__name__)

TEMPLATE = 'legal/delete_account.html'

# محاولات حذف من عنوان واحد في الساعة، ورموز واتساب منه في اليوم. الحدّ
# الحقيقي على كلمة مرور الحساب نفسه (check_own_password: عشر في الساعة)
# وعلى الرمز (خمس محاولات ثم يُبطل)؛ هذان يمنعان عنواناً واحداً من المرور
# على حسابات كثيرة، ومن إغراق أرقام الناس برموز لم يطلبوها.
ATTEMPTS_PER_IP_PER_HOUR = 30
CODES_PER_IP_PER_DAY = 10

WRONG = ('لم نتمكّن من التحقّق: تأكّد من رقم الهاتف أو اسم المستخدم، '
         'ومن كلمة المرور أو رمز واتساب')
WEAK = ('كلمة المرور هذه ضعيفة ولا تكفي لحذف الحساب — اطلب رمز واتساب '
        'وأدخله بدلاً منها')
CODE_NOTICE = ('إن كان هذا حساباً مسجّلاً برقم هاتف فقد أرسلنا رمزاً إلى '
               'واتساب ذلك الرقم. أدخله أدناه خلال دقائق. إن لم يصلك فاستعمل '
               'كلمة المرور، أو راسلنا.')


def _ip(request):
    return ScopedRateThrottle().get_ident(request)


@never_cache
@require_http_methods(['GET', 'POST'])
def delete_account_page(request):
    ctx = {
        'identifier': '',
        'error': '',
        'notice': '',
        'done': False,
        'support_email': settings.SUPPORT_EMAIL,
    }
    if request.method == 'GET':
        return render(request, TEMPLATE, ctx)

    identifier = (request.POST.get('identifier') or '').strip()[:150]
    ctx['identifier'] = identifier
    action = request.POST.get('action')

    if not take_attempt(f'web-delete-ip:{_ip(request)}', ATTEMPTS_PER_IP_PER_HOUR, 3600):
        ctx['error'] = 'محاولات كثيرة — حاول بعد ساعة'
        return render(request, TEMPLATE, ctx, status=429)

    if not identifier:
        ctx['error'] = 'اكتب رقم هاتفك أو اسم المستخدم'
        return render(request, TEMPLATE, ctx, status=400)

    user = account_for(identifier)
    if user is not None and not user.is_active:
        user = None

    if action == 'send_code':
        return _send_code(request, ctx, user)
    return _delete(request, ctx, user)


def _send_code(request, ctx, user):
    """يرسل رمزاً إلى رقم الحساب، ويقول الجملة نفسها سواء وُجد الحساب أم لا."""
    day = timezone.localdate().isoformat()
    if not take_attempt(f'web-delete-code-ip:{_ip(request)}:{day}',
                        CODES_PER_IP_PER_DAY, 2 * 24 * 3600):
        ctx['error'] = 'طلبت رموزاً كثيرة اليوم — استعمل كلمة المرور أو حاول غداً'
        return render(request, TEMPLATE, ctx, status=429)

    if user is not None and user.phone:
        from .otp_views import deliver_code
        result, error = deliver_code(user.phone, member=True)
        if result in ('unavailable', 'failed'):
            logger.warning('web account deletion: code not sent (%s %s)', result, error or '')

    ctx['notice'] = CODE_NOTICE
    ctx['code_sent'] = True
    return render(request, TEMPLATE, ctx)


def _delete(request, ctx, user):
    password = request.POST.get('password') or ''
    code = (request.POST.get('code') or '').strip()
    ctx['code_sent'] = bool(code)

    if not request.POST.get('confirm'):
        ctx['error'] = 'ضع علامة على «أفهم أن الحذف نهائي» أولاً'
        return render(request, TEMPLATE, ctx, status=400)
    if not password and not code:
        ctx['error'] = 'أدخل كلمة المرور، أو اطلب رمز واتساب وأدخله'
        return render(request, TEMPLATE, ctx, status=400)

    try:
        proven, weak = _proof(user, password, code)
    except ProofRequired:
        ctx['error'] = 'محاولات كثيرة على هذا الحساب — حاول بعد ساعة'
        return render(request, TEMPLATE, ctx, status=429)
    if weak:
        ctx['error'] = WEAK
        return render(request, TEMPLATE, ctx, status=400)
    if not proven:
        ctx['error'] = WRONG
        return render(request, TEMPLATE, ctx, status=400)

    blocker = deletion_blocker(user)
    if blocker:
        ctx['error'] = blocker
        return render(request, TEMPLATE, ctx, status=400)

    pk = user.pk
    delete_account(user)
    logger.info('account %s deleted from the web page', pk)
    ctx.update(done=True, identifier='')
    return render(request, TEMPLATE, ctx)


def _proof(user, password, code):
    """(أثبت؟، كلمة المرور صحيحة لكنها ضعيفة؟)."""
    if user is None:
        return False, False
    if password and user.has_usable_password():
        if not check_own_password(user, password):
            return False, False
        if password_error(password, user=user):
            return False, True
        return True, False
    if code and user.phone:
        from .otp_views import _check_code
        ok, _ = _check_code(user.phone, code)
        return ok, False
    return False, False
