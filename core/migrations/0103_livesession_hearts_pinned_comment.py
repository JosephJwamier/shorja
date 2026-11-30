from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0102_livesession_publisher_left_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='livesession',
            name='hearts_count',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='livesession',
            name='pinned_comment',
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name='+', to='core.livesessioncomment'),
        ),
    ]
