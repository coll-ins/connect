"""P3 cash accounting and the fleet desk."""
import time
import unittest
from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, connection, transaction
from django.db.models import Sum
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from bookings.models import BoardingEvent, Booking, Payment
from companies.models import PickupStage, Route, Trip
from fleet import cash
from fleet.models import (BusCashBalance, BusShift, CashRemittance, CashSpotCheck, FareChange, QueueEvent,
                          RouteStopFare, ShiftCashEntry, ShiftDeclaration, StageQueueEntry)

from .test_queue_races import race
from .world import QueueWorld

D = Decimal
REF = 'QWE1234ABC'


class CashWorld(QueueWorld):
    """Route Kencom(main) - Mid - End, a fare matrix, one bus with its conductor and a trip at noon today."""

    def make_cash_world(self, gate=False, limit=0):
        self.make_world()
        self.settings.cash_gate_enabled = gate
        self.settings.cash_gate_limit = D(limit)
        self.settings.save()
        self.mid = PickupStage.objects.create(route=self.route, name='Mid', order=2, latitude=D('-1.30'),
                                              longitude=D('36.83'))
        self.end = PickupStage.objects.create(route=self.route, name='End', order=3, latitude=D('-1.31'),
                                              longitude=D('36.84'))
        for a, b, fare in ((self.stage, self.mid, 40), (self.stage, self.end, 70), (self.mid, self.end, 50)):
            RouteStopFare.objects.create(route=self.route, from_stage=a, to_stage=b, fare=D(fare))
        self.manager = self.staff('company_manager')
        self.operator = self.staff('company_operator')
        self.auditor = self.staff('company_auditor')
        self.driver = self.bus()
        self.fleet = self.driver.bus.bus_number
        self.cond = self.api(self.driver.account)
        self.trip = self.make_trip()
        self.pax = 0

    def noon(self, days=0):
        start, _ = cash.day_bounds(timezone.localdate())
        return start + timedelta(days=days, hours=12)

    def make_trip(self, driver=None, hours=0, status='boarding', route=None):
        driver = driver or self.driver
        return Trip.objects.create(route=route or self.route, driver=driver, bus=driver.bus, capacity=14,
                                   departure_at=self.noon() + timedelta(hours=hours), status=status)

    def book(self, trip, seats, method='digital', pay='confirmed', booking='completed', board=True):
        from django.contrib.auth import get_user_model
        self.pax += 1
        user = get_user_model().objects.create_user(
            username=f'pax{trip.pk}x{self.pax}{time.monotonic_ns()}', password='pw-123456x',
            phone_number=f'+254733{self.pax:03d}{trip.pk % 1000:03d}', role='passenger')
        b = Booking.objects.create(user=user, route=trip.route, driver=trip.driver, trip=trip, seats=seats,
                                   pickup_location='Kencom', total_amount=trip.route.price * seats, status=booking)
        Payment.objects.create(booking=b, amount=b.total_amount, method=method, status=pay,
                               settlement_status='eligible' if pay == 'confirmed' else 'refunded')
        if board:
            BoardingEvent.objects.create(booking=b, trip=trip, method='qr')
        return b

    # -- conductor calls
    def count(self, trip=None, seats=1, expect=201, **extra):
        r = self.cond.post('/api/fleet/shift/count/', {'trip_id': (trip or self.trip).pk, 'seats': seats, **extra},
                           format='json')
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def declare(self, amount, expect=200, **extra):
        r = self.cond.post('/api/fleet/shift/close/', {'amount': amount, **extra}, format='json')
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def remit(self, amount, ref=REF, expect=201, client=None):
        r = (client or self.cond).post('/api/fleet/remit/', {'amount': amount, 'mpesa_ref': ref}, format='json')
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def desk(self, fleet=None, user=None, expect=200, **extra):
        r = self.api(user or self.manager).get(
            '/api/fleet/desk/', {'fleet': self.fleet if fleet is None else fleet, **extra})
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def confirm(self, rid, user=None, expect=200):
        r = self.api(user or self.manager).post(f'/api/fleet/remittance/{rid}/confirm/', {}, format='json')
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()


def app_queries(captured):
    """The queries a view made itself: the DB-backed throttle cache is not the view's."""
    return [x for x in captured.captured_queries if 'django_cache' not in x['sql'] and 'SAVEPOINT' not in x['sql']]


