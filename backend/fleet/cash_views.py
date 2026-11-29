"""Cash endpoints: the conductor's count, declaration and remittance; the manager's
confirmation and fleet desk; operator spot-checks; per-stop fares."""
from datetime import date
from decimal import Decimal

from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from buses.models import Bus, fleet_key
from companies.models import PickupStage, Route, Trip
from connect.ids import parse_id

from . import cash, pay
from .models import BusShift, CashRemittance, ShiftCashEntry
from .views import _can_view_route, _company_id, _not_found, _own_driver

DESK_FIRST, DESK_LAST = date(2000, 1, 1), date(2100, 12, 31)
MONEY = dict(max_digits=10, decimal_places=2)


def _plain(value):
    """Money as exact 2-place strings, never floats, in everything these endpoints send."""
    if isinstance(value, Decimal):
        return str(cash.money(value))
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _err(exc):
    return Response({'error': exc.message}, status=exc.status)


def _forbidden(text):
    return Response({'error': text}, status=status.HTTP_403_FORBIDDEN)


def _manager_company(request):
    """(company_id, None) for a manager or a superuser's chosen company, else (None, a 403/404 response)."""
    user = request.user
    if user.is_superuser:
        company_id = parse_id(request.query_params.get('company_id') or request.data.get('company_id'))
        return (company_id, None) if company_id else (None, _not_found())
    if user.role == 'company_manager' and user.company_id:
        return user.company_id, None
    return None, _forbidden('Only the company manager can do this.')


def _shift_json(shift, declaration):
    return {'id': shift.pk, 'opened_at': shift.opened_at, 'closed_at': shift.closed_at,
            'declared': declaration.amount if declaration else None}


def _entry_json(e):
    return {'id': e.pk, 'trip_id': e.trip_id, 'seats': e.seats, 'from_stage_id': e.from_stage_id,
            'to_stage_id': e.to_stage_id, 'fare': e.fare}


def _remit_json(r):
    return {'id': r.pk, 'amount': r.amount, 'mpesa_ref': r.mpesa_ref, 'status': r.status,
            'fleet_number': r.bus.bus_number, 'created_at': r.created_at, 'decided_at': r.decided_at}


# ------------------------------------------------------------------ conductor

