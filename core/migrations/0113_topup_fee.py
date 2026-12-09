from django.db import migrations, models


class Migration(migrations.Migration):
    """Gateway fee on wallet top-ups: kept on the payment when it is opened,
    and on the deposit it becomes. Rows already there had none (0)."""

    dependencies = [
        ('core', '0112_reservation_ship_separately'),
    ]

    operations = [
        migrations.AddField(
            model_name='paymentintent',
            name='fee',
            field=models.DecimalField(decimal_places=2, default=0, max_digits=14),
        ),
        migrations.AddField(
            model_name='depositrequest',
            name='fee',
            field=models.DecimalField(decimal_places=2, default=0, max_digits=14),
        ),
    ]
