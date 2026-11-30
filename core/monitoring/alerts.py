"""التنبيه على تيليجرام.

القاعدة: يُرسَل عند **التغيّر**، لا في كل فحص. القرص الممتلئ يُبلَّغ عنه
مرة حين يمتلئ، ومرة حين يُفرَّغ، وبينهما تذكير كل MONITOR_REMIND_HOURS ما
دام عطلاً. تنبيهٌ يتكرّر كل دقيقة يُكتم بعد ساعة، ثم يفوت التنبيه الذي
يهمّ.

الإعداد في .env:
    TELEGRAM_BOT_TOKEN       من @BotFather
    TELEGRAM_ALERT_CHAT_ID   المحادثة أو المجموعة التي تصلها التنبيهات
وبلا أحدهما لا يُرسَل شيء ولا يفشل شيء: الصفحة تعمل وحدها.
"""
import html
import logging
import time

import requests
from django.conf import settings
from django.core.cache import cache

from .health import FAIL, OFF, OK, WARN

logger = logging.getLogger(__name__)

ICONS = {OK: '✅', WARN: '🟡', FAIL: '🔴', OFF: '⚪'}
STATE_KEY = 'mon:alert:state:{key}'
SENT_KEY = 'mon:alert:sent:{key}'
STATE_TTL = 30 * 24 * 3600


def telegram_configured():
    return bool(getattr(settings, 'TELEGRAM_BOT_TOKEN', '')
                and getattr(settings, 'TELEGRAM_ALERT_CHAT_ID', ''))


def send_telegram(text):
    """يرسل رسالة HTML. True إن قبلها تيليجرام."""
    if not telegram_configured():
        logger.info('telegram not configured; alert not sent: %s', text[:200])
        return False
    try:
        response = requests.post(
            f'https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/sendMessage',
            json={
                'chat_id': settings.TELEGRAM_ALERT_CHAT_ID,
                'text': text[:4000],  # حدّ تيليجرام 4096 حرفاً
                'parse_mode': 'HTML',
                'disable_web_page_preview': True,
            },
            timeout=8,
        )
        if response.status_code != 200:
            logger.error('telegram refused alert: %s %s', response.status_code, response.text[:200])
            return False
        return True
    except Exception as exc:
        logger.error('telegram send failed: %s', exc)
        return False


def _line(result):
    line = f"{ICONS.get(result['status'], '')} <b>{html.escape(result['title'])}</b>: {html.escape(result['value'])}"
    if result.get('detail'):
        line += f"\n    {html.escape(result['detail'])}"
    return line


def changes_to_announce(results, now=None):
    """ما يستحق رسالة من بين نتائج الفحص، وتحديث الحالة المحفوظة.

    يعيد (problems, recovered): ما ساء أو بقي معطّلاً وحان تذكيره، وما عاد
    سليماً بعد عطل. `off` لا يدخل في أيٍّ منهما.
    """
    now = now or time.time()
    remind_after = getattr(settings, 'MONITOR_REMIND_HOURS', 6) * 3600
    problems, recovered = [], []
    for result in results:
        status, key = result['status'], result['key']
        if status == OFF:
            continue
        previous = cache.get(STATE_KEY.format(key=key), OK)
        cache.set(STATE_KEY.format(key=key), status, STATE_TTL)
        if status in (WARN, FAIL):
            last_sent = cache.get(SENT_KEY.format(key=key))
            changed = status != previous
            reminder = status == FAIL and last_sent is not None and now - last_sent >= remind_after
            if changed or reminder or last_sent is None:
                problems.append(result)
                cache.set(SENT_KEY.format(key=key), now, STATE_TTL)
        elif previous in (WARN, FAIL):
            recovered.append(result)
            cache.delete(SENT_KEY.format(key=key))
    return problems, recovered


def announce(results):
    """يرسل رسالة واحدة تجمع كل التغيّرات، إن وُجدت."""
    problems, recovered = changes_to_announce(results)
    if not problems and not recovered:
        return False
    parts = []
    if problems:
        worst = FAIL if any(r['status'] == FAIL for r in problems) else WARN
        parts.append(f"{ICONS[worst]} <b>مشكلة في شورجة</b>")
        parts.extend(_line(r) for r in problems)
    if recovered:
        if parts:
            parts.append('')
        parts.append('✅ <b>عاد للعمل</b>')
        parts.extend(f"✅ {html.escape(r['title'])}: {html.escape(r['value'])}" for r in recovered)
    return send_telegram('\n'.join(parts))
