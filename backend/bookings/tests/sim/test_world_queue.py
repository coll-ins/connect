"""World simulation of the GPS-driven stage queue on the seeded SACCOs.

Two companies, three buses each, every position posted through the real driver
GPS endpoint while a hand-moved clock runs: buses join, the front one departs
and the next is promoted, a remote bus gets its grace, a late one is demoted,
reservations lapse, and an operator overrides. Queue invariants are checked
after every phase and again at the end of the test.
"""
import datetime as dt
from decimal import Decimal
from unittest import mock

from django.urls import reverse
from django.utils import timezone

from buses.models import Bus
from companies.models import PickupStage, default_main_stage
from fleet.models import LIVE, CompanyFleetSettings, QueueEvent, StageQueueEntry
from fleet.tests.world import M_PER_DEG, queue_problems

from .base import POSTGRES, SimCase

# Two synthetic main stages, well away from the synthetic route stages near Kencom.
POINTS = [(-1.2195, 36.8869), (-1.3000, 36.7600)]


class WorldQueueTests(SimCase):
    def setUp(self):
        super().setUp()
        self.t0 = timezone.now().replace(microsecond=0)
        self.now = self.t0
        self.enterContext(mock.patch('django.utils.timezone.now', new=lambda: self.now))
        self.worlds = []
        for ci, (lat, lng) in enumerate(POINTS):
            company, route = self.ready_route(ci, 0, index=ci)
            CompanyFleetSettings.objects.create(company=company, queue_enabled=True)
            # One main stage per route, chosen the way the app chooses it: the first active stage.
            PickupStage.objects.filter(route=route).update(stage_type='stop')
            stage = PickupStage.objects.create(
                route=route, name=f'SIM queue stage {ci + 1}', order=0, is_active=True,
                radius_m=150, latitude=Decimal(str(lat)), longitude=Decimal(str(lng)))
            default_main_stage(route.pk)
            stage.refresh_from_db()
            self.assertEqual(list(route.pickup_stages.filter(stage_type='main')), [stage])
            buses = []
            for k in range(3):
                bus = Bus.objects.create(company=company, bus_number=f'Q{ci}{k}SIM', capacity=14)
                driver = self.driver(company, bus=bus.bus_number)
                driver.bus = bus
                driver.save(update_fields=['bus'])
                buses.append(driver)
            self.worlds.append({'company': company, 'stage': stage, 'buses': buses,
                                'operator': self.staff(company, 'company_operator')})
        self.overrides = 0

    # ------------------------------------------------------------ helpers
    def at(self, seconds):
        self.assertGreaterEqual(self.t0 + dt.timedelta(seconds=seconds), self.now, 'the clock only moves forward')
        self.now = self.t0 + dt.timedelta(seconds=seconds)

    def gps(self, w, k, metres):
        stage, driver = w['stage'], w['buses'][k]
        body = {'latitude': float(stage.latitude) + metres / M_PER_DEG, 'longitude': float(stage.longitude),
                'accuracy_m': 10}
        r = self.api(driver.account).post(reverse('drivers:driver-location', args=[driver.pk]), body, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(r.json()['ignored'], r.json())

    def drive(self, plan):
        """plan: [(seconds, world, bus, metres)] posted in time order."""
        for seconds, w, k, metres in sorted(plan, key=lambda p: p[0]):
            self.at(seconds)
            self.gps(w, k, metres)

    def line(self, w):
        return [(e.bus.bus_number, e.state) for e in StageQueueEntry.objects.filter(
            stage=w['stage'], state__in=LIVE).select_related('bus').order_by('seq', 'id')]

    def board(self, w, user=None):
        r = self.api(user or w['operator']).get(reverse('fleet:stage-board', args=[w['stage'].pk]))
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def conductor(self, w, k, action, body=None, expect=200):
        driver = w['buses'][k]
        r = self.api(driver.account).post(f'/api/fleet/queue/{action}/', body or {}, format='json')
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def override(self, w, body):
        r = self.api(w['operator']).post(reverse('fleet:stage-override', args=[w['stage'].pk]), body, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.overrides += 1
        return r.json()

    def entry(self, w, k):
        return StageQueueEntry.objects.filter(bus_id=w['buses'][k].bus_id).order_by('-id').first()

    def sound(self):
        self.assertEqual(queue_problems(), [])

    # ------------------------------------------------------------ the day
    def test_join_promote_depart_grace_demote_lapse_and_overrides(self):
        w0, w1 = self.worlds
        n0 = [b.bus.bus_number for b in w0['buses']]
        n1 = [b.bus.bus_number for b in w1['buses']]

        # Join: the first two buses of both companies arrive at the same instant
        # (one after the other on SQLite, which has no row locks).
        self.at(0)
        arrivals = [lambda w=w, k=k: self.gps(w, k, 5 * k) for w in self.worlds for k in (0, 1)]
        if POSTGRES:
            _, errors = self.run_threads(arrivals)
            self.assertEqual(errors, [])
        else:
            for arrive in arrivals:
                arrive()
        for w, n in ((w0, n0), (w1, n1)):
            line = self.line(w)
            self.assertEqual(sorted(line), [(n[0], 'present'), (n[1], 'present')])
            if line[0][0] != n[0]:                                # whoever won the race is bus 0 from here
                w['buses'][:2] = w['buses'][1::-1]
                n[:2] = n[1::-1]
        self.sound()

        # The third bus of each company reserves spot 3 from 2 km out.
        self.drive([(10, w0, 2, 2000), (10, w1, 2, 2000)])
        for w in self.worlds:
            self.assertEqual(self.conductor(w, 2, 'reserve', {'stage_id': w['stage'].pk})['entry']['rank'], 3)
        self.sound()

        # Depart: the front buses drive off; the next bus is promoted and alerted.
        self.drive([(40, w0, 0, 120), (40, w1, 0, 120), (70, w0, 0, 300), (70, w1, 0, 300)])
        for w, n in ((w0, n0), (w1, n1)):
            self.assertEqual(self.entry(w, 0).state, 'departed')
            self.assertEqual(self.line(w), [(n[1], 'present'), (n[2], 'queued')])
            status = self.conductor(w, 1, 'ack') if w is w0 else None
            if status:
                self.assertFalse(status['entry']['needs_ack'])
        self.assertEqual(sorted(label for _, _, label, _ in self.fake.sms if label == 'queue-front'),
                         ['queue-front', 'queue-front'])
        self.sound()

        # An unacknowledged promotion turns red on the board after 2 minutes.
        self.at(200)
        self.assertTrue(self.board(w1)['entries'][0]['ack_overdue'])
        self.assertFalse(self.board(w0)['entries'][0]['ack_overdue'])

        # Grace, both companies on one clock. Company 0's bus waits at a junction, then
        # drives in well inside its 15 minutes. Company 1's bus stays 2 km out while its
        # first bus comes back and queues behind it.
        self.drive([(210, w0, 2, 1500), (340, w0, 2, 1500), (470, w0, 2, 1500),
                    (600, w0, 2, 1000), (730, w0, 2, 500), (860, w0, 2, 100),
                    (211, w1, 2, 2000), (341, w1, 2, 2000), (471, w1, 2, 2000), (601, w1, 2, 2000),
                    (731, w1, 2, 2000), (480, w1, 0, 900), (610, w1, 0, 400), (740, w1, 0, 50),
                    # Company 1's front bus never confirms the alarm but its phone keeps
                    # pinging, so it keeps the front (a dead phone would give it up).
                    (212, w1, 1, 10), (342, w1, 1, 10), (472, w1, 1, 10), (602, w1, 1, 10),
                    (732, w1, 1, 10)])
        self.assertEqual(self.line(w0), [(n0[1], 'present'), (n0[2], 'present')])
        self.assertFalse(QueueEvent.objects.filter(stage=w0['stage'], kind='demoted').exists())
        self.assertEqual(self.line(w1), [(n1[1], 'present'), (n1[2], 'queued'), (n1[0], 'present')])
        self.sound()

        # Demote: the 15 minutes run out with company 1's bus still 2 km away.
        self.drive([(861, w1, 2, 2000), (862, w1, 1, 10), (985, w1, 1, 10)])
        # Grace began when its bus reached spot 2 (t=70): 15 min, plus 21 s back for the
        # 201 s gap between its fixes at t=10 and t=211 (signal counted as lost after 180 s).
        deadline = self.entry(w1, 2).grace_until
        self.assertEqual(deadline, self.t0 + dt.timedelta(seconds=70 + 900 + 21))
        self.at(990)
        self.board(w1)
        self.assertEqual(self.entry(w1, 2).state, 'queued')
        self.at(991)
        self.board(w1)                                            # a board read applies the deadline
        self.assertEqual(self.line(w1), [(n1[1], 'present'), (n1[0], 'present'), (n1[2], 'reserved')])
        self.assertEqual(QueueEvent.objects.filter(stage=w1['stage'], kind='demoted').count(), 1)
        self.sound()

        # Lapse: the demoted bus never comes; the backstop job lapses it 20 minutes later.
        # The buses at the stages keep their phones on (a silent one would be demoted too).
        self.drive([(1500, w1, 1, 5), (1501, w1, 0, 5), (1502, w0, 1, 5), (1503, w0, 2, 5),
                    (2185, w1, 1, 5)])
        self.at(991 + 1200)
        self.run_command('advance_stage_queues')
        self.assertEqual(self.entry(w1, 2).state, 'lapsed')
        self.assertEqual(self.line(w1), [(n1[1], 'present'), (n1[0], 'present')])
        self.sound()

        # Overrides: the operator admits company 0's first bus, moves it to the front, removes another.
        self.at(2200)
        self.override(w0, {'action': 'admit', 'bus_id': w0['buses'][0].bus_id, 'reason': 'Phone dead, bus is here'})
        admitted = self.entry(w0, 0)
        self.override(w0, {'action': 'move', 'entry_id': admitted.pk, 'position': 1, 'reason': 'Booked group'})
        self.override(w0, {'action': 'remove', 'entry_id': self.entry(w0, 2).pk, 'reason': 'Brake check'})
        self.assertEqual(self.line(w0), [(n0[0], 'present'), (n0[1], 'present')])
        self.assertEqual(self.board(w0)['entries'][0]['fleet_number'], n0[0])
        self.assertTrue(QueueEvent.objects.filter(stage=w0['stage'], kind='promoted', bus_id=admitted.bus_id).exists())

        # Every override is audited; the rival company's operator sees nothing.
        audited = QueueEvent.objects.filter(kind__startswith='override')
        self.assertEqual(audited.count(), self.overrides)
        self.assertEqual(set(audited.values_list('actor_id', flat=True)), {w0['operator'].pk})
        r = self.api(w1['operator']).get(reverse('fleet:stage-board', args=[w0['stage'].pk]))
        self.assertEqual(r.status_code, 404)
        self.sound()
