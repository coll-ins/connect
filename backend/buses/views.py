from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone

from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from bookings.seats import occupied_numbers
from bookings.services import seats_taken
from companies.models import Company, Trip
from connect.ids import parse_id
from users.permissions import can_manage_company

from .models import Bus, fleet_key
from .serializers import FLEET_NUMBER_TAKEN, BusSerializer


def _clash(company_id, data, exclude_pk=None):
    """400 body for a save that lost a race to another bus: the unique fleet
    number or plate was taken after validation passed."""
    key = fleet_key(data.get('bus_number'))
    if key and Bus.objects.filter(company_id=company_id, fleet_key=key).exclude(pk=exclude_pk).exists():
        return Response({'bus_number': [FLEET_NUMBER_TAKEN]}, status=status.HTTP_400_BAD_REQUEST)
    return Response({'registration_number': ['A bus with this number plate already exists.']},
                    status=status.HTTP_400_BAD_REQUEST)


COMPANY_STAFF_ROLES = {
    'company_manager',
    'company_auditor',
    'company_operator',
}


def _can_view_company_buses(user):
    """
    Company staff can view buses belonging to their company.
    Superusers can view all buses.
    """
    if not user or not user.is_authenticated:
        return False

    if user.is_superuser:
        return True

    return (
        user.role in COMPANY_STAFF_ROLES
        and user.company_id is not None
    )


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def bus_list(request):
    """
    List or create buses.

    GET:
        Company staff can view buses belonging to their company.
        Superusers can view buses across all companies.

    POST:
        Only Company Managers and superusers can create buses.
    """
    user = request.user

    if request.method == 'GET':
        if not _can_view_company_buses(user):
            return Response(
                {'error': 'You are not authorized to view buses.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        queryset = Bus.objects.select_related('company')

        requested_company_id = request.query_params.get('company_id')
        if requested_company_id and parse_id(requested_company_id) is None:
            return Response(
                {'error': 'company_id must be a valid id.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if user.is_superuser:
            if requested_company_id:
                queryset = queryset.filter(
                    company_id=requested_company_id
                )
        else:
            if requested_company_id and str(
                requested_company_id
            ) != str(user.company_id):
                return Response(
                    {
                        'error':
                        'You cannot access buses from another company.'
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

            queryset = queryset.filter(
                company_id=user.company_id
            )

        queryset = queryset.order_by('company_id', 'bus_number')

        return Response(
            BusSerializer(queryset, many=True).data,
            status=status.HTTP_200_OK,
        )

    requested_company_id = request.data.get('company')

    if user.is_superuser:
        if not requested_company_id:
            return Response(
                {'error': 'company is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        company_id = parse_id(requested_company_id)
        if company_id is None:
            return Response(
                {'error': 'company must be a valid id.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

    else:
        if not can_manage_company(user):
            return Response(
                {
                    'error':
                    'Only a Company Manager can add buses.'
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        company_id = user.company_id

        if requested_company_id and str(
            requested_company_id
        ) != str(company_id):
            return Response(
                {
                    'error':
                    'You cannot create buses for another company.'
                },
                status=status.HTTP_403_FORBIDDEN,
            )

    company = get_object_or_404(
        Company,
        id=company_id,
    )

    serializer = BusSerializer(data=request.data, context={'company_id': company.id})

    if not serializer.is_valid():
        return Response(
            serializer.errors,
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        with transaction.atomic():
            bus = serializer.save(company=company)
    except IntegrityError:
        return _clash(company.id, serializer.validated_data)

    return Response(
        BusSerializer(bus).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(['GET', 'PATCH', 'PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def bus_detail(request, bus_id):
    """
    Retrieve, update or delete one bus.

    Company Managers can modify buses belonging to their company.
    Auditors and Operators are read-only.
    Superusers can modify any bus.
    """
    bus = get_object_or_404(
        Bus.objects.select_related('company'),
        id=bus_id,
    )

    user = request.user

    if not user.is_superuser:
        if user.role not in COMPANY_STAFF_ROLES:
            return Response(
                {'error': 'You are not authorized to access buses.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if user.company_id is None:
            return Response(
                {'error': 'Company assignment required.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        if bus.company_id != user.company_id:
            return Response(
                {
                    'error':
                    'You cannot access buses from another company.'
                },
                status=status.HTTP_403_FORBIDDEN,
            )

    if request.method == 'GET':
        return Response(
            BusSerializer(bus).data,
            status=status.HTTP_200_OK,
        )

    if not can_manage_company(user, bus.company):
        return Response(
            {
                'error':
                'Only a Company Manager can modify buses.'
            },
            status=status.HTTP_403_FORBIDDEN,
        )

    if request.method == 'DELETE':
        if bus.trips.exists() or bus.trip_schedules.exists():
            return Response(
                {'error': 'This bus has trips. Mark it inactive instead of removing it.'},
                status=status.HTTP_409_CONFLICT,
            )
        bus.delete()

        return Response(
            {'message': 'Bus removed successfully.'},
            status=status.HTTP_200_OK,
        )

    serializer = BusSerializer(
        bus,
        data=request.data,
        partial=request.method == 'PATCH',
    )

    if not serializer.is_valid():
        return Response(
            serializer.errors,
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        locked = Bus.objects.select_for_update().get(pk=bus.pk)
        new_capacity = serializer.validated_data.get('capacity', locked.capacity)
        upcoming = list(
            Trip.objects.select_for_update()
            .filter(bus=locked, status__in=('scheduled', 'boarding'))
        )
        if new_capacity != locked.capacity:
            for trip in upcoming:
                used = max(seats_taken(trip), max(occupied_numbers(trip), default=0))
                if used > new_capacity:
                    return Response(
                        {
                            'error': (
                                f'The trip at {timezone.localtime(trip.departure_at):%d %b %H:%M} '
                                f'already has {used} seats booked on this bus. Move it to '
                                'another bus first.'
                            ),
                        },
                        status=status.HTTP_409_CONFLICT,
                    )
        serializer.instance = locked
        try:
            with transaction.atomic():
                bus = serializer.save()
        except IntegrityError:
            return _clash(locked.company_id, serializer.validated_data, exclude_pk=locked.pk)
        # Seats on its open trips and schedules follow the bus.
        for trip in upcoming:
            trip.save(update_fields=['capacity'])
        for sch in bus.trip_schedules.all():
            sch.save(update_fields=['capacity'])

    return Response(
        BusSerializer(bus).data,
        status=status.HTTP_200_OK,
    )
