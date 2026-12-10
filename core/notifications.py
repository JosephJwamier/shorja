"""
ReSell Trust - Notifications System
Handles email, SMS, and push notifications (FCM)
"""

from django.core.mail import send_mail, EmailMultiAlternatives
from django.template.loader import render_to_string
from django.conf import settings
from django.utils.html import strip_tags
import logging

logger = logging.getLogger(__name__)

# Firebase FCM push notifications
from .firebase import send_push_notification, FIREBASE_AVAILABLE

# Unicode bidi isolates (Bidi_Control chars, unaffected by GSM-7/UCS-2 concerns
# since Arabic already forces Unicode SMS encoding). FSI picks the embedded
# run's own direction (Arabic or Latin) without letting it drag the
# surrounding Arabic sentence out of order; PDI closes the isolation.
_FSI = '⁨'
_PDI = '⁩'


def bidi_isolate(value):
    """
    Wrap a dynamic value (product title, username, store name, ...) that may
    contain Latin/English text before splicing it into an Arabic sentence.
    Without this, the bidi algorithm can reorder punctuation/words around an
    embedded LTR run (e.g. an English product name) and scramble the Arabic
    text around it. Safe to use even when the value turns out to be Arabic.
    """
    return f'{_FSI}{value}{_PDI}'


def format_days_ar(n):
    """Arabic day-count with correct singular/plural: 1 -> 'يوم واحد', else 'N أيام'."""
    return 'يوم واحد' if n == 1 else f'{n} أيام'


# Arabic labels for Transaction.transaction_type, kept local to this module so
# notification copy can be Arabic without changing Transaction's stored
# choices (which are relied on elsewhere and would need a migration).
_TRANSACTION_TYPE_LABELS_AR = {
    'deposit': 'عربون',
    'payment': 'دفعة',
    'refund': 'استرداد',
    'commission': 'عمولة',
    'penalty': 'غرامة',
    'withdrawal': 'سحب',
    'storage_fee': 'رسوم تخزين',
    'purchase': 'شراء',
    'payout': 'صرف',
    'delivery_fee': 'رسوم توصيل',
}


def _transaction_type_label(transaction):
    return _TRANSACTION_TYPE_LABELS_AR.get(
        transaction.transaction_type, transaction.get_transaction_type_display()
    )


class NotificationService:
    """Central notification service"""

    @staticmethod
    def send_email(to_email, subject, message, html_message=None, from_email=None):
        """
        Send email notification.

        Returns False without sending while settings.EMAIL_NOTIFICATIONS_ENABLED
        is off — the single switch for all outgoing platform mail (see the
        setting's comment). Logged, not silent: the trail says what would have
        gone out, so turning the switch on later is a change in delivery, not
        a change in behaviour.

        Only two callers read this return value (ResendVerificationView and
        send_email_verification_code); every notify_* function below calls it
        and ignores the result, so a disabled mailer costs them nothing — the
        FCM push beside each one still goes.
        """
        if not getattr(settings, 'EMAIL_NOTIFICATIONS_ENABLED', False):
            logger.info('Email disabled; not sending to %s: %s', to_email, subject)
            return False

        try:
            from_email = from_email or settings.DEFAULT_FROM_EMAIL

            if html_message:
                email = EmailMultiAlternatives(
                    subject=subject,
                    body=message,
                    from_email=from_email,
                    to=[to_email]
                )
                email.attach_alternative(html_message, "text/html")
                email.send()
            else:
                send_mail(
                    subject=subject,
                    message=message,
                    from_email=from_email,
                    recipient_list=[to_email],
                    fail_silently=False,
                )

            logger.info(f"Email sent to {to_email}: {subject}")
            return True

        except Exception as e:
            logger.error(f"Failed to send email to {to_email}: {str(e)}")
            return False

    @staticmethod
    def send_sms(to_phone, message):
        """No SMS provider is wired up — and none ever delivered a message:
        the Twilio integration only ever ran with placeholder credentials,
        so every caller below has effectively been a no-op since day one.
        Push (FCM) is the transactional transport; phone verification is
        Firebase Phone Auth on the device. Kept as a stub so the call sites
        stay in place for whenever an Iraqi SMS gateway is contracted —
        implement it here, nowhere else."""
        logger.debug("SMS transport not configured; not sending to %s", to_phone)
        return False

    @staticmethod
    def send_template_email(to_email, template_name, context, subject):
        """
        Send email using Django template
        """
        try:
            html_message = render_to_string(f'emails/{template_name}.html', context)
            plain_message = strip_tags(html_message)

            return NotificationService.send_email(
                to_email=to_email,
                subject=subject,
                message=plain_message,
                html_message=html_message
            )
        except Exception as e:
            logger.error(f"Failed to send template email: {str(e)}")
            return False


def notify_push(user, title, body, data=None, actionable=False, save=True, group=None):
    """Save notification to DB and send FCM push to user's device.

    [actionable] يجعل الإشعار يحمل أزراراً على شاشة القفل — ويُرسَل
    بيانات فقط لأن أزراره يرسمها التطبيق لا أندرويد (انظر
    send_push_notification). يُرفع علم `actionable` في data ليعرف
    التطبيق أنه مطالَب ببناء إشعار بأزرار لا إشعار عاديّ.

    [save] False لما مكانه شاشة أخرى: رسائل المحادثة تُقرأ في المحادثات،
    وحفظ كل رسالة هنا كان يملأ شاشة الإشعارات ويعدّها مرتين.
    [group] انظر send_push_notification.
    """
    from .models import Notification
    notification_type = (data or {}).get('type', 'general')
    payload = dict(data or {})
    title = str(title)[:Notification._meta.get_field('title').max_length]
    if actionable:
        payload['actionable'] = '1'

    if save:
        Notification.objects.create(
            user=user,
            notification_type=notification_type,
            title=title,
            body=body,
            data=payload,
        )
    if FIREBASE_AVAILABLE and user.fcm_token:
        send_push_notification(
            user.fcm_token, title, body, payload, data_only=actionable, group=group)


# Specific notification functions for different events

def notify_reservation_created(reservation):
    """Notify seller about new reservation and confirm to buyer"""
    seller = reservation.item.owner
    buyer = reservation.buyer
    item_title = bidi_isolate(reservation.item.title)

    subject = f"حجز جديد: {item_title}"
    message = f"""
    مرحباً {seller.username}،

    قام {buyer.username} بحجز منتجك "{item_title}".

    تفاصيل الحجز:
    - المنتج: {item_title}
    - العربون: {reservation.deposit_amount} IQD
    - السعر الإجمالي: {reservation.total_price} IQD
    - ينتهي في: {reservation.expires_at.strftime('%Y-%m-%d %H:%M')}

    يرجى تجهيز المنتج للمشتري.

    فريق سوقي
    """

    NotificationService.send_email(seller.email, subject, message)
    notify_push(
        seller, subject, f'{bidi_isolate(buyer.username)} حجز منتجك "{item_title}".',
        data={'type': 'reservation_created', 'reservation_id': str(reservation.id)})

    # لا إشعار فوري للمشتري: هو الذي ضغط «احجز» قبل ثانية ورأى شاشة
    # التأكيد، فإشعار يخبره بما فعله للتوّ لا يضيف شيئاً. وأسوأ من ذلك
    # أن نصّه «تم تأكيد حجزك» كان يوحي بأن المعاملة انتهت، بينما الحجز
    # ما زال 'pending' وينتظر الدفع — فيكتشف بعضهم أنه انتهى صلاحيته.
    #
    # بدلاً منه: تذكير بعد ساعة يقول «أكمل حجزك»، ولا يُرسَل إن أكمله.
    # انظر remind_to_complete_reservation في core/tasks.py.
    if buyer.email:
        buyer_subject = f"أكمل حجزك: {item_title}"
        NotificationService.send_email(buyer.email, buyer_subject, f"""
    مرحباً {buyer.get_full_name() or buyer.username}،

    حجزت "{item_title}" — ويبقى إكمال الحجز قبل انتهاء المهلة.

    تفاصيل الحجز:
    - العربون: {reservation.deposit_amount} IQD
    - السعر الإجمالي: {reservation.total_price} IQD
    - ينتهي في: {reservation.expires_at.strftime('%Y-%m-%d %H:%M')}

    فريق الشورجة
    """)


