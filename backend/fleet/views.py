import re
from datetime import timedelta

from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from django.db import transaction
from rest_framework import serializers

from buses.models import Bus, fleet_key
from companies.models import PickupStage, Route, Trip
from connect.ids import parse_id
from drivers.models import Driver
from users.identity import drivers_for_user
from users.permissions import COMPANY_ROLES
from users.route_scope import can_handle_route

from . import qr
from . import queue
from .models import CompanyFleetSettings, RouteTimeBand
from .throttles import FleetPublicThrottle

LIVE = ('scheduled', 'boarding')


def _staff_company_id(request):
    """Company whose codes this user may see: a manager's or auditor's own,
    or a superuser's chosen one. None = not allowed (callers answer 404/403)."""
    user = request.user
    if user.is_superuser:
        return parse_id(request.query_params.get('company_id'))
    if user.role in ('company_manager', 'company_auditor'):
        return user.company_id
    return None


def _svg(payload):
    resp = HttpResponse(qr.svg(payload), content_type='image/svg+xml')
    resp['Cache-Control'] = 'private, max-age=300'
    return resp


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def bus_qr(request, bus_id):
    bus = Bus.objects.filter(pk=bus_id).first()
    company_id = _staff_company_id(request)
    if bus is None or company_id is None or bus.company_id != company_id:
        return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
    if not bus.fleet_key:
        return Response({'detail': 'This fleet number has no QR code yet. Edit the bus and save its fleet number again.'},
                        status=status.HTTP_409_CONFLICT)
    return _svg(qr.bus_url(bus))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def stage_qr(request, stage_id):
    stage = PickupStage.objects.select_related('route').filter(pk=stage_id).first()
    company_id = _staff_company_id(request)
    if stage is None or company_id is None or stage.route.company_id != company_id:
        return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
    return _svg(qr.stage_url(stage))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def qr_sheet(request):
    """Every bus and main stage code of the company, as inline SVG for printing."""
    company_id = _staff_company_id(request)
    if company_id is None:
        return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
    buses = Bus.objects.filter(company_id=company_id, is_active=True, fleet_key__isnull=False)
    stages = PickupStage.objects.filter(
        route__company_id=company_id, is_active=True, stage_type='main',
    ).select_related('route').order_by('route__name', 'order', 'id')
    return Response({
        'buses': [{'id': b.id, 'fleet_number': b.bus_number, 'url': qr.bus_url(b), 'svg': qr.svg(qr.bus_url(b))}
                  for b in buses.order_by('bus_number')],
        'stages': [{'id': s.id, 'name': s.name, 'route': s.route.name, 'url': qr.stage_url(s),
                    'svg': qr.svg(qr.stage_url(s))} for s in stages],
    })


def _upcoming(trips):
    # Only fields a passenger at the stage may see: no driver, phone or plate.
    return trips.filter(status__in=LIVE, departure_at__gte=timezone.now() - timedelta(minutes=30))


@api_view(['GET'])
@permission_classes([AllowAny])
@throttle_classes([FleetPublicThrottle])
def public_bus(request, company_id, fleet):
    key = fleet_key(fleet) if re.fullmatch(r'[A-Za-z0-9]{1,20}', fleet) else None
    bus = (Bus.objects.select_related('company')
           .filter(company_id=company_id, fleet_key=key, is_active=True).first()) if key else None
    if bus is None:
        return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
    trips = _upcoming(Trip.objects.filter(bus=bus)).select_related('route').order_by('departure_at')[:5]
    return Response({
        'company': {'id': bus.company_id, 'name': bus.company.name},
        'bus': {'fleet_number': bus.bus_number, 'vehicle': bus.get_vehicle_type_display(), 'seats': bus.capacity},
        'trips': [{'id': t.id, 'route': t.route.name, 'from': t.route.start_point, 'to': t.route.end_point,
                   'departure_at': t.departure_at, 'price': str(t.route.price), 'status': t.status}
                  for t in trips],
    })


@api_view(['GET'])
@permission_classes([AllowAny])
@throttle_classes([FleetPublicThrottle])
def public_stage(request, company_id, stage_id):
    stage = (PickupStage.objects.select_related('route__company')
             .filter(pk=stage_id, route__company_id=company_id, is_active=True).first())
    if stage is None:
        return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)
    route = stage.route
    trips = (_upcoming(Trip.objects.filter(route=route, bus__isnull=False))
             .select_related('bus').order_by('departure_at')[:3])
    return Response({
        'company': {'id': route.company_id, 'name': route.company.name},
        'stage': {'id': stage.id, 'name': stage.name, 'route': route.name,
                  'from': route.start_point, 'to': route.end_point},
        'next_buses': [{'trip_id': t.id, 'fleet_number': t.bus.bus_number, 'departure_at': t.departure_at,
                        'status': t.status} for t in trips],
    })