def _conductor_view(driver):
    from .queue import enabled_settings

    now = timezone.now()
    start, end = cash.day_bounds(timezone.localdate(now))
    trips = list(Trip.objects.filter(bus_id=driver.bus_id, departure_at__gte=start, departure_at__lt=end)
                 .exclude(status='cancelled').select_related('route').order_by('departure_at', 'id')) \
        if driver.bus_id else []
    entries = ShiftCashEntry.objects.filter(trip__in=[t.pk for t in trips], superseded_by__isnull=True)
    shift = BusShift.objects.filter(driver_id=driver.pk).order_by('-opened_at', '-id').first()
    declaration = shift.declarations.filter(superseded_by__isnull=True).first() if shift else None
    fleet = enabled_settings(driver)
    blocked = cash.gate(fleet, driver.bus_id) if driver.bus_id else None
    stops = {}
    for s in PickupStage.objects.filter(route_id__in={t.route_id for t in trips}, is_active=True).order_by('order', 'id'):
        stops.setdefault(s.route_id, []).append({'id': s.pk, 'name': s.name})
    by_trip = {}
    for e in entries:
        by_trip.setdefault(e.trip_id, []).append(_entry_json(e))
    recent = CashRemittance.objects.filter(bus_id=driver.bus_id).select_related('bus').order_by('-created_at', '-id')[:5]
    return {
        'fleet_number': driver.bus.bus_number if driver.bus_id else None,
        'outstanding': cash.outstanding(driver.bus_id) if driver.bus_id else 0,
        'gate': {'on': bool(fleet and fleet.cash_gate_enabled), 'limit': fleet.cash_gate_limit if fleet else None,
                 'blocked': bool(blocked)},
        'shift': _shift_json(shift, declaration) if shift else None,
        'trips': [{'id': t.pk, 'route': t.route.name, 'departure_at': t.departure_at, 'status': t.status,
                   'countable': t.status in cash.COUNTABLE, 'stops': stops.get(t.route_id, []),
                   'counts': by_trip.get(t.pk, [])} for t in trips],
        'remittances': [_remit_json(r) for r in recent],
        'pay_reference': driver.bus.bus_number if driver.bus_id else None,
        'paybill': pay.paybill_info(driver.bus.bus_number if driver.bus_id else None),
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def my_cash(request):
    driver = _own_driver(request)
    return _not_found() if driver is None else Response(_plain(_conductor_view(driver)))


class CountSerializer(serializers.Serializer):
    trip_id = serializers.IntegerField(min_value=1)
    seats = serializers.IntegerField(min_value=0, max_value=60)
    from_stage_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    to_stage_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    corrects_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def shift_count(request):
    driver = _own_driver(request)
    if driver is None:
        return _not_found()
    body = CountSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    d = body.validated_data
    try:
        entry = cash.count_seats(driver, request.user, d['trip_id'], d['seats'], d['from_stage_id'],
                                 d['to_stage_id'], d['corrects_id'])
    except cash.CashError as exc:
        return _err(exc)
    return Response(_plain(_entry_json(entry)), status=status.HTTP_201_CREATED)


class DeclareSerializer(serializers.Serializer):
    amount = serializers.DecimalField(min_value=0, **MONEY)
    shift_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    correct = serializers.BooleanField(required=False, default=False)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def shift_close(request):
    driver = _own_driver(request)
    if driver is None:
        return _not_found()
    body = DeclareSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    d = body.validated_data
    try:
        shift, row = cash.declare(driver, request.user, d['amount'], d['shift_id'], d['correct'])
    except cash.CashError as exc:
        return _err(exc)
    return Response(_plain(_shift_json(shift, row)))


class MpesaRef(serializers.CharField):
    """Upper-cased and trimmed, then exactly ten capital letters and digits."""

    def to_internal_value(self, data):
        value = super().to_internal_value(data).strip().upper()
        if not cash.MPESA_RE.fullmatch(value):
            raise serializers.ValidationError('Enter the 10-character M-Pesa code, letters and digits only.')
        return value


class RemitSerializer(serializers.Serializer):
    amount = serializers.DecimalField(min_value=cash.CENT, **MONEY)
    mpesa_ref = MpesaRef(max_length=40)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def remit(request):
    driver = _own_driver(request)
    if driver is None:
        return _not_found()
    body = RemitSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    try:
        row, created = cash.remit(driver, request.user, body.validated_data['amount'], body.validated_data['mpesa_ref'])
    except cash.CashError as exc:
        return _err(exc)
    row.bus = driver.bus
    return Response(_plain(_remit_json(row)), status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


# ------------------------------------------------------------------ manager: money in

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def remittances(request):
    user = request.user
    company_id = _company_id(request)
    if company_id is None or not (user.is_superuser or user.role in ('company_manager', 'company_auditor')):
        return _forbidden('Only the manager and auditor can see remittances.')
    rows = (CashRemittance.objects.filter(company_id=company_id, status='claimed')
            .select_related('bus').order_by('created_at', 'id')[:100])
    return Response(_plain({'remittances': [_remit_json(r) for r in rows]}))


def _decide(request, remittance_id, outcome):
    company_id, refusal = _manager_company(request)
    if refusal:
        return refusal
    try:
        row = cash.decide(company_id, remittance_id, request.user, outcome)
    except cash.CashError as exc:
        return _err(exc)
    return Response(_plain(_remit_json(row)))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def remittance_confirm(request, remittance_id):
    return _decide(request, remittance_id, 'confirmed')


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def remittance_reject(request, remittance_id):
    return _decide(request, remittance_id, 'rejected')


def _bus_by_fleet(company_id, fleet):
    key = fleet_key(fleet) if isinstance(fleet, str) else None
    return Bus.objects.filter(company_id=company_id, fleet_key=key).first() if key else None


class MarkReceivedSerializer(serializers.Serializer):
    fleet_number = serializers.CharField(max_length=20)
    amount = serializers.DecimalField(min_value=cash.CENT, **MONEY)
    mpesa_ref = MpesaRef(max_length=40, required=False, allow_blank=True, default='')
    idempotency_key = serializers.UUIDField(required=False, default=None)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def mark_received(request):
    company_id, refusal = _manager_company(request)
    if refusal:
        return refusal
    body = MarkReceivedSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    d = body.validated_data
    bus = _bus_by_fleet(company_id, d['fleet_number'])
    if bus is None:
        return _not_found()
    try:
        row, created = cash.mark_received(bus, request.user, d['amount'], d['mpesa_ref'], d['idempotency_key'])
    except cash.CashError as exc:
        return _err(exc)
    row.bus = bus
    return Response(_plain(_remit_json(row)), status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


# ------------------------------------------------------------------ operator spot-check

class SpotCheckSerializer(serializers.Serializer):
    trip_id = serializers.IntegerField(min_value=1)
    counted = serializers.IntegerField(min_value=1, max_value=60)
    note = serializers.CharField(max_length=200, required=False, allow_blank=True, default='', trim_whitespace=True)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def spot_check(request):
    user = request.user
    if not (user.is_superuser or user.role in ('company_manager', 'company_operator')):
        return _forbidden('Only operators and managers can spot-check a count.')
    body = SpotCheckSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    d = body.validated_data
    trip = Trip.objects.select_related('route').filter(pk=d['trip_id']).first()
    if trip is None or not _can_view_route(user, trip.route.company_id, trip.route_id):
        return _not_found()
    try:
        row = cash.record_spot_check(trip, user, d['counted'], d['note'])
    except cash.CashError as exc:
        return _err(exc)
    return Response({'trip_id': trip.pk, 'counted': row.counted, 'conductor_count': row.system_expected,
                     'note': row.note}, status=status.HTTP_201_CREATED)


# ------------------------------------------------------------------ the desk

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def fleet_desk(request):
    user = request.user
    if not (user.is_superuser or user.role in ('company_manager', 'company_auditor')):
        return _forbidden('Only the manager and auditor can open the fleet desk.')
    company_id = _company_id(request)
    if company_id is None:
        return _not_found()
    raw = request.query_params.get('date')
    try:
        day = date.fromisoformat(raw) if raw else timezone.localdate()
    except ValueError:
        return Response({'error': 'date must look like 2026-11-30.'}, status=status.HTTP_400_BAD_REQUEST)
    if not DESK_FIRST <= day <= DESK_LAST:
        return Response({'error': 'date must be between 2000 and 2100.'}, status=status.HTTP_400_BAD_REQUEST)
    fleet = request.query_params.get('fleet', '')
    bus = _bus_by_fleet(company_id, fleet) if len(fleet) <= 20 else None
    if bus is None:
        return Response({'error': 'No bus with that fleet number.'}, status=status.HTTP_404_NOT_FOUND)
    return Response(_plain(cash.desk(bus, day)))


# ------------------------------------------------------------------ per-stop fares

class FareSerializer(serializers.Serializer):
    from_stage = serializers.IntegerField(min_value=1)
    to_stage = serializers.IntegerField(min_value=1)
    fare = serializers.DecimalField(min_value=cash.CENT, **MONEY)


MAX_FARES = 400


def _fares_json(route):
    stages = list(route.pickup_stages.filter(is_active=True).order_by('order', 'id'))
    return {
        'route_id': route.pk, 'online_price': route.price,
        'note': 'Stop fares price cash seats only. Online prices stay the route price.',
        'stages': [{'id': s.pk, 'name': s.name} for s in stages],
        'fares': [{'from_stage': f.from_stage_id, 'to_stage': f.to_stage_id, 'fare': f.fare}
                  for f in route.stop_fares.order_by('from_stage__order', 'to_stage__order', 'id')],
    }


@api_view(['GET', 'PUT'])
@permission_classes([IsAuthenticated])
def route_fares(request, route_id):
    route = Route.objects.filter(pk=route_id).first()
    if route is None or not _can_view_route(request.user, route.company_id, route.id):
        return _not_found()
    if request.method == 'GET':
        return Response(_plain(_fares_json(route)))
    if not (request.user.is_superuser or request.user.role == 'company_manager'):
        return _forbidden('Only the company manager can change fares.')
    items = request.data.get('fares') if isinstance(request.data, dict) else None
    if not isinstance(items, list) or len(items) > MAX_FARES:
        return Response({'fares': f'Send a list of at most {MAX_FARES} fares.'}, status=status.HTTP_400_BAD_REQUEST)
    body = FareSerializer(data=items, many=True)
    body.is_valid(raise_exception=True)
    order = dict(route.pickup_stages.filter(is_active=True).values_list('pk', 'order'))
    pairs = set()
    for f in body.validated_data:
        a, b = f['from_stage'], f['to_stage']
        if a not in order or b not in order:
            return Response({'fares': 'Every stop must be an active stop on this route.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if order[a] >= order[b]:
            return Response({'fares': 'A fare goes from an earlier stop to a later one.'},
                            status=status.HTTP_400_BAD_REQUEST)
        if (a, b) in pairs:
            return Response({'fares': 'Each stop pair can only have one fare.'}, status=status.HTTP_400_BAD_REQUEST)
        pairs.add((a, b))
    cash.set_route_fares(route, request.user, [(f['from_stage'], f['to_stage'], f['fare'])
                                               for f in body.validated_data])
    return Response(_plain(_fares_json(route)))