def notify_complete_your_reservation(reservation):
    """تذكير المشتري بإكمال حجز ما زال معلّقاً.

    يُرسل بعد ساعة من الحجز (core/tasks.py)، وبعد التحقّق من أنه ما زال
    'pending' — فمن أكمل حجزه لا يُطالَب بإكماله.

    النوع 'reservation_expiring' لا نوع جديد: التطبيق يوجّهه إلى شاشة
    الحجوزات أصلاً، وهو ما نريده هنا بالضبط. المعنى واحد — حجز يحتاج
    فعلاً قبل أن تنتهي مهلته.
    """
    item_title = bidi_isolate(reservation.item.title)
    notify_push(
        reservation.buyer,
        'أكمل حجزك',
        f'أكمل حجزك لمنتج "{item_title}" قبل انتهاء المهلة.',
        data={'type': 'reservation_expiring',
              'reservation_id': str(reservation.id)},
        # تفاعليّ: زرّ «أكمل الحجز» يفتح الحجز مباشرة من شاشة القفل.
        # هذا تذكير لا خبر عاجل، فتأخّر رسائل البيانات مقبول هنا.
        actionable=True,
    )


def notify_reservation_cancelled_by_seller(reservation):
    """Notify buyer that the seller cancelled their reservation"""
    seller = reservation.item.owner
    buyer = reservation.buyer
    item_title = bidi_isolate(reservation.item.title)

    subject = f"تم إلغاء حجزك: {item_title}"
    message = f"""
    مرحباً {buyer.username}،

    قام البائع {seller.username} بإلغاء حجزك لمنتج "{item_title}".

    تفاصيل الحجز:
    - المنتج: {item_title}
    - السعر: {reservation.total_price} IQD

    سيتم استرداد المبلغ المدفوع إن وجد.

    نعتذر عن الإزعاج.
    فريق سوقي
    """

    NotificationService.send_email(buyer.email, subject, message)
    notify_push(
        buyer,
        subject,
        f'قام البائع بإلغاء حجزك لمنتج "{item_title}".',
        data={'type': 'reservation_cancelled_by_seller', 'reservation_id': str(reservation.id)}
    )

    if buyer.phone_verified and buyer.phone:
        sms_message = f"تم إلغاء حجزك لمنتج '{item_title}' من قبل البائع."
        NotificationService.send_sms(buyer.phone, sms_message)


def notify_reservation_cancelled_by_buyer(reservation):
    """Notify seller that the buyer cancelled their reservation"""
    seller = reservation.item.owner
    buyer = reservation.buyer
    item_title = bidi_isolate(reservation.item.title)

    subject = f"إلغاء حجز لمنتجك: {item_title}"
    message = f"""
    مرحباً {seller.username}،

    قام المشتري {buyer.username} بإلغاء حجزه لمنتجك "{item_title}".

    تفاصيل الحجز:
    - المنتج: {item_title}
    - السعر: {reservation.total_price} IQD

    أصبح منتجك متاحاً للمشترين الآخرين.

    فريق سوقي
    """

    NotificationService.send_email(seller.email, subject, message)
    notify_push(
        seller,
        subject,
        f'ألغى {bidi_isolate(buyer.username)} حجزه لمنتجك "{item_title}".',
        data={'type': 'reservation_cancelled_by_buyer', 'reservation_id': str(reservation.id)}
    )


def notify_reservation_expiring(reservation, hours_remaining):
    """Notify buyer that reservation is expiring soon"""
    buyer = reservation.buyer
    item_title = bidi_isolate(reservation.item.title)

    subject = f"حجزك على وشك الانتهاء: {item_title}"
    message = f"""
    مرحباً {buyer.username}،

    حجزك لمنتج "{item_title}" سينتهي خلال {hours_remaining} ساعة!

    يرجى إتمام عملية الشراء لتجنب خسارة العربون البالغ {reservation.deposit_amount} IQD.

    المبلغ المتبقي: {reservation.total_price - reservation.deposit_amount} IQD
    ينتهي في: {reservation.expires_at.strftime('%Y-%m-%d %H:%M')}

    أكمل الشراء من هنا: {settings.FRONTEND_URL}/reservations/{reservation.id}

    فريق سوقي
    """

    NotificationService.send_email(buyer.email, subject, message)
    notify_push(buyer, subject, f"حجزك ينتهي خلال {hours_remaining} ساعة. أكمل عملية الشراء الآن!",
                data={'type': 'reservation_expiring', 'reservation_id': str(reservation.id)})

    if buyer.phone_verified and buyer.phone:
        sms_message = f"تذكير: حجزك لمنتج '{item_title}' ينتهي خلال {hours_remaining} ساعة. أكمل عملية الشراء الآن!"
        NotificationService.send_sms(buyer.phone, sms_message)


def notify_reservation_completed(reservation):
    """Notify seller and buyer when buyer completes a reservation"""
    seller = reservation.item.owner
    buyer = reservation.buyer
    item_title = bidi_isolate(reservation.item.title)

    # --- Notify seller ---
    seller_subject = f"تم شراء منتجك: {item_title}"
    seller_message = f"""
    مرحباً {seller.username}،

    تم اكمال الحجز وشراء منتجك "{item_title}" بواسطة {buyer.username}.

    تفاصيل البيع:
    - السعر النهائي: {reservation.total_price} IQD
    - المشتري: {buyer.username}
    - وقت الاكمال: {reservation.completed_at.strftime('%Y-%m-%d %H:%M')}

    يرجى التواصل مع المشتري لترتيب الاستلام.

    فريق سوقي
    """
    NotificationService.send_email(seller.email, seller_subject, seller_message)
    notify_push(
        seller,
        seller_subject,
        f'أكمل {bidi_isolate(buyer.username)} شراء منتجك "{item_title}" بمبلغ {reservation.total_price} IQD.',
        data={'type': 'reservation_completed', 'reservation_id': str(reservation.id)},
    )

    # --- Notify buyer ---
    buyer_subject = f"تم تأكيد شرائك: {item_title}"
    buyer_message = f"""
    مرحباً {buyer.username}،

    تم تأكيد عملية الشراء بنجاح لمنتج "{item_title}".

    تفاصيل الشراء:
    - المبلغ المدفوع: {reservation.total_price} IQD
    - البائع: {seller.username}
    - وقت الاكمال: {reservation.completed_at.strftime('%Y-%m-%d %H:%M')}

    يرجى التواصل مع البائع لترتيب الاستلام.

    فريق سوقي
    """
    NotificationService.send_email(buyer.email, buyer_subject, buyer_message)
    notify_push(
        buyer,
        buyer_subject,
        f'تم تأكيد شرائك لـ "{item_title}" بمبلغ {reservation.total_price} IQD.',
        data={'type': 'reservation_completed', 'reservation_id': str(reservation.id)},
    )


SELLER_BID_PUSH_EVERY = 30 * 60  # seconds


def notify_new_bid(auction, bid, previous_bid=None):
    """A bid landed: the seller is told, and so is whoever it just overtook —
    the one who has a reason to bid again. Pushes, which the app receives;
    place_bid's socket notices reach only a screen that is open on the auction.
    `previous_bid` is the bid that was winning before this one."""
    from django.core.cache import cache
    item_title = bidi_isolate(auction.item.title)
    # A busy auction is a hundred bids: one push each and the seller mutes
    # the app, and with it the news that matters (orders, money).
    if cache.add(f'new-bid-push:{auction.id}', 1, SELLER_BID_PUSH_EVERY):
        count = auction.bids.count()
        body = (f'{bidi_isolate(bid.bidder.username)} زايد بمبلغ {bid.amount:,.0f} د.ع على "{item_title}"'
                if count <= 1 else
                f'{count} مزايدة على "{item_title}" — الأعلى الآن {bid.amount:,.0f} د.ع')
        notify_push(
            auction.item.owner, f"مزايدة جديدة: {item_title}", body,
            data={'type': 'new_bid', 'auction_id': str(auction.id), 'bid_amount': str(bid.amount)})
    if previous_bid is not None and previous_bid.bidder_id != bid.bidder_id:
        notify_push(
            previous_bid.bidder, f"تم تجاوز مزايدتك: {item_title}",
            f'تجاوز مزايد آخر مزايدتك على "{item_title}". الأعلى الآن {bid.amount:,.0f} د.ع — زايد من جديد.',
            data={'type': 'outbid', 'auction_id': str(auction.id)})


