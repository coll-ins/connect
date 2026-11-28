# Driver serializers placeholder
from rest_framework import serializers
from connect.validation import kenyan_mobile, person_name

from buses.models import Bus, fleet_key
from buses.serializers import FLEET_NUMBER_CHARS

from .models import Driver

class DriverSerializer(serializers.ModelSerializer):
    company_name = serializers.CharField(source='company.name', read_only=True)
    # One message for a missing id and another company's id: no bus-id oracle.
    bus = serializers.PrimaryKeyRelatedField(
        queryset=Bus.objects.none(), required=False, allow_null=True,
        error_messages={'does_not_exist': "Pick one of your company's buses."},
    )

    class Meta:
        model = Driver
        extra_kwargs = {'bus_number': {'required': False}}
        fields = [
            'id', 'name', 'phone_number', 'bus_number', 'bus', 'company', 'company_name',
            'is_available', 'latitude', 'longitude', 'location_updated_at',
        ]
        # The view decides the company (context['company_id'] on create, the
        # driver's own on update); a client never moves a driver or picks it.
        read_only_fields = ['company']

    def _company_id(self):
        return self.context.get('company_id') or getattr(self.instance, 'company_id', None)

    def get_fields(self):
        fields = super().get_fields()
        company_id = self._company_id()
        fields['bus'].queryset = Bus.objects.filter(company_id=company_id) if company_id else Bus.objects.none()
        return fields

    def validate_name(self, value):
        return person_name(value, "the driver's name")

    def validate_phone_number(self, value):
        return kenyan_mobile(value)

    def validate_bus_number(self, value):
        # A bus made from this number (companies/fleet.py) needs a key for its QR code.
        if str(value or '').strip() and fleet_key(value) is None:
            raise serializers.ValidationError(FLEET_NUMBER_CHARS)
        return value

    def validate(self, attrs):
        """A bus id must be one of the company's buses and free; a typed fleet
        number that names an existing bus links it. A number with no bus yet
        stays text (the bus is made when the first trip is created)."""
        company_id = self._company_id()
        if self.instance is None and not attrs.get('bus') and not str(attrs.get('bus_number', '')).strip():
            raise serializers.ValidationError({'bus_number': 'Enter the fleet number or pick a bus.'})
        bus = attrs.get('bus')
        if bus is None and 'bus' not in attrs and 'bus_number' in attrs:
            key = fleet_key(attrs['bus_number'])
            current = getattr(self.instance, 'bus', None)
            if current and current.fleet_key == key:
                return attrs  # same number as the linked bus: nothing to resolve
            bus = Bus.objects.filter(company_id=company_id, fleet_key=key).first() if key else None
            attrs['bus'] = bus
        elif bus is not None:
            attrs['bus_number'] = bus.bus_number  # the bus field only resolves this company's buses
        if bus is not None:
            other = Driver.objects.filter(bus=bus)
            if self.instance:
                other = other.exclude(pk=self.instance.pk)
            taken = other.first()
            if taken:
                field = 'bus' if 'bus' in self.initial_data else 'bus_number'
                raise serializers.ValidationError({
                    field: f'Fleet number {bus.bus_number} already belongs to {taken.name}. '
                           'Give each bus one conductor.',
                })
        return attrs