# ------------------------------------------------------------------ stage queue

def _not_found():
    return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)


def _err(exc):
    return Response({'error': exc.message}, status=exc.status)


def _company_id(request):
    """The company a staff user works for, or a superuser's ?company_id."""
    user = request.user
    if user.is_superuser:
        return parse_id(request.query_params.get('company_id'))
    if user.role in COMPANY_ROLES:
        return user.company_id
    return None


def _can_view_route(user, company_id, route_id):
    if user.is_superuser:
        return True
    return (user.role in COMPANY_ROLES and user.company_id == company_id
            and can_handle_route(user, route_id))


def _can_override(user, company_id, route_id):
    return _can_view_route(user, company_id, route_id) and (
        user.is_superuser or user.role in ('company_manager', 'company_operator'))


def _main_stage(stage_id):
    return (PickupStage.objects.select_related('route')
            .filter(pk=stage_id, stage_type='main', is_active=True).first())


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def queue_stages(request):
    """Main stages this staff user can watch, with how many buses are in line."""
    from django.db.models import Count, Q
    from .models import LIVE

    company_id = _company_id(request)
    if company_id is None:
        return _not_found()
    stages = (PickupStage.objects.filter(route__company_id=company_id, stage_type='main', is_active=True)
              .select_related('route').annotate(in_line=Count('queue_entries', filter=Q(queue_entries__state__in=LIVE)))
              .order_by('route__name', 'order', 'id'))
    user = request.user
    return Response({
        'queue_enabled': queue.company_settings(company_id) is not None,
        'can_override': user.is_superuser or user.role in ('company_manager', 'company_operator'),
        'stages': [{'id': s.id, 'name': s.name, 'route': s.route.name, 'route_id': s.route_id, 'in_line': s.in_line}
                   for s in stages if _can_view_route(user, company_id, s.route_id)],
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def stage_board(request, stage_id):
    stage = _main_stage(stage_id)
    if stage is None or not _can_view_route(request.user, stage.route.company_id, stage.route_id):
        return _not_found()
    can_write = _can_override(request.user, stage.route.company_id, stage.route_id)
    return Response(queue.board(stage, queue.company_settings(stage.route.company_id), advance_first=can_write))


class OverrideSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=['move', 'remove', 'admit'])
    reason = serializers.CharField(min_length=3, max_length=200, trim_whitespace=True)
    entry_id = serializers.IntegerField(required=False, min_value=1)
    bus_id = serializers.IntegerField(required=False, min_value=1)
    position = serializers.IntegerField(required=False, min_value=1, max_value=60)

    def validate(self, data):
        if data['action'] == 'admit' and 'bus_id' not in data:
            raise serializers.ValidationError({'bus_id': 'Choose the bus to admit.'})
        if data['action'] != 'admit' and 'entry_id' not in data:
            raise serializers.ValidationError({'entry_id': 'Choose the bus in the queue.'})
        if data['action'] == 'move' and 'position' not in data:
            raise serializers.ValidationError({'position': 'Choose the new place.'})
        return data


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def stage_override(request, stage_id):
    stage = _main_stage(stage_id)
    company_id = stage.route.company_id if stage else None
    if stage is None or not _can_view_route(request.user, company_id, stage.route_id):
        return _not_found()
    if not _can_override(request.user, company_id, stage.route_id):
        return Response({'error': 'Only operators and managers can change the queue.'},
                        status=status.HTTP_403_FORBIDDEN)
    settings = queue.company_settings(company_id)
    if settings is None:
        return Response({'error': 'The stage queue is off for this company.'}, status=status.HTTP_409_CONFLICT)
    body = OverrideSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    data = body.validated_data
    try:
        queue.override(settings, stage, request.user, data['action'], data['reason'],
                       entry_id=data.get('entry_id'), bus_id=data.get('bus_id'), position=data.get('position'))
    except queue.QueueError as exc:
        return _err(exc)
    return Response(queue.board(stage, settings))


def _own_driver(request):
    if request.user.role != 'driver':
        return None
    return (Driver.objects.select_related('company', 'company__fleet_settings', 'bus')
            .filter(pk__in=drivers_for_user(request.user).values('pk')).first())


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def my_queue(request):
    driver = _own_driver(request)
    if driver is None:
        return _not_found()
    return Response(queue.conductor_status(queue.enabled_settings(driver), driver))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def my_queue_action(request, action):
    driver = _own_driver(request)
    if driver is None:
        return _not_found()
    settings = queue.enabled_settings(driver)
    if settings is None:
        return Response({'error': 'The stage queue is off for this company.'}, status=status.HTTP_409_CONFLICT)
    try:
        if action == 'reserve':
            stage = _main_stage(parse_id(request.data.get('stage_id')))
            if stage is None or stage.route.company_id != driver.company_id:
                return _not_found()
            queue.reserve(settings, driver, stage, request.user)
        elif action == 'leave':
            queue.leave(settings, driver, request.user)
        else:
            queue.ack(settings, driver, request.user)
    except queue.QueueError as exc:
        return _err(exc)
    return Response(queue.conductor_status(settings, driver))


class FleetSettingsSerializer(serializers.ModelSerializer):
    reserve_km = serializers.IntegerField(min_value=1, max_value=10, required=False)
    reserve_hold_minutes = serializers.IntegerField(min_value=5, max_value=60, required=False)
    grace_min_minutes = serializers.IntegerField(min_value=1, max_value=15, required=False)
    grace_max_minutes = serializers.IntegerField(min_value=1, max_value=30, required=False)
    cash_gate_limit = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=0, required=False)

    class Meta:
        model = CompanyFleetSettings
        fields = ['queue_enabled', 'cash_gate_enabled', 'cash_gate_limit', 'reserve_km', 'reserve_hold_minutes',
                  'grace_min_minutes', 'grace_max_minutes']

    def validate(self, data):
        low = data.get('grace_min_minutes', getattr(self.instance, 'grace_min_minutes', 3))
        high = data.get('grace_max_minutes', getattr(self.instance, 'grace_max_minutes', 15))
        if low > high:
            raise serializers.ValidationError({'grace_max_minutes': 'The longest grace must not be shorter than the shortest.'})
        return data