def notify_auto_bids_exhausted(auction, rows):
    """The price passed someone's auto-bid ceiling: they are told once, so
    they can raise it or bid by hand. Each row is switched off when this is
    sent, so a later bid cannot tell them again."""
    from .money_text import iqd
    item_title = bidi_isolate(auction.item.title)
    seen = set()
    for row in rows:
        if row.user_id in seen:
            continue
        seen.add(row.user_id)
        try:
            notify_push(
                row.user, f'تجاوز السعر حدّك: {item_title}',
                f'وصل مزاد "{item_title}" إلى {iqd(auction.current_price)} وتوقفت مزايدتك '
                f'التلقائية عند {iqd(row.max_amount)}. ارفع الحد أو زايد بنفسك.',
                data={'type': 'auto_bid_exhausted', 'auction_id': str(auction.id)})
        except Exception as e:
            logger.error(f'Auto-bid notice failed for auction {auction.id}: {e}')


def notify_auction_started(auction):
    """«ذكّرني»: everyone who asked is told the auction opened, once."""
    from django.utils import timezone
    from .models import AuctionReminder
    from .money_text import iqd
    item_title = bidi_isolate(auction.item.title)
    due = list(AuctionReminder.objects.filter(auction=auction, sent_at__isnull=True)
               .select_related('user'))
    if not due:
        return 0
    AuctionReminder.objects.filter(id__in=[r.id for r in due]).update(sent_at=timezone.now())
    for reminder in due:
        try:
            notify_push(
                reminder.user, f'بدأ المزاد: {item_title}',
                f'المزايدة مفتوحة الآن على "{item_title}" — السعر الافتتاحي {iqd(auction.current_price)}.',
                data={'type': 'auction_started', 'auction_id': str(auction.id)})
        except Exception as e:
            logger.error(f'Auction-started reminder failed for auction {auction.id}: {e}')
    return len(due)


def notify_auction_result(auction):
    """After an auction ends, those who did not win: each losing bidder (their
    bid deposit went back), or the seller when nobody bid at all. The winner
    has notify_auction_won."""
    from django.contrib.auth import get_user_model
    item_title = bidi_isolate(auction.item.title)
    if auction.winner_id is None:
        notify_push(
            auction.item.owner, f"انتهى مزادك بلا مزايدات: {item_title}",
            f'لم يزايد أحد على "{item_title}"، وعاد المنتج مسودة — اعرضه من جديد بسعر أو بمزاد.',
            data={'type': 'auction_no_winner', 'auction_id': str(auction.id)})
        return
    back = ' وعاد إليك عربون المزايدة' if auction.bid_deposit > 0 else ''
    losers = (auction.bids.exclude(bidder_id=auction.winner_id)
              .values_list('bidder_id', flat=True).distinct())
    for user in get_user_model().objects.filter(id__in=list(losers), is_active=True):
        notify_push(
            user, f"انتهى المزاد: {item_title}",
            f'انتهى مزاد "{item_title}" بمبلغ {auction.current_price:,.0f} د.ع ولم تفز به{back}.',
            data={'type': 'auction_lost', 'auction_id': str(auction.id)})


def notify_auction_ending_soon(auction, minutes_remaining):
    """Notify bidders that auction is ending soon"""
    bidders = auction.bids.values_list('bidder', flat=True).distinct()

    from django.contrib.auth import get_user_model
    User = get_user_model()
    item_title = bidi_isolate(auction.item.title)

    for user_id in bidders:
        try:
            user = User.objects.get(id=user_id)

            subject = f"المزاد ينتهي قريباً: {item_title}"
            message = f"""
            مرحباً {user.username}،

            سينتهي المزاد على "{item_title}" خلال {minutes_remaining} دقيقة!

            السعر الحالي: {auction.current_price} IQD
            أقل زيادة مسموحة: {auction.minimum_increment} IQD

            قدّم مزايدتك الأخيرة: {settings.FRONTEND_URL}/auctions/{auction.id}

            فريق سوقي
            """

            NotificationService.send_email(user.email, subject, message)
            notify_push(
                user, subject,
                f'باقي {minutes_remaining} دقيقة على نهاية مزاد "{item_title}". '
                f'السعر الآن {auction.current_price:,.0f} د.ع — زايد قبل أن ينتهي.',
                data={'type': 'auction_ending_soon', 'auction_id': str(auction.id)})

        except User.DoesNotExist:
            continue


def notify_auction_won(auction, reservation):
    """
    Notify the winner that they need to complete their reservation — either
    pay the remaining balance now, or keep the bid deposit already paid and
    settle the rest in cash at delivery. `reservation` is the Reservation
    just created for them by auction_utils.create_winner_reservation.
    """
    winner = reservation.buyer
    remaining = reservation.total_price - reservation.deposit_amount
    item_title = bidi_isolate(auction.item.title)

    subject = f"مبروك! فزت بمزاد: {item_title}"
    message = f"""
    مرحباً {winner.username}،

    مبروك! فزت بمزاد "{item_title}" بمبلغ {reservation.total_price} IQD.

    لقد دفعت عربون مزايدة قدره {reservation.deposit_amount} IQD. اختر طريقة دفع الباقي:
    1. ادفع المتبقي {remaining} IQD الآن، ثم رتّب التوصيل
    2. أبقِ عربونك كما هو وادفع المتبقي {remaining} IQD نقداً عند التوصيل

    يرجى الاختيار خلال 48 ساعة — وإلا سنعتمد الخيار الثاني تلقائياً.

    أكمل حجزك: {settings.FRONTEND_URL}/reservations/{reservation.id}

    فريق سوقي
    """

    NotificationService.send_email(winner.email, subject, message)
    notify_push(
        winner, subject,
        f'فزت بمزاد "{item_title}" بمبلغ {reservation.total_price} IQD! أكمل حجزك لاختيار طريقة الدفع.',
        data={
            'type': 'auction_won',
            'auction_id': str(auction.id),
            'reservation_id': str(reservation.id),
        }
    )

    if winner.phone_verified and winner.phone:
        sms_message = f"مبروك! فزت بمزاد '{item_title}' بمبلغ {reservation.total_price} IQD. أكمل حجزك الآن!"
        NotificationService.send_sms(winner.phone, sms_message)

    # Notify seller
    seller = auction.item.owner
    seller_subject = f"انتهى مزادك: {item_title}"
    seller_message = f"""
    مرحباً {seller.username}،

    انتهى مزادك على "{item_title}"!

    الفائز: {winner.username}
    السعر النهائي: {reservation.total_price} IQD

    سيكمل المشتري حجزه قريباً (إما بدفع كامل المبلغ الآن، أو الباقي نقداً عند
    التوصيل). يرجى تجهيز المنتج للتوصيل.

    فريق سوقي
    """

    NotificationService.send_email(seller.email, seller_subject, seller_message)


