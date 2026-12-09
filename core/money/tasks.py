"""لقطة آخر اليوم للتسوية (core/money/books.py).

تعمل بعد منتصف الليل بدقائق وتسجّل اللقطة لليوم الذي انتهى للتوّ: ما كان
يجب أن يكون في الحساب في تلك اللحظة. فحص الدفاتر يقارن كل لقطتين متتاليتين
بحركة اليوم بينهما. تشغيلها مرتين في الليلة نفسها يستبدل اللقطة ولا يضاعفها.
"""
import logging
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from . import books
from .models import MoneySnapshot

logger = logging.getLogger(__name__)


@shared_task
def take_nightly_snapshot():
    yesterday = timezone.localdate() - timedelta(days=1)
    snap = books.take_snapshot(MoneySnapshot.KIND_NIGHTLY, yesterday)
    drift = books.continuity(yesterday)
    if drift and not drift['ok']:
        # Money moved without a record. Loud in the logs; the day's page
        # shows it in red to whoever opens it.
        logger.error('reconciliation %s: the books moved %s more than the day\'s flows',
                     yesterday, drift['drift'])
    return str(snap.expected)
