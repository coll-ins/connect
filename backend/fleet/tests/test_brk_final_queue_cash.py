"""Final breaker: seams between the stage queue (P2) and cash accounting (P3).
Each test asserts the SAFE behaviour; a failure is a live bug."""
from datetime import timedelta
from decimal import Decimal as D

from django.test import TestCase

from fleet import cash, queue
from fleet.models import LIVE, BusShift, QueueEvent, StageQueueEntry

from .test_cash import CashWorld


class FinalSeams(CashWorld, TestCase):
    def setUp(self):
        self.make_cash_world(gate=True, limit=100)

    def owe(self, driver, amount='500.00'):
        cash._bump(driver.bus_id, declared=D(amount))

    def live(self):
        return StageQueueEntry.objects.filter(state__in=LIVE).count()

    def test_blocked_bus_standing_at_stage_logs_one_event_not_one_per_fix(self):
        self.owe(self.driver)
        for i in range(12):
            self.fix(self.driver, 0, at=30 * i)
        self.assertEqual(self.live(), 0)
        n = QueueEvent.objects.filter(kind='blocked_cash').count()
        self.assertLessEqual(n, 1, f'{n} blocked_cash rows for one arrival')

    def test_bus_that_pays_while_standing_at_the_stage_gets_in_on_next_fix(self):
        self.owe(self.driver)
        self.fix(self.driver, 0, at=0)
        self.assertEqual(self.live(), 0)
        cash.mark_received(self.driver.bus, self.manager, D('500.00'))
        self.fix(self.driver, 0, at=60)
        self.assertEqual(self.live(), 1, 'debt cleared, bus still at the stage, but never joins until it leaves and returns')

    def test_admit_over_the_gate_is_logged_and_fits_the_reason_column(self):
        self.owe(self.driver, '99999999.99')
        self.settings.cash_gate_limit = D('99999999.00')
        self.settings.save()
        self.owe(self.driver, '0')
        queue.override(self.settings, self.stage, self.operator, 'admit', 'x' * 200, bus_id=self.driver.bus_id)
        ev = QueueEvent.objects.get(kind='override_admit')
        self.assertIn('cash gate overridden', ev.reason)
        self.assertLessEqual(len(ev.reason), 200)

    def test_reserve_is_refused_when_blocked_even_inside_the_radius(self):
        self.owe(self.driver)
        self.fix(self.driver, 0, at=0)
        row = type(self.driver).objects.get(pk=self.driver.pk)
        with self.frozen(), self.assertRaises(queue.QueueError):
            queue.reserve(self.settings, row, self.stage, self.manager)

    def test_declaration_after_trip_end_lands_on_the_shift_that_holds_the_counts(self):
        self.settings.cash_gate_enabled = False  # with the gate on, a bus owing its counted cash cannot join
        self.settings.save()
        self.count(seats=5)
        s1 = BusShift.objects.get()
        queue.close_shift_for_trip(self.trip)          # trip end
        self.fix(self.driver, 0, at=10)                # bus returns to the stage, joins, new shift
        self.assertEqual(BusShift.objects.count(), 2)
        self.declare('500.00')
        s1.refresh_from_db()
        self.assertTrue(s1.declarations.exists(), 'cash for the counted trip was declared on the empty next shift')

    def test_stale_closed_shift_loses_the_undeclared_flag_once_declared(self):
        self.count(seats=5)
        s = BusShift.objects.get()
        BusShift.objects.filter(pk=s.pk).update(opened_at=self.now - timedelta(hours=20))
        queue.close_stale_shifts(self.now)
        self.declare('200.00', shift_id=s.pk)
        s.refresh_from_db()
        self.assertFalse(s.undeclared, 'declared shift still flagged undeclared')

    def test_never_declaring_does_not_leave_the_gate_open(self):
        """Seats counted and cash expected, nothing declared: outstanding is 0 so the gate passes."""
        self.count(seats=14)
        self.assertGreater(cash.outstanding(self.driver.bus_id), 100,
                           'a conductor who counts and never declares is never blocked')

    def test_turning_the_queue_off_keeps_shifts_and_cash_and_lapses_entries(self):
        self.fix(self.driver, 0, at=0)
        self.count(seats=3)
        self.settings.queue_enabled = False
        self.settings.save()
        queue.clear(self.settings)
        self.assertEqual(self.live(), 0)
        self.assertEqual(BusShift.objects.filter(closed_at__isnull=True).count(), 1)
        self.declare('120.00')
        self.assertEqual(cash.outstanding(self.driver.bus_id), D('120.00'))

    def test_front_alarm_lapse_with_two_buses_lets_the_bus_back_in_when_signal_returns(self):
        a, b, c = self.driver, self.bus(), self.bus()
        self.settings.cash_gate_enabled = False
        self.settings.save()
        for i, d in enumerate((c, a, b)):
            self.fix(d, 0, at=i)
        # c (front) leaves; a is promoted and never answers, then its phone dies
        self.fix(c, 400, at=10)
        self.fix(c, 600, at=20)
        with self.frozen():
            queue.advance_all(self.now)
        self.at(500)
        self.fix(b, 0, at=500)
        with self.frozen():
            queue.advance_all(self.now)
        in_queue = set(StageQueueEntry.objects.filter(state__in=LIVE).values_list('bus_id', flat=True))
        if a.bus_id in in_queue:
            self.skipTest('alarm demotion did not lapse the bus in this layout')
        self.fix(a, 0, at=520)
        in_queue = set(StageQueueEntry.objects.filter(state__in=LIVE).values_list('bus_id', flat=True))
        self.assertIn(a.bus_id, in_queue, 'bus standing at the stage with GPS back is not in the queue')