def notify_dispute_resolved(dispute, reservation, refunded=None):
    """Both sides hear how a dispute ended, and what it did to their money.
    `refunded`: what went back to the buyer, when something did."""
    title = bidi_isolate(dispute.title)
    action = dispute.resolution_action
    amount = lambda v: '{:,.0f}'.format(v or 0)
    returning = reservation is not None and reservation.status != 'refunded'
    # Refused at the door, and the complaint turned down (trip_terms.without_reason).
    baseless = (action == 'refund_less_deposit' and reservation is not None
                and not (dispute.outbound_payer or dispute.return_payer)
                and reservation.delivery_orders.filter(
                    direction='outbound', status__in=('refused', 'failed')).exists())

    def trips(who):
        return ' و'.join(filter(None, [
            'أجرة التوصيل' if dispute.outbound_payer == who else '',
            'أجرة الإرجاع' if dispute.return_payer == who else '']))
    if dispute.sends_goods_back:
        share = {'refund_less_deposit': 'ما دفعتَه إلا العربون',
                 'partial_refund': '%s د.ع مما دفعتَه' % amount(dispute.refund_amount)}.get(action, 'المبلغ')
        to_buyer = ('حُسم النزاع "%s"%s. ' % (title, ' لصالحك' if action == 'refund_buyer' else '')) + (
            'تعود القطعة إلى البائع مع شركة التوصيل، ثم يعود إليك %s.' % share if returning
            else 'عاد إليك %s د.ع.' % amount(refunded) if refunded else 'لا مبلغ يعود إليك.')
        if baseless:
            to_buyer = 'راجعت الإدارة شكواك "%s" ولم تجد فيها سبباً للرفض%s. ' % (
                title, '، فالعربون للبائع' if reservation.deposit_amount > 0 else '') + (
                'ويعود إليك الباقي حين تصل القطعة إلى شركة التوصيل.' if returning
                else 'وعاد إليك %s د.ع.' % amount(refunded) if refunded else 'ولا مبلغ آخر يعود إليك.')
        to_seller = {
            'refund_less_deposit': 'حُسم النزاع "%s": تعود إليك القطعة، والعربون لك.',
            'partial_refund': 'حُسم النزاع "%s": تعود إليك القطعة ومعها جزء من ثمنها.',
        }.get(action, 'حُسم النزاع "%s" لصالح المشتري: تعود إليك القطعة، ويعود إليه المبلغ.') % title
        if trips('buyer'):
            to_buyer += ' وقرّرت الإدارة أن عليك %s، %s.' % (
                trips('buyer'), 'تُخصم من المبلغ' if returning else 'وقد خُصمت')
        if trips('seller'):
            coming = reservation.delivery_orders.filter(
                direction='return', status__in=('assigned', 'picked_up')).exists()
            to_seller += ' وقرّرت الإدارة أن عليك %s، %s.' % (
                trips('seller'), 'تدفعها نقداً لسائق شركة التوصيل حين يعيد إليك القطعة' if coming
                else 'تُؤخذ من محفظتك')
    elif action == 'partial_refund':
        to_buyer = 'حُسم النزاع "%s": عاد إليك %s د.ع وتبقى القطعة معك.' % (title, amount(refunded))
        to_seller = 'حُسم النزاع "%s": أُعيد للمشتري %s د.ع، وحُرّر لك الباقي.' % (title, amount(refunded))
    else:  # pay_seller, no_action
        to_buyer = 'حُسم النزاع "%s": يبقى البيع قائماً ولا استرداد.' % title
        to_seller = 'حُسم النزاع "%s" لصالحك، وحُرّر لك ثمن البيع.' % title
    note = (dispute.resolution or '').strip()
    if note:
        to_buyer += ' ' + note[:200]
        to_seller += ' ' + note[:200]
    data = {'type': 'dispute_resolved', 'dispute_id': str(dispute.pk)}
    buyer = reservation.buyer if reservation is not None else dispute.complainant
    seller = reservation.item.owner if reservation is not None else dispute.defendant
    notify_push(buyer, 'حُسم النزاع', to_buyer, data=data)
    notify_push(seller, 'حُسم النزاع', to_seller, data=data)


def notify_payment_released(reservation, how):
    """The seller's money for a sale reached their wallet. `how`: 'auto'
    (the warranty ran out) or 'buyer' (the buyer confirmed receipt)."""
    from .models import Transaction
    from django.db.models import Sum
    seller = reservation.item.owner
    got = Transaction.objects.filter(
        reservation=reservation, user=seller, transaction_type='payout', status='completed',
    ).aggregate(t=Sum('amount'))['t']
    why = 'انتهت مدة الضمان دون نزاع' if how == 'auto' else 'أكّد المشتري الاستلام'
    notify_push(
        seller, 'وصلك ثمن البيع',
        'وصلك %s د.ع ثمن "%s" — %s.' % ('{:,.0f}'.format(got or 0), bidi_isolate(reservation.item.title), why),
        data={'type': 'payment_released', 'reservation_id': str(reservation.id)})


def notify_reservation_lapsed(reservation, can_rebook):
    """A reservation nobody paid for ran out."""
    item_title = bidi_isolate(reservation.item.title)
    tail = ' احجزه من جديد إن ما زلت تريده.' if can_rebook else ''
    notify_push(
        reservation.buyer, 'انتهى حجزك',
        f'انتهت مهلة حجزك لـ"{item_title}" دون دفع.{tail}',
        data={'type': 'reservation_expired', 'reservation_id': str(reservation.id)})


def notify_goods_still_with_buyer(reservation):
    """A handed-over order was refunded or cancelled: its stock waits for the
    seller (ReservationViewSet.goods_returned)."""
    notify_push(
        reservation.item.owner, 'القطعة ما زالت عند المشتري',
        f'أُلغي طلب "{bidi_isolate(reservation.item.title)}" بعد تسليمه يداً بيد. '
        'حين تستعيد القطعة اضغط «استلمت القطعة» في صفحة الطلب لتعود إلى المخزون.',
        data={'type': 'general', 'reservation_id': str(reservation.id)},
    )


def notify_auction_win_lapsed(reservation):
    """The winner never paid the rest, and the wallet could not: the win is
    off, and the bid deposit went to the seller (tasks.auto_complete_unclaimed_
    auction_reservations)."""
    item_title = bidi_isolate(reservation.item.title)
    deposit = reservation.deposit_amount
    lost = (' وذهب عربون المزايدة (%s د.ع) إلى البائع' % '{:,.0f}'.format(deposit)) if deposit > 0 else ''
    notify_push(
        reservation.buyer, 'أُلغي فوزك بالمزاد',
        f'انتهت مهلة إتمام شراء "{item_title}" ولم يكفِ رصيدك لدفع الباقي، فأُلغي الفوز{lost}.',
        data={'type': 'general', 'reservation_id': str(reservation.id)},
    )
    gain = (' ووصلك عربونه (%s د.ع)' % '{:,.0f}'.format(deposit)) if deposit > 0 else ''
    notify_push(
        reservation.item.owner, 'لم يُكمل الفائز الشراء',
        f'لم يدفع الفائز بمزاد "{item_title}" الباقي في المهلة، فأُلغي فوزه{gain}. المنتج متاح لك لعرضه من جديد.',
        data={'type': 'general', 'reservation_id': str(reservation.id)},
    )


def notify_auction_no_winner(auction):
    """Notify seller that auction ended with no winner"""
    seller = auction.item.owner
    item_title = bidi_isolate(auction.item.title)

    subject = f"انتهى مزادك: {item_title}"
    message = f"""
    مرحباً {seller.username}،

    انتهى مزادك على "{item_title}" دون أي مزايدات فائزة.

    يمكنك:
    1. إنشاء مزاد جديد بسعر بدء أقل
    2. عرضه كمنتج بسعر ثابت
    3. الاحتفاظ به في متجرك

    إدارة منتجك: {settings.FRONTEND_URL}/items/{auction.item.id}

    فريق سوقي
    """

    NotificationService.send_email(seller.email, subject, message)


def notify_representative_assigned(representative):
    """Notify representative about assignment"""
    item_title = bidi_isolate(representative.item.title)

    subject = f"طلب تمثيل: {item_title}"
    message = f"""
    مرحباً {representative.representative.username}،

    يريدك {representative.owner.username} أن تكون ممثلاً لبيع "{item_title}".

    العمولة: {representative.commission_percentage}%

    الصلاحيات:
    - يمكنه الإدراج: {'نعم' if representative.can_list else 'لا'}
    - يمكنه التفاوض: {'نعم' if representative.can_negotiate else 'لا'}
    - يمكنه إتمام البيع: {'نعم' if representative.can_complete_sale else 'لا'}

    اقبل أو ارفض الطلب: {settings.FRONTEND_URL}/representatives/{representative.id}

    فريق سوقي
    """

    NotificationService.send_email(representative.representative.email, subject, message)


