"""Pay by fleet number: a passenger pays a seat from a USSD menu, and a conductor can remit by Paybill.

USSD: a payment is credited only when an STK Push Query says ResultCode 0. The STK callback only
triggers that query, and the cron backstop queries whatever is still pending, so a lost or forged
callback can neither credit nor lose a payment.
Paybill (C2B): a confirmation whose account is a fleet number becomes a cash remittance, confirmed
by itself only when the amount fits what the bus owes and the call came from a Safaricom address."""
import ipaddress
import logging
import re
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from bookings.services import seats_taken
from buses.models import Bus, fleet_key
from companies.models import PickupStage, Trip

from . import cash, daraja
from .models import LIVE, C2BReceipt, CashRemittance, RouteStopFare, StageQueueEntry, UssdPayment

log = logging.getLogger(__name__)

QUERY_AFTER = timedelta(minutes=2)     # ask Safaricom about a push this old
EXPIRE_AFTER = timedelta(minutes=10)   # give up on a push this old...
HARD_EXPIRE_AFTER = timedelta(hours=1)  # ...even when Safaricom could not be asked
MAX_SEATS = 9
STK_REF = re.compile(r'PF-(\d{1,9})')  # the account reference of our own STK pushes, never a fleet number
PHONE = re.compile(r'\+?(254[17]\d{8})')


class PayError(Exception):
    """A reason to show the passenger, as plain text."""


def ussd_on():
    return bool(settings.USSD_ENABLED and settings.DARAJA_ENABLED)


def ip_in(ip, networks):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in ipaddress.ip_network(n) for n in networks)


def paybill_info(account):
    """What a conductor needs to pay the float in by Paybill; nothing secret. None while Paybill is not in use."""
    if not (account and settings.DARAJA_ENABLED and settings.DARAJA_SHORTCODE
            and settings.DARAJA_TRANSACTION_TYPE == 'CustomerPayBillOnline'):
        return None
    return {'paybill': settings.DARAJA_SHORTCODE, 'account': account}


# ------------------------------------------------------------------ what a bus sells now

def current_trip(bus, now=None):
    """(trip, origin stage) the bus is working: today's boarding trip, else the trip of the line
    it waits in, else today's departed one. None when it has none."""
    now = now or timezone.now()
    start, end = cash.day_bounds(timezone.localtime(now).date())
    today = Trip.objects.filter(bus=bus, departure_at__gte=start, departure_at__lt=end).select_related('route')
    origin = None
    trip = today.filter(status='boarding').order_by('departure_at', 'id').first()
    if trip is None:
        entry = StageQueueEntry.objects.filter(bus=bus, state__in=LIVE).select_related('stage').first()
        if entry is not None:
            trip = (Trip.objects.filter(bus=bus, route_id=entry.stage.route_id, status__in=('scheduled', 'boarding'),
                                        departure_at__gte=now - timedelta(hours=2),
                                        departure_at__lte=now + timedelta(hours=2))
                    .select_related('route').order_by('departure_at', 'id').first())
            origin = entry.stage if trip else None
    if trip is None:
        trip = today.filter(status='departed').order_by('-departure_at', '-id').first()
    if trip is None:
        return None
    if origin is None:
        origin = (PickupStage.objects.filter(route_id=trip.route_id, is_active=True, stage_type='main')
                  .order_by('order', 'id').first())
    return (trip, origin) if origin is not None else None


def _whole(value):
    return Decimal(value).to_integral_value(rounding=ROUND_CEILING)


def fares_from(trip, origin):
    """[(stage, whole-shilling fare per seat)] for every stop after the origin: the stop-to-stop fare,
    else the route price. Pricing never varies from the cash fare the conductor counts at."""
    stops = list(PickupStage.objects.filter(route_id=trip.route_id, is_active=True, order__gt=origin.order)
                 .order_by('order', 'id'))
    table = dict(RouteStopFare.objects.filter(route_id=trip.route_id, from_stage=origin)
                 .values_list('to_stage_id', 'fare'))
    return [(s, _whole(table.get(s.pk, trip.route.price))) for s in stops]


