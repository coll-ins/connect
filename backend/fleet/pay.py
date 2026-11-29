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
from django.core.cache import cache
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q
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
PHONE_PER_HOUR = 3                      # STK prompts one phone may be sent per hour, whatever the session
STK_REF = re.compile(r'PF-(\d{1,9})')  # the account reference of our own STK pushes, never a fleet number
PHONE = re.compile(r'\+?(254[17][0-9]{8})')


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


def quote(fare_per_seat, seats, fee_per_seat=None):
    fee = _whole(settings.USSD_FEE_PER_SEAT if fee_per_seat is None else fee_per_seat) * seats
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

def start_payment(bus, trip, origin, dest, fare_per_seat, seats, phone, session_id='', fee_per_seat=None):
    """Create the payment and push the prompt. The same AT session never pushes twice, and the seat
    check, the per-phone limits and the insert happen under the trip row lock every booking takes."""
    if not 1 <= seats <= MAX_SEATS:
        raise PayError('Seats must be 1 to 9.')
    now = timezone.now()
    q = quote(fare_per_seat, seats, fee_per_seat)
    # The trip lock serialises one trip; this serialises one phone across trips, so two
    # sessions on different buses cannot both slip past the per-phone limits.
    phone_lock = f'ussd-phone:{phone}'
    if not cache.add(phone_lock, 1, timeout=30):
        raise PayError('You have a payment waiting. Check your phone and enter your PIN.')
    try:
        return _start_payment_locked(bus, trip, origin, dest, seats, phone, session_id, now, q)
    finally:
        cache.delete(phone_lock)


def _start_payment_locked(bus, trip, origin, dest, seats, phone, session_id, now, q):
    try:
        with transaction.atomic():
            locked = Trip.objects.select_for_update(of=('self',)).get(pk=trip.pk)
            if session_id:
                same = UssdPayment.objects.filter(session_id=session_id).first()
                if same is not None:
                    return same
            mine = UssdPayment.objects.filter(phone=phone)
            if mine.filter(status='pending', created_at__gte=now - QUERY_AFTER).exists():
                raise PayError('You have a payment waiting. Check your phone and enter your PIN.')
            if mine.filter(created_at__gte=now - timedelta(hours=1)).count() >= PHONE_PER_HOUR:
                raise PayError('Too many payment requests for this number. Try again in an hour.')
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
        if code == 0 and Trip.objects.filter(pk=row.trip_id, status='cancelled').exists():
            row.status = 'refund_due'   # paid after the company cancelled the trip
        fields = ['result_code', 'result_desc', 'last_queried_at', 'status']
        if code == 0:
            row.paid_at = now
            fields.append('paid_at')
            if cash.MPESA_RE.fullmatch(receipt) and not UssdPayment.objects.filter(receipt=receipt).exists():
                row.receipt = receipt
                fields.append('receipt')
        row.save(update_fields=fields)
        if row.status == 'refund_due':
            _alert_refund(row)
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
    """Cron backstop: query pushes older than 2 minutes. A push is given up on only when Safaricom has
    answered with a failure code (settle), or after an hour with no answer at all. "Still processing",
    HTTP errors and silence are not answers, so a payment that may be paid is never expired early. A push
    that was never sent (no checkout id) is given up on after 10 minutes."""
    now = now or timezone.now()
    queried = expired = 0
    for row in UssdPayment.objects.filter(status='pending', created_at__lte=now - QUERY_AFTER).order_by('id')[:200]:
        result = settle(row.pk) if row.checkout_request_id else 'pending'
        queried += row.checkout_request_id is not None
        age = now - row.created_at
        limit = HARD_EXPIRE_AFTER if row.checkout_request_id else EXPIRE_AFTER
        if result in ('pending', 'unreachable') and age >= limit:
            expired += UssdPayment.objects.filter(pk=row.pk, status='pending').update(
                status='expired', result_desc='no answer from M-Pesa')
    return queried, expired


# ------------------------------------------------------------------ money we cannot turn into a seat

