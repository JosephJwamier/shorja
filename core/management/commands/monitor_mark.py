"""يسجّل أن شيئاً خارج Django حدث، لتراه صفحة المراقبة.

    python manage.py monitor_mark backup.ok

يناديه deploy/backup.sh في آخره، بعد أن ينجح كل شيء. ومنه يعرف فحص
«النسخ الاحتياطي» متى نجح آخر مرة: سكربتٌ يفشل بصمت كل ليلة شهراً لا يراه
أحد، وتنبيه Sentry فيه لا يصل إن لم يُضبط SENTRY_DSN.
"""
from django.core.management.base import BaseCommand, CommandError

from core.monitoring.metrics import bump

ALLOWED = {'backup.ok'}


class Command(BaseCommand):
    help = 'يسجّل حدثاً خارجياً (مثل نجاح النسخ الاحتياطي) لصفحة المراقبة.'

    def add_arguments(self, parser):
        parser.add_argument('key', help='اسم الحدث، مثل backup.ok')

    def handle(self, *args, key, **options):
        if key not in ALLOWED:
            raise CommandError(f'غير معروف: {key}. المسموح: {", ".join(sorted(ALLOWED))}')
        bump(key)
        self.stdout.write(f'marked {key}')