def ledger_problems(bus, day):
    """Recompute everything the desk shows from the raw ledger tables; [] when they agree."""
    out = cash.desk(bus, day)
    problems = []
    t = out['totals']
    rows = out['trips']
    start, end = cash.day_bounds(day)
    live = ShiftCashEntry.objects.filter(trip__bus=bus, trip__departure_at__gte=start, trip__departure_at__lt=end,
                                         superseded_by__isnull=True)
    if t['seats_counted'] != (live.aggregate(n=Sum('seats'))['n'] or 0):
        problems.append('seats_counted differs from the entries')
    for field in ('seats_counted', 'seats_paid_app', 'seats_cash'):
        if t[field] != sum(r[field] for r in rows if not r['uncounted']):
            problems.append(f'{field} is not the sum of the rows')
    for r in rows:
        if r['seats_paid_ussd'] != sum(u['seats'] for u in r['ussd_payments']) or r['seats_paid_ussd'] > r['seats_paid_app']:
            problems.append(f'trip {r["trip_id"]}: USSD seats are not part of the app-paid seats')
    from fleet.models import UssdPayment
    raw_ussd = UssdPayment.objects.filter(trip__bus=bus, trip__departure_at__gte=start, trip__departure_at__lt=end,
                                          status='paid').aggregate(n=Sum('seats'))['n'] or 0
    if sum(r['seats_paid_ussd'] for r in rows) != raw_ussd:
        problems.append('USSD seats differ from the paid USSD payments')
    if t['expected_cash'] != sum((r['expected_cash'] for r in rows if not r['uncounted']), D(0)):
        problems.append('expected_cash is not the sum of the rows')
    decl = ShiftDeclaration.objects.filter(shift__bus=bus, shift__opened_at__gte=start, shift__opened_at__lt=end,
                                           superseded_by__isnull=True).aggregate(n=Sum('amount'))['n']
    if t['declared'] != decl:
        problems.append('declared differs from the declarations')
    done = CashRemittance.objects.filter(bus=bus, status='confirmed', decided_at__gte=start, decided_at__lt=end)
    if t['remitted'] != (done.aggregate(n=Sum('amount'))['n'] or D(0)):
        problems.append('remitted differs from the confirmed remittances')
    owed = (ShiftDeclaration.objects.filter(shift__bus=bus, superseded_by__isnull=True).aggregate(n=Sum('amount'))['n']
            or D(0)) - (CashRemittance.objects.filter(bus=bus, status='confirmed').aggregate(n=Sum('amount'))['n']
                        or D(0)) + cash.undeclared_expected(bus.pk)
    if t['outstanding'] != owed:
        problems.append(f'outstanding {t["outstanding"]} differs from the ledgers {owed}')
    if t['declared'] is not None and t['variance'] != t['declared'] - t['expected_cash']:
        problems.append('variance is not declared - expected')
    return problems


