"""ملاحظات الفريق على حساب: ما يراه الموظفون وحدهم."""
from django.conf import settings
from django.db import models


class StaffNote(models.Model):
    """«اتصل مرتين يسأل عن طلب 112». ملاحظة داخلية لا يراها الزبون.

    سطرٌ لكل ملاحظة باسم كاتبها ووقتها، لا حقل نصّ واحد يُكتب فوقه
    (User.admin_notes): من يقرأ الحساب بعد شهر يحتاج أن يعرف من قال ماذا
    ومتى. ولا تُعدَّل ولا تُحذف من اللوحة، للسبب نفسه.
    """
    person = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='staff_notes')
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+')
    text = models.TextField(max_length=1000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'core'
        ordering = ['-created_at']
        verbose_name = 'ملاحظة الفريق'
        verbose_name_plural = 'ملاحظات الفريق'

    def __str__(self):
        return f'{self.person}: {self.text[:40]}'
