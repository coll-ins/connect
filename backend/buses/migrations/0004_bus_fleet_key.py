from collections import defaultdict
import logging
import unicodedata

from django.db import migrations, models

log = logging.getLogger(__name__)


def _key(value):
    """Frozen copy of buses.models.fleet_key: ASCII A-Z/0-9 after NFKC, any
    decimal digit as ASCII; None if empty or over 20 (the column)."""
    out = []
    for ch in unicodedata.normalize('NFKC', str(value or '')).upper():
        if ch.isdecimal():
            ch = str(unicodedata.decimal(ch))
        if ('A' <= ch <= 'Z') or ('0' <= ch <= '9'):
            out.append(ch)
    key = ''.join(out)
    return key if 0 < len(key) <= 20 else None


def backfill_keys(apps, schema_editor):
    """Set fleet_key only where it is unambiguous; clashing rows stay null."""
    Bus = apps.get_model('buses', 'Bus')
    groups = defaultdict(list)
    for pk, company_id, number in Bus.objects.filter(fleet_key__isnull=True).values_list('pk', 'company_id', 'bus_number'):
        key = _key(number)
        if key:
            groups[(company_id, key)].append(pk)
    taken = set(Bus.objects.filter(fleet_key__isnull=False).values_list('company_id', 'fleet_key'))
    for (company_id, key), pks in groups.items():
        if len(pks) == 1 and (company_id, key) not in taken:
            Bus.objects.filter(pk=pks[0]).update(fleet_key=key)
        else:
            log.warning('Buses %s of company %s share fleet number %s: fleet_key left empty.', pks, company_id, key)


class Migration(migrations.Migration):

    dependencies = [
        ('buses', '0003_bus_plate_optional'),
    ]

    operations = [
        migrations.AddField(
            model_name='bus',
            name='fleet_key',
            field=models.CharField(blank=True, editable=False, max_length=20, null=True),
        ),
        migrations.RunPython(backfill_keys, migrations.RunPython.noop),
    ]
