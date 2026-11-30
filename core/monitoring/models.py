"""ما تحتاجه المراقبة من قاعدة البيانات: جدولان صغيران.

لماذا في القاعدة لا في Redis: Redis هنا ذاكرة تخزين مؤقت، وقد يُفرَّغ عند
إعادة تشغيل أو ضغط ذاكرة. نسبة الاحتفاظ تُحسب على أشهر، فلو ضاعت أيامها
ضاع الرقم كله بلا أن يدري أحد. ما يُحسب على الدقائق (سرعة الواجهة) يبقى
في Redis، لأن ضياعه لا يكلّف أكثر من ساعة رسم بياني.
"""
from django.conf import settings
from django.db import models


class DailyCounter(models.Model):
    """عدّاد يومي باسم: `push.sent`، `app.launch.android.7`، `live.play.hls`...

    صفّ واحد لكل (يوم، اسم)، يُزاد بـF() فلا تضيع زيادة بين عمليّتين
    متزامنتين. `updated_at` هو «آخر مرة حدث هذا»: منه يُعرف متى نجح النسخ
    الاحتياطي آخر مرة.
    """
    day = models.DateField(db_index=True)
    key = models.CharField(max_length=80)
    value = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'core'
        unique_together = [('day', 'key')]
        indexes = [models.Index(fields=['key', 'day'], name='daily_counter_key_day')]
        verbose_name = 'عدّاد يومي'
        verbose_name_plural = 'عدّادات المراقبة'

    def __str__(self):
        return f'{self.day} {self.key}={self.value}'


class UserDailyActivity(models.Model):
    """أن المستخدم استعمل التطبيق في هذا اليوم. صفّ واحد لكل (مستخدم، يوم).

    `last_login` لا يكفي: رمز JWT يعيش أسابيع، فمن فتح التطبيق كل يوم شهراً
    كاملاً لا يسجّل دخوله إلا مرة. ومنه وحده تُحسب نسبة الاحتفاظ: من سجّل في
    أسبوعٍ ما، كم منهم عاد بعد أسبوع وبعد شهر.
    """
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='daily_activity')
    day = models.DateField()

    class Meta:
        app_label = 'core'
        unique_together = [('user', 'day')]
        indexes = [models.Index(fields=['day'], name='user_activity_day')]
        verbose_name = 'نشاط يومي'
        verbose_name_plural = 'النشاط اليومي'
