"""Real concurrency on the stage queue. PostgreSQL only: SQLite serialises every
write, so it cannot prove anything about row locks."""
import threading
import unittest
from unittest import mock

from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser
from django.db import connection
from django.test import TransactionTestCase, override_settings

from drivers.models import Driver
from drivers.views import record_driver_fix
from fleet import queue
from fleet.consumers import DriverQueueConsumer, StageBoardConsumer
from fleet.models import LIVE, QueueEvent, StageQueueEntry

from .world import QueueWorld, north, queue_problems

LAYERS = {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}}


def race(jobs):
    """Run callables at the same instant. Returns (results, errors)."""
    barrier = threading.Barrier(len(jobs))
    results, errors = [None] * len(jobs), []

    def go(i, job):
        try:
            barrier.wait()
            results[i] = job()
        except Exception as exc:
            errors.append(f'{type(exc).__name__}: {exc}')
        finally:
            connection.close()

    threads = [threading.Thread(target=go, args=(i, j)) for i, j in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results, errors


def gps(driver, metres):
    def job():
        row = Driver.objects.select_related('company', 'company__fleet_settings').get(pk=driver.pk)
        record_driver_fix(row, *north(metres))
    return job


@unittest.skipUnless(connection.vendor == 'postgresql', 'needs real row locks')
class QueueRaceTests(QueueWorld, TransactionTestCase):
    def setUp(self):
        self.make_world()
        # Promotions commit here, so their alerts really run: keep them off the network.
        self.sms = self.enterContext(mock.patch('notifications.sms._send'))

    def live(self):
        return list(StageQueueEntry.objects.filter(stage=self.stage, state__in=LIVE).order_by('seq'))

    def test_two_buses_arriving_at_the_same_instant_get_places_1_and_2(self):
        a, b = self.bus(), self.bus()
        _, errors = race([gps(a, 0), gps(b, 10)])
        self.assertEqual(errors, [])
        line = self.live()
        self.assertEqual([e.seq for e in line], [1, 2])
        self.assertEqual({e.bus_id for e in line}, {a.bus_id, b.bus_id})
        self.assertEqual(queue_problems(), [])

    def test_six_buses_arriving_together_never_share_a_place(self):
        drivers = [self.bus() for _ in range(6)]
        _, errors = race([gps(d, i * 5) for i, d in enumerate(drivers)])
        self.assertEqual(errors, [])
        self.assertEqual([e.seq for e in self.live()], [1, 2, 3, 4, 5, 6])
        self.assertEqual(queue_problems(), [])

    def test_one_bus_sending_two_fixes_at_once_joins_once(self):
        a = self.bus()
        _, errors = race([gps(a, 0), gps(a, 5), gps(a, 10)])
        self.assertEqual(errors, [])
        self.assertEqual(StageQueueEntry.objects.filter(bus_id=a.bus_id, state__in=LIVE).count(), 1)
        self.assertEqual(queue_problems(), [])

    def test_two_reservations_at_once_get_distinct_places(self):
        a, b, c, d = self.bus(), self.bus(), self.bus(), self.bus()
        for x, m in ((a, 0), (b, 5)):
            gps(x, m)()
        gps(c, 3000)()
        gps(d, 4000)()

        def reserve(driver):
            def job():
                row = Driver.objects.select_related('company', 'company__fleet_settings').get(pk=driver.pk)
                return queue.reserve(queue.enabled_settings(row), row, self.stage, driver.account).seq
            return job

        results, errors = race([reserve(c), reserve(d)])
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [3, 4])
        self.assertEqual(queue_problems(), [])

    def test_front_departing_while_an_operator_moves_a_bus_never_deadlocks(self):
        drivers = [self.bus() for _ in range(4)]
        for i, d in enumerate(drivers):
            gps(d, i * 5)()
        operator = self.staff('company_operator')
        last = StageQueueEntry.objects.get(bus_id=drivers[3].bus_id)

        def move():
            queue.override(self.settings, self.stage, operator, 'move', 'Booked group', entry_id=last.pk, position=2)

        _, errors = race([gps(drivers[0], 400), move, gps(drivers[1], 10), gps(drivers[2], 15)])
        self.assertEqual(errors, [])
        self.assertEqual(StageQueueEntry.objects.get(bus_id=drivers[0].bus_id).state, 'departed')
        self.assertEqual(len(self.live()), 3)
        self.assertEqual(QueueEvent.objects.filter(kind='override_move').count(), 1)
        self.assertEqual(queue_problems(), [])
        for t in threading.enumerate():                           # the SMS of the promotion
            if t is not threading.current_thread() and t.daemon:
                t.join(5)
        self.assertEqual([c.args[2] for c in self.sms.call_args_list], ['queue-front'])


@override_settings(CHANNEL_LAYERS=LAYERS)
class QueueSocketTests(QueueWorld, TransactionTestCase):
    def setUp(self):
        self.make_world()
        self.driver = self.bus()

    async def connect(self, consumer, pk, user):
        comm = WebsocketCommunicator(consumer.as_asgi(), '/ws/fleet/x/')
        comm.scope['user'] = user or AnonymousUser()
        comm.scope['url_route'] = {'kwargs': {'pk': pk}}
        connected, code = await comm.connect()
        return comm, connected, code

    async def test_stage_board_socket_is_company_and_route_scoped(self):
        from asgiref.sync import sync_to_async
        from companies.models import Company

        own = await sync_to_async(self.staff)('company_operator')
        rival_co = await sync_to_async(Company.objects.create)(name='Beta', areas_served='N')
        rival = await sync_to_async(self.staff)('company_manager', company=rival_co)
        for user, expect in ((None, 4401), (rival, 4403), (self.driver.account, 4403)):
            comm, ok, code = await self.connect(StageBoardConsumer, self.stage.pk, user)
            self.assertFalse(ok)
            self.assertEqual(code, expect)
        comm, ok, _ = await self.connect(StageBoardConsumer, self.stage.pk, own)
        self.assertTrue(ok)
        await sync_to_async(queue._broadcast)(f'fleet-stage-{self.stage.pk}', {'type': 'board'})
        self.assertEqual(await comm.receive_json_from(timeout=2), {'type': 'board'})
        await comm.disconnect()

    async def test_driver_socket_only_for_the_conductors_own_account(self):
        from asgiref.sync import sync_to_async

        other = await sync_to_async(self.bus)()
        comm, ok, code = await self.connect(DriverQueueConsumer, self.driver.pk, other.account)
        self.assertEqual((ok, code), (False, 4403))
        comm, ok, _ = await self.connect(DriverQueueConsumer, self.driver.pk, self.driver.account)
        self.assertTrue(ok)
        await sync_to_async(queue._broadcast)(f'fleet-driver-{self.driver.pk}', {'type': 'queue', 'event': 'promoted'})
        self.assertEqual((await comm.receive_json_from(timeout=2))['event'], 'promoted')
        await comm.disconnect()