def _alert_refund(row):
    """Tell the company's managers and the platform admin that a USSD fare must be sent back by hand."""
    text = f'USSD fare KES {row.amount} for bus {row.bus.bus_number} must be refunded by hand (M-Pesa {row.receipt or "ref unknown"}).'
    def send():
        try:
            from notifications import push
            from notifications.sms import send_admin_alert_sms
            users = get_user_model().objects
            managers = users.filter(role='company_manager', company_id=row.company_id).values_list('id', flat=True)
            admins = users.filter(is_superuser=True).values_list('id', flat=True)
            push.notify_users(list(managers), 'USSD fare to refund', text, url='/company-manager/fleet-desk', tag=f'ussd-refund-{row.pk}')
            push.notify_users(list(admins), 'USSD fare to refund', text, url='/platform-admin/paybill', tag=f'ussd-refund-{row.pk}')
            send_admin_alert_sms(text)
        except Exception:
            log.exception('USSD refund alert failed')
    transaction.on_commit(send)


def _credit_late(payment_id, trans_id):
    """Safaricom says a push we gave up on was paid. The seat goes back to the passenger if it is still
    free, else the fare waits for a person to refund it. Never dropped."""
    with transaction.atomic():
        row = UssdPayment.objects.get(pk=payment_id)
        trip = Trip.objects.select_for_update(of=('self',)).get(pk=row.trip_id)   # trip lock first, like every booking
        row = UssdPayment.objects.select_for_update(of=('self',)).select_related('bus').get(pk=payment_id)
        if row.status not in ('failed', 'expired'):
            return row.status
        if trip.status == 'cancelled':
            row.status = 'refund_due'
        elif row.seats <= seats_left(trip):
            row.status = 'paid'
        else:
            row.status = 'review'
        row.result_desc = 'paid after we had given up on the push'
        fields = ['status', 'result_desc']
        if row.status == 'paid':
            row.paid_at = timezone.now()
            fields.append('paid_at')
        if cash.MPESA_RE.fullmatch(trans_id) and not UssdPayment.objects.filter(receipt=trans_id).exists():
            row.receipt = trans_id
            fields.append('receipt')
        row.save(update_fields=fields)
        if row.status != 'paid':
            _alert_refund(row)
        return row.status


def hold_refunds(trip):
    """The company cancelled `trip`: every USSD fare paid for it is now owed back. Call inside the atomic
    block that cancels the trip. No automatic reversal: a person sends the money and records it."""
    rows = list(UssdPayment.objects.select_for_update(of=('self',)).select_related('bus')
                .filter(trip=trip, status='paid'))
    for row in rows:
        row.status, row.result_desc = 'refund_due', 'trip cancelled'
        row.save(update_fields=['status', 'result_desc'])
        _alert_refund(row)
    return len(rows)


def mark_refunded(payment_id, actor, note):
    """A person sent the money back by hand."""
    with transaction.atomic():
        row = UssdPayment.objects.select_for_update(of=('self',)).filter(pk=payment_id).first()
        if row is None:
            raise ReviewError('Payment not found.', 404)
        if row.status not in REFUND_STATUSES:
            raise ReviewError(f'This payment is already {row.status}.', 409)
        row.status, row.refunded_by, row.refunded_at, row.note = 'refunded', actor, timezone.now(), note
        row.save(update_fields=['status', 'refunded_by', 'refunded_at', 'note'])
        log.info('USSD payment %s refunded by hand, recorded by user %s', row.pk, actor.pk)
        return row


# ------------------------------------------------------------------ Paybill (C2B)

def _money(value):
    try:
        amount = Decimal(str(value).strip()).quantize(cash.CENT)
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() and Decimal(0) < amount < Decimal('100000000') else None


def _stk_payment_for(bill_ref, trans_id, amount=None):
    """The USSD payment this Paybill payment is the money of: by its PF-<id> reference and the same amount,
    or by its receipt. A fleet number that happens to look like PF-<id> is only taken for one when a payment
    with that id and amount exists."""
    m = STK_REF.fullmatch(bill_ref)
    if m and amount is not None:
        return UssdPayment.objects.filter(pk=int(m.group(1)), amount=amount).first()
    return UssdPayment.objects.filter(receipt=trans_id).first() if trans_id else None


def _buses_for(bill_ref):
    key = fleet_key(bill_ref)
    return list(Bus.objects.filter(fleet_key=key, is_active=True).select_related('company')[:2]) if key else []


