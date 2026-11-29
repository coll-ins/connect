"""P2 stage queue: grace math, promotion, reservations, overrides, cron, board, queue off."""
import time
from datetime import time as clock_time, timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from bookings.models import Booking
from companies.models import Trip
from fleet import queue
from fleet.models import BusShift, CompanyFleetSettings, QueueEvent, RouteTimeBand, StageQueueEntry

from .world import QueueWorld, north


class GraceMathTests(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()

    def test_grace_is_eta_times_1_25_plus_2_min_clamped_to_3_and_15_min(self):
        s = self.settings
        self.assertEqual(queue.eta_s(self.stage, 500), 156)       # 500 m * 1.3 at 15 km/h
        self.assertEqual(queue.grace_s(s, 156), 315)
        self.assertEqual(queue.grace_s(s, 0), 180)
        self.assertEqual(queue.grace_s(s, 5000), 900)
        self.assertEqual(queue.eta_s(self.stage, 100), 0)         # inside the radius

    def test_heavy_traffic_near_the_stage_slows_the_eta(self):
        seg = [{'level': 'heavy', 'coordinates': [[north(300)[1], north(300)[0]]]}]
        with mock.patch('drivers.traffic.route_traffic', return_value=seg):
            self.assertEqual(queue.eta_s(self.stage, 500), int(500 * 1.3 / (6 / 3.6)))
        with mock.patch('drivers.traffic.route_traffic', side_effect=RuntimeError):
            self.assertEqual(queue.eta_s(self.stage, 500), 156)   # traffic down: fallback speed

    def line_with_remote(self, metres, extra=False):
        """A and B at the stage, C reserved `metres` away (spot 3), optionally D behind
        it (self.d); A then leaves at t=10. Fleet numbers KB001..KB004 in that order."""
        a, b, c = self.bus(), self.bus(), self.bus()
        self.fix(a, 0, at=0)
        self.fix(b, 20, at=1)
        self.reserve(c, metres, at=5)
        if extra:
            self.d = self.bus()
            self.reserve(self.d, metres + 100, at=6)
        self.fix(a, 0, at=8)
        self.fix(a, 300, at=10)                                   # past radius + 100 m: gone
        self.assertEqual(self.entry(a).state, 'departed')
        self.assertEqual(self.entry(c).state, 'queued')
        return a, b, c

    def test_bus_500_m_away_held_at_a_red_light_is_not_demoted(self):
        a, b, c = self.line_with_remote(500, extra=True)
        e = self.entry(c)
        self.assertEqual(self.secs(e.grace_until), 10 + 315)
        for t in range(30, 151, 20):                              # two minutes at the light
            self.fix(c, 500, at=t)
        d = 500
        t = 150
        while d > 0:                                              # then 15 km/h to the stage
            t += 20
            d = max(0, d - 83)
            self.fix(c, d, at=t)
        e = self.entry(c)
        self.assertEqual(e.state, 'present')
        self.assertEqual(self.line()[:2], [('KB002', 'present'), ('KB003', 'present')])
        self.assertFalse(QueueEvent.objects.filter(kind='demoted').exists())

    def test_bus_500_m_away_that_never_comes_is_demoted_to_the_bottom(self):
        a, b, c = self.line_with_remote(500, extra=True)
        for t in range(40, 330, 30):
            self.fix(b, 20, at=t)                 # the front bus at the stage keeps pinging
            self.fix(c, 500, at=t)
        self.assertEqual(self.entry(c).state, 'queued')
        self.fix(c, 500, at=326)
        self.assertEqual(self.line(), [('KB002', 'present'), ('KB004', 'queued'), ('KB003', 'reserved')])
        ev = QueueEvent.objects.get(kind='demoted')
        self.assertEqual((ev.from_rank, ev.to_rank, ev.bus_id), (2, 3, c.bus_id))

    def test_bus_2_km_away_stuck_at_a_junction_then_driving_in_is_not_demoted(self):
        a, b, c = self.line_with_remote(2000, extra=True)
        self.assertEqual(self.secs(self.entry(c).grace_until), 10 + 900)
        for t in range(40, 251, 30):                              # four minutes stuck
            self.fix(c, 2000, at=t)
        d, t = 2000, 250
        while d > 0:
            t += 20
            d = max(0, d - 83)
            self.fix(c, d, at=t)
            self.assertNotEqual(self.entry(c).state, 'reserved', f'demoted at t={t}, {d} m out')
        self.assertLess(t, 910)
        self.assertEqual(self.entry(c).state, 'present')

    def test_no_signal_freezes_the_timer_and_hard_demotes_after_20_min(self):
        a, b, c = self.line_with_remote(1000, extra=True)
        e = self.entry(c)
        self.assertEqual(self.secs(e.grace_until), 10 + 510)
        self.assertEqual(self.secs(e.last_fix_at), 5)
        self.advance(at=400)                                      # past the deadline, but no signal
        self.assertEqual(self.entry(c).state, 'queued')
        with self.frozen():
            body = self.api(self.staff('company_operator')).get(f'/api/fleet/stages/{self.stage.pk}/board/').json()
        row = next(r for r in body['entries'] if r['fleet_number'] == 'KB003')
        self.assertTrue(row['no_signal'])
        self.assertEqual(row['grace_left_s'], 520 - 185)          # frozen 180 s after the last fix
        self.advance(at=5 + 1199)
        self.assertEqual(self.entry(c).state, 'queued')
        self.advance(at=5 + 1200)
        # Demoted once; every bus in this line is silent, so none can hold a top place and c is released.
        self.assertEqual(QueueEvent.objects.filter(kind='demoted', bus_id=c.bus_id).count(), 1)
        self.assertEqual(self.entry(c).state, 'lapsed')
        self.assertFalse(self.advance(at=5 + 1200))

    def test_signal_back_gives_back_the_time_without_signal(self):
        a, b, c = self.line_with_remote(1000, extra=True)
        self.fix(c, 1000, at=600)                                 # 595 s gap, 415 s of it frozen
        e = self.entry(c)
        self.assertEqual(e.state, 'queued')
        self.assertEqual(self.secs(e.grace_until), 520 + 415)
        self.assertEqual(queue.grace_left_s(e, self.now), 335)

    def test_closing_in_extends_once_to_the_cap(self):
        a, b, c = self.line_with_remote(1000)
        self.fix(c, 950, at=110)
        self.fix(c, 900, at=210)
        self.assertEqual(self.secs(self.entry(c).grace_until), 520)
        self.fix(c, 600, at=310)                                  # 40% closer in 5 min
        e = self.entry(c)
        self.assertTrue(e.grace_extended)
        self.assertEqual(self.secs(e.grace_until), 10 + 900)
        self.assertEqual(QueueEvent.objects.filter(kind='extended').count(), 1)
        self.fix(c, 500, at=370)                                  # still closing in: the extension stays
        self.assertEqual(self.secs(self.entry(c).grace_until), 10 + 900)
        for t in (430, 490, 550, 610, 670):                       # then parks 500 m out: the deadline follows the ETA
            self.fix(c, 500, at=t)
        self.assertEqual(self.secs(self.entry(c).grace_until), 430 + 315)
        self.assertEqual(QueueEvent.objects.filter(kind='extended').count(), 1)
        self.advance(at=744)
        self.assertEqual(self.entry(c).state, 'queued')
        self.advance(at=745)
        self.assertEqual(self.entry(c).state, 'lapsed')           # nobody behind: cannot keep a top-2 place

    def test_grace_never_passes_the_15_minute_cap(self):
        a, b, c = self.line_with_remote(5000, extra=True)
        e = self.entry(c)
        self.assertEqual(self.secs(e.grace_until), 10 + 900)
        for t in range(70, 900, 60):                              # crawling closer the whole time
            self.fix(c, 5000 - t * 3, at=t)
            e = self.entry(c)
            self.assertLessEqual((e.grace_until - e.grace_started_at).total_seconds(), 900)
        self.advance(at=909)
        self.assertEqual(self.entry(c).state, 'queued')
        self.advance(at=910)
        self.assertEqual(self.entry(c).state, 'reserved')


class PromotionTests(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()
        self.a, self.b = self.bus(), self.bus()
        self.fix(self.a, 0, at=0)
        self.fix(self.b, 30, at=1)

    def test_first_bus_at_an_empty_stage_is_front_without_an_alarm(self):
        e = self.entry(self.a)
        self.assertEqual(e.state, 'present')
        self.assertIsNotNone(e.promoted_at)
        self.assertIsNotNone(e.acked_at)
        self.assertEqual(self.line(), [('KB001', 'present'), ('KB002', 'present')])

    def test_gps_wobble_at_the_edge_does_not_depart_the_front_bus(self):
        self.fix(self.a, 190, at=10)
        self.assertEqual(self.entry(self.a).state, 'present')

    def test_front_leaving_departs_and_promotes_next_with_alarm_push_sms_and_socket(self):
        with mock.patch('notifications.push.notify_users') as push, \
                mock.patch('fleet.queue.threading.Thread') as thread, \
                mock.patch('fleet.queue._broadcast') as ws, \
                self.captureOnCommitCallbacks(execute=True):
            self.fix(self.a, 300, at=20)
        self.assertEqual(self.entry(self.a).state, 'departed')
        b = self.entry(self.b)
        self.assertEqual(self.secs(b.promoted_at), 20)
        self.assertIsNone(b.acked_at)
        push.assert_called_once()
        self.assertEqual(push.call_args[0][0], [self.b.account.pk])
        self.assertEqual(push.call_args[0][1], 'You are first in line')
        self.assertEqual(thread.call_args.kwargs['args'], (self.b.phone_number, 'Kencom', 'KB002'))
        groups = {c.args[0]: c.args[1] for c in ws.call_args_list}
        self.assertEqual(groups[f'fleet-driver-{self.b.pk}']['event'], 'promoted')
        self.assertIn(f'fleet-stage-{self.stage.pk}', groups)
        kinds = list(QueueEvent.objects.order_by('id').values_list('kind', flat=True))
        self.assertEqual(kinds[-2:], ['departed', 'promoted'])

    def test_unacknowledged_promotion_turns_red_after_2_min_and_ack_clears_it(self):
        self.fix(self.a, 300, at=20)
        operator = self.staff('company_operator')
        self.at(20 + 121)
        with self.frozen():
            row = self.api(operator).get(f'/api/fleet/stages/{self.stage.pk}/board/').json()['entries'][0]
            self.assertTrue(row['ack_overdue'])
            r = self.api(self.b.account).post('/api/fleet/queue/ack/', {}, format='json')
            self.assertEqual(r.status_code, 200, r.content)
            self.assertFalse(r.json()['entry']['needs_ack'])
            row = self.api(operator).get(f'/api/fleet/stages/{self.stage.pk}/board/').json()['entries'][0]
        self.assertFalse(row['ack_overdue'])
        self.assertTrue(QueueEvent.objects.filter(kind='acked', actor=self.b.account).exists())

    def test_ack_is_refused_for_a_bus_that_is_not_first(self):
        with self.frozen():
            r = self.api(self.b.account).post('/api/fleet/queue/ack/', {}, format='json')
        self.assertEqual(r.status_code, 409)

    def test_trip_departure_by_auto_depart_promotes_in_the_same_transaction(self):
        self.stage.radius_m = 400                                 # so only the trip rule fires
        self.stage.save()
        Trip.objects.create(route=self.route, driver=self.a, bus=self.a.bus, capacity=14, status='boarding',
                            departure_at=self.t0 - timedelta(minutes=1))
        self.fix(self.a, 200, at=10)
        self.fix(self.a, 260, at=20)
        self.assertEqual(Trip.objects.get(driver=self.a).status, 'departed')
        self.assertEqual(self.entry(self.a).state, 'departed')
        self.assertEqual(self.secs(self.entry(self.b).promoted_at), 20)
        self.fix(self.a, 250, at=30)                              # still inside the radius: a departed bus stays out
        self.assertEqual(self.entry(self.a).state, 'departed')

    def test_a_failing_queue_hook_never_breaks_the_departure_or_the_ping(self):
        Trip.objects.create(route=self.route, driver=self.a, bus=self.a.bus, capacity=14, status='boarding',
                            departure_at=self.t0 - timedelta(minutes=1))
        self.fix(self.a, 0, at=5)
        with mock.patch('fleet.queue._Round', side_effect=RuntimeError('boom')):
            self.fix(self.a, 300, at=10)
            self.fix(self.a, 400, at=20)
        self.assertEqual(Trip.objects.get(driver=self.a).status, 'departed')
        self.assertEqual(self.entry(self.a).state, 'present')     # queue untouched, trip still left

    def test_removed_bus_standing_at_the_stage_does_not_rejoin_until_it_comes_back(self):
        manager = self.staff('company_manager')
        with self.frozen():
            r = self.api(manager).post(f'/api/fleet/stages/{self.stage.pk}/override/',
                                       {'action': 'remove', 'entry_id': self.entry(self.b).pk,
                                        'reason': 'Broken door'}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.fix(self.b, 30, at=30)
        self.assertEqual(self.entry(self.b).state, 'lapsed')
        self.fix(self.b, 400, at=100)
        self.fix(self.b, 300, at=150)
        self.fix(self.b, 100, at=200)
        self.assertEqual(self.entry(self.b).state, 'present')
        self.assertEqual(self.line(), [('KB001', 'present'), ('KB002', 'present')])

    def test_bus_parked_overnight_joins_with_its_first_fix(self):
        self.fix(self.a, 300, at=20)
        self.fix(self.a, 0, at=20 + 8 * 3600)
        self.assertEqual(self.entry(self.a).state, 'present')


class ReservationTests(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()
        self.a, self.b, self.c = self.bus(), self.bus(), self.bus()
        self.fix(self.a, 0, at=0)
        self.fix(self.b, 0, at=1)

    def test_more_than_10_km_away_is_refused(self):
        r = self.reserve(self.c, 10_500, at=5, expect=400)
        self.assertIn('10 km', r.json()['error'])
        self.assertIsNone(self.entry(self.c))

    def test_stale_gps_is_refused(self):
        self.fix(self.c, 5000, at=5)
        self.at(5 + 181)
        with self.frozen():
            r = self.api(self.c.account).post('/api/fleet/queue/reserve/', {'stage_id': self.stage.pk}, format='json')
        self.assertEqual(r.status_code, 409)

    def test_top_two_places_cannot_be_reserved_from_afar(self):
        self.fix(self.b, 400, at=2)
        self.fix(self.b, 600, at=3)                               # B left: one bus at the stage
        StageQueueEntry.objects.filter(bus_id=self.b.bus_id).update(state='lapsed')
        r = self.reserve(self.c, 3000, at=5, expect=409)
        self.assertIn('first two places', r.json()['error'])

    def test_reservation_lapses_after_20_min_unless_the_bus_approaches(self):
        self.reserve(self.c, 8000, at=5)
        e = self.entry(self.c)
        self.assertEqual((e.state, self.secs(e.reserved_until)), ('reserved', 5 + 1200))
        self.fix(self.c, 7900, at=600)                            # 100 m closer: hold refreshed
        self.assertEqual(self.secs(self.entry(self.c).reserved_until), 600 + 1200)
        self.fix(self.c, 7890, at=900)                            # 10 m: no refresh
        self.assertEqual(self.secs(self.entry(self.c).reserved_until), 600 + 1200)
        self.fix(self.c, 7960, at=1000)                           # jitter back out, then in: still no refresh
        self.fix(self.c, 7900, at=1030)
        self.assertEqual(self.secs(self.entry(self.c).reserved_until), 600 + 1200)
        self.fix(self.a, 0, at=1100)                              # A and B keep their phones on
        self.fix(self.b, 0, at=1101)
        self.advance(at=1799)
        self.assertEqual(self.entry(self.c).state, 'reserved')
        self.advance(at=1800)
        self.assertEqual(self.entry(self.c).state, 'lapsed')
        self.assertTrue(QueueEvent.objects.filter(kind='lapsed', reason='Reservation ran out').exists())

    def test_driving_more_than_10_km_away_lapses_the_reservation(self):
        self.reserve(self.c, 9000, at=5)
        self.fix(self.c, 10_100, at=60)
        self.assertEqual(self.entry(self.c).state, 'lapsed')

    def test_conductor_status_lists_near_main_stages_then_the_place(self):
        self.fix(self.c, 4000, at=5)
        with self.frozen():
            body = self.api(self.c.account).get('/api/fleet/queue/').json()
        self.assertEqual(body['stages'], [{'id': self.stage.pk, 'name': 'Kencom', 'route': 'CBD - Rongai',
                                           'distance_m': 4000}])
        self.reserve(self.c, 4000, at=6)
        with self.frozen():
            body = self.api(self.c.account).get('/api/fleet/queue/').json()
        self.assertEqual((body['entry']['rank'], body['entry']['state']), (3, 'reserved'))
        self.assertNotIn('conductor', body['entry'])
        with self.frozen():
            r = self.api(self.c.account).post('/api/fleet/queue/leave/', {}, format='json')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.entry(self.c).state, 'lapsed')
        self.assertTrue(QueueEvent.objects.filter(kind='left', actor=self.c.account).exists())

    def test_another_companys_stage_is_not_found(self):
        from companies.models import Company
        other = self.bus(Company.objects.create(name='Beta', areas_served='N'))
        CompanyFleetSettings.objects.create(company=other.company, queue_enabled=True)
        self.fix(other, 100, at=5)
        with self.frozen():
            r = self.api(other.account).post('/api/fleet/queue/reserve/', {'stage_id': self.stage.pk}, format='json')
        self.assertEqual(r.status_code, 404)
        self.assertIsNone(self.entry(other))


class OverrideAuditTests(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()
        self.a, self.b, self.c = self.bus(), self.bus(), self.bus()
        for i, d in enumerate((self.a, self.b, self.c)):
            self.fix(d, 10 * i, at=i)
        self.operator = self.staff('company_operator')
        self.url = f'/api/fleet/stages/{self.stage.pk}/override/'

    def post(self, user, body, expect=200):
        with self.frozen():
            r = self.api(user).post(self.url, body, format='json')
        self.assertEqual(r.status_code, expect, r.content)
        return r

    def test_move_remove_and_admit_are_each_audited_with_actor_and_reason(self):
        self.post(self.operator, {'action': 'move', 'entry_id': self.entry(self.c).pk, 'position': 1,
                                  'reason': 'Booked school trip'})
        self.assertEqual([n for n, _ in self.line()], ['KB003', 'KB001', 'KB002'])
        self.post(self.operator, {'action': 'remove', 'entry_id': self.entry(self.a).pk, 'reason': 'Flat tyre'})
        spare = self.bus()
        self.post(self.operator, {'action': 'admit', 'bus_id': spare.bus_id, 'position': 2,
                                  'reason': 'Phone is dead, bus is here'})
        self.assertEqual(self.line(), [('KB003', 'present'), (spare.bus.bus_number, 'present'),
                                       ('KB002', 'present')])
        overrides = QueueEvent.objects.filter(kind__startswith='override').order_by('id')
        self.assertEqual([(e.kind, e.actor_id, e.reason) for e in overrides], [
            ('override_move', self.operator.pk, 'Booked school trip'),
            ('override_remove', self.operator.pk, 'Flat tyre'),
            ('override_admit', self.operator.pk, 'Phone is dead, bus is here'),
        ])
        self.assertEqual((overrides[0].from_rank, overrides[0].to_rank), (3, 1))
        self.assertTrue(QueueEvent.objects.filter(kind='promoted', bus_id=self.c.bus_id).exists())

    def test_reason_is_mandatory(self):
        before = QueueEvent.objects.count()
        for reason in (None, '', '  ', 'ok', 'x' * 201):
            body = {'action': 'remove', 'entry_id': self.entry(self.a).pk}
            if reason is not None:
                body['reason'] = reason
            self.post(self.operator, body, expect=400)
        self.assertEqual(QueueEvent.objects.count(), before)
        self.assertEqual(self.entry(self.a).state, 'present')

    def test_database_refuses_an_override_event_without_a_reason(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            QueueEvent.objects.create(stage=self.stage, kind='override_move', reason='')

    def test_bad_positions_and_unknown_buses_are_refused(self):
        self.post(self.operator, {'action': 'move', 'entry_id': self.entry(self.a).pk, 'position': 4,
                                  'reason': 'Too far'}, expect=400)
        self.post(self.operator, {'action': 'move', 'entry_id': 999999, 'position': 1, 'reason': 'Gone'}, expect=404)
        self.post(self.operator, {'action': 'admit', 'bus_id': self.a.bus_id, 'reason': 'Twice'}, expect=409)
        self.post(self.operator, {'action': 'jump', 'entry_id': self.entry(self.a).pk, 'reason': 'Nope'}, expect=400)

    def test_role_and_route_scope(self):
        auditor = self.staff('company_auditor')
        body = {'action': 'remove', 'entry_id': self.entry(self.a).pk, 'reason': 'Testing roles'}
        self.post(auditor, body, expect=403)
        with self.frozen():
            self.assertEqual(self.api(auditor).get(f'/api/fleet/stages/{self.stage.pk}/board/').status_code, 200)
        from companies.models import Company, Route
        elsewhere = Route.objects.create(company=self.company, name='CBD - Ngong', start_point='CBD',
                                         end_point='Ngong', price=100)
        scoped = self.staff('company_operator', all_routes=False)
        scoped.assigned_routes.add(elsewhere)
        self.post(scoped, body, expect=404)
        with self.frozen():
            self.assertEqual(self.api(scoped).get(f'/api/fleet/stages/{self.stage.pk}/board/').status_code, 404)
            self.assertEqual(self.api(scoped).get('/api/fleet/stages/').json()['stages'], [])
        rival = self.staff('company_manager', company=Company.objects.create(name='Beta', areas_served='N'))
        self.post(rival, body, expect=404)
        passenger = self.staff('passenger')
        self.post(passenger, body, expect=404)
        self.assertEqual(QueueEvent.objects.filter(kind__startswith='override').count(), 0)


class CronTests(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()

    def test_advance_stage_queues_is_idempotent(self):
        a, b, c = self.bus(), self.bus(), self.bus()
        self.fix(a, 0, at=0)
        self.fix(b, 0, at=1)
        self.reserve(c, 6000, at=2)
        old = BusShift.objects.create(bus=self.bus().bus, driver=self.bus(), opened_at=self.t0 - timedelta(hours=17))
        self.fix(a, 0, at=1100)                                   # A and B keep their phones on
        self.fix(b, 0, at=1101)
        self.at(2 + 1300)
        out = StringIO()
        with self.frozen():
            call_command('advance_stage_queues', stdout=out)
            events = QueueEvent.objects.count()
            call_command('advance_stage_queues', stdout=out)
        self.assertEqual(out.getvalue().splitlines(), [
            'advanced 1 stage(s), closed 1 stale shift(s)',
            'advanced 0 stage(s), closed 0 stale shift(s)',
        ])
        self.assertEqual(QueueEvent.objects.count(), events)
        self.assertEqual(self.entry(c).state, 'lapsed')
        old.refresh_from_db()
        self.assertTrue(old.undeclared)
        self.assertIsNotNone(old.closed_at)

    def test_disabled_company_is_left_alone(self):
        a, b, c = self.bus(), self.bus(), self.bus()
        self.fix(a, 0, at=0)
        self.fix(b, 0, at=1)
        self.reserve(c, 6000, at=2)
        CompanyFleetSettings.objects.filter(pk=self.settings.pk).update(queue_enabled=False)
        self.at(5000)
        with self.frozen():
            call_command('advance_stage_queues', stdout=StringIO())
        self.assertEqual(self.entry(c).state, 'reserved')


class ShiftTests(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()

    def test_shift_opens_at_a_stop_and_on_queue_join_and_closes_at_trip_end(self):
        from companies.models import PickupStage
        from decimal import Decimal
        stop_lat, _ = north(3000)
        PickupStage.objects.create(route=self.route, name='Langata', order=2, latitude=Decimal(str(round(stop_lat, 6))),
                                   longitude=self.stage.longitude)
        a = self.bus()
        self.fix(a, 3000, at=0)
        shift = BusShift.objects.get(bus=a.bus, closed_at__isnull=True)
        self.fix(a, 0, at=900)
        self.assertEqual(BusShift.objects.filter(bus=a.bus, closed_at__isnull=True).get().pk, shift.pk)
        trip = Trip.objects.create(route=self.route, driver=a, bus=a.bus, capacity=14, status='completed',
                                   departure_at=self.t0)
        queue.close_shift_for_trip(trip)
        self.assertFalse(BusShift.objects.filter(bus=a.bus, closed_at__isnull=True).exists())

    def test_new_conductor_on_a_bus_closes_the_old_pairing(self):
        a = self.bus()
        queue.open_shift(a.bus_id, a.pk, self.t0)
        b = self.bus()
        queue.open_shift(a.bus_id, b.pk, self.t0)
        self.assertEqual(list(BusShift.objects.filter(closed_at__isnull=True).values_list('driver_id', flat=True)),
                         [b.pk])


class BoardTests(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()
        self.manager = self.staff('company_manager')

    def fill(self, n):
        drivers = [self.bus() for _ in range(n)]
        for i, d in enumerate(drivers):
            self.fix(d, i * 5, at=i)
        return drivers

    def board_queries(self):
        self.at(self.secs(self.now) + 1)
        with self.frozen(), CaptureQueriesContext(connection) as ctx:
            started = time.monotonic()
            r = self.api(self.manager).get(f'/api/fleet/stages/{self.stage.pk}/board/')
            took = time.monotonic() - started
        self.assertEqual(r.status_code, 200)
        # The throttle's own cache rows are not the board's cost.
        own = [q for q in ctx.captured_queries if 'django_cache' not in q['sql'] and 'SAVEPOINT' not in q['sql']]
        return len(own), took, r.json()

    def test_board_is_fast_and_its_query_count_does_not_grow_with_the_line(self):
        drivers = self.fill(3)
        RouteTimeBand.objects.create(route=self.route, days=127, start=clock_time(0, 0), end=clock_time(23, 59),
                                     target_gap_min=5, min_load_pct=80, max_wait_min=20)
        Trip.objects.create(route=self.route, driver=drivers[0], bus=drivers[0].bus, capacity=14,
                            status='boarding', departure_at=self.t0 + timedelta(minutes=5))
        small, _, _ = self.board_queries()
        for _ in range(7):
            d = self.bus()
            self.fix(d, 10, at=self.secs(self.now) + 1)
        big, took, body = self.board_queries()
        self.assertEqual(len(body['entries']), 10)
        self.assertEqual(small, big)
        self.assertLessEqual(big, 10)  # +1: the load counts USSD seats now
        self.assertLess(took, 1.0)

    def test_release_advice_follows_the_time_band_without_blocking(self):
        drivers = self.fill(2)
        RouteTimeBand.objects.create(route=self.route, days=127, start=clock_time(0, 0), end=clock_time(23, 59),
                                     target_gap_min=10, min_load_pct=50, max_wait_min=15)
        trip = Trip.objects.create(route=self.route, driver=drivers[0], bus=drivers[0].bus, capacity=14,
                                   status='boarding', departure_at=self.t0 + timedelta(minutes=5))
        _, _, body = self.board_queries()
        self.assertFalse(body['advice']['release_now'])
        self.assertEqual(body['advice']['load_pct'], 0)
        user = self.staff('passenger')
        Booking.objects.create(user=user, trip=trip, route=self.route, driver=drivers[0], seats=7,
                               total_amount=700, status='confirmed', pickup_location='Kencom')
        _, _, body = self.board_queries()
        self.assertEqual(body['advice']['load_pct'], 50)
        self.assertTrue(body['advice']['release_now'])
        self.assertEqual(self.entry(drivers[0]).state, 'present')  # advice only, nothing changed

    def test_time_bands_manager_writes_others_read(self):
        url = f'/api/fleet/routes/{self.route.pk}/time-bands/'
        band = {'days': 31, 'start': '06:00', 'end': '09:30', 'target_gap_min': 5, 'min_load_pct': 80,
                'max_wait_min': 15}
        r = self.api(self.manager).put(url, {'bands': [band]}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()['bands'][0]['start'], '06:00:00')
        for bad in ({**band, 'end': '05:00'}, {**band, 'days': 0}, {**band, 'min_load_pct': 101},
                    {**band, 'target_gap_min': 0}):
            self.assertEqual(self.api(self.manager).put(url, {'bands': [bad]}, format='json').status_code, 400)
        self.assertEqual(self.api(self.manager).put(url, {'bands': [band] * 25}, format='json').status_code, 400)
        operator = self.staff('company_operator')
        self.assertEqual(self.api(operator).get(url).status_code, 200)
        self.assertEqual(self.api(operator).put(url, {'bands': []}, format='json').status_code, 403)
        self.assertEqual(RouteTimeBand.objects.count(), 1)

    def test_fleet_settings_manager_only_and_validated(self):
        url = '/api/fleet/settings/'
        self.assertEqual(self.api(self.manager).get(url).json()['queue_enabled'], True)
        r = self.api(self.manager).put(url, {'queue_enabled': False, 'reserve_km': 8}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.settings.refresh_from_db()
        self.assertEqual((self.settings.queue_enabled, self.settings.reserve_km), (False, 8))
        for bad in ({'reserve_km': 11}, {'grace_min_minutes': 10, 'grace_max_minutes': 5}, {'cash_gate_limit': -1}):
            self.assertEqual(self.api(self.manager).put(url, bad, format='json').status_code, 400, bad)
        auditor = self.staff('company_auditor')
        self.assertEqual(self.api(auditor).get(url).status_code, 200)
        self.assertEqual(self.api(auditor).put(url, {'queue_enabled': True}, format='json').status_code, 403)

    def test_settings_default_off_for_a_new_company(self):
        from companies.models import Company
        other = Company.objects.create(name='Gamma', areas_served='N')
        manager = self.staff('company_manager', company=other)
        self.assertFalse(self.api(manager).get('/api/fleet/settings/').json()['queue_enabled'])
        self.assertFalse(CompanyFleetSettings._meta.get_field('queue_enabled').default)


class QueueOffTests(QueueWorld, TestCase):
    """With the queue off, a GPS ping costs exactly what it did before P2."""

    def setUp(self):
        self.make_world(enabled=False)
        self.d = self.bus()

    def ping(self, metres, at):
        self.at(at)
        lat, lng = north(metres)
        with self.frozen(), CaptureQueriesContext(connection) as ctx:
            r = self.api(self.d.account).post(f'/api/drivers/{self.d.pk}/location/',
                                              {'latitude': lat, 'longitude': lng, 'accuracy_m': 10}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        return len(ctx.captured_queries), r.json()

    def compare(self, metres, at):
        """Steady-state pings with the hooks, with them stubbed out, then with them again."""
        with mock.patch('random.random', return_value=0.5):
            self.ping(metres, at)
            with_hook = self.ping(metres + 1, at + 10)
            with mock.patch('fleet.queue.on_fix'), mock.patch('fleet.queue.on_trip_departed'):
                without = self.ping(metres + 2, at + 20)
            again = self.ping(metres + 3, at + 30)
        self.assertEqual(with_hook[0], without[0])
        self.assertEqual(again[0], without[0])
        return with_hook[1]

    def test_no_settings_row_means_zero_extra_queries_and_no_queue(self):
        self.settings.delete()
        self.compare(0, 0)
        self.compare(5, 100)
        self.assertFalse(StageQueueEntry.objects.exists())
        self.assertFalse(BusShift.objects.exists())

    def test_queue_switched_off_means_zero_extra_queries_and_no_queue(self):
        body = self.compare(0, 0)
        self.assertEqual(set(body), {'message', 'ignored', 'driver_id', 'latitude', 'longitude', 'location_updated_at'})
        self.compare(5, 100)
        self.assertFalse(StageQueueEntry.objects.exists())
        self.assertFalse(QueueEvent.objects.exists())

    def test_departure_ping_with_queue_off_costs_nothing_extra(self):
        Trip.objects.create(route=self.route, driver=self.d, bus=self.d.bus, capacity=14, status='boarding',
                            departure_at=self.t0 - timedelta(minutes=1))
        with mock.patch('random.random', return_value=0.5):
            self.ping(0, 0)
            self.ping(400, 20)
            departing, _ = self.ping(500, 40)
        self.assertEqual(Trip.objects.get(driver=self.d).status, 'departed')
        Trip.objects.filter(driver=self.d).update(status='boarding')
        with mock.patch('random.random', return_value=0.5), mock.patch('fleet.queue.on_trip_departed'):
            stubbed, _ = self.ping(600, 60)
        self.assertEqual(departing, stubbed)

    def test_hook_reads_the_switch_from_the_joined_row(self):
        from drivers.models import Driver
        row = Driver.objects.select_related('company', 'company__fleet_settings').get(pk=self.d.pk)
        with self.assertNumQueries(0):
            self.assertIsNone(queue.enabled_settings(row))
            queue.on_fix(row, *north(0), None)

    def test_board_shows_the_queue_is_off(self):
        manager = self.staff('company_manager')
        body = self.api(manager).get(f'/api/fleet/stages/{self.stage.pk}/board/').json()
        self.assertFalse(body['queue_enabled'])
        r = self.api(manager).post(f'/api/fleet/stages/{self.stage.pk}/override/',
                                   {'action': 'admit', 'bus_id': self.d.bus_id, 'reason': 'Queue off'}, format='json')
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.api(self.d.account).post('/api/fleet/queue/reserve/', {'stage_id': self.stage.pk},
                                                       format='json').status_code, 409)


class HookSafetyTests(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()

    def test_on_fix_never_raises(self):
        d = self.bus()
        with mock.patch('fleet.queue._on_fix', side_effect=RuntimeError('boom')):
            self.fix(d, 0, at=0)
        self.assertIsNone(self.entry(d))

    def test_conductor_without_a_bus_is_ignored(self):
        d = self.bus()
        d.bus = None
        d.save()
        self.fix(d, 0, at=0)
        self.assertFalse(StageQueueEntry.objects.exists())

    def test_closing_a_main_stage_frees_its_buses_to_queue_elsewhere(self):
        from companies.models import PickupStage, default_main_stage
        from decimal import Decimal
        a = self.bus()
        self.fix(a, 0, at=0)
        lat, _ = north(5000)
        other = PickupStage.objects.create(route=self.route, name='Rongai', order=2, longitude=self.stage.longitude,
                                           latitude=Decimal(str(round(lat, 6))))
        PickupStage.objects.filter(pk=self.stage.pk).update(is_active=False)
        default_main_stage(self.route.pk)                         # the next active stage becomes main
        other.refresh_from_db()
        self.assertEqual(other.stage_type, 'main')
        self.fix(a, 10, at=30)
        self.assertEqual(self.entry(a).state, 'lapsed')
        self.fix(a, 5000, at=1000)
        self.assertEqual((self.entry(a).stage_id, self.entry(a).state), (other.pk, 'present'))

    def test_stop_stages_never_get_a_queue(self):
        self.stage.stage_type = 'stop'
        self.stage.save()
        d = self.bus()
        self.fix(d, 0, at=0)
        self.assertFalse(StageQueueEntry.objects.exists())
        with self.frozen():
            self.assertEqual(self.api(self.staff('company_manager'))
                             .get(f'/api/fleet/stages/{self.stage.pk}/board/').status_code, 404)