class VarianceTests(CashWorld, TestCase):
    def setUp(self):
        self.make_cash_world()

    def test_cash_comes_from_the_count_not_from_bookings(self):
        self.book(self.trip, 5, 'digital')
        self.book(self.trip, 2, 'wallet')
        row = self.desk()['trips'][0]
        self.assertTrue(row['uncounted'])
        self.assertIsNone(row['expected_cash'])
        self.assertEqual(row['seats_paid_app'], 7)

    def test_expected_declared_remitted_outstanding_and_variance(self):
        self.book(self.trip, 5, 'digital')
        self.book(self.trip, 2, 'wallet')
        self.count(seats=10)                                   # 3 seats paid cash at 100
        self.declare('250.00')
        r = self.remit('200.00')
        self.confirm(r['id'])
        t = self.desk()['totals']
        self.assertEqual((t['seats_counted'], t['seats_paid_app'], t['seats_cash']), (10, 7, 3))
        self.assertEqual(D(t['expected_cash']), D('300.00'))
        self.assertEqual(D(t['declared']), D('250.00'))
        self.assertEqual(D(t['variance']), D('-50.00'))
        self.assertEqual(D(t['remitted']), D('200.00'))
        self.assertEqual(D(t['outstanding']), D('50.00'))
        self.assertEqual(ledger_problems(self.driver.bus, timezone.localdate()), [])

    def test_a_refund_after_boarding_is_neither_app_paid_nor_cash_owed(self):
        self.book(self.trip, 4, 'digital')
        self.book(self.trip, 1, 'digital', pay='refunded')     # boarded, then refunded
        self.count(seats=6)                                    # 4 paid + 1 refunded + 1 cash
        row = self.desk()['trips'][0]
        self.assertEqual((row['seats_paid_app'], row['seats_refunded'], row['seats_cash']), (4, 1, 1))
        self.assertEqual(D(row['expected_cash']), D('100.00'))

    def test_a_refund_before_boarding_changes_nothing(self):
        self.book(self.trip, 3, 'digital')
        self.book(self.trip, 2, 'digital', pay='refunded', booking='cancelled', board=False)
        self.count(seats=4)
        row = self.desk()['trips'][0]
        self.assertEqual((row['seats_paid_app'], row['seats_refunded'], row['seats_cash']), (3, 0, 1))

    def test_a_no_show_is_not_on_the_bus_so_it_is_not_subtracted(self):
        self.book(self.trip, 3, 'digital')
        self.book(self.trip, 2, 'digital', booking='no_show', board=False)   # paid, never came
        self.book(self.trip, 1, 'wallet', booking='confirmed', board=False)  # confirmed, still waiting
        self.count(seats=5)                                    # 3 paid on board + 2 cash
        row = self.desk()['trips'][0]
        self.assertEqual((row['seats_paid_app'], row['seats_cash']), (3, 2))
        self.assertEqual(D(row['expected_cash']), D('200.00'))

    def test_walk_in_cash_is_already_inside_the_count_and_is_not_added_twice(self):
        # Walk-in closes 2h after a boarding trip's departure: a fixed noon would fail every afternoon.
        Trip.objects.filter(pk=self.trip.pk).update(departure_at=timezone.now() - timedelta(minutes=5))
        self.book(self.trip, 3, 'digital')
        r = self.api(self.operator).post(f'/api/bookings/walk-in/{self.trip.pk}/',
                                         {'seats': 2, 'phone_number': '0712345678'}, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        self.count(seats=5)
        row = self.desk()['trips'][0]
        self.assertEqual(row['cash_recorded_seats'], 2)
        self.assertEqual(row['seats_cash'], 2)                 # not 2 walk-in + 2 more
        self.assertEqual(D(row['expected_cash']), D('200.00'))
        later = self.make_trip(hours=1)
        Trip.objects.filter(pk=later.pk).update(departure_at=timezone.now() + timedelta(minutes=30))
        self.count(later, seats=3)                             # an unrecorded cash rider shows as a gap
        self.assertEqual(self.desk()['trips'][1]['cash_recorded_seats'], 0)

    def test_more_app_paid_than_counted_is_flagged_and_never_negative(self):
        self.book(self.trip, 4, 'digital')
        self.count(seats=3)
        row = self.desk()['trips'][0]
        self.assertTrue(row['paid_exceeds_count'])
        self.assertEqual((row['seats_cash'], D(row['expected_cash'])), (0, D('0.00')))

    def test_per_stop_fares_price_the_counted_seats_and_online_prices_stay(self):
        self.book(self.trip, 2, 'digital')
        self.count(seats=3, from_stage_id=self.stage.pk, to_stage_id=self.mid.pk)    # 3 x 40
        self.count(seats=2, from_stage_id=self.stage.pk, to_stage_id=self.end.pk)    # 2 x 70
        self.count(seats=1, from_stage_id=self.mid.pk, to_stage_id=self.end.pk)      # 1 x 50
        row = self.desk()['trips'][0]
        # 6 counted worth 310 in all; 2 paid in app: 4 cash seats at the 51.67 average.
        self.assertEqual((row['seats_counted'], row['seats_cash']), (6, 4))
        self.assertEqual(D(row['avg_fare']), D('51.67'))
        self.assertEqual(D(row['expected_cash']), D('206.67'))
        self.route.refresh_from_db()
        self.assertEqual(self.route.price, D('100.00'))
        self.assertIn('cash seats only', self.api(self.manager).get(
            f'/api/fleet/routes/{self.route.pk}/fares/').json()['note'])

    def test_stop_pair_rules(self):
        self.count(seats=1, from_stage_id=self.mid.pk, to_stage_id=self.stage.pk, expect=400)   # backwards
        self.count(seats=1, from_stage_id=self.mid.pk, to_stage_id=self.mid.pk, expect=400)
        self.count(seats=1, from_stage_id=self.mid.pk, expect=400)                             # one stop only
        other = PickupStage.objects.create(route=Route.objects.create(
            company=self.company, name='Other', start_point='x', end_point='y', price=D(10)),
            name='Z', order=1, latitude=D('-1.4'), longitude=D('36.9'))
        self.count(seats=1, from_stage_id=other.pk, to_stage_id=self.end.pk, expect=400)
        RouteStopFare.objects.filter(from_stage=self.mid).delete()
        self.count(seats=1, from_stage_id=self.mid.pk, to_stage_id=self.end.pk, expect=400)   # no fare set
        self.assertFalse(ShiftCashEntry.objects.exists())


class CountAndCorrectionTests(CashWorld, TestCase):
    def setUp(self):
        self.make_cash_world()

    def test_counting_twice_is_refused_and_a_correction_adds_a_row(self):
        first = self.count(seats=8)
        self.count(seats=9, expect=409)                        # a double tap must not double the cash
        fixed = self.count(seats=9, corrects_id=first['id'])
        self.count(seats=7, corrects_id=first['id'], expect=409)   # already corrected
        self.assertEqual(ShiftCashEntry.objects.count(), 2)
        self.assertEqual(self.desk()['trips'][0]['seats_counted'], 9)
        self.assertEqual(ShiftCashEntry.objects.get(pk=fixed['id']).supersedes_id, first['id'])

    def test_ledger_rows_cannot_be_edited(self):
        e = ShiftCashEntry.objects.get(pk=self.count(seats=3)['id'])
        e.seats = 9
        with self.assertRaises(ValueError):
            e.save()
        self.assertEqual(ShiftCashEntry.objects.get(pk=e.pk).seats, 3)

    def test_the_count_opens_the_shift_and_belongs_to_it(self):
        self.count(seats=3)
        shift = BusShift.objects.get()
        self.assertEqual((shift.bus_id, shift.driver_id, shift.closed_at), (self.driver.bus_id, self.driver.pk, None))
        self.assertEqual(ShiftCashEntry.objects.get().shift_id, shift.pk)

    def test_strict_validation(self):
        for bad in (0, 61, -1, 'x', None, 2.5, True):
            self.count(seats=bad, expect=400)
        for body in ({'seats': 3}, {'trip_id': 'x', 'seats': 3}, {'trip_id': 0, 'seats': 3}):
            r = self.cond.post('/api/fleet/shift/count/', body, format='json')
            self.assertEqual(r.status_code, 400, body)
        self.assertFalse(ShiftCashEntry.objects.exists())

    def test_only_the_buss_own_trip_in_a_countable_state(self):
        other = self.bus()
        other_trip = self.make_trip(driver=other)
        self.count(other_trip, seats=3, expect=404)
        self.count(self.make_trip(hours=2, status='scheduled'), seats=3, expect=409)
        self.count(self.make_trip(hours=3, status='cancelled'), seats=3, expect=409)
        self.count(self.make_trip(hours=4, status='completed'), seats=3)
        self.count(self.make_trip(hours=5, status='departed'), seats=3)

    def test_a_conductor_without_a_bus_cannot_count(self):
        self.driver.bus = None
        self.driver.save()
        self.count(seats=3, expect=404)


class DeclarationTests(CashWorld, TestCase):
    def setUp(self):
        self.make_cash_world()
        self.count(seats=5)

    def balance(self):
        row = BusCashBalance.objects.get(bus=self.driver.bus)
        return row.declared_total, row.confirmed_total

    def test_declaring_closes_the_shift_and_repeating_it_is_harmless(self):
        out = self.declare('300.00')
        self.assertIsNotNone(out['closed_at'])
        self.declare('300.00')
        self.assertEqual(ShiftDeclaration.objects.count(), 1)
        self.assertEqual(self.balance()[0], D('300.00'))

    def test_a_different_amount_needs_an_explicit_correction_and_keeps_the_old_row(self):
        self.declare('300.00')
        self.declare('280.00', expect=409)
        self.declare('280.00', correct=True)
        self.assertEqual(ShiftDeclaration.objects.count(), 2)
        self.assertEqual(self.balance()[0], D('280.00'))
        self.assertEqual(ledger_problems(self.driver.bus, timezone.localdate()), [])

    def test_a_shift_closed_by_the_trip_ending_can_still_be_declared(self):
        shift = BusShift.objects.get()
        BusShift.objects.filter(pk=shift.pk).update(closed_at=timezone.now())
        self.declare('150.00')
        self.assertEqual(ShiftDeclaration.objects.get().shift_id, shift.pk)

    def test_amount_validation(self):
        for bad in (-1, '-0.01', 'abc', 'NaN', 'Infinity', '10.001', '99999999999', None, ''):
            self.declare(bad, expect=400)
        self.declare('0')                                      # nothing collected is a real answer
        self.assertEqual(ShiftDeclaration.objects.get().amount, D('0'))

    def test_no_shift_means_nothing_to_close(self):
        BusShift.objects.all().delete()
        self.declare('10', expect=404)


class RemittanceTests(CashWorld, TestCase):
    def setUp(self):
        self.make_cash_world()
        self.count(seats=5)
        self.declare('500.00')

    def totals(self):
        row = BusCashBalance.objects.get(bus=self.driver.bus)
        return row.declared_total, row.confirmed_total

    def test_a_claim_does_not_reduce_what_is_owed_until_the_manager_confirms(self):
        r = self.remit('500.00')
        self.assertEqual(r['status'], 'claimed')
        self.assertEqual(r['fleet_number'], self.driver.bus.bus_number)
        self.assertEqual(self.totals()[1], D('0'))
        self.assertEqual(self.confirm(r['id'])['status'], 'confirmed')
        self.assertEqual(self.totals()[1], D('500.00'))

    def test_the_same_code_twice_is_one_remittance(self):
        first = self.remit('200.00')
        again = self.remit('200.00', expect=200)
        self.assertEqual(again['id'], first['id'])
        self.assertEqual(CashRemittance.objects.count(), 1)
        self.confirm(first['id'])
        self.remit('200.00', expect=200)
        self.assertEqual(self.totals()[1], D('200.00'))

    def test_the_same_code_for_another_amount_or_bus_is_refused(self):
        self.remit('200.00')
        self.remit('300.00', expect=409)
        rival = self.bus()
        self.remit('200.00', expect=409, client=self.api(rival.account))
        self.assertEqual(CashRemittance.objects.count(), 1)

    def test_a_confirmed_row_is_counted_once_however_many_times_it_is_confirmed(self):
        r = self.remit('200.00')
        for _ in range(3):
            self.confirm(r['id'])
        self.assertEqual(self.totals()[1], D('200.00'))

    def test_reject_and_the_one_way_rule(self):
        a = self.remit('100.00', ref='AAAAAAAAA1')
        b = self.remit('100.00', ref='BBBBBBBBB2')
        self.assertEqual(self.api(self.manager).post(f'/api/fleet/remittance/{a["id"]}/reject/', {},
                                                     format='json').json()['status'], 'rejected')
        self.confirm(a['id'], expect=409)
        self.confirm(b['id'])
        self.assertEqual(self.api(self.manager).post(f'/api/fleet/remittance/{b["id"]}/reject/', {},
                                                     format='json').status_code, 409)
        self.assertEqual(self.totals()[1], D('100.00'))

    def test_code_and_amount_validation(self):
        for ref in ('abc', '123456789', '12345678901', 'ABCDEFGHI!', 'ABCDE FGHI', '', None, 'ÀBCDEFGHIJ'):
            self.remit('10', ref=ref, expect=400)
        for amount in (0, '0.00', -5, 'x', 'NaN', '1.234', None):
            self.remit(amount, ref='ZZZZZZZZZ9', expect=400)
        self.assertFalse(CashRemittance.objects.exists())
        self.assertEqual(self.remit('10', ref=' qwe1234abc ')['mpesa_ref'], REF)   # trimmed and upper-cased

    def test_manager_marks_cash_received_in_one_step(self):
        r = self.api(self.manager).post('/api/fleet/remittance/mark-received/',
                                        {'fleet_number': self.fleet.lower(), 'amount': '120.00'}, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()['status'], r.json()['mpesa_ref']), ('confirmed', ''))
        self.assertEqual(self.totals()[1], D('120.00'))
        for body in ({'fleet_number': 'NOPE', 'amount': '5'}, {'fleet_number': self.fleet, 'amount': '0'},
                     {'fleet_number': self.fleet, 'amount': '5', 'mpesa_ref': 'short'}):
            self.assertIn(self.api(self.manager).post('/api/fleet/remittance/mark-received/', body,
                                                      format='json').status_code, (400, 404), body)

    def test_a_rival_company_may_reuse_a_code_but_not_touch_ours(self):
        self.remit('200.00')
        from companies.models import Company
        other = Company.objects.create(name='Beta', areas_served='Nairobi')
        rival_bus = self.bus(other)
        CashRemittance.objects.create(company=other, bus=rival_bus.bus, amount=D(5), mpesa_ref=REF)
        self.assertEqual(CashRemittance.objects.filter(mpesa_ref=REF).count(), 2)
        with self.assertRaises(IntegrityError), transaction.atomic():
            CashRemittance.objects.create(company=other, bus=rival_bus.bus, amount=D(6), mpesa_ref=REF)


