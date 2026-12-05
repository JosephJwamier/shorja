from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0111_user_gender_category_audience'),
    ]

    operations = [
        migrations.AddField(
            model_name='reservation',
            name='ship_separately',
            field=models.BooleanField(default=False, editable=False),
        ),
    ]
