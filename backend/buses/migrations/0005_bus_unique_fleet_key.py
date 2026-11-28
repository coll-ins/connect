from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('buses', '0004_bus_fleet_key'),
    ]

    operations = [
        migrations.AddConstraint(
            model_name='bus',
            constraint=models.UniqueConstraint(
                condition=models.Q(('fleet_key__isnull', False)),
                fields=('company', 'fleet_key'),
                name='unique_fleet_key_per_company',
            ),
        ),
    ]