def quote(fare_per_seat, seats):
    fee = _whole(settings.USSD_FEE_PER_SEAT) * seats
    fare = fare_per_seat * seats
    return {'fare': fare, 'fee': fee, 'amount': fare + fee}


def ussd_live_q(now=None, prefix=''):
    """A USSD payment that holds its seats: paid, or still pending inside the hour the cron gives
    Safaricom to answer. The same window as sweep(), so a pending row never holds a seat for good."""
    now = now or timezone.now()
    return (Q(**{f'{prefix}status': 'paid'})
            | Q(**{f'{prefix}status': 'pending', f'{prefix}created_at__gt': now - HARD_EXPIRE_AFTER}))


def seats_left(trip):
    """Seats still sellable: seats_taken already counts bookings, blocked seats and live USSD payments."""
    return max(trip.capacity - seats_taken(trip), 0)


# ------------------------------------------------------------------ USSD payment

def start_payment(bus, trip, origin, dest, fare_per_seat, seats, phone, session_id=''):
    """Create the payment and push the prompt. The same AT session never pushes twice."""
    if not 1 <= seats <= MAX_SEATS:
        raise PayError('Seats must be 1 to 9.')
    now = timezone.now()
    if session_id:
        same = UssdPayment.objects.filter(session_id=session_id).first()
        if same is not None:
            return same
    if UssdPayment.objects.filter(phone=phone, status='pending', created_at__gte=now - QUERY_AFTER).exists():
        raise PayError('You have a payment waiting. Check your phone and enter your PIN.')
    q = quote(fare_per_seat, seats)
    try:
        with transaction.atomic():
            # The trip row lock every booking path takes first: the last seat has one buyer.
            locked = Trip.objects.select_for_update(of=('self',)).get(pk=trip.pk)
            left = seats_left(locked)
            if seats > left:
                raise PayError(f'Only {left} seats are left on {bus.bus_number}.')
            row = UssdPayment.objects.create(
                company_id=bus.company_id, bus=bus, trip=trip, from_stage=origin, to_stage=dest, seats=seats,
                phone=phone, session_id=session_id, created_at=now, **q)
    except IntegrityError:
        return UssdPayment.objects.get(session_id=session_id)
    try:
        merchant, checkout = daraja.stk_push(phone, row.amount, f'PF-{row.pk}')
    except daraja.DarajaError:
        UssdPayment.objects.filter(pk=row.pk, status='pending').update(status='failed', result_desc='push not sent')
        raise PayError('Could not start the payment. Try again later.') from None
    UssdPayment.objects.filter(pk=row.pk, status='pending').update(
        checkout_request_id=checkout, merchant_request_id=merchant)
    row.checkout_request_id, row.merchant_request_id = checkout, merchant
    return row


def settle(payment_id, receipt=''):
    """Ask Safaricom how the push ended and record it. Returns the status, or 'unreachable' when
    Safaricom could not be asked. paid only ever comes from a query that answered ResultCode 0."""
    p = UssdPayment.objects.filter(pk=payment_id, status='pending', checkout_request_id__isnull=False).first()
    if p is None:
        return None
    now = timezone.now()
    try:
        code, desc = daraja.stk_query(p.checkout_request_id)
    except daraja.DarajaError:
        return 'unreachable'
    if code is None:   # still being processed
        UssdPayment.objects.filter(pk=p.pk, status='pending').update(last_queried_at=now)
        return 'pending'
    with transaction.atomic():
        row = UssdPayment.objects.select_for_update().get(pk=p.pk)
        if row.status != 'pending':
            return row.status
        row.result_code, row.result_desc, row.last_queried_at = code, desc, now
        row.status = 'paid' if code == 0 else 'failed'
        fields = ['result_code', 'result_desc', 'last_queried_at', 'status']
        if code == 0:
            row.paid_at = now
            fields.append('paid_at')
            if cash.MPESA_RE.fullmatch(receipt) and not UssdPayment.objects.filter(receipt=receipt).exists():
                row.receipt = receipt
                fields.append('receipt')
        row.save(update_fields=fields)
        return row.status