class GateTests(CashWorld, TestCase):
    def owe(self, amount):
        BusCashBalance.objects.update_or_create(bus=self.driver.bus, defaults={'declared_total': D(amount)})

    def test_gate_off_never_blocks_and_costs_no_query(self):
        self.make_cash_world(gate=False)
        self.owe(99999)
        self.fix(self.driver, 0, at=0)
        self.assertEqual(self.entry(self.driver).state, 'present')
        row = self.driver.__class__.objects.select_related('company', 'company__fleet_settings').get(pk=self.driver.pk)
        with CaptureQueriesContext(connection) as q:
            self.assertIsNone(cash.gate(row.company.fleet_settings, row.bus_id))
        self.assertEqual(len(q), 0)

    def test_gate_on_blocks_reserve_and_arrival_above_the_limit_only(self):
        self.make_cash_world(gate=True, limit=500)
        self.owe(501)
        self.fix(self.driver, 0, at=0)                         # drives into the stage: not admitted
        self.assertIsNone(self.entry(self.driver))
        event = QueueEvent.objects.get(kind='blocked_cash')
        self.assertIn('501', event.reason)
        r = self.reserve(self.driver, 0, at=5, expect=409)
        self.assertIn('Remit your cash first', r.json()['error'])
        self.owe(500)                                          # exactly the limit is allowed
        self.fix(self.driver, 0, at=10)                        # standing there: the next fix joins
        self.assertEqual(self.entry(self.driver).state, 'present')

    def test_confirming_a_remittance_lifts_the_block(self):
        self.make_cash_world(gate=True, limit=0)
        self.owe(300)
        self.reserve(self.driver, 0, at=0, expect=409)
        status = self.api(self.driver.account).get('/api/fleet/queue/').json()
        self.assertIn('Remit your cash first', status['cash_block'])
        r = CashRemittance.objects.create(company=self.company, bus=self.driver.bus, amount=D(300))
        self.confirm(r.pk)
        self.fix(self.driver, 0, at=20)                        # standing there: the next fix joins
        self.assertEqual(self.entry(self.driver).state, 'present')
        self.assertIsNone(self.api(self.driver.account).get('/api/fleet/queue/').json().get('cash_block'))

    def test_an_operator_can_admit_a_blocked_bus_and_the_override_is_logged(self):
        self.make_cash_world(gate=True, limit=100)
        self.owe(900)
        r = self.api(self.operator).post(
            f'/api/fleet/stages/{self.stage.pk}/override/',
            {'action': 'admit', 'bus_id': self.driver.bus_id, 'reason': 'Manager said let it in'}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        ev = QueueEvent.objects.get(kind='override_admit')
        self.assertEqual(ev.actor_id, self.operator.pk)
        self.assertIn('cash gate overridden', ev.reason)
        self.assertIn('Manager said let it in', ev.reason)
        self.assertTrue(StageQueueEntry.objects.filter(bus=self.driver.bus, state='present').exists())

    def test_an_admit_that_was_not_blocked_has_the_plain_reason(self):
        self.make_cash_world(gate=True, limit=100)
        self.api(self.operator).post(f'/api/fleet/stages/{self.stage.pk}/override/',
                                     {'action': 'admit', 'bus_id': self.driver.bus_id, 'reason': 'Normal admit'},
                                     format='json')
        self.assertEqual(QueueEvent.objects.get(kind='override_admit').reason, 'Normal admit')


class RoleMatrixTests(CashWorld, TestCase):
    def setUp(self):
        self.make_cash_world()
        self.count(seats=5)
        self.declare('300.00')
        self.claim = self.remit('300.00')
        self.pax_user = self.staff('passenger')

    def status(self, user, method, url, body=None):
        client = self.api(user)
        return getattr(client, method)(url, body or {}, format='json').status_code

    def test_only_the_manager_confirms_or_rejects_or_marks_money(self):
        confirm = f'/api/fleet/remittance/{self.claim["id"]}/confirm/'
        reject = f'/api/fleet/remittance/{self.claim["id"]}/reject/'
        mark = {'fleet_number': self.fleet, 'amount': '10'}
        for who in (self.operator, self.auditor, self.driver.account, self.pax_user):
            self.assertEqual(self.status(who, 'post', confirm), 403, who.role)
            self.assertEqual(self.status(who, 'post', reject), 403, who.role)
            self.assertEqual(self.status(who, 'post', '/api/fleet/remittance/mark-received/', mark), 403, who.role)
        self.assertEqual(CashRemittance.objects.get().status, 'claimed')
        self.assertEqual(self.status(self.manager, 'post', confirm), 200)

    def test_the_desk_is_for_the_manager_and_the_read_only_auditor(self):
        url = f'/api/fleet/desk/?fleet={self.fleet}'
        self.assertEqual(self.status(self.manager, 'get', url), 200)
        self.assertEqual(self.status(self.auditor, 'get', url), 200)
        for who in (self.operator, self.driver.account, self.pax_user):
            self.assertEqual(self.status(who, 'get', url), 403, who.role)
        self.assertEqual(self.status(self.auditor, 'post', url), 405)
        self.assertEqual(self.api(self.auditor).get(url).json()['totals']['declared'], '300.00')

    def test_operators_spot_check_counts_but_auditors_cannot(self):
        body = {'trip_id': self.trip.pk, 'counted': 5}
        self.assertEqual(self.status(self.operator, 'post', '/api/fleet/spot-check/', body), 201)
        for who in (self.auditor, self.driver.account, self.pax_user):
            self.assertEqual(self.status(who, 'post', '/api/fleet/spot-check/', body), 403, who.role)

    def test_a_spot_check_never_moves_a_count_or_any_money(self):
        before = (list(ShiftCashEntry.objects.values()), BusCashBalance.objects.values_list(
            'declared_total', 'confirmed_total').get())
        self.api(self.operator).post('/api/fleet/spot-check/',
                                     {'trip_id': self.trip.pk, 'counted': 9, 'note': 'Standing riders'}, format='json')
        self.assertEqual(before, (list(ShiftCashEntry.objects.values()), BusCashBalance.objects.values_list(
            'declared_total', 'confirmed_total').get()))
        spot = self.desk()['trips'][0]['spot_checks'][0]
        self.assertEqual((spot['counted'], spot['conductor_count']), (9, 5))

    def test_a_mismatched_spot_check_must_say_why(self):
        client = self.api(self.operator)
        r = client.post('/api/fleet/spot-check/', {'trip_id': self.trip.pk, 'counted': 9}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(CashSpotCheck.objects.exists())
        for bad in (0, 61, 'x'):
            self.assertEqual(client.post('/api/fleet/spot-check/', {'trip_id': self.trip.pk, 'counted': bad},
                                         format='json').status_code, 400)
        with self.assertRaises(IntegrityError), transaction.atomic():   # the database says no as well
            CashSpotCheck.objects.create(trip=self.trip, counted=9, system_expected=5, note='')
        with self.assertRaises(IntegrityError), transaction.atomic():
            CashSpotCheck.objects.create(trip=self.trip, counted=9, system_expected=None, note='')

    def test_only_conductors_count_declare_and_remit(self):
        for who in (self.manager, self.operator, self.auditor, self.pax_user):
            self.assertEqual(self.status(who, 'post', '/api/fleet/shift/count/',
                                         {'trip_id': self.trip.pk, 'seats': 3}), 404, who.role)
            self.assertEqual(self.status(who, 'post', '/api/fleet/shift/close/', {'amount': '1'}), 404, who.role)
            self.assertEqual(self.status(who, 'post', '/api/fleet/remit/', {'amount': '1', 'mpesa_ref': REF}),
                             404, who.role)
            self.assertEqual(self.status(who, 'get', '/api/fleet/shift/'), 404, who.role)

    def test_fares_are_read_by_staff_and_written_by_the_manager(self):
        url = f'/api/fleet/routes/{self.route.pk}/fares/'
        for who in (self.manager, self.operator, self.auditor):
            self.assertEqual(self.status(who, 'get', url), 200, who.role)
        for who in (self.operator, self.auditor, self.driver.account, self.pax_user):
            self.assertIn(self.status(who, 'put', url, {'fares': []}), (403, 404), who.role)
        self.assertEqual(RouteStopFare.objects.count(), 3)

    def test_another_companys_manager_sees_and_changes_nothing_here(self):
        from companies.models import Company
        other = Company.objects.create(name='Beta', areas_served='Nairobi')
        rival = self.staff('company_manager', company=other)
        self.assertEqual(self.status(rival, 'get', '/api/fleet/desk/?fleet=KB001'), 404)
        self.assertEqual(self.status(rival, 'post', f'/api/fleet/remittance/{self.claim["id"]}/confirm/'), 404)
        self.assertEqual(self.status(rival, 'get', f'/api/fleet/routes/{self.route.pk}/fares/'), 404)
        self.assertEqual(self.status(rival, 'post', '/api/fleet/remittance/mark-received/',
                                     {'fleet_number': self.fleet, 'amount': '5'}), 404)
        self.assertEqual(self.status(rival, 'post', '/api/fleet/spot-check/',
                                     {'trip_id': self.trip.pk, 'counted': 5}), 404)
        self.assertEqual(CashRemittance.objects.get().status, 'claimed')

    def test_a_conductor_cannot_count_or_remit_for_another_bus(self):
        other = self.bus()
        self.count(self.make_trip(driver=other), seats=2, expect=404)
        self.assertEqual(CashRemittance.objects.get().bus_id, self.driver.bus_id)


class FareTests(CashWorld, TestCase):
    def setUp(self):
        self.make_cash_world()
        self.url = f'/api/fleet/routes/{self.route.pk}/fares/'

    def put(self, fares, expect=200):
        r = self.api(self.manager).put(self.url, {'fares': fares}, format='json')
        self.assertEqual(r.status_code, expect, r.content)
        return r

    def pair(self, a, b, fare):
        return {'from_stage': a.pk, 'to_stage': b.pk, 'fare': fare}

    def test_changes_and_removals_are_audited(self):
        self.put([self.pair(self.stage, self.mid, '45.00'), self.pair(self.stage, self.end, '70.00')])
        by = {(c.from_stage_id, c.to_stage_id): (c.old_fare, c.new_fare) for c in FareChange.objects.all()}
        self.assertEqual(by[(self.stage.pk, self.mid.pk)], (D('40.00'), D('45.00')))
        self.assertEqual(by[(self.mid.pk, self.end.pk)], (D('50.00'), None))
        self.assertNotIn((self.stage.pk, self.end.pk), by)     # untouched
        self.assertEqual(RouteStopFare.objects.count(), 2)
        self.assertTrue(all(c.actor_id == self.manager.pk for c in FareChange.objects.all()))

    def test_validation(self):
        for bad in ('0', '-5', 'x', '1.999', None):
            self.put([self.pair(self.stage, self.mid, bad)], expect=400)
        self.put([self.pair(self.mid, self.stage, '10')], expect=400)             # backwards
        self.put([self.pair(self.stage, self.stage, '10')], expect=400)
        self.put([self.pair(self.stage, self.mid, '10'), self.pair(self.stage, self.mid, '12')], expect=400)
        self.put([{'from_stage': 99999999, 'to_stage': self.mid.pk, 'fare': '10'}], expect=400)
        self.put('nope', expect=400)
        self.assertEqual(RouteStopFare.objects.count(), 3)
        self.assertFalse(FareChange.objects.exists())

    def test_a_fare_change_does_not_rewrite_counted_cash(self):
        self.count(seats=2, from_stage_id=self.stage.pk, to_stage_id=self.mid.pk)
        self.put([self.pair(self.stage, self.mid, '999.00')])
        self.assertEqual(ShiftCashEntry.objects.get().fare, D('40.00'))


class DeskTests(CashWorld, TestCase):
    def setUp(self):
        self.make_cash_world()

    def busy_day(self):
        t2 = self.make_trip(hours=1, status='completed')
        t3 = self.make_trip(hours=2, status='departed')
        self.make_trip(hours=3)                                # never counted
        self.book(self.trip, 4, 'digital')
        self.book(self.trip, 1, 'wallet', pay='refunded')
        self.book(t2, 3, 'digital')
        self.book(t2, 2, 'cash')
        self.book(t3, 6, 'wallet')
        a = self.count(seats=9)
        self.count(seats=10, corrects_id=a['id'])
        self.count(t2, seats=7, from_stage_id=self.stage.pk, to_stage_id=self.mid.pk)
        self.count(t2, seats=2, from_stage_id=self.mid.pk, to_stage_id=self.end.pk)
        self.count(t3, seats=6)
        self.declare('777.00')
        self.declare('800.00', correct=True)
        r = self.remit('300.00')
        self.confirm(r['id'])
        self.remit('120.00', ref='PENDING001')
        self.api(self.manager).post('/api/fleet/remittance/mark-received/',
                                    {'fleet_number': self.fleet, 'amount': '50.00'}, format='json')

    def test_desk_totals_equal_the_sum_of_the_ledger_entries(self):
        self.busy_day()
        self.assertEqual(ledger_problems(self.driver.bus, timezone.localdate()), [])
        out = self.desk()
        t = out['totals']
        self.assertEqual((t['trips'], t['trips_uncounted']), (4, 1))
        self.assertEqual(D(t['declared']), D('800.00'))
        self.assertEqual(D(t['remitted']), D('350.00'))
        self.assertEqual(D(t['outstanding']), D('450.00'))
        self.assertEqual([r['status'] for r in out['remittances']].count('claimed'), 1)

    def test_other_days_do_not_leak_into_this_one(self):
        self.busy_day()
        other = self.make_trip(hours=-48)
        self.count(other, seats=3)
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        out = self.desk(date=tomorrow)
        self.assertEqual((out['totals']['trips'], out['totals']['declared'], out['totals']['remitted']), (0, None, '0.00'))
        # what the bus owes does not reset at midnight: 450 declared-unconfirmed + 3 counted seats at 100 never declared
        self.assertEqual(out['totals']['outstanding'], '750.00')
        self.assertEqual(ledger_problems(self.driver.bus, timezone.localdate()), [])

    def test_fleet_number_is_found_however_it_is_typed(self):
        for typed in (self.fleet, self.fleet.lower(), f' {self.fleet[:2]}-{self.fleet[2:]} ', ' '.join(self.fleet)):
            self.assertEqual(self.desk(fleet=typed)['bus']['id'], self.driver.bus_id, typed)

    def test_bad_input(self):
        self.desk(fleet='NOPE', expect=404)
        self.desk(fleet='', expect=404)
        self.desk(fleet='x' * 200, expect=404)
        self.desk(date='30-11-2026', expect=400)
        self.desk(date='2026-13-45', expect=400)
        r = self.api(self.manager).get('/api/fleet/desk/')
        self.assertEqual(r.status_code, 404)

    def test_a_bus_of_another_company_is_a_404_not_a_leak(self):
        from companies.models import Company
        other = Company.objects.create(name='Beta', areas_served='Nairobi')
        rival = self.bus(other)
        self.desk(fleet=rival.bus.bus_number, expect=404)

    def test_desk_stays_inside_its_query_budget_and_a_second(self):
        self.busy_day()
        self.desk()                                            # warm
        with CaptureQueriesContext(connection) as q:
            start = time.perf_counter()
            self.desk()
            took = time.perf_counter() - start
        self.assertLessEqual(len(app_queries(q)), 11, [x['sql'][:90] for x in app_queries(q)])  # +1: USSD payments
        self.assertLess(took, 1.0)

    def test_desk_query_count_does_not_grow_with_the_day(self):
        self.busy_day()
        with CaptureQueriesContext(connection) as small:
            self.desk()
        for h in range(4, 12):
            t = self.make_trip(hours=h, status='completed')
            self.book(t, 2, 'digital')
            self.count(t, seats=4)
        with CaptureQueriesContext(connection) as big:
            self.desk()
        self.assertEqual(len(app_queries(big)), len(app_queries(small)))

    def test_conductor_screen_and_cash_endpoints_are_budgeted_too(self):
        self.busy_day()
        with CaptureQueriesContext(connection) as q:
            r = self.cond.get('/api/fleet/shift/')
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(app_queries(q)), 10, [x['sql'][:90] for x in app_queries(q)])
        with CaptureQueriesContext(connection) as q:
            self.api(self.manager).get('/api/fleet/remittances/')
        self.assertLessEqual(len(app_queries(q)), 2)

    def test_the_conductor_sees_their_own_day_and_the_pay_reference(self):
        self.busy_day()
        body = self.cond.get('/api/fleet/shift/').json()
        self.assertEqual(body['pay_reference'], self.fleet)
        self.assertEqual(D(body['outstanding']), D('450.00'))
        self.assertEqual(len(body['trips']), 4)
        self.assertTrue(any(t['counts'] for t in body['trips']))
        self.assertEqual(body['shift']['declared'], '800.00')


@unittest.skipUnless(connection.vendor == 'postgresql', 'needs real row locks')
class CashRaceTests(CashWorld, TransactionTestCase):
    def setUp(self):
        self.make_cash_world()
        self.count(seats=4)
        self.declare('400.00')

    def test_the_same_code_sent_twice_at_once_is_one_remittance(self):
        body = {'amount': '150.00', 'mpesa_ref': REF}
        results, errors = race([lambda: self.cond.post('/api/fleet/remit/', body, format='json').status_code
                                for _ in range(4)])
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [200, 200, 200, 201])
        self.assertEqual(CashRemittance.objects.count(), 1)

    def test_confirming_at_once_counts_the_money_once(self):
        r = self.remit('150.00')
        url = f'/api/fleet/remittance/{r["id"]}/confirm/'
        results, errors = race([lambda: self.api(self.manager).post(url, {}, format='json').status_code
                                for _ in range(4)])
        self.assertEqual((errors, results), ([], [200] * 4))
        self.assertEqual(BusCashBalance.objects.get().confirmed_total, D('150.00'))

    def test_a_double_tapped_count_is_one_entry(self):
        body = {'trip_id': self.make_trip(hours=1).pk, 'seats': 5}
        results, errors = race([lambda: self.cond.post('/api/fleet/shift/count/', body, format='json').status_code
                                for _ in range(4)])
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [201, 409, 409, 409])
