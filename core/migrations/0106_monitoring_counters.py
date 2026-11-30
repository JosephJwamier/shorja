# Written by hand: only the monitoring tables (core/monitoring/models.py).
# makemigrations would also have swept in unrelated message-model changes
# that are still in progress elsewhere.
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0105_auction_reminders_auto_bids'),
    ]

    operations = [
        migrations.CreateModel(
            name='DailyCounter',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('day', models.DateField(db_index=True)),
                ('key', models.CharField(max_length=80)),
                ('value', models.BigIntegerField(default=0)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'verbose_name': 'عدّاد يومي',
                'verbose_name_plural': 'عدّادات المراقبة',
                'indexes': [models.Index(fields=['key', 'day'], name='daily_counter_key_day')],
                'unique_together': {('day', 'key')},
            },
        ),
        migrations.CreateModel(
            name='UserDailyActivity',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('day', models.DateField()),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='daily_activity', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'نشاط يومي',
                'verbose_name_plural': 'النشاط اليومي',
                'indexes': [models.Index(fields=['day'], name='user_activity_day')],
                'unique_together': {('user', 'day')},
            },
        ),
    ]
