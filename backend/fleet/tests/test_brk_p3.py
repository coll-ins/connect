"""Breaker P3: attacks on cash accounting and the fleet desk. Each test asserts the SAFE behaviour,
so a failing test is a live bug."""
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from companies.models import Trip
from fleet import cash
from fleet.models import CashRemittance, ShiftCashEntry

from .test_cash import CashWorld, app_queries, ledger_problems

D = Decimal


class BrkCash(CashWorld, TestCase):
    def setUp(self):
        self.make_cash_world()

    def test_extreme_dates_do_not_crash_the_desk(self):
        for d in ('0001-01-01', '9999-12-31'):
            r = self.api(self.manager).get('/api/fleet/desk/', {'fleet': self.fleet, 'date': d})
            self.assertLess(r.status_code, 500, f'date={d} -> {r.status_code}')

    def test_a_wrong_count_can_be_corrected_to_zero(self):
        e = self.count(seats=5)
        r = self.cond.post('/api/fleet/shift/count/', {'trip_id': self.trip.pk, 'seats': 0, 'corrects_id': e['id']},
                           format='json')
        self.assertEqual(r.status_code, 201, 'no way to zero a mistaken count; expected cash stays inflated')

    def test_overpaid_remittance_does_not_pre_pay_future_cash(self):
        """A confirmed overpayment makes outstanding negative; later cash then hides under the credit."""
        self.settings.cash_gate_enabled, self.settings.cash_gate_limit = True, D(100)
        self.settings.save()
        self.count(seats=3)
        self.declare('120.00')
        rid = self.remit('5000.00')['id']
        self.confirm(rid, expect=400)
        self.assertGreaterEqual(cash.outstanding(self.driver.bus_id), 0, 'negative outstanding = credit that evades the gate')

    def test_mark_received_twice_without_code_is_not_double_counted(self):
        self.count(seats=10)
        self.declare('500.00')
        for _ in range(2):
            self.api(self.manager).post('/api/fleet/remittance/mark-received/',
                                        {'fleet_number': self.fleet, 'amount': '500.00'}, format='json')
        self.assertEqual(CashRemittance.objects.filter(bus=self.driver.bus).count(), 1,
                         'a double click records the same cash twice')

    def test_counts_cannot_exceed_bus_capacity(self):
        self.count(seats=60, expect=400)

    def test_same_passengers_cannot_be_counted_again_under_a_stop_pair(self):
        self.count(seats=10)
        self.cond.post('/api/fleet/shift/count/', {'trip_id': self.trip.pk, 'seats': 10,
                           'from_stage_id': self.stage.pk, 'to_stage_id': self.end.pk}, format='json')
        total = sum(ShiftCashEntry.objects.filter(trip=self.trip, superseded_by__isnull=True).values_list('seats', flat=True))
        self.assertLessEqual(total, self.trip.capacity, f'{total} seats counted on a {self.trip.capacity}-seat trip')

    def test_cancelled_trip_after_count_keeps_its_declared_cash_visible(self):
        self.count(seats=4)
        self.declare('200.00')
        Trip.objects.filter(pk=self.trip.pk).update(status='cancelled')
        out = self.desk()
        self.assertEqual(out['totals']['variance'], str(D(200) - D(out['totals']['expected_cash'])))
        self.assertTrue(out['totals']['expected_cash'] != '0.00' or any(t['trip_id'] == self.trip.pk for t in out['trips']),
                        'counted cash for a cancelled trip vanished from expected while the declaration stays: false variance')

    def test_midnight_eat_trip_lands_on_its_eat_date(self):
        start, _ = cash.day_bounds(timezone.localdate())
        t = Trip.objects.create(route=self.route, driver=self.driver, bus=self.driver.bus, capacity=14,
                                departure_at=start + timedelta(minutes=30), status='boarding')
        out = self.desk(date=timezone.localdate().isoformat())
        self.assertIn(t.pk, [x['trip_id'] for x in out['trips']])
        prev = self.desk(date=(timezone.localdate() - timedelta(days=1)).isoformat())
        self.assertNotIn(t.pk, [x['trip_id'] for x in prev['trips']])

    def test_garbage_amounts_are_400_never_500(self):
        for amt in ('NaN', 'Infinity', '-1', '1e9', '10.005', '99999999999', '', None, [], {}, True):
            for url, body in (('/api/fleet/shift/close/', {'amount': amt}),
                              ('/api/fleet/remit/', {'amount': amt, 'mpesa_ref': 'ABCDE12345'})):
                r = self.cond.post(url, body, format='json')
                self.assertLess(r.status_code, 500, f'{url} {amt!r}')
                if amt in ('NaN', 'Infinity', '-1', '1e9', '10.005', '99999999999'):
                    self.assertEqual(r.status_code, 400, f'{url} {amt!r} accepted')

    def test_roles_cannot_touch_money(self):
        rid = self.remit('50.00')['id']
        for u in (self.operator, self.auditor):
            api = self.api(u)
            self.assertEqual(api.post(f'/api/fleet/remittance/{rid}/confirm/', {}, format='json').status_code, 403)
            self.assertEqual(api.post('/api/fleet/remittance/mark-received/',
                             {'fleet_number': self.fleet, 'amount': '5'}, format='json').status_code, 403)
        self.assertEqual(self.cond.post(f'/api/fleet/remittance/{rid}/confirm/', {}, format='json').status_code, 403)
        self.assertEqual(self.api(self.auditor).post('/api/fleet/spot-check/', {'trip_id': self.trip.pk, 'counted': 1,
                         'note': 'x'}, format='json').status_code, 403)
        self.assertEqual(self.api(self.operator).put(f'/api/fleet/routes/{self.route.pk}/fares/', {'fares': []},
                         format='json').status_code, 403)

    def test_confirm_reject_flips_are_refused_and_ledger_holds(self):
        self.count(seats=2)
        self.declare('80.00')
        rid = self.remit('80.00')['id']
        self.confirm(rid)
        self.api(self.manager).post(f'/api/fleet/remittance/{rid}/reject/', {}, format='json')
        self.assertEqual(CashRemittance.objects.get(pk=rid).status, 'confirmed')
        self.assertEqual(ledger_problems(self.driver.bus, timezone.localdate()), [])

    def test_desk_with_50_trips_has_a_flat_query_budget(self):
        for i in range(50):
            t = self.make_trip(hours=i % 10)
            self.book(t, 1)
        with CaptureQueriesContext(connection) as q:
            self.desk()
        self.assertLessEqual(len(app_queries(q)), 15, len(app_queries(q)))

    def test_refund_and_cash_mix_matches_ledger(self):
        self.count(seats=5)
        self.book(self.trip, 1, method='wallet')
        self.book(self.trip, 1, pay='refunded')
        self.book(self.trip, 1, method='cash')
        self.book(self.trip, 1, board=False)
        self.declare('120.00')
        self.assertEqual(ledger_problems(self.driver.bus, timezone.localdate()), [])
        t = self.desk()['totals']
        self.assertEqual(t['seats_cash'], 3)