def notify_new_message(message):
    """The other side of the chat is told, by push only: chat messages are
    read in the chats screen, not the notifications list.

    One notification per chat that updates itself — «3 رسائل جديدة من فلان»
    and the latest line — instead of one per message piling up."""
    from .chat_utils import preview_text
    chat = message.chat
    recipient = chat.seller if message.sender_id == chat.buyer_id else chat.buyer

    about_raw = chat.item.title if chat.item else (chat.store.name if chat.store else 'متجرك')
    about = bidi_isolate(about_raw)
    sender_name = bidi_isolate(message.sender.username) if message.sender else 'شورجة'
    text = preview_text(message)

    unread = chat.messages.filter(is_read=False, sender_id=message.sender_id).count()
    title = f'{sender_name} · {about}'
    body = text[:80] if unread <= 1 else f'{unread} رسائل جديدة — {text[:60]}'

    # الحقول الإضافية (content/msg_type/created_at) تتيح لتطبيق الجوال
    # (ChatsProvider.handleIncomingMessagePush) تحديث صف المحادثة في القائمة
    # محلياً فوراً من حمولة FCM نفسها، بدل طلب REST كامل لإعادة تحميل القائمة.
    notify_push(recipient, title, body,
                data={
                    'type': 'new_message',
                    'chat_id': str(chat.id),
                    'content': text[:300],
                    'msg_type': message.message_type,
                    'created_at': message.created_at.isoformat(),
                },
                save=False, group=f'chat-{chat.id}')


def notify_dispute_created(dispute):
    """Notify admin and defendant about new dispute"""
    dispute_title = bidi_isolate(dispute.title)
    item_title = bidi_isolate(dispute.item.title)

    # Notify defendant
    subject = f"تم فتح نزاع: {dispute_title}"
    message = f"""
    مرحباً {dispute.defendant.username}،

    قام {dispute.complainant.username} بفتح نزاع ضدك.

    المنتج: {item_title}
    المشكلة: {dispute.description}

    يرجى الرد على النزاع: {settings.FRONTEND_URL}/disputes/{dispute.id}

    فريق سوقي
    """

    NotificationService.send_email(dispute.defendant.email, subject, message)

    # Notify admin (you can have a list of admin emails)
    admin_subject = f"نزاع جديد: {dispute_title}"
    admin_message = f"""
    تم فتح نزاع جديد:

    المُشتكي: {dispute.complainant.username}
    المُشتكى عليه: {dispute.defendant.username}
    المنتج: {item_title}

    مراجعة النزاع: {settings.FRONTEND_URL}/disputes/{dispute.id}
    """

    # Send to all admin emails, if any are configured
    for admin_email in getattr(settings, 'ADMIN_EMAILS', []):
        NotificationService.send_email(admin_email, admin_subject, admin_message)

    # The email above is off on this platform; these are what arrive.
    notify_push(
        dispute.defendant, 'فُتح نزاع على طلبك',
        f'فتح {bidi_isolate(dispute.complainant.username)} نزاعاً على "{item_title}"، '
        'وأُوقف المبلغ حتى يُحسم. ردّ وأرفق صورك من صفحة النزاع.',
        data={'type': 'dispute_created', 'dispute_id': str(dispute.pk)})
    tell_staff('change_dispute', 'نزاع جديد',
               f'{bidi_isolate(dispute.complainant.username)} ضد {bidi_isolate(dispute.defendant.username)}: '
               f'"{item_title}"', {'type': 'general', 'dispute_id': str(dispute.pk)})


def tell_staff(permission, title, body, data):
    """Pushes whoever may act on it: the superusers and the staff whose
    groups hold `permission` (a codename such as 'change_dispute')."""
    from django.db.models import Q
    from .models import User
    for person in User.objects.filter(is_active=True, is_staff=True).filter(
            Q(is_superuser=True) | Q(groups__permissions__codename=permission)).distinct():
        notify_push(person, title, body, data=data)


_REPORT_TARGET_LABELS_AR = {'item': 'منتج', 'store': 'متجر', 'user': 'مستخدم', 'reel': 'ريل'}


def notify_report_submitted(report):
    """Notify admins that a new policy-violation report needs review"""
    target_label = _REPORT_TARGET_LABELS_AR[report.target_type]
    target_name = bidi_isolate(str(report.target))

    admin_subject = f"بلاغ جديد عن {target_label}: {target_name}"
    admin_message = f"""
    تم استلام بلاغ جديد:

    المُبلِغ: {report.reporter.username}
    نوع الهدف: {target_label}
    الهدف: {target_name}
    السبب: {report.get_reason_display()}
    التفاصيل: {report.description or '—'}

    مراجعة البلاغ: {settings.FRONTEND_URL}/admin/reports/{report.id}
    """

    for admin_email in getattr(settings, 'ADMIN_EMAILS', []):
        NotificationService.send_email(admin_email, admin_subject, admin_message)
    tell_staff('change_report', admin_subject, 'بلاغ ينتظر المراجعة في لوحة الإدارة.',
               {'type': 'general', 'report_id': str(report.pk)})


def notify_report_reviewed(report):
    """Notify the reporter that their report was reviewed"""
    if report.status == 'resolved':
        title = "تم اتخاذ إجراء بخصوص بلاغك"
        body = "راجع فريقنا بلاغك واتخذ الإجراء المناسب. شكراً لمساعدتك في الحفاظ على أمان المنصة."
    else:
        title = "تمت مراجعة بلاغك"
        body = "راجع فريقنا بلاغك ولم يجد ما يستدعي اتخاذ إجراء."

    notify_push(
        report.reporter, title, body,
        data={'type': 'report_reviewed', 'report_id': str(report.id), 'status': report.status}
    )


def notify_delivery_assigned(delivery_order):
    """Notify the delivery company's account that a new order was handed to them"""
    company = delivery_order.company
    if not company or not company.account:
        return

    account = company.account
    subject = f"طلب توصيل جديد #{delivery_order.id}"
    body = (
        f'استلام من: {bidi_isolate(delivery_order.from_name)} ({delivery_order.from_phone})\n'
        f'تسليم إلى: {bidi_isolate(delivery_order.to_name)} ({delivery_order.to_phone})\n'
        f'المنتج: {bidi_isolate(delivery_order.item_summary)}'
    )
    notify_push(
        account,
        subject,
        body,
        data={
            'type': 'delivery_assigned',
            'delivery_order_id': str(delivery_order.id),
            'reservation_id': str(delivery_order.reservation_id),
            'direction': delivery_order.direction,
        }
    )


def notify_orders_moved(company, order_ids, reason, *, arrived):
    """Staff moved orders between delivery companies (services.dispatch.transfer):
    one message to each, not one per order."""
    if not company or not company.account:
        return
    from .inbox.queues import _count_ar
    count = _count_ar(len(order_ids), 'طلب واحد', 'طلبان', 'طلبات', 'طلباً')
    if arrived:
        title, body = 'نُقلت إليكم طلبات توصيل', f'{count} من شركة أخرى. تجدونها في بوابتكم.'
    else:
        title = 'نُقلت منكم طلبات توصيل'
        body = f'{count} إلى شركة أخرى، ولم تعد في بوابتكم. السبب: {bidi_isolate(reason)}'
    notify_push(company.account, title, body, data={
        'type': 'general', 'delivery_order_ids': ','.join(str(i) for i in order_ids[:50])})


def notify_due_opened(due, home=False):
    """A trip's fee is on a seller (core/money/dues.py): the courier takes it in
    cash, unless the goods are `home` already."""
    notify_push(
        due.user, 'عليك أجرة توصيل %s د.ع' % '{:,.0f}'.format(due.amount),
        f'{due.trip} عن "{bidi_isolate(due.order.reservation.item.title)}" عليك. ' + (
            'تُؤخذ من محفظتك، وما لا تكفيه من أول شحن أو أول بيعة يصلك ثمنها.' if home
            else 'ادفعها نقداً لسائق شركة التوصيل حين يعيد إليك القطعة.'),
        data={'type': 'general', 'reservation_id': str(due.order.reservation_id)})


def notify_due_collected(user, taken, remaining):
    """What came out of their wallet for delivery fees, and what is left."""
    notify_push(
        user, 'دُفعت أجرة توصيل عليك',
        'استُقطع من محفظتك %s د.ع لشركة التوصيل. %s' % (
            '{:,.0f}'.format(taken),
            'بقي عليك %s د.ع.' % '{:,.0f}'.format(remaining) if remaining > 0 else 'لم يبقَ عليك شيء.'),
        data={'type': 'general', 'screen': 'wallet'})