def _receipt_from(callback):
    items = ((callback.get('CallbackMetadata') or {}).get('Item')) or []
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get('Name') == 'MpesaReceiptNumber':
            return str(item.get('Value') or '')
    return ''


def on_stk_callback(body):
    """Safaricom says a push ended. Whatever it says, the answer comes from the query."""
    inner = body.get('Body') if isinstance(body, dict) else None
    callback = inner.get('stkCallback') if isinstance(inner, dict) else None
    checkout = callback.get('CheckoutRequestID') if isinstance(callback, dict) else None
    if not isinstance(checkout, str) or not checkout:
        log.warning('STK callback without a CheckoutRequestID')
        return None
    row = UssdPayment.objects.filter(checkout_request_id=checkout).first()
    if row is None:
        log.warning('STK callback for an unknown checkout id')
        return None
    if row.status != 'pending':
        return row.status   # a replay
    return settle(row.pk, _receipt_from(callback) if callback.get('ResultCode') == 0 else '')


def sweep(now=None):
    """Cron backstop: query pushes older than 2 minutes, expire the ones Safaricom has no answer
    for after 10. A push is not expired while Safaricom is unreachable, until an hour has passed."""
    now = now or timezone.now()
    queried = expired = 0
    for row in UssdPayment.objects.filter(status='pending', created_at__lte=now - QUERY_AFTER).order_by('id')[:200]:
        result = settle(row.pk) if row.checkout_request_id else 'pending'
        queried += row.checkout_request_id is not None
        age = now - row.created_at
        if result == 'unreachable' and age < HARD_EXPIRE_AFTER:
            continue
        if result in ('pending', 'unreachable') and age >= EXPIRE_AFTER:
            expired += UssdPayment.objects.filter(pk=row.pk, status='pending').update(
                status='expired', result_desc='no answer from M-Pesa')
    return queried, expired


# ------------------------------------------------------------------ Paybill (C2B)

def _money(value):
    try:
        amount = Decimal(str(value).strip()).quantize(cash.CENT)
    except (InvalidOperation, ValueError):
        return None
    return amount if Decimal(0) < amount < Decimal('100000000') else None


def _stk_payment_for(bill_ref, trans_id):
    """Is this Paybill payment one of our own STK pushes? By its PF-<id> reference, or by its receipt."""
    m = STK_REF.fullmatch(bill_ref)
    if m:
        return UssdPayment.objects.filter(pk=int(m.group(1))).exists()
    return UssdPayment.objects.filter(receipt=trans_id).exists() if trans_id else False


def _buses_for(bill_ref):
    key = fleet_key(bill_ref)
    return list(Bus.objects.filter(fleet_key=key, is_active=True).select_related('company')[:2]) if key else []


def validate_c2b(body):
    """True when the payment should be taken: one of our STK pushes, or an account that is exactly one bus."""
    ref = str(body.get('BillRefNumber') or '').strip()[:40]
    if _money(body.get('TransAmount')) is None:
        return False
    return _stk_payment_for(ref, '') or len(_buses_for(ref)) == 1


def on_c2b_confirmation(body, trusted_ip):
    """Store the payment, then book it. Returns the receipt, or None for a body with no usable TransID/amount."""
    trans_id = str(body.get('TransID') or '').strip().upper()
    amount = _money(body.get('TransAmount'))
    if not cash.MPESA_RE.fullmatch(trans_id) or amount is None:
        log.error('C2B confirmation without a usable TransID or amount')
        return None
    bill_ref = str(body.get('BillRefNumber') or '').strip()[:40]
    receipt, _ = C2BReceipt.objects.get_or_create(trans_id=trans_id, defaults={
        'amount': amount, 'bill_ref': bill_ref, 'raw': {k: v for k, v in body.items() if k != 'MSISDN'}})
    if receipt.status != 'new':
        return receipt   # the same TransID again
    if _stk_payment_for(bill_ref, trans_id):
        # Our own STK pushes are reported here too. They are USSD fares, not conductor remittances.
        C2BReceipt.objects.filter(pk=receipt.pk).update(status='stk')
        receipt.status = 'stk'
        return receipt
    buses = _buses_for(bill_ref)
    if len(buses) != 1:
        receipt.status = 'ambiguous' if buses else 'unmatched'
        receipt.save(update_fields=['status'])
        return receipt
    return _book_remittance(receipt, buses[0], trusted_ip)


