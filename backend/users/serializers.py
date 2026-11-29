from django.contrib.auth.password_validation import validate_password

from rest_framework import serializers

from django.core.exceptions import ValidationError as DjangoValidationError

from connect.validation import kenyan_mobile, person_name, place

from .models import CustomUser
from .phone import canonical_phone, phone_variants


class _TypedFields:
    """Phone and location as people type them, checked the same everywhere."""

    def validate_phone_number(self, value):
        # Signup requires a phone (users/views.signup); staff may have none.
        # None, not '': the column is unique and allows many NULLs.
        return kenyan_mobile(value) if str(value or '').strip() else None

    def validate_location(self, value):
        return place(value, 'the usual location', required=False)




class UserSerializer(_TypedFields, serializers.ModelSerializer):
    # Always made from the phone: a chosen name could squat the admin or staff ones.
    username = serializers.CharField(read_only=True)
    name = serializers.CharField(
        required=False, allow_blank=True, write_only=True, max_length=150
    )

    class Meta:
        model = CustomUser
        fields = [
            'id',
            'username',
            'email',
            'phone_number',
            'location',
            'role',
            'company',
            'password',
            'name',
        ]
        extra_kwargs = {
            'password': {'write_only': True, 'min_length': 8, 'validators': [validate_password]},
            'email': {'required': False, 'allow_blank': True},
            'role': {'read_only': True},
            'company': {'read_only': True},
        }

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if self.instance is None:
            try:
                attrs['name'] = person_name(attrs.get('name'), 'your name', max_length=150)
            except DjangoValidationError as e:
                raise serializers.ValidationError({'name': e.messages[0]})
        return attrs

    def create(self, validated_data):
        phone = validated_data['phone_number']
        username = phone.replace('+', 'user_')

        base_username = username
        suffix = 1
        while CustomUser.objects.filter(username=username).exists():
            suffix += 1
            username = f'{base_username}_{suffix}'

        full_name = ' '.join(validated_data.pop('name', '').split())
        first_name, _, last_name = full_name.partition(' ')

        return CustomUser.objects.create_user(
            username=username,
            email=validated_data.get('email', ''),
            phone_number=phone,
            location=validated_data.get('location', ''),
            password=validated_data['password'],
            first_name=first_name,
            last_name=last_name,
        )


class CompanyStaffSerializer(_TypedFields, serializers.ModelSerializer):
    """
    Serializer for company-managed staff.

    Company and sensitive Django permission fields are controlled
    by the server and are never accepted from the client.
    """

    company_name = serializers.CharField(
        source='company.name',
        read_only=True
    )

    class Meta:
        model = CustomUser
        fields = [
            'id',
            'username',
            'email',
            'phone_number',
            'location',
            'role',
            'company',
            'company_name',
            'is_active',
        ]
        read_only_fields = [
            'id',
            'company',
            'company_name',
        ]
        # Made from the phone when left out (company_staff).
        extra_kwargs = {'username': {'required': False}}

    def validate_phone_number(self, value):
        # Same check as every other phone; blank is None (staff may have no phone).
        value = super().validate_phone_number(value)
        if value is None:
            return None
        # The model stores the canonical form, so a differently written copy of
        # an existing number would only fail later, as a database error.
        canonical = canonical_phone(value)
        taken = CustomUser.objects.filter(phone_number__in=phone_variants(canonical))
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError(
                'A user with this phone number already exists.')
        return canonical

    def validate_role(self, value):
        allowed_roles = {
            'company_manager',
            'company_auditor',
            'company_operator',
        }

        if value not in allowed_roles:
            raise serializers.ValidationError(
                'Staff role must be company_manager, '
                'company_auditor, or company_operator.'
            )

        return value