def validate_c2b(body):
    """True when the payment should be taken: one of our STK pushes, or an account that is exactly one bus."""
    ref = str(body.get('BillRefNumber') or '').strip()[:40]
    amount = _money(body.get('TransAmount'))
    if amount is None:
        return False
    return _stk_payment_for(ref, '', amount) is not None or len(_buses_for(ref)) == 1


# The documented C2B fields we keep (MSISDN is left out: it is masked and personal). Anything
# else, or a NUL byte Postgres cannot store, must never stop a real payment being recorded.
C2B_FIELDS = ('TransactionType', 'TransID', 'TransTime', 'TransAmount', 'BusinessShortCode', 'BillRefNumber',
              'InvoiceNumber', 'OrgAccountBalance', 'ThirdPartyTransID', 'FirstName', 'MiddleName', 'LastName')


def _clean(value):
    return str(value if value is not None else '').replace('\x00', '').strip()


def store_c2b(body):
    """Keep a Paybill payment as it came: (receipt, trans_id, amount, bill_ref), or None for a body with no
    usable TransID/amount. Nothing is booked."""
    trans_id = str(body.get('TransID') or '').strip().upper()
    amount = _money(body.get('TransAmount'))
    if not cash.MPESA_RE.fullmatch(trans_id) or amount is None:
        log.error('C2B confirmation without a usable TransID or amount')
        return None
    bill_ref = _clean(body.get('BillRefNumber'))[:40]
    raw = {k: _clean(body.get(k))[:200] for k in C2B_FIELDS if k in body}
    receipt, _ = C2BReceipt.objects.get_or_create(trans_id=trans_id, defaults={
        'amount': amount, 'bill_ref': bill_ref, 'raw': raw})
    return receipt, trans_id, amount, bill_ref


def on_c2b_confirmation(body, trusted_ip):
    """Store the payment, then book it. Returns the receipt, or None for a body with no usable TransID/amount."""
    stored = store_c2b(body)
    if stored is None:
        return None
    receipt, trans_id, amount, bill_ref = stored
    # One delivery at a time per TransID: Safaricom may send the same confirmation twice at once.
    with transaction.atomic():
        receipt = C2BReceipt.objects.select_for_update(of=('self',)).get(pk=receipt.pk)
        if receipt.status != 'new':
            return receipt   # the same TransID again
        return _route_c2b(receipt, trans_id, amount, bill_ref, trusted_ip)


def _route_c2b(receipt, trans_id, amount, bill_ref, trusted_ip):
    buses = _buses_for(bill_ref)
    stk = _stk_payment_for(bill_ref, trans_id, amount)
    if stk is not None and (stk.receipt == trans_id or not buses):
        # Our own STK pushes are reported here too. They are USSD fares, not conductor remittances.
        # Money for a push we had given up on is credited now, but only on a confirmation from
        # Safaricom's own addresses; from anywhere else a person checks the statement first.
        late = stk.status in ('failed', 'expired')
        if late and not trusted_ip:
            receipt.status = 'conflict'
            receipt.save(update_fields=['status'])
            return receipt
        if late:
            _credit_late(stk.pk, trans_id)
        C2BReceipt.objects.filter(pk=receipt.pk).update(status='stk')
        receipt.status = 'stk'
        return receipt
    if stk is not None or len(buses) != 1:   # a fleet number that looks like a push reference: a person decides
        receipt.status = 'ambiguous' if buses or stk is not None else 'unmatched'
        receipt.save(update_fields=['status'])
        return receipt
    return _book_remittance(receipt, buses[0], trusted_ip)


def _book_remittance(receipt, bus, trusted_ip):
    row = None
    with transaction.atomic():
        found = CashRemittance.objects.filter(company_id=bus.company_id, mpesa_ref=receipt.trans_id).first()
        if found is None:
            try:
                with transaction.atomic():
                    found = row = CashRemittance.objects.create(
                        company_id=bus.company_id, bus=bus, amount=receipt.amount, mpesa_ref=receipt.trans_id)
            except IntegrityError:   # the conductor claimed this code at the same moment
                found = CashRemittance.objects.filter(company_id=bus.company_id, mpesa_ref=receipt.trans_id).first()
        if row is None and found is not None and found.bus_id == bus.pk and found.amount == receipt.amount \
                and found.status != 'rejected':
            row = found   # the conductor already claimed this code: the same payment, now proven
        if row is None:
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

REFUND_STATUSES = ('review', 'refund_due')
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