def _book_remittance(receipt, bus, trusted_ip):
    with transaction.atomic():
        found = CashRemittance.objects.filter(company_id=bus.company_id, mpesa_ref=receipt.trans_id).first()
        if found is None:
            row = CashRemittance.objects.create(company_id=bus.company_id, bus=bus, amount=receipt.amount,
                                                mpesa_ref=receipt.trans_id)
        elif found.bus_id == bus.pk and found.amount == receipt.amount and found.status != 'rejected':
            row = found   # the conductor already claimed this code: the same payment, now proven
        else:
            receipt.bus, receipt.status = bus, 'conflict'
            receipt.save(update_fields=['bus', 'status'])
            return receipt
    if row.status == 'claimed' and trusted_ip:
        try:
            cash.decide(bus.company_id, row.pk, None, 'confirmed')
        except cash.CashError:
            pass   # more than the bus owes: the manager decides
        row.refresh_from_db()
    receipt.bus, receipt.remittance = bus, row
    receipt.status = 'confirmed' if row.status == 'confirmed' else 'claimed'
    receipt.save(update_fields=['bus', 'remittance', 'status'])
    return receipt


# ------------------------------------------------------------------ the platform admin's review

OPEN_C2B = ('new', 'unmatched', 'ambiguous', 'conflict')
REVIEW_C2B = OPEN_C2B + ('claimed',)
SETTLING = timedelta(minutes=2)   # a 'new' receipt this young is still being booked by its callback


class ReviewError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


def _open_receipt(receipt_id, now):
    """The receipt, locked, if a person may still deal with it. Call inside transaction.atomic()."""
    receipt = C2BReceipt.objects.select_for_update(of=('self',)).filter(pk=receipt_id).first()
    if receipt is None:
        raise ReviewError('Payment not found.', 404)
    if receipt.status not in OPEN_C2B:
        raise ReviewError(f'This payment is already {receipt.status}.', 409)
    if receipt.status == 'new' and receipt.created_at > now - SETTLING:
        raise ReviewError('This payment is still being processed. Try again in a minute.', 409)
    return receipt


def assign_c2b(receipt_id, bus_id, actor, note=''):
    """Book an unmatched Paybill payment to a company bus as a claimed remittance, under the same
    rules as a matched one: the bus's manager still confirms it, and a TransID already used for
    another payment stays a conflict. Returns the receipt."""
    now = timezone.now()
    with transaction.atomic():
        receipt = _open_receipt(receipt_id, now)
        bus = Bus.objects.filter(pk=bus_id, is_active=True).first()
        if bus is None:
            raise ReviewError('Bus not found.', 404)
        receipt = _book_remittance(receipt, bus, False)
        if receipt.status == 'conflict':
            raise ReviewError('That M-Pesa code is already booked for a different payment in this company.', 409)
        receipt.resolved_by, receipt.resolved_at, receipt.note = actor, now, note
        receipt.save(update_fields=['resolved_by', 'resolved_at', 'note'])
        log.info('C2B %s assigned to bus %s by user %s', receipt.trans_id, bus.pk, actor.pk)
        return receipt


def resolve_c2b(receipt_id, actor, note):
    """Close a Paybill payment that needs no booking (refunded by hand, paid by mistake...)."""
    now = timezone.now()
    with transaction.atomic():
        receipt = _open_receipt(receipt_id, now)
        receipt.status, receipt.resolved_by, receipt.resolved_at, receipt.note = 'resolved', actor, now, note
        receipt.save(update_fields=['status', 'resolved_by', 'resolved_at', 'note'])
        log.info('C2B %s resolved by user %s', receipt.trans_id, actor.pk)
        return receipt