def notify_due_paid_in_cash(user, amount):
    """The company says they paid it: they hear it, so a wrong one is caught."""
    notify_push(
        user, 'سُجّل دفعك لأجرة التوصيل',
        'سجّلت شركة التوصيل أن سائقها أخذ منك %s د.ع نقداً. إن لم تدفعها فراسل الدعم.' % '{:,.0f}'.format(amount),
        data={'type': 'general', 'screen': 'wallet'})


def notify_due_unpaid(user, amount):
    """The goods were handed back and the company says they did not pay."""
    notify_push(
        user, 'بقيت عليك أجرة توصيل',
        'أعاد إليك السائق القطعة وسجّل أنك لم تدفع %s د.ع. تُؤخذ من محفظتك، وما لا تكفيه من أول شحن أو بيعة. '
        'إن كنت دفعتها نقداً فراسل الدعم.' % '{:,.0f}'.format(amount),
        data={'type': 'general', 'screen': 'wallet'})


def notify_refusal_settled(reservation, to_seller, trip):
    """A refusal with no complaint is settled: what the seller got of the
    deposit, and that the trip was paid out of it first."""
    title = bidi_isolate(reservation.item.title)
    if to_seller > 0:
        body = f'لم يستلم الزبون "{title}" بلا سبب، ' + (
            f'فلك من عربونه {to_seller:,.0f} د.ع بعد أجرة التوصيل {trip:,.0f} د.ع.' if trip > 0
            else f'فعربونه لك: {to_seller:,.0f} د.ع.')
    elif trip > 0:
        body = f'لم يستلم الزبون "{title}" بلا سبب، وذهب عربونه أجرةً للتوصيل ({trip:,.0f} د.ع).'
    else:
        return
    notify_push(reservation.item.owner, 'سُوّي طلب مرفوض', body,
                data={'type': 'general', 'reservation_id': str(reservation.id)})


def notify_delivery_arrived(delivery_order):
    """Tell the buyer their order has arrived — they must confirm or refuse receipt"""
    buyer = delivery_order.reservation.buyer
    subject = "وصل طلبك — اضغط تم الاستلام"
    body = f'وصل "{bidi_isolate(delivery_order.item_summary)}". اضغط "تم الاستلام" إذا استلمته بحالة جيدة، أو "رفض الاستلام" إذا كانت هناك مشكلة.'

    notify_push(
        buyer,
        subject,
        body,
        data={
            'type': 'delivery_arrived',
            'delivery_order_id': str(delivery_order.id),
            'reservation_id': str(delivery_order.reservation_id),
        }
    )

    if buyer.phone_verified and buyer.phone:
        NotificationService.send_sms(buyer.phone, body)


def notify_delivery_refused(delivery_order):
    """Notify seller and delivery company that the buyer refused the delivery"""
    reservation = delivery_order.reservation
    seller = reservation.item.owner

    notify_push(
        seller,
        "رفض المشتري استلام الطلب",
        f'رفض {bidi_isolate(reservation.buyer.username)} استلام "{bidi_isolate(delivery_order.item_summary)}". سيُعاد المنتج إليك عبر شركة التوصيل.',
        data={
            'type': 'delivery_refused',
            'delivery_order_id': str(delivery_order.id),
            'reservation_id': str(reservation.id),
        }
    )
    notify_delivery_assigned(delivery_order)


def notify_return_pickup_assigned(delivery_order):
    """Notify the buyer a return pickup for a disputed/refused item was scheduled"""
    buyer = delivery_order.reservation.buyer
    notify_push(
        buyer,
        "جدولة استلام إرجاع المنتج",
        f'ستتواصل شركة التوصيل معك لاستلام "{bidi_isolate(delivery_order.item_summary)}" منك. سيُعاد مبلغك بعد استلامهم للمنتج.',
        data={
            'type': 'delivery_return_scheduled',
            'delivery_order_id': str(delivery_order.id),
            'reservation_id': str(delivery_order.reservation_id),
        }
    )
    notify_delivery_assigned(delivery_order)


def notify_return_refund_released(reservation, amount, trips=0):
    """Notify buyer their refund was released after the company confirmed the
    item's return. `trips`: the delivery fees a ruling put on them, taken off."""
    buyer = reservation.buyer
    title = bidi_isolate(reservation.item.title)
    if amount > 0:
        subject = "تم استرداد مبلغك"
        body = f'وصل "{title}" إلى شركة التوصيل، وعاد إليك {amount:,.0f} د.ع'
        body += f' بعد أجرة توصيل {trips:,.0f} د.ع، بقرار الإدارة.' if trips > 0 else '.'
    else:
        subject = "أُغلق طلبك"
        body = f'وصل "{title}" إلى شركة التوصيل، ولا مبلغ يعود إليك عن هذا الطلب.'

    notify_push(
        buyer,
        subject,
        body,
        data={'type': 'refund_processed', 'reservation_id': str(reservation.id)}
    )
    if buyer.phone_verified and buyer.phone:
        NotificationService.send_sms(buyer.phone, body)


def notify_cash_collected(delivery_order):
    """Notify seller the delivery company collected the COD remainder — it now counts toward their releasable amount"""
    reservation = delivery_order.reservation
    seller = reservation.item.owner
    subject = "تم تحصيل الباقي نقداً"
    body = (
        f'حصّلت شركة التوصيل {delivery_order.cash_to_collect} من {bidi_isolate(reservation.buyer.username)} '
        f'مقابل "{bidi_isolate(reservation.item.title)}" — أصبح المبلغ كاملاً قابلاً للتحرير لك.'
    )
    notify_push(
        seller,
        subject,
        body,
        data={
            'type': 'cash_collected',
            'delivery_order_id': str(delivery_order.id),
            'reservation_id': str(reservation.id),
        }
    )


def notify_payment_successful(transaction):
    """Notify user about successful payment"""
    subject = "تمت عملية الدفع بنجاح"
    item_title = bidi_isolate(transaction.item.title) if transaction.item else 'لا يوجد'
    message = f"""
    مرحباً {transaction.user.username}،

    تمت معالجة دفعتك بمبلغ {transaction.amount} IQD بنجاح.

    نوع العملية: {_transaction_type_label(transaction)}
    المنتج: {item_title}

    عرض العملية: {settings.FRONTEND_URL}/transactions/{transaction.id}

    فريق سوقي
    """

    NotificationService.send_email(transaction.user.email, subject, message)


def notify_payment_failed(transaction):
    """Notify user about failed payment"""
    subject = "فشلت عملية الدفع"
    message = f"""
    مرحباً {transaction.user.username}،

    فشلت عملية دفعك بمبلغ {transaction.amount} IQD.

    يرجى تحديث طريقة الدفع والمحاولة مرة أخرى.

    أعد المحاولة: {settings.FRONTEND_URL}/transactions/{transaction.id}/retry

    فريق سوقي
    """

    NotificationService.send_email(transaction.user.email, subject, message)


def notify_refund_processed(transaction):
    """Notify user about refund"""
    subject = "تم استرداد مبلغك"
    item_title = bidi_isolate(transaction.item.title) if transaction.item else 'لا يوجد'
    message = f"""
    مرحباً {transaction.user.username}،

    تم استرداد مبلغ {transaction.amount} IQD إلى حسابك.

    نوع العملية: {_transaction_type_label(transaction)}
    المنتج: {item_title}

    سيظهر المبلغ المسترد في حسابك خلال 5-10 أيام عمل.

    فريق سوقي
    """

    NotificationService.send_email(transaction.user.email, subject, message)


def notify_live_stream_started(session):
    """Notify a store's followers that it has just gone live (push only — real-time, no email)"""
    from .models import StoreFollow

    store_name = bidi_isolate(session.store.name)
    session_title = bidi_isolate(session.title)

    follows = StoreFollow.objects.filter(store=session.store).select_related('follower')
    for follow in follows:
        notify_push(
            follow.follower,
            f'{store_name} يبث الآن مباشرة!',
            f'"{session_title}" بدأ الآن — انضم قبل فوات الأوان.',
            data={
                'type': 'live_stream_started',
                'live_session_id': str(session.id),
                'store_id': str(session.store_id),
            }
        )


