"""P3 breaker fixes: money that must not be overpaid or booked twice, and the counts that must fit the bus."""
import unittest
import uuid
from decimal import Decimal

from django.db import connection
from django.test import TestCase, TransactionTestCase

from fleet import cash
from fleet.models import CashRemittance

from .test_cash import CashWorld
from .test_queue_races import race

D = Decimal


class CashFixTests(CashWorld, TestCase):
    def setUp(self):
        self.make_cash_world()

    def mark(self, amount, **extra):
        return self.api(self.manager).post('/api/fleet/remittance/mark-received/',
                                           {'fleet_number': self.fleet, 'amount': amount, **extra}, format='json')

    def test_desk_dates_are_bounded(self):
        for d, code in (('2000-01-01', 200), ('2100-12-31', 200), ('1999-12-31', 400), ('2101-01-01', 400)):
            r = self.api(self.manager).get('/api/fleet/desk/', {'fleet': self.fleet, 'date': d})
            self.assertEqual(r.status_code, code, d)

    def test_zero_seats_only_corrects(self):
        self.count(seats=0, expect=400)
        e = self.count(seats=5)
        self.count(seats=0, expect=201, corrects_id=e['id'])
        self.assertTrue(self.desk()['trips'][0]['uncounted'])

    def test_counts_across_stop_pairs_share_the_capacity(self):
        self.count(seats=10)
        self.count(seats=5, from_stage_id=self.stage.pk, to_stage_id=self.end.pk, expect=400)
        self.count(seats=4, from_stage_id=self.stage.pk, to_stage_id=self.end.pk)

    def test_a_correction_may_grow_up_to_capacity(self):
        e = self.count(seats=10)
        self.count(seats=15, corrects_id=e['id'], expect=400)
        self.count(seats=14, corrects_id=e['id'])

    def test_mark_received_cannot_exceed_what_is_owed(self):
        self.count(seats=3)
        self.declare('120.00')
        self.assertEqual(self.mark('120.01').status_code, 400)
        self.assertEqual(self.mark('120.00').status_code, 201)
        self.assertEqual(cash.outstanding(self.driver.bus_id), 0)

    def test_the_same_key_books_once_and_replays(self):
        self.count(seats=10)
        self.declare('500.00')
        key = str(uuid.uuid4())
        first, second = self.mark('200', idempotency_key=key), self.mark('200', idempotency_key=key)
        self.assertEqual((first.status_code, second.status_code), (201, 200))
        self.assertEqual(first.json()['id'], second.json()['id'])
        self.assertEqual(CashRemittance.objects.filter(bus=self.driver.bus).count(), 1)
        self.assertEqual(self.mark('300', idempotency_key=key).status_code, 409)

    def test_a_key_that_is_not_a_uuid_is_400(self):
        self.assertEqual(self.mark('5', idempotency_key='not-a-uuid').status_code, 400)

    def test_gate_ignores_credit(self):
        self.settings.cash_gate_enabled, self.settings.cash_gate_limit = True, D(100)
        self.settings.save()
        cash._bump(self.driver.bus_id, confirmed=D(900))
        self.assertIsNone(cash.gate(self.settings, self.driver.bus_id))
        cash._bump(self.driver.bus_id, declared=D(1000))
        self.assertIsNone(cash.gate(self.settings, self.driver.bus_id))
        cash._bump(self.driver.bus_id, declared=D(200))
        self.assertEqual(cash.gate(self.settings, self.driver.bus_id)['outstanding'], D(300))

    def test_a_cancelled_trip_that_was_counted_stays_on_the_desk_flagged(self):
        from companies.models import Trip
        self.count(seats=4)
        Trip.objects.filter(pk=self.trip.pk).update(status='cancelled')
        row = self.desk()['trips'][0]
        self.assertTrue(row['cancelled'])
        self.assertEqual(row['seats_counted'], 4)
        spare = self.make_trip(hours=3, status='cancelled')
        self.assertNotIn(spare.pk, [t['trip_id'] for t in self.desk()['trips']])


@unittest.skipUnless(connection.vendor == 'postgresql', 'needs real row locks')
class CashRaceTests(CashWorld, TransactionTestCase):
    def setUp(self):
        self.make_cash_world()

    def test_two_confirms_cannot_overpay_one_debt(self):
        self.count(seats=3)
        self.declare('100.00')
        a = self.remit('100.00', ref='AAAAAAAAA1')['id']
        b = self.remit('100.00', ref='BBBBBBBBB2')['id']
        results, errors = race([lambda: self.api(self.manager).post(f'/api/fleet/remittance/{a}/confirm/', {}, format='json').status_code,
                                lambda: self.api(self.manager).post(f'/api/fleet/remittance/{b}/confirm/', {}, format='json').status_code])
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [200, 400])
        self.assertEqual(cash.outstanding(self.driver.bus_id), 0)

    def test_two_counts_cannot_overfill_the_trip(self):
        def at(to):
            return lambda: self.cond.post('/api/fleet/shift/count/', {
                'trip_id': self.trip.pk, 'seats': 10, 'from_stage_id': self.stage.pk, 'to_stage_id': to.pk},
                format='json').status_code
        results, errors = race([at(self.mid), at(self.end)])
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [201, 400])
