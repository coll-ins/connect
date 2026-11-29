"""A small stage-queue world for the fleet tests: one company, one main stage,
buses with linked conductors, and a clock the tests move by hand."""
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from buses.models import Bus
from companies.models import Company, PickupStage, Route
from drivers.models import Driver
from drivers.views import record_driver_fix
from fleet import queue
from fleet.models import LIVE, CompanyFleetSettings, StageQueueEntry

User = get_user_model()
LAT, LNG = -1.2856, 36.8250
M_PER_DEG = 111195.0  # metres per degree of latitude for the haversine radius used


def north(metres):
    return LAT + metres / M_PER_DEG, LNG


class QueueWorld:
    def make_world(self, enabled=True, radius=150):
        self.t0 = timezone.now().replace(microsecond=0)
        self.now = self.t0
        self._n = getattr(self, '_n', 0)
        self.company = Company.objects.create(name='Alpha SACCO', areas_served='Nairobi')
        self.settings = CompanyFleetSettings.objects.create(company=self.company, queue_enabled=enabled)
        self.route = Route.objects.create(company=self.company, name='CBD - Rongai', start_point='CBD',
                                          end_point='Rongai', price=Decimal('100'))
        self.stage = PickupStage.objects.create(
            route=self.route, name='Kencom', order=1, latitude=Decimal(str(LAT)), longitude=Decimal(str(LNG)),
            stage_type='main', radius_m=radius)

    def bus(self, company=None):
        company = company or self.company
        self._n += 1
        bus = Bus.objects.create(company=company, bus_number=f'KB{self._n:03d}', capacity=14)
        phone = f'+2547110{self._n:05d}'
        driver = Driver.objects.create(name=f'Conductor {self._n}', phone_number=phone,
                                       bus_number=bus.bus_number, bus=bus, company=company)
        driver.account = User.objects.create_user(username=f'cond{self._n}', password='pw-123456x',
                                                  phone_number=phone, role='driver', company=company)
        return driver

    def staff(self, role, company=None, **extra):
        self._n += 1
        return User.objects.create_user(username=f'{role[:8]}{self._n}', password='pw-123456x',
                                        phone_number=f'+2547220{self._n:05d}', role=role,
                                        company=company or self.company, **extra)

    # -- time
    def at(self, seconds):
        self.now = self.t0 + timedelta(seconds=seconds)

    @contextmanager
    def frozen(self):
        with mock.patch('django.utils.timezone.now', return_value=self.now):
            yield

    # -- actions
    def fix(self, driver, metres, at=None):
        """One accepted GPS fix `metres` north of the stage, through record_driver_fix."""
        if at is not None:
            self.at(at)
        row = Driver.objects.select_related('company', 'company__fleet_settings').get(pk=driver.pk)
        lat, lng = north(metres)
        with self.frozen():
            record_driver_fix(row, lat, lng, fixed_at=self.now)

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def reserve(self, driver, metres, at=None, expect=200):
        self.fix(driver, metres, at)
        with self.frozen():
            r = self.api(driver.account).post('/api/fleet/queue/reserve/', {'stage_id': self.stage.pk},
                                              format='json')
        self.assertEqual(r.status_code, expect, r.content)
        return r

    def advance(self, at=None):
        if at is not None:
            self.at(at)
        self.settings.refresh_from_db()
        with self.frozen():
            return queue.advance(self.stage, self.settings, self.now)

    # -- reads
    def entry(self, driver):
        return StageQueueEntry.objects.filter(bus_id=driver.bus_id).order_by('-id').first()

    def line(self, stage=None):
        return [(e.bus.bus_number, e.state) for e in
                StageQueueEntry.objects.filter(stage=stage or self.stage, state__in=LIVE)
                .select_related('bus').order_by('seq', 'id')]

    def secs(self, value):
        return int((value - self.t0).total_seconds())


def queue_problems():
    """Stage-queue invariants as readable lines; [] when the queues are sound."""
    from django.db.models import Count

    from fleet.models import QueueEvent

    problems = []
    live = list(StageQueueEntry.objects.filter(state__in=LIVE).order_by('stage_id', 'seq', 'id'))
    by_stage = {}
    for e in live:
        by_stage.setdefault(e.stage_id, []).append(e)
    for stage_id, line in by_stage.items():
        fronts = [e for e in line if e.promoted_at is not None]
        if len(fronts) != 1 or fronts[0] is not line[0]:
            problems.append(f'stage {stage_id}: front buses {[e.bus_id for e in fronts]}, first {line[0].bus_id}')
        seqs = [e.seq for e in line]
        if len(set(seqs)) != len(seqs):
            problems.append(f'stage {stage_id}: repeated seq {seqs}')
        for e in line[:2]:
            if e.state == 'reserved':
                problems.append(f'stage {stage_id}: bus {e.bus_id} holds a top-2 place from afar')
        for e in line:
            if e.state == 'queued' and e.grace_until is None:
                problems.append(f'stage {stage_id}: bus {e.bus_id} queued without a grace deadline')
            if e.state == 'reserved' and e.reserved_until is None:
                problems.append(f'stage {stage_id}: bus {e.bus_id} reserved without an end')
    twice = (StageQueueEntry.objects.filter(state__in=LIVE).values('bus_id')
             .annotate(n=Count('id')).filter(n__gt=1))
    for row in twice:
        problems.append(f'bus {row["bus_id"]} has {row["n"]} live entries')
    for ev in QueueEvent.objects.filter(kind__startswith='override'):
        if ev.actor_id is None or not ev.reason.strip():
            problems.append(f'override event {ev.pk} has no actor or reason')
    return problems
