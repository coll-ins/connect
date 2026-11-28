from django.db import models

from bookings.seats import OTHER, VEHICLES

from companies.models import Company


def fleet_key(value):
    """Upper-case letters and digits only, or None: 'kbe-465s' and 'KBE 465S' are one fleet number."""
    key = ''.join(ch for ch in str(value or '').upper() if ch.isalnum())
    return key or None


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
    fleet_key = models.CharField(max_length=20, null=True, blank=True, editable=False)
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
        if key and Bus.objects.filter(company_id=self.company_id, fleet_key=key).exclude(pk=self.pk).exists():
            key = None  # an old clashing row stays editable; the new-number check is in the serializer
        self.fleet_key = key
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.company.name} - {self.bus_number} ({self.registration_number or 'no plate'})"
