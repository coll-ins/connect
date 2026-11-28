import unicodedata

from django.db import models

from bookings.seats import OTHER, VEHICLES

from companies.models import Company

FLEET_KEY_MAX = 20  # Bus.fleet_key max_length


def fleet_key(value):
    """ASCII A-Z and 0-9 only, or None if nothing is left or it is longer than
    the column: 'kbe-465s', 'KBE 465S', fullwidth 'ＫＢＥ４６５Ｓ' and
    Arabic-Indic '١٤' (= 14) are the same fleet number as their ASCII form.
    Keep in step with buses/migrations/0004_bus_fleet_key._key."""
    out = []
    for ch in unicodedata.normalize('NFKC', str(value or '')).upper():
        if ch.isdecimal():
            ch = str(unicodedata.decimal(ch))
        if ('A' <= ch <= 'Z') or ('0' <= ch <= '9'):
            out.append(ch)
    key = ''.join(out)
    return key if 0 < len(key) <= FLEET_KEY_MAX else None


class Bus(models.Model):
    MAINTENANCE_STATUS_CHOICES = [
        ('operational', 'Operational'),
        ('maintenance', 'Under Maintenance'),
        ('out_of_service', 'Out of Service'),
    ]

    company = models.ForeignKey(
        Company,
        on_delete=models.CASCADE,
        related_name='buses',
    )
    # Null only for a bus made from a driver's fleet number (companies/fleet.py):
    # a plate is never guessed. Added later under Buses & seats.
    registration_number = models.CharField(
        max_length=20,
        unique=True,
        null=True,
    )
    bus_number = models.CharField(
        max_length=20,
    )
    # bus_number without case, spaces or dashes; kept by save(). Null on old
    # rows whose number clashed with another bus of the company.
    fleet_key = models.CharField(max_length=FLEET_KEY_MAX, null=True, blank=True, editable=False)
    VEHICLE_TYPE_CHOICES = [(k, v['label']) for k, v in VEHICLES.items()] + [
        (OTHER, 'Other (enter the seat count)'),
    ]
    vehicle_type = models.CharField(max_length=20, choices=VEHICLE_TYPE_CHOICES, default=OTHER)
    # Passenger seats. Fixed by vehicle_type except for 'other'.
    capacity = models.PositiveIntegerField()
    is_active = models.BooleanField(default=True)
    is_available = models.BooleanField(default=True)
    maintenance_status = models.CharField(
        max_length=20,
        choices=MAINTENANCE_STATUS_CHOICES,
        default='operational',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['company_id', 'bus_number']
        constraints = [
            models.UniqueConstraint(
                fields=['company', 'bus_number'],
                name='unique_bus_number_per_company',
            ),
            models.UniqueConstraint(
                fields=['company', 'fleet_key'],
                condition=models.Q(fleet_key__isnull=False),
                name='unique_fleet_key_per_company',
            ),
        ]

    def save(self, *args, **kwargs):
        if self.vehicle_type in VEHICLES:
            self.capacity = VEHICLES[self.vehicle_type]['seats']
        key = fleet_key(self.bus_number)
        # Only a legacy row already without a key (it clashed at migration) stays
        # null so it can still be edited. A new or keyed row that clashes hits
        # unique_fleet_key_per_company: callers turn that IntegrityError into a 400.
        if (key and not self._state.adding and self.fleet_key is None
                and Bus.objects.filter(company_id=self.company_id, fleet_key=key).exclude(pk=self.pk).exists()):
            key = None
        self.fleet_key = key
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.company.name} - {self.bus_number} ({self.registration_number or 'no plate'})"
