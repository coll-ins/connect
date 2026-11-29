"""The platform admin's Paybill review: C2B payments nobody could book on their own."""
from django.db.models import Count
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from buses.models import Bus
from connect.ids import parse_id

from . import cash, pay
from .models import C2BReceipt, UssdPayment
from .throttles import PlatformReviewThrottle

PAGE = 50


def _admin_only(request):
    if request.user.is_superuser:
        return None
    return Response({'error': 'Only the platform admin can do this.'}, status=status.HTTP_403_FORBIDDEN)


def _row(r):
    return {
        'id': r.pk, 'trans_id': r.trans_id, 'amount': str(cash.money(r.amount)), 'bill_ref': r.bill_ref,
        'status': r.status, 'created_at': r.created_at, 'note': r.note, 'resolved_at': r.resolved_at,
        'bus': ({'id': r.bus_id, 'bus_number': r.bus.bus_number, 'company': r.bus.company.name}
                if r.bus_id else None),
        'remittance_status': r.remittance.status if r.remittance_id else None,
    }


class NoteSerializer(serializers.Serializer):
    note = serializers.CharField(min_length=3, max_length=200, trim_whitespace=True)


class AssignSerializer(serializers.Serializer):
    bus_id = serializers.IntegerField(min_value=1)
    note = serializers.CharField(max_length=200, required=False, allow_blank=True, default='', trim_whitespace=True)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@throttle_classes([PlatformReviewThrottle])
def c2b_list(request):
    denied = _admin_only(request)
    if denied:
        return denied
    wanted = request.query_params.get('status') or ''
    if wanted and wanted not in pay.REVIEW_C2B:
        return Response({'error': 'Unknown status.'}, status=status.HTTP_400_BAD_REQUEST)
    before = parse_id(request.query_params.get('before')) if request.query_params.get('before') else None
    rows = C2BReceipt.objects.filter(status__in=[wanted] if wanted else pay.REVIEW_C2B)
    if before:
        rows = rows.filter(pk__lt=before)
    page = list(rows.select_related('bus__company', 'remittance').order_by('-id')[:PAGE + 1])
    counts = dict(C2BReceipt.objects.filter(status__in=pay.REVIEW_C2B).values_list('status')
                  .annotate(n=Count('id')).order_by())
    return Response({'results': [_row(r) for r in page[:PAGE]],
                     'next_before': page[PAGE - 1].pk if len(page) > PAGE else None,
                     'counts': counts})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@throttle_classes([PlatformReviewThrottle])
def c2b_buses(request):
    """Find a bus by fleet number across companies, to assign a payment to."""
    denied = _admin_only(request)
    if denied:
        return denied
    q = (request.query_params.get('q') or '').strip()
    if not 2 <= len(q) <= 20:
        return Response({'error': 'Type 2 to 20 characters of the fleet number.'}, status=status.HTTP_400_BAD_REQUEST)
    buses = Bus.objects.filter(is_active=True, bus_number__icontains=q).select_related('company').order_by('bus_number', 'id')[:20]
    return Response({'results': [{'id': b.pk, 'bus_number': b.bus_number, 'company': b.company.name} for b in buses]})


def _act(request, receipt_id, run):
    denied = _admin_only(request)
    if denied:
        return denied
    try:
        receipt = run(receipt_id)
    except pay.ReviewError as exc:
        return Response({'error': exc.message}, status=exc.status)
    receipt = C2BReceipt.objects.select_related('bus__company', 'remittance').get(pk=receipt.pk)
    return Response(_row(receipt))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([PlatformReviewThrottle])
def c2b_assign(request, receipt_id):
    data = AssignSerializer(data=request.data)
    if not data.is_valid():
        return Response({'error': 'Pick a bus.', 'fields': data.errors}, status=status.HTTP_400_BAD_REQUEST)
    return _act(request, receipt_id, lambda pk: pay.assign_c2b(pk, data.validated_data['bus_id'], request.user,
                                                                data.validated_data['note']))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([PlatformReviewThrottle])
def c2b_resolve(request, receipt_id):
    data = NoteSerializer(data=request.data)
    if not data.is_valid():
        return Response({'error': 'Say why in a few words (3 to 200 characters).', 'fields': data.errors},
                        status=status.HTTP_400_BAD_REQUEST)
    return _act(request, receipt_id, lambda pk: pay.resolve_c2b(pk, request.user, data.validated_data['note']))


def _refund_row(u):
    return {
        'id': u.pk, 'amount': str(cash.money(u.amount)), 'seats': u.seats, 'status': u.status, 'receipt': u.receipt,
        'phone_end': u.phone[-3:], 'bus_number': u.bus.bus_number, 'company': u.company.name,
        'route': u.trip.route.name, 'departure_at': u.trip.departure_at, 'created_at': u.created_at,
        'reason': u.result_desc,
    }


@api_view(['GET'])
@permission_classes([IsAuthenticated])
@throttle_classes([PlatformReviewThrottle])
def ussd_refunds(request):
    """USSD fares that were paid for a seat we cannot give: the trip was cancelled, or the money came late."""
    denied = _admin_only(request)
    if denied:
        return denied
    rows = (UssdPayment.objects.filter(status__in=pay.REFUND_STATUSES)
            .select_related('bus', 'company', 'trip__route').order_by('-id')[:PAGE])
    return Response({'results': [_refund_row(u) for u in rows]})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@throttle_classes([PlatformReviewThrottle])
def ussd_refunded(request, payment_id):
    denied = _admin_only(request)
    if denied:
        return denied
    data = NoteSerializer(data=request.data)
    if not data.is_valid():
        return Response({'error': 'Say how it was sent back (3 to 200 characters).', 'fields': data.errors},
                        status=status.HTTP_400_BAD_REQUEST)
    try:
        row = pay.mark_refunded(payment_id, request.user, data.validated_data['note'])
    except pay.ReviewError as exc:
        return Response({'error': exc.message}, status=exc.status)
    return Response({'id': row.pk, 'status': row.status})
