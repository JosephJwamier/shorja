"""من يراقب المراقِب.

التنبيهات تُرسلها مهمة Celery. فإن توقّف العامل أو beat توقّفت التنبيهات
معهما — في اللحظة التي تكون فيها أهمّ ما يكون. هذا الأمر يعمل من cron
المضيف، خارج Celery كلياً، ويسأل سؤالاً واحداً: متى نبضت monitor_tick آخر
مرة؟

    */5 * * * * cd /app && docker compose -f deploy/docker-compose.yml exec -T web python manage.py monitor_watchdog >> /var/log/balla-watchdog.log 2>&1

يرسل مرة حين يتوقّف النبض، ويذكّر كل ساعة، ويرسل مرة حين يعود.
"""
import time

from django.core.cache import cache
from django.core.management.base import BaseCommand

from core.monitoring.alerts import send_telegram
from core.monitoring.health import HEARTBEAT_KEY

STALE_SECONDS = 5 * 60
REMIND_SECONDS = 3600
ALERTED_KEY = 'mon:watchdog:alerted_at'


class Command(BaseCommand):
    help = 'ينبّه على تيليجرام إن توقّفت مهام Celery الدورية (يُشغَّل من cron المضيف).'

    def handle(self, *args, **options):
        try:
            stamp = cache.get(HEARTBEAT_KEY)
        except Exception as exc:
            # Redis نفسه لا يردّ: هذا أسوأ، فقل ذلك.
            send_telegram(f'🔴 <b>Redis لا يردّ</b>\nالمراقب لا يستطيع قراءة النبض: {exc}')
            self.stdout.write(f'redis error: {exc}')
            return

        now = time.time()
        age = None if stamp is None else now - float(stamp)
        alerted_at = cache.get(ALERTED_KEY)

        if age is not None and age < STALE_SECONDS:
            if alerted_at is not None:
                send_telegram('✅ <b>المهام الدورية عادت للعمل</b>\nCelery beat والعامل ينبضان من جديد.')
                cache.delete(ALERTED_KEY)
            self.stdout.write(f'ok: heartbeat {int(age)}s ago')
            return

        if alerted_at is None or now - alerted_at >= REMIND_SECONDS:
            minutes = 'لا نبض مسجّل' if age is None else f'آخر نبض قبل {int(age // 60)} دقيقة'
            send_telegram(
                '🔴 <b>المهام الدورية متوقّفة</b>\n'
                f'{minutes}.\n'
                'beat أو العامل لا يعمل: لا تنبيهات، ولا إلغاء للحجوزات المنتهية، '
                'ولا إنهاء للبثوث المهجورة، ولا تحرير للأموال حتى يعودا.\n'
                'افحص: docker compose -f deploy/docker-compose.yml ps worker beat'
            )
            cache.set(ALERTED_KEY, now, 7 * 24 * 3600)
        self.stdout.write(f'stale: {"never" if age is None else f"{int(age)}s"}')
