import re
from datetime import timedelta

from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from buses.models import Bus, fleet_key
from companies.models import PickupStage, Trip
from connect.ids import parse_id

from . import qr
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
