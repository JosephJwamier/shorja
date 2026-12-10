"""حذف الحساب: ما يمنعه وما يفعله.

مصدر واحد لزرّ «حذف الحساب» في التطبيق (POST /users/delete-account/)
ولصفحة الويب /delete-account/ التي يشترطها Google Play لمن حذف التطبيق من
هاتفه. لو كتبت كل واحدة شروطها لنفسها لافترقتا مع أول شرط جديد، فيُحذف من
الويب حساب يمنع التطبيق حذفه.

الحذف ناعم لا فعلي: الطلبات والمعاملات والنزاعات تشير إلى هذا المستخدم
ويحتاجها الطرف الآخر وسجلّ المال، فيبقى الصفّ لكن يُعطَّل الحساب، وتُلغى كل
جلساته، وتُمحى البيانات التي تعرّف بصاحبه.
"""
import uuid

from django.db import transaction
from django.db.models import Q


def deletion_blocker(user):
    """سبب بالعربية يمنع حذف الحساب الآن، أو None إن جاز الحذف.

    يمنع ما دام فيه مال حقيقي في منتصف الطريق: رصيد، أجرة توصيل عليه، طلب، مزاد، عمولة،
    نزاع، أو بضاعة جملة لم تُسوَّ."""
    from ..models import AuctionListing, Dispute, Reservation, Transaction, Wallet
    from .wholesale import holds_others_goods

    # من قاعدة البيانات لا من user.wallet: ذاك قد يكون محمّلاً قبل أن يتغيّر
    # الرصيد، فيُحذف حساب فيه مال.
    if Wallet.objects.filter(user=user, balance__gt=0).exists():
        return 'يوجد رصيد في محفظتك — يرجى سحبه بالكامل أولًا قبل حذف الحساب.'

    # وإلا حذف حسابه وفتح غيره بالرقم نفسه ولا شيء عليه.
    from ..money import dues
    owed = dues.owed(user)
    if owed > 0:
        return ('عليك %s د.ع أجرة توصيل لشركة التوصيل — ادفعها لها نقداً، أو اشحن محفظتك بها لتُؤخذ منها، '
                'قبل حذف الحساب.' % '{:,.0f}'.format(owed))

    if Reservation.objects.filter(
        Q(buyer=user) | Q(item__owner=user),
        status__in=['pending', 'completed', 'disputed'],
    ).exists():
        return 'لديك حجوزات قيد التنفيذ — يرجى إتمامها أو إلغاؤها أولًا قبل حذف الحساب.'

    if AuctionListing.objects.filter(status='active').filter(
            Q(item__owner=user) | Q(bids__bidder=user)).exists():
        return 'لديك مزاد جارٍ أو مزايدة قائمة — انتظر انتهاء المزاد قبل حذف الحساب.'

    if Transaction.objects.filter(user=user, transaction_type='commission', status='pending').exists():
        return 'لديك عمولة مندوب لم تُحرَّر بعد — انتظر تسويتها قبل حذف الحساب.'

    if Dispute.objects.filter(
        Q(reservation__buyer=user) | Q(reservation__item__owner=user),
        status__in=['open', 'investigating'],
    ).exists():
        return 'لديك نزاع مفتوح — يجب إغلاقه أولًا قبل حذف الحساب.'

    if holds_others_goods(user):
        return 'لديك اتفاقية جملة لم تُسوَّ: بضاعة أو ثمن بينك وبين طرف آخر — أنهِها أولًا قبل حذف الحساب.'

    return None


def delete_account(user):
    """يحذف الحساب حذفاً ناعماً. يُستدعى بعد deletion_blocker وبعد إثبات
    أن الطالب صاحب الحساب — لا يفحص أيّاً منهما بنفسه."""
    from ..auth_tokens import revoke_refresh_tokens
    from ..models import Item, UserStore
    from .moderation import close_store
    from .reels import delete_user_reels

    with transaction.atomic():
        # رموز التحديث لا تُفحص مقابل is_active افتراضياً، فبدون هذا يبقى
        # الحساب المعطّل قادراً على إصدار رموز دخول جديدة.
        revoke_refresh_tokens(user)

        anon_suffix = uuid.uuid4().hex[:12]
        user.is_active = False
        user.username = f'deleted-user-{anon_suffix}'
        user.email = ''
        user.first_name = ''
        user.last_name = ''
        user.phone = ''
        user.fcm_token = None
        user.firebase_uid = None
        user.set_unusable_password()
        user.save()
        Item.objects.filter(owner=user).exclude(status='sold').update(status='archived')
        # close_store لا تحديث مباشر: بثّ على الهواء ينتهي معه.
        for store in UserStore.objects.filter(user=user):
            close_store(store)
        # والمقاطع أيضاً: حساب طلب صاحبه حذفه لا يبقى يُعرض في الريلز.
        delete_user_reels(user)
