"""من أخذ ماذا من «ما ينتظرك»، وحتى متى."""
from django.conf import settings
from django.db import models


class InboxClaim(models.Model):
    """«خذها»: موظفٌ يعمل على صفٍّ في «ما ينتظرك»، لساعتين.

    القفل تنبيهي لا مانع: من يفتح الصف وهو مأخوذ يرى من أخذه وحتى متى، وزرّ
    «خذها» يرفض أن ينتزعه منه قبل انتهاء المهلة. لكنه لا يُغلق شاشة القرار
    نفسها؛ المدير قد يحتاج أن يحسم نزاعاً وصاحبه غائب، وقفلٌ يمنعه حينها
    أضرّ من عملٍ مكرّر.

    `key` هو «اسم الجدول:الرقم» (withdrawalrequest:12)، لا مفتاح أجنبي: الصفوف
    من ثمانية جداول، والسجل لا يلزمه أكثر من أن يُعرف بالاسم.
    """
    key = models.CharField(max_length=64, unique=True)
    claimed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    claimed_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        app_label = 'core'
        verbose_name = 'مهمة مأخوذة'
        verbose_name_plural = 'المهام المأخوذة'

    def __str__(self):
        return f'{self.key} ← {self.claimed_by}'
