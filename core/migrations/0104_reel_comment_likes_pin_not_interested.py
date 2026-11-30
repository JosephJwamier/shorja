from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('core', '0103_livesession_hearts_pinned_comment'),
    ]

    operations = [
        migrations.AddField(
            model_name='reelcomment',
            name='likes_count',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='reel',
            name='pinned_comment',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name='+', to='core.reelcomment'),
        ),
        migrations.CreateModel(
            name='ReelCommentLike',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('comment', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='likes', to='core.reelcomment')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='reel_comment_likes', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'إعجاب بتعليق ريل',
                'verbose_name_plural': 'إعجابات تعليقات الريلز',
                'unique_together': {('comment', 'user')},
            },
        ),
        migrations.CreateModel(
            name='ReelNotInterested',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('reel', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='not_interested', to='core.reel')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='reels_not_interested', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'ريل غير مرغوب',
                'verbose_name_plural': 'ريلز غير مرغوبة',
                'unique_together': {('reel', 'user')},
            },
        ),
    ]
