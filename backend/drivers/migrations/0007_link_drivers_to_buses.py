from collections import Counter

from django.db import migrations


def _key(value):
    return ''.join(ch for ch in str(value or '').upper() if ch.isalnum()) or None


def link_drivers(apps, schema_editor):
    """Link a driver to a bus only when the match is certain: the company has
    exactly one bus with that fleet number and no other driver claims it.
    Never creates a bus; safe to run twice."""
    Bus = apps.get_model('buses', 'Bus')
    Driver = apps.get_model('drivers', 'Driver')
    drivers = list(Driver.objects.values_list('pk', 'company_id', 'bus_number', 'bus_id'))
    claims = Counter((c, _key(n)) for _, c, n, _b in drivers if _key(n))
    buses = {}
    for pk, company_id, number in Bus.objects.values_list('pk', 'company_id', 'bus_number'):
        key = _key(number)
        if key:
            buses.setdefault((company_id, key), []).append(pk)
    linked = set(b for *_x, b in drivers if b)
    for pk, company_id, number, bus_id in drivers:
        key = _key(number)
        if bus_id or not key or claims[(company_id, key)] != 1:
            continue
        match = buses.get((company_id, key), [])
        if len(match) == 1 and match[0] not in linked:
            Driver.objects.filter(pk=pk, bus__isnull=True).update(bus_id=match[0])
            linked.add(match[0])


class Migration(migrations.Migration):

    dependencies = [
        ('drivers', '0006_driver_bus_link'),
    ]

    operations = [
        migrations.RunPython(link_drivers, migrations.RunPython.noop),
    ]
