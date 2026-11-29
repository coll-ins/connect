from django.db import migrations
from django.db.models import Min


def mark_main(apps, schema_editor):
    """Each route's first active stage (lowest order, then id) is its main stage."""
    PickupStage = apps.get_model('companies', 'PickupStage')
    first = (
        PickupStage.objects.filter(is_active=True)
        .values('route_id').annotate(order=Min('order'))
    )
    for row in first:
        stage = (
            PickupStage.objects.filter(route_id=row['route_id'], is_active=True, order=row['order'])
            .order_by('id').first()
        )
        if stage and stage.stage_type != 'main':
            PickupStage.objects.filter(pk=stage.pk).update(stage_type='main')


def unmark_main(apps, schema_editor):
    apps.get_model('companies', 'PickupStage').objects.filter(stage_type='main').update(stage_type='stop')


class Migration(migrations.Migration):

    dependencies = [
        ('companies', '0025_stage_type_radius_trip_bus_index'),
    ]

    operations = [
        migrations.RunPython(mark_main, unmark_main),
    ]
