# Driver serializers placeholder
from rest_framework import serializers
from connect.validation import kenyan_mobile, person_name

from buses.models import Bus, fleet_key

from .models import Driver

class DriverSerializer(serializers.ModelSerializer):
    company_name = serializers.CharField(source='company.name', read_only=True)
    bus = serializers.PrimaryKeyRelatedField(queryset=Bus.objects.all(), required=False, allow_null=True)

    class Meta:
        model = Driver
        extra_kwargs = {'bus_number': {'required': False}}
        fields = [
            'id', 'name', 'phone_number', 'bus_number', 'bus', 'company', 'company_name',
            'is_available', 'latitude', 'longitude', 'location_updated_at',
        ]

    def validate_name(self, value):
        return person_name(value, "the driver's name")

    def validate_phone_number(self, value):
        return kenyan_mobile(value)

    def validate(self, attrs):
        """A bus id must be one of the company's buses and free; a typed fleet
        number that names an existing bus links it. A number with no bus yet
        stays text (the bus is made when the first trip is created)."""
        company_id = (attrs.get('company') or getattr(self.instance, 'company', None))
        company_id = getattr(company_id, 'pk', company_id)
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
            if bus.company_id != company_id:
                raise serializers.ValidationError({'bus': 'Pick one of your company\'s buses.'})
            attrs['bus_number'] = bus.bus_number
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