def notify_reel_posted(reel):
    """Notify a store's followers that it just posted a new reel (push only,
    same fan-out shape as notify_live_stream_started)."""
    from .models import StoreFollow

    store_name = bidi_isolate(reel.store.name)

    follows = StoreFollow.objects.filter(store=reel.store).select_related('follower')
    for follow in follows:
        notify_push(
            follow.follower,
            f'{store_name} نشر ريلًا جديدًا!',
            'شاهد أحدث فيديو من متجرك المفضل الآن.',
            data={
                'type': 'reel_posted',
                'reel_id': str(reel.id),
                'store_id': str(reel.store_id),
            }
        )


def notify_live_item_reserved(reservation):
    """Notify the item's owner that a viewer reserved it during a live session"""
    owner = reservation.item.owner
    notify_push(
        owner,
        'تم حجز منتجك أثناء البث المباشر',
        f'{bidi_isolate(reservation.buyer.username)} حجز "{bidi_isolate(reservation.item.title)}" بعربون {reservation.deposit_amount}.',
        data={
            'type': 'live_item_reserved',
            'reservation_id': str(reservation.id),
            'live_session_id': str(reservation.live_session_id),
            'item_id': str(reservation.item_id),
        }
    )


def notify_live_item_sold_out(queue_item):
    """Notify the item's owner that a live-session queue item has sold out"""
    owner = queue_item.item.owner
    notify_push(
        owner,
        'نفدت الكمية',
        f'نفدت كمية "{bidi_isolate(queue_item.item.title)}" أثناء البث المباشر.',
        data={
            'type': 'live_item_sold_out',
            'live_session_id': str(queue_item.session_id),
            'item_id': str(queue_item.item_id),
        }
    )


# Utility function for bulk notifications
def send_bulk_notification(user_ids, subject, message, notification_type='email'):
    """
    Send notification to multiple users
    """
    from django.contrib.auth import get_user_model
    User = get_user_model()

    users = User.objects.filter(id__in=user_ids)

    for user in users:
        if notification_type == 'email':
            NotificationService.send_email(user.email, subject, message)
        elif notification_type == 'sms' and user.phone_verified:
            NotificationService.send_sms(user.phone, message)


# ── الريلز ───────────────────────────────────────────────────────────────

# عتبات الإعجاب. إشعار لكل إعجاب يعني مئتي إشعار على ريل ناجح واحد —
# فيُطفئ التاجر إشعارات التطبيق كلها، ويخسر معها إشعارات الحجوزات
# والمزادات. العتبات تجعل الإشعار خبراً ("وصل ريلك إلى 100 إعجاب")
# لا ضجيجاً، وتُشتقّ من likes_count بلا حالة إضافية تُخزَّن.
REEL_LIKE_MILESTONES = (1, 10, 50, 100, 500, 1000, 5000)
REEL_MILESTONE_REMEMBER_SECONDS = 90 * 24 * 3600


def notify_reel_liked(reel, liker):
    """يُشعر صاحب الريل عند أول إعجاب ثم عند كل عتبة."""
    owner = reel.store.user if reel.store_id else None
    # لا إشعار لصاحبه عن نفسه: إعجاب المرء بريله لا خبر فيه.
    if owner is None or owner.pk == liker.pk:
        return
    if reel.likes_count not in REEL_LIKE_MILESTONES:
        return
    # Each milestone once per reel. Unlike-then-like walks the counter back
    # over the same number, and every pass used to push "أعجب فلان بريلك"
    # again: a toy anyone could use to spam a seller's phone.
    from django.core.cache import cache
    if not cache.add(f'reel-like-milestone:{reel.id}:{reel.likes_count}', 1,
                     timeout=REEL_MILESTONE_REMEMBER_SECONDS):
        return

    if reel.likes_count == 1:
        body = f'أعجب {bidi_isolate(liker.get_full_name() or liker.username)} بريلك'
    else:
        body = f'وصل ريلك إلى {reel.likes_count} إعجاب'

    notify_push(
        owner, 'إعجاب جديد', body,
        data={'type': 'reel_liked', 'reel_id': str(reel.id)},
    )


def notify_reel_comment(comment):
    """يُشعر صاحب الريل بكل تعليق، ومن رُدّ عليه بكل ردّ.

    بلا عتبات هنا: التعليق كلام موجَّه وغالباً سؤال عن البضاعة، وتأخيره
    يُضيّع بيعاً. وحجمه أقل من الإعجاب بمراتب فلا يُغرق.

    إشعار واحد للشخص الواحد: صاحب الريل الذي رُدّ على تعليقه يصله «ردّ على
    تعليقك» لا الإشعاران معاً.
    """
    reel = comment.reel
    owner = reel.store.user if reel.store_id else None

    author = bidi_isolate(comment.user.get_full_name() or comment.user.username)
    preview = comment.content.strip()
    # الإشعار يُعرض في سطرٍ على القفل؛ النصّ الطويل يُقطع بلا إشارة.
    if len(preview) > 60:
        preview = preview[:60].rstrip() + '…'
    data = {'reel_id': str(reel.id), 'comment_id': str(comment.id)}

    replied_to = None
    if comment.parent_id:
        replied_to = comment.reply_to or comment.parent.user
        if replied_to.pk != comment.user_id:
            notify_push(
                replied_to, 'ردّ على تعليقك', f'{author}: {preview}',
                data={**data, 'type': 'reel_comment_reply'},
            )

    if owner is None or owner.pk == comment.user_id:
        return
    if replied_to is not None and owner.pk == replied_to.pk:
        return

    notify_push(
        owner, 'تعليق جديد على ريلك', f'{author}: {preview}',
        data={**data, 'type': 'reel_comment'},
    )


def notify_seller_to_hand_over(reservation):
    """يُذكّر البائع بتسليم طلب مدفوع إلى شركة التوصيل.

    قناتان، وواحدة منهما مضمونة:

      الإشعار الفوري (FCM) — يعمل دائماً، ولا يكلّف شيئاً.
      واتساب (Wevlix)      — يصل من أسكت إشعارات التطبيق، وهو حال كثير
                             من التجّار. يحتاج قالباً معتمداً عند Meta.

    وفشل واتساب لا يُفشل التذكير: الإشعار أُرسل، والرسالة تحسينٌ فوقه.
    فبلا قالب مضبوط تعمل الميزة منقوصةً لا أن تتعطّل.
    """
    from django.conf import settings

    seller = reservation.item.owner
    item_title = bidi_isolate(reservation.item.title)

    since = ('وصل العراق منذ أكثر من يوم' if reservation.ships_from_abroad
             else 'مدفوع منذ أكثر من يوم')
    notify_push(
        seller,
        'سلّم طلبك للمشتري',
        f'طلب "{item_title}" {since} ولم يُسلَّم بعد — '
        'أرسله مع شركة التوصيل، أو سجّل تسليمه يداً بيد من صفحة الطلب.',
        data={'type': 'handover_reminder', 'reservation_id': str(reservation.id)},
    )

    phone = (seller.phone or '').strip()
    if not phone:
        return

    try:
        from .services.wevlix import (
            WevlixError, WevlixNotConfigured, send_template_message,
        )
        send_template_message(
            phone,
            'handover_reminder',
            # الترتيب يطابق {{1}} و{{2}} في القالب المعتمد عند Meta.
            variables=[seller.first_name or seller.username, item_title],
        )
    except WevlixNotConfigured:
        # القالب لم يُعتمد بعد — ليس عطباً، والإشعار الفوري خرج أعلاه.
        logger.debug('handover reminder: WhatsApp template not configured')
    except WevlixError as e:
        logger.warning('handover reminder WhatsApp failed for %s: %s',
                       reservation.id, e)


# =============================================================================
# الطلب من الخارج
# -----------------------------------------------------------------------------
# كلها إشعارات فورية تفتح صفحة الطلب (reservation_id). لا واتساب: لا قالب
# معتمداً لها عند Meta، والمهل هنا بالأيام فالإشعار يكفي.
# =============================================================================