@api_view(['GET', 'PUT'])
@permission_classes([IsAuthenticated])
def fleet_settings(request):
    from companies.models import Company

    company_id = _company_id(request)
    if company_id is None or not Company.objects.filter(pk=company_id).exists():
        return _not_found()
    current = CompanyFleetSettings.objects.filter(company_id=company_id).first()
    if request.method == 'GET':
        return Response(FleetSettingsSerializer(current or CompanyFleetSettings()).data)
    if not (request.user.is_superuser or request.user.role == 'company_manager'):
        return Response({'error': 'Only the company manager can change fleet settings.'},
                        status=status.HTTP_403_FORBIDDEN)
    body = FleetSettingsSerializer(current, data=request.data, partial=True)
    body.is_valid(raise_exception=True)
    was_on = bool(current and current.queue_enabled)
    saved = body.save(company_id=company_id)
    if was_on and not saved.queue_enabled:
        queue.clear(saved)
    return Response(body.data)


class TimeBandSerializer(serializers.ModelSerializer):
    days = serializers.IntegerField(min_value=1, max_value=127)
    target_gap_min = serializers.IntegerField(min_value=1, max_value=180)
    min_load_pct = serializers.IntegerField(min_value=0, max_value=100)
    max_wait_min = serializers.IntegerField(min_value=1, max_value=240)

    class Meta:
        model = RouteTimeBand
        fields = ['id', 'days', 'start', 'end', 'target_gap_min', 'min_load_pct', 'max_wait_min']
        read_only_fields = ['id']

    def validate(self, data):
        if data['start'] >= data['end']:
            raise serializers.ValidationError({'end': 'The band must end after it starts.'})
        return data


MAX_BANDS = 24


@api_view(['GET', 'PUT'])
@permission_classes([IsAuthenticated])
def route_time_bands(request, route_id):
    route = Route.objects.filter(pk=route_id).first()
    if route is None or not _can_view_route(request.user, route.company_id, route.id):
        return _not_found()
    if request.method == 'GET':
        return Response({'route_id': route.id, 'bands': TimeBandSerializer(route.time_bands.all(), many=True).data})
    if not (request.user.is_superuser or request.user.role == 'company_manager'):
        return Response({'error': 'Only the company manager can change time bands.'},
                        status=status.HTTP_403_FORBIDDEN)
    bands = request.data.get('bands') if isinstance(request.data, dict) else None
    if not isinstance(bands, list) or len(bands) > MAX_BANDS:
        return Response({'bands': f'Send a list of at most {MAX_BANDS} bands.'}, status=status.HTTP_400_BAD_REQUEST)
    body = TimeBandSerializer(data=bands, many=True)
    body.is_valid(raise_exception=True)
    with transaction.atomic():
        route.time_bands.all().delete()
        RouteTimeBand.objects.bulk_create(RouteTimeBand(route=route, **item) for item in body.validated_data)
    return Response({'route_id': route.id, 'bands': TimeBandSerializer(route.time_bands.all(), many=True).data})
