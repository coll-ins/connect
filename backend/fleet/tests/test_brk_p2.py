"""Breaker attacks on the P2 stage queue. A failing test here is a confirmed bug."""
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from buses.models import Bus
from companies.models import Company, PickupStage, Route
from drivers.models import Driver
from drivers.views import record_driver_fix
from fleet import queue
from fleet.models import CompanyFleetSettings, QueueEvent, StageQueueEntry

from .world import LAT, LNG, QueueWorld, north, queue_problems


class Crawl(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()

    def test_closing_in_extension_survives_the_next_fix(self):
        """A bus crawling in at 1 m/s from 800 m is closing >30%/5min: it must get the
        15 min cap. min(grace_until, now+grace(eta)) undoes the extension on the next fix."""
        a, b, c = self.bus(), self.bus(), self.bus()
        self.fix(a, 0, at=0)
        self.fix(b, 0, at=1)
        self.reserve(c, 800, at=2)
        self.fix(a, 0, at=3)
        self.fix(a, 300, at=4)                       # A leaves, C becomes top-2 and starts grace
        self.assertEqual(self.entry(c).state, 'queued')
        for t in range(10, 700, 10):
            self.fix(c, max(0, 800 - (t - 4)), at=t)
            self.fix(b, 0, at=t)
            self.assertNotEqual(self.entry(c).state, 'lapsed',
                                f'bus {self.entry(c).last_dist_m:.0f} m away, closing at 1 m/s, dropped at t={t}')


class Stuck(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()

    def test_front_bus_with_dead_phone_does_not_hold_the_queue_forever(self):
        a, b = self.bus(), self.bus()
        self.fix(a, 0, at=0)
        self.fix(b, 0, at=1)
        self.fix(b, 0, at=6 * 3600)       # b's phone is alive, a's is dead
        with self.frozen():
            queue.advance_all(self.now)
        self.assertNotEqual(self.line()[0][0], a.bus.bus_number,
                            'present bus silent for 6 h still holds front (no no-signal expiry for present)')


class Teleport(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()

    def post(self, driver, metres, at, acc=10):
        lat, lng = north(metres)
        self.at(at)
        with self.frozen():
            return self.api(driver.account).post(
                f'/api/drivers/{driver.pk}/location/',
                {'latitude': lat, 'longitude': lng, 'accuracy_m': acc, 'fix_at': self.now.isoformat()}, format='json')

    def test_teleport_9km_in_121s_is_refused(self):
        a = self.bus()
        self.post(a, 9000, 0)
        r = self.post(a, 0, 121)          # 267 km/h
        self.assertEqual(r.json().get('ignored'), 'jump', r.content)

    def test_accuracy_zero_is_refused(self):
        a = self.bus()
        r = self.post(a, 0, 0, acc=0)
        self.assertTrue(r.json().get('ignored'), 'accuracy 0 m is not a real GPS fix')

    def test_one_noisy_fix_does_not_depart_front_bus(self):
        a = self.bus()
        self.fix(a, 0, at=0)
        self.fix(a, 210, at=5)            # 60 m of noise beyond radius 150 + 50
        self.assertEqual(self.entry(a).state, 'present', 'one 60 m GPS glitch departed the front bus')


class Reserve(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()

    def test_reservation_cannot_be_held_by_gps_jitter(self):
        a, b, c = self.bus(), self.bus(), self.bus()
        self.fix(a, 0, at=0)
        self.fix(b, 0, at=1)
        self.reserve(c, 5000, at=2)
        for i in range(1, 400):           # 3.3 h of 60 m jitter, parked 5 km away
            self.fix(c, 5000 if i % 2 else 5060, at=2 + i * 30)
            self.fix(a, 0, at=2 + i * 30)
            self.fix(b, 0, at=2 + i * 30)
        self.assertIn(self.entry(c).state, ('lapsed',), 'parked bus kept its place via 60 m jitter')

    def test_other_company_non_main_and_far_and_twice(self):
        a = self.bus()
        other = Company.objects.create(name='Beta', areas_served='X')
        CompanyFleetSettings.objects.create(company=other, queue_enabled=True)
        r2 = Route.objects.create(company=other, name='R', start_point='a', end_point='b', price=Decimal('1'))
        s2 = PickupStage.objects.create(route=r2, name='S', order=1, latitude=Decimal(str(LAT)),
                                        longitude=Decimal(str(LNG)), stage_type='main')
        stop = PickupStage.objects.create(route=self.route, name='stop', order=2, latitude=Decimal(str(LAT)),
                                          longitude=Decimal(str(LNG)), stage_type='stop')
        self.fix(a, 100, at=0)
        c = self.api(a.account)
        with self.frozen():
            for sid in (s2.pk, stop.pk, 10**30, 'x', None, -1):
                self.assertEqual(c.post('/api/fleet/queue/reserve/', {'stage_id': sid}, format='json').status_code, 404, sid)
        self.fix(a, 12000, at=5)
        with self.frozen():
            self.assertEqual(c.post('/api/fleet/queue/reserve/', {'stage_id': self.stage.pk}, format='json').status_code, 400)


class Access(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()
        self.a = self.bus()
        self.fix(self.a, 0, at=0)
        self.other = Company.objects.create(name='Beta', areas_served='X')
        CompanyFleetSettings.objects.create(company=self.other, queue_enabled=True)

    def ov(self, user, **body):
        return self.api(user).post(f'/api/fleet/stages/{self.stage.pk}/override/', body, format='json')

    def test_roles(self):
        e = self.entry(self.a)
        good = {'action': 'remove', 'entry_id': e.pk, 'reason': 'test reason'}
        foreign = self.staff('company_operator', company=self.other)
        self.assertEqual(self.api(foreign).get(f'/api/fleet/stages/{self.stage.pk}/board/').status_code, 404)
        self.assertEqual(self.ov(foreign, **good).status_code, 404)
        r2 = Route.objects.create(company=self.company, name='R2', start_point='a', end_point='b', price=Decimal('1'))
        scoped = self.staff('company_operator', all_routes=False)
        scoped.assigned_routes.set([r2])
        self.assertEqual(self.api(scoped).get(f'/api/fleet/stages/{self.stage.pk}/board/').status_code, 404)
        self.assertEqual(self.ov(scoped, **good).status_code, 404)
        op = self.staff('company_operator')
        for bad in ({**good, 'reason': ''}, {**good, 'reason': '   '}, {**good, 'reason': 'ab'},
                    {k: v for k, v in good.items() if k != 'reason'}):
            self.assertEqual(self.ov(op, **bad).status_code, 400, bad)
        self.assertEqual(self.ov(self.a.account, **good).status_code, 404)
        self.assertEqual(StageQueueEntry.objects.get(pk=e.pk).state, 'present')

    def test_huge_ids_do_not_500(self):
        op = self.staff('company_operator')
        c = self.api(op)
        self.assertEqual(c.get('/api/fleet/stages/%d/board/' % 10**30).status_code, 404)
        self.assertEqual(self.ov(op, action='admit', bus_id=10**30, reason='because').status_code, 404)
        self.assertEqual(c.get('/api/fleet/routes/%d/time-bands/' % 10**30).status_code, 404)

    def test_admit_other_company_bus_and_busy_bus(self):
        op = self.staff('company_operator')
        foreign_bus = Bus.objects.create(company=self.other, bus_number='ZZ1', capacity=14)
        Driver.objects.create(name='x', phone_number='+254711999999', bus_number='ZZ1', bus=foreign_bus, company=self.other)
        self.assertEqual(self.ov(op, action='admit', bus_id=foreign_bus.pk, reason='because').status_code, 404)
        self.assertEqual(self.ov(op, action='admit', bus_id=self.a.bus_id, reason='because').status_code, 409)

    def test_ack_only_own_and_only_when_front(self):
        b = self.bus()
        self.fix(b, 10, at=1)
        with self.frozen():
            self.assertEqual(self.api(b.account).post('/api/fleet/queue/ack/').status_code, 409)

    def test_board_get_by_auditor_must_not_write(self):
        b, c = self.bus(), self.bus()
        self.fix(b, 0, at=1)
        self.fix(c, 0, at=2)
        self.fix(c, 400, at=3)
        aud = self.staff('company_auditor')
        self.at(3 + 3600)
        before = list(QueueEvent.objects.values_list('id', flat=True))
        with self.frozen():
            self.api(aud).get(f'/api/fleet/stages/{self.stage.pk}/board/')
        self.assertEqual(list(QueueEvent.objects.values_list('id', flat=True)), before,
                         'read-only GET board by an auditor wrote queue events')


class Off(QueueWorld, TestCase):
    def test_off_adds_no_queries_and_no_rows(self):
        self.make_world(enabled=False)
        a = self.bus()
        lat, lng = north(0)

        def run(hook):
            row = Driver.objects.select_related('company', 'company__fleet_settings').get(pk=a.pk)
            with CaptureQueriesContext(connection) as q:
                if hook:
                    record_driver_fix(row, lat, lng)
                else:
                    with mock.patch('fleet.queue.on_fix'):
                        record_driver_fix(row, lat, lng)
            return len(q)
        # keep_ping prunes old pings on a 2% coin flip; pin it so only the hook can differ.
        with mock.patch('drivers.traffic.random.random', return_value=1.0):
            run(False)  # warm caches
            self.assertEqual(run(True), run(False))
        self.assertEqual(StageQueueEntry.objects.count(), 0)

    def test_hook_exception_never_breaks_saving(self):
        self.make_world()
        a = self.bus()
        for boom in ('fleet.queue.enabled_settings', 'fleet.queue._on_fix'):
            with mock.patch(boom, side_effect=RuntimeError('x')):
                self.fix(a, 5)
            self.assertAlmostEqual(Driver.objects.get(pk=a.pk).latitude, north(5)[0], places=6)

    def test_board_query_budget_30_buses(self):
        self.make_world()
        for i in range(30):
            self.fix(self.bus(), i * 5, at=i)
        op = self.staff('company_operator')
        c = self.api(op)
        with self.frozen(), CaptureQueriesContext(connection) as q:
            r = c.get(f'/api/fleet/stages/{self.stage.pk}/board/')
        self.assertEqual(r.status_code, 200)
        self.assertLessEqual(len(q), 20, len(q))
        self.assertEqual(queue_problems(), [])