def _day(dt):
    from django.utils import timezone
    return timezone.localdate(dt).strftime('%Y/%m/%d')


def _abroad_data(reservation, kind):
    return {'type': kind, 'reservation_id': str(reservation.id)}


def notify_abroad_shipped(reservation, first_time=True):
    """للمشتري: خرج طلبه من البلد المصدر، ومعه رقم التتبع."""
    from datetime import timedelta

    title = bidi_isolate(reservation.item.title)
    tracking = reservation.abroad_tracking_number
    if reservation.abroad_carrier:
        tracking = f'{tracking} ({reservation.abroad_carrier})'
    if not first_time:
        notify_push(reservation.buyer, 'تحدّث رقم تتبع طلبك',
                    f'رقم تتبع "{title}" الجديد: {tracking}',
                    data=_abroad_data(reservation, 'abroad_shipped'))
        return
    by = ''
    if reservation.completed_at and reservation.abroad_max_days:
        by = ' يصلك تقريباً حتى %s.' % _day(
            reservation.completed_at + timedelta(days=reservation.abroad_max_days))
    notify_push(
        reservation.buyer,
        'شُحن طلبك من %s' % (reservation.origin_country or 'الخارج'),
        f'"{title}" في الطريق. رقم التتبع: {tracking}.{by}',
        data=_abroad_data(reservation, 'abroad_shipped'),
    )


def notify_abroad_arrived(reservation):
    """للمشتري: البضاعة في العراق، والخطوة التالية شركة التوصيل."""
    title = bidi_isolate(reservation.item.title)
    notify_push(
        reservation.buyer, 'وصل طلبك إلى العراق',
        f'وصل "{title}" إلى العراق، ويُسلَّم لشركة التوصيل قريباً.',
        data=_abroad_data(reservation, 'abroad_arrived'),
    )


def notify_abroad_ship_reminder(reservation):
    """للبائع، قبل نهاية مهلة الشحن بيومين: سجّل الشحن برقم التتبع."""
    title = bidi_isolate(reservation.item.title)
    notify_push(
        reservation.item.owner, 'سجّل شحن طلبك',
        f'طلب "{title}" مدفوع ولم يُسجَّل شحنه بعد. سجّله برقم التتبع حال شحنه — '
        'قبل ذلك يستطيع المشتري إلغاءه واسترداد ماله.',
        data=_abroad_data(reservation, 'abroad_ship_reminder'),
    )


def notify_abroad_not_shipped(reservation):
    """للمشتري، بعد مهلة الشحن: البائع لم يشحن، والقرار له."""
    from django.conf import settings

    title = bidi_isolate(reservation.item.title)
    notify_push(
        reservation.buyer, 'لم يُشحن طلبك بعد',
        f'مرّت {settings.ABROAD_SHIP_DAYS} أيام ولم يسجّل البائع شحن "{title}". '
        'تستطيع انتظاره، أو إلغاءه من صفحة الطلب واسترداد مالك كاملاً.',
        data=_abroad_data(reservation, 'abroad_not_shipped'),
    )
    notify_push(
        reservation.item.owner, 'المشتري ينتظر الشحن',
        f'مرّت {settings.ABROAD_SHIP_DAYS} أيام على دفع "{title}" بلا شحن مسجَّل، '
        'وأُبلغ المشتري أنه يستطيع الإلغاء.',
        data=_abroad_data(reservation, 'abroad_not_shipped'),
    )


def notify_abroad_due(reservation):
    """للطرفين، يوم ينقضي أقصى ما وعد به البائع: كم بقي قبل الاسترداد."""
    title = bidi_isolate(reservation.item.title)
    refund_from = _day(reservation.abroad_refund_from)
    notify_push(
        reservation.buyer, 'تأخّر طلبك عن موعده',
        f'تجاوز "{title}" أقصى مدة وعد بها البائع. إن لم يصلك حتى {refund_from} '
        'تستطيع إلغاءه واسترداد مالك كاملاً.',
        data=_abroad_data(reservation, 'abroad_due'),
    )
    notify_push(
        reservation.item.owner, 'تجاوز طلبك المدة التي وعدت بها',
        f'وعدت بوصول "{title}" خلال {reservation.abroad_max_days} يوماً وانقضت. '
        f'إن لم يصل المشتري حتى {refund_from} يستطيع إلغاءه واسترداد ماله.',
        data=_abroad_data(reservation, 'abroad_due'),
    )


def notify_abroad_late(reservation):
    """للطرفين، يوم يصير الاسترداد متاحاً."""
    title = bidi_isolate(reservation.item.title)
    notify_push(
        reservation.buyer, 'تستطيع استرداد مالك',
        f'تأخّر "{title}" عن وعد البائع. ألغِه الآن من صفحة الطلب واسترد مالك كاملاً، '
        'أو انتظره إن شئت.',
        data=_abroad_data(reservation, 'abroad_late'),
    )
    notify_push(
        reservation.item.owner, 'صار المشتري يستطيع الإلغاء',
        f'تأخّر "{title}" عن المدة التي وعدت بها، وصار المشتري يستطيع إلغاءه '
        'واسترداد ماله. إن كان وصل فأرسله الآن مع شركة التوصيل.',
        data=_abroad_data(reservation, 'abroad_late'),
    )


# =============================================================================
# التقسيط اليدوي عبر كي كارد
# -----------------------------------------------------------------------------
# رقم الحساب لا يظهر في أي من هذه الرسائل: البريد والإشعار يخرجان من
# خادمنا إلى أطراف لا نتحكّم بها. الإدارة تقرؤه من لوحة الإدارة وحدها.
# =============================================================================

def notify_installment_requested(plan):
    """طلب تقسيط جديد: الإدارة تتصل بالمشتري، والمشتري يعرف أن ذلك قادم."""
    reservation = plan.reservation
    item_title = bidi_isolate(reservation.item.title)

    subject = f"طلب تقسيط جديد — حجز #{reservation.id}"
    message = f"""
    طلب تقسيط جديد عبر كي كارد بانتظار المراجعة:

    الحجز: #{reservation.id} — {item_title}
    المشتري: {plan.buyer.username}
    ثمن الطلب: {plan.principal} IQD
    يُكتب في كي كارد: {plan.amount_at_qi} IQD
    القسط الشهري على الزبون: {plan.monthly_amount} IQD × {plan.months}
    الحساب: {plan.account_mask}

    افتح لوحة الإدارة ← خطط التقسيط ← «مراجعة» لرؤية رقم الحساب الكامل
    ورقم هاتف المشتري.
    """
    for admin_email in getattr(settings, 'ADMIN_EMAILS', []):
        NotificationService.send_email(admin_email, subject, message)

    notify_push(
        plan.buyer,
        'استلمنا طلب التقسيط',
        f'سيتم الاتصال بك لإكمال إجراءات تقسيط "{item_title}" عبر كي كارد.',
        data={'type': 'installment_requested',
              'reservation_id': str(reservation.id),
              'reference': plan.reference},
    )


def notify_installment_approved(plan):
    """فُعّل التقسيط واكتمل الحجز. إشعار اكتمال الحجز العادي للطرفين يُرسَل
    معه — البائع لا يهمّه من موّل البيعة."""
    reservation = plan.reservation
    notify_reservation_completed(reservation)
    notify_push(
        plan.buyer,
        'تم تفعيل التقسيط',
        f'اكتمل حجزك لـ "{bidi_isolate(reservation.item.title)}" بالتقسيط — '
        f'{plan.monthly_amount} IQD شهرياً لمدة {plan.months} أشهر.',
        data={'type': 'installment_approved',
              'reservation_id': str(reservation.id),
              'reference': plan.reference},
    )


def notify_installment_rejected(plan):
    reservation = plan.reservation
    notify_push(
        plan.buyer,
        'تعذّر تفعيل التقسيط',
        f'لم يُفعَّل التقسيط لحجز "{bidi_isolate(reservation.item.title)}": '
        f'{plan.failure_reason}. يمكنك إكمال الحجز بطريقة دفع أخرى.',
        data={'type': 'installment_rejected',
              'reservation_id': str(reservation.id),
              'reference': plan.reference},
    )
