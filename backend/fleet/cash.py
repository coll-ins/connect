"""Cash accounting for a bus: what the conductor counted, what the app already paid,
what is therefore owed in cash, what was declared and what reached the company.

Cash comes only from the conductor's seat count. Nothing is estimated from
bookings: no count for a trip means no expected cash for it.

  cash seats = counted - paid in app (boarded, digital or wallet; USSD payments that M-Pesa confirmed) - refunded after boarding
  expected   = cash seats x the counted seats' average cash fare
  variance   = declared - expected
  outstanding = declared - confirmed remittances (all days), plus the expected cash of counted
                shifts with no declaration (a conductor cannot owe nothing by never declaring)
"""
import re
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import IntegrityError, transaction
from django.db.models import Exists, F, OuterRef, Q, Sum
from django.utils import timezone

from bookings.models import Booking
from companies.models import PickupStage, Trip

from .models import (BusCashBalance, BusShift, CashRemittance, CashSpotCheck, FareChange, RouteStopFare,
                     ShiftCashEntry, ShiftDeclaration, UssdPayment)

MPESA_RE = re.compile(r'[A-Z0-9]{10}')
COUNTABLE = ('boarding', 'departed', 'completed')
CENT = Decimal('0.01')


class CashError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.message = message
        self.status = status


