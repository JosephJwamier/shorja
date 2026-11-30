"""هل نكبر؟

ما في لوحة «نبض المنصة» (core/services/analytics.py) يبقى هناك: التسجيلات
والمبيعات اليومية وأعلى المتاجر. هنا ما ينقصها:

  - النشطون يومياً/أسبوعياً/شهرياً، من UserDailyActivity لا من last_login.
  - الاحتفاظ: من سجّل في أسبوعٍ ما، كم منهم عاد بعد أسبوع وأسبوعين وشهر.
  - مسار التحويل: تسجيل ← حجز ← شراء ← شراء ثانٍ. أين يتوقّف الناس؟
  - المبيعات مقارنةً بالفترة السابقة، لا رقماً وحده.
  - البث المباشر كقناة بيع، والكتيّبات كقناة جذب.

النشاط يُسجَّل منذ نُشرت هذه الوحدة فقط. فالأفواج التي تقع نوافذها قبل
ذلك تظهر «—» لا 0%: صفرٌ كاذب أسوأ من فراغ صريح.
"""
from datetime import datetime, time as dtime, timedelta
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from ..models import Campaign, LiveSession, Reservation, UserStore
from ..services.analytics import SOLD_STATUSES, _real_users
from .models import UserDailyActivity


def _today():
    return timezone.localdate()


def _day_start(day):
    """منتصف ليل بغداد لذلك اليوم، كوقتٍ مع منطقة."""
    return timezone.make_aware(datetime.combine(day, dtime.min))


def _pct(part, whole):
    return round(part * 100 / whole, 1) if whole else 0.0


def _change(current, previous):
    """النسبة بين فترتين، أو None حين لا أساس للمقارنة."""
    if not previous:
        return None
    return round((float(current) - float(previous)) * 100 / float(previous), 1)


# ------------------------------------------------------------------ active users

def tracking_started():
    first = UserDailyActivity.objects.order_by('day').values_list('day', flat=True).first()
    return first


def _active_between(start_day, end_day):
    """عدد المستخدمين المختلفين النشطين من start_day حتى end_day شاملاً."""
    return (UserDailyActivity.objects.filter(day__gte=start_day, day__lte=end_day)
            .values('user_id').distinct().count())


def active_users():
    today = _today()
    dau = _active_between(today, today)
    wau = _active_between(today - timedelta(days=6), today)
    mau = _active_between(today - timedelta(days=29), today)
    series = dict(UserDailyActivity.objects.filter(day__gte=today - timedelta(days=29))
                  .values_list('day').annotate(n=Count('user_id')))
    return {
        'dau': dau,
        'wau': wau,
        'mau': mau,
        # كم يوماً في الشهر يعود المستخدم النموذجي، تقريباً. 20% فما فوق جيّد لسوق.
        'stickiness': _pct(dau, mau),
        'series': [{'date': (today - timedelta(days=29 - i)).isoformat(),
                    'value': series.get(today - timedelta(days=29 - i), 0)}
                   for i in range(30)],
        'tracking_since': tracking_started(),
    }


# ------------------------------------------------------------------ retention

RETENTION_OFFSETS = (1, 2, 4)  # بالأسابيع


def weekly_retention(weeks=8):
    """أفواج أسبوعية: حجم الفوج، ونسبة من نشط منهم في الأسبوع +1 و+2 و+4.

    الأسبوع يبدأ الاثنين، كما في لوحة «نبض المنصة». خلية لم يكتمل أسبوعها
    بعد، أو بدأ قبل تسجيل النشاط، قيمتها None.
    """
    today = _today()
    this_monday = today - timedelta(days=today.weekday())
    since = tracking_started()
    cohorts = []
    for back in range(weeks, 0, -1):
        start = this_monday - timedelta(weeks=back)
        end = start + timedelta(days=6)
        members = list(_real_users().filter(
            created_at__gte=_day_start(start), created_at__lt=_day_start(end + timedelta(days=1)),
        ).values_list('id', flat=True))
        row = {'week': start.isoformat(), 'size': len(members), 'cells': []}
        for offset in RETENTION_OFFSETS:
            w_start = start + timedelta(weeks=offset)
            w_end = w_start + timedelta(days=6)
            if w_end >= today or since is None or w_start < since or not members:
                row['cells'].append(None)
                continue
            returned = (UserDailyActivity.objects
                        .filter(user_id__in=members, day__gte=w_start, day__lte=w_end)
                        .values('user_id').distinct().count())
            row['cells'].append(_pct(returned, len(members)))
        cohorts.append(row)
    return {'offsets': list(RETENTION_OFFSETS), 'cohorts': cohorts}


# ------------------------------------------------------------------ funnel

def funnel(days=30):
    """من سجّل في آخر `days` يوماً: كم حجز، وكم اشترى، وكم اشترى مرتين."""
    since = timezone.now() - timedelta(days=days)
    users = _real_users().filter(created_at__gte=since)
    registered = users.count()
    reserved = users.filter(reservations__isnull=False).distinct().count()
    bought = (users.annotate(n=Count('reservations', filter=Q(reservations__status__in=SOLD_STATUSES)))
              .filter(n__gte=1))
    bought_once = bought.count()
    bought_twice = bought.filter(n__gte=2).count()
    steps = [
        ('سجّل', registered),
        ('حجز منتجاً', reserved),
        ('أكمل شراءً', bought_once),
        ('اشترى مرة ثانية', bought_twice),
    ]
    out = []
    previous = None
    for title, count in steps:
        out.append({
            'title': title,
            'count': count,
            'of_registered': _pct(count, registered),
            'of_previous': _pct(count, previous) if previous is not None else None,
        })
        previous = count
    return {'days': days, 'steps': out}