def money(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def day_bounds(day):
    tz = timezone.get_current_timezone()
    start = datetime.combine(day, time.min, tzinfo=tz)
    return start, start + timedelta(days=1)


# ------------------------------------------------------------------ balance and gate

def _bump(bus_id, declared=Decimal(0), confirmed=Decimal(0)):
    """Move a bus's totals by a delta. Call inside the transaction that writes the ledger row."""
    BusCashBalance.objects.get_or_create(bus_id=bus_id)
    BusCashBalance.objects.filter(bus_id=bus_id).update(
        declared_total=F('declared_total') + declared, confirmed_total=F('confirmed_total') + confirmed)


def _locked_balance(bus_id):
    """The bus's balance row, locked until the transaction ends so two payments cannot both fit one debt."""
    BusCashBalance.objects.get_or_create(bus_id=bus_id)
    return BusCashBalance.objects.select_for_update().get(bus_id=bus_id)


def _check_not_overpaid(bus_id, amount):
    owed = _locked_balance(bus_id).outstanding
    if amount > owed:
        raise CashError(f'KES {amount} is more than the KES {max(owed, Decimal(0))} this bus owes. '
                        'Declare the cash first, or confirm a smaller amount.', 400)


def ledger_outstanding(bus_id):
    """Declared minus confirmed: the part a manager can confirm a remittance against."""
    row = BusCashBalance.objects.filter(bus_id=bus_id).values_list('declared_total', 'confirmed_total').first()
    return (row[0] - row[1]) if row else Decimal(0)


def _live_declarations():
    return ShiftDeclaration.objects.filter(superseded_by__isnull=True)


def undeclared_trip_ids(bus_id):
    """Trips counted on shifts that have no live declaration (and on no declared shift)."""
    live = ShiftCashEntry.objects.filter(superseded_by__isnull=True, shift__bus_id=bus_id)
    declared_shifts = _live_declarations().values('shift_id')
    return set(live.exclude(shift__in=declared_shifts)
               .exclude(trip__in=live.filter(shift__in=declared_shifts).values('trip_id'))
               .values_list('trip_id', flat=True))


def undeclared_expected(bus_id):
    """Expected cash of the counted trips nobody has declared."""
    ids = undeclared_trip_ids(bus_id)
    counted, value, paid, refunded, _, _ = _trip_figures(ids)
    return sum((_expected(counted[t], paid[t], refunded[t], value[t]) for t in ids if counted[t]), Decimal(0))


def outstanding(bus_id):
    return ledger_outstanding(bus_id) + undeclared_expected(bus_id)


def gate(settings, bus_id):
    """None when the bus may join a queue, else {'outstanding', 'limit'}. One query, none when the gate is off."""
    if settings is None or not settings.cash_gate_enabled:
        return None
    owed = max(outstanding(bus_id), Decimal(0))
    if owed > settings.cash_gate_limit:
        return {'outstanding': owed, 'limit': settings.cash_gate_limit}
    return None


def gate_message(blocked):
    return (f'Remit your cash first: KES {blocked["outstanding"]} is unremitted and the limit is '
            f'KES {blocked["limit"]}.')


# ------------------------------------------------------------------ conductor

def _shift_for(driver, now):
    from .queue import open_shift

    shift = BusShift.objects.filter(driver_id=driver.pk, bus_id=driver.bus_id, closed_at__isnull=True).first()
    if shift is None:
        open_shift(driver.bus_id, driver.pk, now)
        shift = BusShift.objects.filter(driver_id=driver.pk, bus_id=driver.bus_id, closed_at__isnull=True).first()
    if shift is None:
        raise CashError('Could not open your shift. Try again.')
    return shift


def stop_fare(trip, from_id, to_id):
    """The cash fare for a seat on this trip: the stop pair's fare, or the route price when no stops are given."""
    if from_id is None and to_id is None:
        return trip.route.price, None, None
    if from_id is None or to_id is None or from_id == to_id:
        raise CashError('Choose two different stops, or none.', 400)
    stages = {s.pk: s for s in PickupStage.objects.filter(
        pk__in=(from_id, to_id), route_id=trip.route_id, is_active=True)}
    if len(stages) != 2:
        raise CashError('Those stops are not on this route.', 400)
    if stages[from_id].order >= stages[to_id].order:
        raise CashError('The first stop must come before the second.', 400)
    fare = RouteStopFare.objects.filter(route_id=trip.route_id, from_stage_id=from_id, to_stage_id=to_id) \
        .values_list('fare', flat=True).first()
    if fare is None:
        raise CashError('No fare is set between those stops. Ask your manager.', 400)
    return fare, from_id, to_id


def count_seats(driver, actor, trip_id, seats, from_id=None, to_id=None, corrects_id=None):
    """Record the seats counted on a trip. A second count of the same trip and stops is refused
    unless it names the entry it corrects, so a double tap cannot double the cash."""
    now = timezone.now()
    if driver.bus_id is None:
        raise CashError('This conductor is not linked to a bus.', 404)
    try:
        with transaction.atomic():
            trip = (Trip.objects.select_for_update(of=('self',)).select_related('route')
                    .filter(pk=trip_id, bus_id=driver.bus_id).first())
            if trip is None:
                raise CashError('Trip not found for your bus.', 404)
            if trip.status not in COUNTABLE:
                raise CashError('Count seats once the trip is boarding.')
            if seats == 0 and corrects_id is None:
                raise CashError('Count at least 1 seat. Zero is only for correcting a wrong count.', 400)
            fare, from_id, to_id = stop_fare(trip, from_id, to_id)
            live = ShiftCashEntry.objects.filter(trip=trip, superseded_by__isnull=True)
            old = None
            if corrects_id is not None:
                old = live.filter(pk=corrects_id).first()
                if old is None:
                    raise CashError('That count is already corrected or is not on this trip.')
            if live.filter(from_stage_id=from_id, to_stage_id=to_id).exclude(pk=corrects_id).exists():
                raise CashError('This trip is already counted. Send a correction to change it.')
            others = live.exclude(pk=corrects_id).aggregate(n=Sum('seats'))['n'] or 0
            if others + seats > trip.capacity:
                raise CashError(f'That makes {others + seats} seats counted on a {trip.capacity}-seat trip. '
                                'Check the count, or correct the earlier one.', 400)
            entry = ShiftCashEntry.objects.create(
                shift=_shift_for(driver, now), trip=trip, seats=seats, from_stage_id=from_id,
                to_stage_id=to_id, fare=fare, supersedes=old, counted_by=actor, created_at=now)
            return entry
    except IntegrityError:
        raise CashError('This count was just corrected. Reload and try again.')


def declare(driver, actor, amount, shift_id=None, correct=False):
    """Close the shift and declare the cash held. Declaring again needs correct=True and adds a row."""
    now = timezone.now()
    with transaction.atomic():
        shifts = BusShift.objects.select_for_update().filter(driver_id=driver.pk)
        if shift_id:
            shift = shifts.filter(pk=shift_id).first()
        else:
            # The shift that holds counts nobody declared (a trip end may have opened an empty one since).
            pending = ShiftCashEntry.objects.filter(superseded_by__isnull=True, shift=OuterRef('pk'))
            shift = (shifts.filter(Exists(pending)).exclude(Exists(_live_declarations().filter(shift=OuterRef('pk'))))
                     .order_by('-opened_at', '-id').first()
                     or shifts.filter(closed_at__isnull=True).first() or shifts.order_by('-opened_at', '-id').first())
        if shift is None:
            raise CashError('You have no shift to close.', 404)
        current = shift.declarations.filter(superseded_by__isnull=True).first()
        if current is not None:
            if current.amount == amount:
                return shift, current
            if not correct:
                raise CashError(f'Already declared KES {current.amount}. Send a correction to change it.')
        if shift.closed_at is None:
            shift.closed_at = now
            shift.save(update_fields=['closed_at'])
        if shift.undeclared:
            shift.undeclared = False
            shift.save(update_fields=['undeclared'])
        row = ShiftDeclaration.objects.create(shift=shift, amount=amount, supersedes=current,
                                              declared_by=actor, created_at=now)
        _bump(shift.bus_id, declared=amount - (current.amount if current else 0))
        return shift, row


def remit(driver, actor, amount, ref):
    """The conductor sent M-Pesa to the company and gives the code. Same code again = the same claim."""
    if driver.bus_id is None:
        raise CashError('This conductor is not linked to a bus.', 404)
    fields = dict(company_id=driver.company_id, bus_id=driver.bus_id, driver=driver, amount=amount, mpesa_ref=ref)
    try:
        with transaction.atomic():
            return CashRemittance.objects.create(**fields), True
    except IntegrityError:
        found = CashRemittance.objects.filter(company_id=driver.company_id, mpesa_ref=ref).first()
        if found is None:
            raise
        if found.bus_id != driver.bus_id or found.amount != amount:
            raise CashError('This M-Pesa code was already used for a different payment.')
        return found, False


# ------------------------------------------------------------------ manager

def decide(company_id, remittance_id, actor, outcome):
    """claimed -> confirmed or rejected. Repeating the same decision is a no-op; reversing one is refused."""
    with transaction.atomic():
        row = CashRemittance.objects.select_for_update(of=('self',)).select_related('bus').filter(pk=remittance_id, company_id=company_id).first()
        if row is None:
            raise CashError('Remittance not found.', 404)
        if row.status == outcome:
            return row
        if row.status != 'claimed':
            raise CashError(f'This payment was already {row.status}.')
        if outcome == 'confirmed':
            _check_not_overpaid(row.bus_id, row.amount)
        row.status, row.decided_by, row.decided_at = outcome, actor, timezone.now()
        row.save(update_fields=['status', 'decided_by', 'decided_at'])
        if outcome == 'confirmed':
            _bump(row.bus_id, confirmed=row.amount)
        return row


DUPLICATE_WINDOW = timedelta(minutes=2)


def mark_received(bus, actor, amount, ref='', key=None):
    """The manager took the cash in person (or saw the M-Pesa): a confirmed remittance in one step.
    The same key again returns the first row. With no key, the same amount for the same bus within
    two minutes is refused, so a double click cannot book the cash twice."""
    now = timezone.now()
    try:
        with transaction.atomic():
            balance = _locked_balance(bus.pk)
            if key is not None:
                found = CashRemittance.objects.filter(company_id=bus.company_id, idempotency_key=key).first()
                if found is not None:
                    if found.bus_id != bus.pk or found.amount != amount:
                        raise CashError('This request key was already used for a different payment.')
                    return found, False
            elif CashRemittance.objects.filter(bus=bus, amount=amount, status='confirmed', mpesa_ref='',
                                               created_at__gte=now - DUPLICATE_WINDOW).exists():
                raise CashError(f'KES {amount} was just recorded for this bus. Reload before recording it again.')
            if amount > balance.outstanding:
                raise CashError(f'KES {amount} is more than the KES {max(balance.outstanding, Decimal(0))} this '
                                'bus owes. Record a smaller amount.', 400)
            row = CashRemittance.objects.create(
                company_id=bus.company_id, bus=bus, amount=amount, mpesa_ref=ref, status='confirmed',
                decided_by=actor, decided_at=now, created_at=now, idempotency_key=key)
            _bump(bus.pk, confirmed=amount)
            return row, True
    except IntegrityError:
        raise CashError('This M-Pesa code was already used.')


def record_spot_check(trip, actor, counted, note):
    conductor = (ShiftCashEntry.objects.filter(trip=trip, superseded_by__isnull=True)
                 .aggregate(n=Sum('seats'))['n'])
    if conductor != counted and not note:
        raise CashError('Your count differs from the conductor\'s. Say why in the note.', 400)
    return CashSpotCheck.objects.create(trip=trip, counted=counted, system_expected=conductor,
                                        note=note, actor=actor)


def set_route_fares(route, actor, items):
    """Replace a route's stop fares with `items` [(from_id, to_id, fare)], logging every change."""
    now = timezone.now()
    with transaction.atomic():
        existing = {(f.from_stage_id, f.to_stage_id): f for f in
                    RouteStopFare.objects.select_for_update().filter(route=route)}
        wanted = {(a, b): fare for a, b, fare in items}
        changes = []
        for key, fare in wanted.items():
            row = existing.get(key)
            if row is None:
                RouteStopFare.objects.create(route=route, from_stage_id=key[0], to_stage_id=key[1], fare=fare)
            elif row.fare != fare:
                RouteStopFare.objects.filter(pk=row.pk).update(fare=fare)
            else:
                continue
            changes.append((key, row.fare if row else None, fare))
        for key, row in existing.items():
            if key not in wanted:
                row.delete()
                changes.append((key, row.fare, None))
        FareChange.objects.bulk_create(
            FareChange(route=route, from_stage_id=k[0], to_stage_id=k[1], old_fare=old, new_fare=new,
                       actor=actor, created_at=now) for k, old, new in changes)


# ------------------------------------------------------------------ the desk

def _trip_figures(ids):
    """Per trip: seats counted, their fare value, seats paid in app (a confirmed USSD payment is one), seats
    refunded, cash bookings recorded, and the USSD payments themselves."""
    counted, value = defaultdict(int), defaultdict(Decimal)
    for e in ShiftCashEntry.objects.filter(trip_id__in=ids, superseded_by__isnull=True):
        counted[e.trip_id] += e.seats
        value[e.trip_id] += e.seats * e.fare

    paid, refunded, recorded_cash = defaultdict(int), defaultdict(int), defaultdict(int)
    for row in (Booking.objects.filter(trip_id__in=ids, status='completed', boarding_event__isnull=False,
                                       payment__status__in=('confirmed', 'refunded'))
                .values('trip_id', 'payment__method', 'payment__status').annotate(n=Sum('seats'))):
        if row['payment__method'] == 'cash':
            if row['payment__status'] == 'confirmed':
                recorded_cash[row['trip_id']] += row['n']
        elif row['payment__status'] == 'refunded':
            refunded[row['trip_id']] += row['n']
        else:
            paid[row['trip_id']] += row['n']
    ussd = defaultdict(list)
    for u in (UssdPayment.objects.filter(trip_id__in=ids, status='paid').select_related('from_stage', 'to_stage')
              .order_by('paid_at', 'id')):
        paid[u.trip_id] += u.seats
        ussd[u.trip_id].append({
            'id': u.pk, 'seats': u.seats, 'from': u.from_stage.name if u.from_stage else None,
            'to': u.to_stage.name if u.to_stage else None, 'fare': u.fare, 'fee': u.fee, 'amount': u.amount,
            'receipt': u.receipt, 'phone_end': u.phone[-3:], 'paid_at': u.paid_at})
    return counted, value, paid, refunded, recorded_cash, ussd


def _expected(n, paid, refunded, value):
    """Expected cash for a counted trip: cash seats at the counted seats' average fare."""
    return money(max(n - paid - refunded, 0) * value / n)


def desk(bus, day):
    """One bus's day, from the ledgers. Totals are sums of the rows shown and nothing else."""
    start, end = day_bounds(day)
    counted_ids = ShiftCashEntry.objects.filter(superseded_by__isnull=True).values('trip_id')
    trips = list(Trip.objects.filter(bus=bus, departure_at__gte=start, departure_at__lt=end)
                 .filter(~Q(status='cancelled') | Q(pk__in=counted_ids)).select_related('route').order_by('departure_at', 'id'))
    ids = [t.pk for t in trips]

    owed_ids = undeclared_trip_ids(bus.pk)
    counted, value, paid, refunded, recorded_cash, ussd = _trip_figures(set(ids) | owed_ids)
    owed_undeclared = sum((_expected(counted[t], paid[t], refunded[t], value[t]) for t in owed_ids if counted[t]),
                          Decimal(0))

    checks = defaultdict(list)
    for c in CashSpotCheck.objects.filter(trip_id__in=ids).select_related('actor').order_by('created_at', 'id'):
        checks[c.trip_id].append({
            'counted': c.counted, 'conductor_count': c.system_expected, 'note': c.note,
            'by': c.actor.username if c.actor else None, 'at': c.created_at})

    rows = []
    for t in trips:
        n = counted.get(t.pk, 0)
        row = {'trip_id': t.pk, 'route': t.route.name, 'departure_at': t.departure_at, 'status': t.status, 'cancelled': t.status == 'cancelled',
               'seats_counted': n or None, 'seats_paid_app': paid.get(t.pk, 0),
               'seats_paid_ussd': sum(u['seats'] for u in ussd.get(t.pk, ())), 'ussd_payments': ussd.get(t.pk, []),
               'seats_refunded': refunded.get(t.pk, 0), 'cash_recorded_seats': recorded_cash.get(t.pk, 0),
               'seats_cash': None, 'avg_fare': None, 'expected_cash': None, 'uncounted': n == 0,
               'paid_exceeds_count': False, 'spot_checks': checks.get(t.pk, [])}
        if n:
            seats_cash = n - row['seats_paid_app'] - row['seats_refunded']
            row['paid_exceeds_count'] = seats_cash < 0
            row['seats_cash'] = max(seats_cash, 0)
            row['avg_fare'] = money(value[t.pk] / n)
            row['expected_cash'] = _expected(n, paid[t.pk], refunded[t.pk], value[t.pk])
        rows.append(row)

    shifts = list(BusShift.objects.filter(bus=bus, opened_at__gte=start, opened_at__lt=end)
                  .order_by('opened_at', 'id'))
    declared_by = {d.shift_id: d for d in ShiftDeclaration.objects.filter(
        shift_id__in=[s.pk for s in shifts], superseded_by__isnull=True)}
    remits = list(CashRemittance.objects.filter(bus=bus).filter(
        Q(status='claimed') | Q(status='confirmed', decided_at__gte=start, decided_at__lt=end))
        .order_by('created_at', 'id'))
    day_remits = [r for r in remits if r.status == 'confirmed']
    pending = [r for r in remits if r.status == 'claimed']

    counted_rows = [r for r in rows if not r['uncounted']]
    declared = sum((d.amount for d in declared_by.values()), Decimal(0)) if declared_by else None
    expected = sum((r['expected_cash'] for r in counted_rows), Decimal(0))
    totals = {
        'trips': len(rows), 'trips_uncounted': len(rows) - len(counted_rows),
        'seats_counted': sum(r['seats_counted'] for r in counted_rows),
        'seats_paid_app': sum(r['seats_paid_app'] for r in counted_rows),
        'seats_cash': sum(r['seats_cash'] for r in counted_rows),
        'expected_cash': expected, 'declared': declared,
        'remitted': sum((r.amount for r in day_remits), Decimal(0)),
        'outstanding': ledger_outstanding(bus.pk) + owed_undeclared,
        'variance': (declared - expected) if declared is not None else None,
    }
    return {
        'bus': {'id': bus.pk, 'fleet_number': bus.bus_number}, 'date': day.isoformat(),
        'trips': rows, 'totals': totals,
        'shifts': [{'id': s.pk, 'opened_at': s.opened_at, 'closed_at': s.closed_at, 'undeclared': s.undeclared,
                    'declared': declared_by[s.pk].amount if s.pk in declared_by else None} for s in shifts],
        'remittances': [{'id': r.pk, 'amount': r.amount, 'mpesa_ref': r.mpesa_ref, 'status': r.status,
                         'at': r.decided_at or r.created_at} for r in day_remits + pending],
    }