# ------------------------------------------------------------------ sales

def _sales_between(start, end):
    agg = Reservation.objects.filter(
        status__in=SOLD_STATUSES, completed_at__gte=start, completed_at__lt=end,
    ).aggregate(gmv=Coalesce(Sum('total_price'), Decimal('0.00')), orders=Count('id'),
                buyers=Count('buyer', distinct=True))
    agg['aov'] = (agg['gmv'] / agg['orders']).quantize(Decimal('1')) if agg['orders'] else Decimal('0')
    return agg


def sales_comparison():
    """اليوم مقابل أمس، وآخر 7 أيام مقابل السبعة قبلها، وآخر 30 مقابل الثلاثين قبلها."""
    now = timezone.now()
    today_start = _day_start(_today())
    periods = [
        ('اليوم', today_start, now, today_start - timedelta(days=1), today_start),
        ('آخر 7 أيام', now - timedelta(days=7), now, now - timedelta(days=14), now - timedelta(days=7)),
        ('آخر 30 يوماً', now - timedelta(days=30), now, now - timedelta(days=60), now - timedelta(days=30)),
    ]
    rows = []
    for title, start, end, p_start, p_end in periods:
        current = _sales_between(start, end)
        previous = _sales_between(p_start, p_end)
        rows.append({
            'title': title,
            'gmv': current['gmv'],
            'orders': current['orders'],
            'buyers': current['buyers'],
            'aov': current['aov'],
            'gmv_change': _change(current['gmv'], previous['gmv']),
            'orders_change': _change(current['orders'], previous['orders']),
        })
    return rows


# ------------------------------------------------------------------ channels

def live_channel(days=30):
    """البث كقناة بيع: كم بثّاً، وكم شاهد، وكم بيع خلاله، وأيّ المتاجر تبيع به."""
    since = timezone.now() - timedelta(days=days)
    sessions = LiveSession.objects.filter(started_at__gte=since)
    agg = sessions.aggregate(count=Count('id'), views=Coalesce(Sum('total_views'), 0),
                             avg_peak=Coalesce(Sum('peak_viewer_count'), 0))
    sold = Reservation.objects.filter(live_session__in=sessions, status__in=SOLD_STATUSES)
    sold_agg = sold.aggregate(gmv=Coalesce(Sum('total_price'), Decimal('0.00')), orders=Count('id'))
    reserved = Reservation.objects.filter(live_session__in=sessions).count()
    top = list(sold.values('live_session__store__name')
               .annotate(gmv=Sum('total_price'), orders=Count('id'))
               .order_by('-gmv')[:5])
    return {
        'sessions': agg['count'],
        'views': agg['views'],
        'avg_peak': round(agg['avg_peak'] / agg['count'], 1) if agg['count'] else 0,
        'reservations': reserved,
        'orders': sold_agg['orders'],
        'gmv': sold_agg['gmv'],
        'conversion': _pct(sold_agg['orders'], agg['views']),
        'top_stores': [{'name': r['live_session__store__name'] or '—',
                        'gmv': r['gmv'], 'orders': r['orders']} for r in top],
    }


def campaigns(days=30):
    """الكتيّبات: كم فتحاً للصفحة، وكم ضغطة تحميل، ونسبة التحويل بينهما."""
    since = timezone.now() - timedelta(days=days)
    rows = (Campaign.objects
            .annotate(scans=Count('events', filter=Q(events__kind='scan', events__created_at__gte=since)),
                      clicks=Count('events', filter=Q(events__kind='click', events__created_at__gte=since)),
                      new=Count('events', filter=Q(events__kind='scan', events__is_new=True,
                                                   events__created_at__gte=since)))
            .order_by('-scans'))
    return [{'code': c.code, 'name': c.name, 'scans': c.scans, 'clicks': c.clicks,
             'new': c.new, 'printed': c.printed_copies,
             'click_rate': _pct(c.clicks, c.scans)} for c in rows]


def new_stores(weeks=8):
    """متاجر جديدة لكل أسبوع: العرض في سوقٍ ينمو بقدر ما ينمو الطلب."""
    today = _today()
    this_monday = today - timedelta(days=today.weekday())
    out = []
    for back in range(weeks - 1, -1, -1):
        start = this_monday - timedelta(weeks=back)
        out.append({'week': start.isoformat(),
                    'value': UserStore.objects.filter(
                        created_at__gte=_day_start(start),
                        created_at__lt=_day_start(start + timedelta(days=7))).count()})
    return out


def growth_summary():
    return {
        'active': active_users(),
        'retention': weekly_retention(),
        'funnel': funnel(),
        'sales': sales_comparison(),
        'live': live_channel(),
        'campaigns': campaigns(),
        'new_stores': new_stores(),
    }
