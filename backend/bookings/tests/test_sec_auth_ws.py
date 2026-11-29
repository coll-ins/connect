"""Breaker: a WebSocket is authorised once, at connect. Revoked access must stop the stream."""
from decimal import Decimal

from channels.db import database_sync_to_async
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.contrib.auth import get_user_model
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone

from bookings.models import Booking
from companies.models import Company, PickupStage, Route, Trip
from drivers.models import Driver

User = get_user_model()
WS_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
ORIGIN = b'http://localhost:5173'


@override_settings(CHANNEL_LAYERS=WS_LAYERS)
class WebSocketRevocation(TransactionTestCase):
    def setUp(self):
        co = Company.objects.create(name='WS Co', areas_served='N')
        route = Route.objects.create(company=co, name='R', start_point='A', end_point='B', price=Decimal('100'))
        stage = PickupStage.objects.create(route=route, name='S1', latitude=Decimal('-1.28'), longitude=Decimal('36.82'), order=1)
        self.drv = Driver.objects.create(name='D', phone_number='+254700000001', bus_number='K1', company=co)
        trip = Trip.objects.create(route=route, driver=self.drv, capacity=10, status='boarding', departure_at=timezone.now())
        self.owner = User.objects.create_user(username='wown', password='pw-123456', phone_number='+254711000001')
        self.mgr = User.objects.create_user(username='wmgr', password='pw-123456', phone_number='+254711000003',
                                            role='company_manager', company=co)
        self.booking = Booking.objects.create(user=self.owner, route=route, trip=trip, driver=self.drv, pickup_stage=stage,
                                              pickup_location='S1', seats=1, total_amount=Decimal('100'), status='confirmed')

    def sess(self, user):
        c = Client(); c.force_login(user)
        return c

    async def open(self, client):
        from connect.ws_origin import build_websocket_application
        headers = [(b'origin', ORIGIN), (b'cookie', f'sessionid={client.cookies["sessionid"].value}'.encode())]
        comm = WebsocketCommunicator(build_websocket_application(), f'/ws/bookings/{self.booking.id}/live/', headers=headers)
        ok, _ = await comm.connect()
        self.assertTrue(ok)
        await comm.receive_json_from()  # hello
        return comm

    async def leaks_after(self, comm):
        await get_channel_layer().group_send(f'booking_live_{self.booking.id}',
                                             {'type': 'live.update', 'payload': {'type': 'location', 'driver': {'latitude': -1.2, 'longitude': 36.8}}})
        # Closing the socket is the wanted outcome, so only a data frame counts as a leak.
        leaked = False
        while not await comm.receive_nothing(timeout=0.3):
            out = await comm.receive_output()
            leaked = leaked or out['type'] == 'websocket.send'
        await comm.disconnect()
        return leaked

    async def test_stream_stops_after_logout(self):
        client = await database_sync_to_async(self.sess)(self.owner)
        comm = await self.open(client)
        await database_sync_to_async(client.post)('/api/users/logout/')
        self.assertFalse(await self.leaks_after(comm), "driver GPS still streams to a logged-out session")

    async def test_stream_stops_after_account_deactivated(self):
        client = await database_sync_to_async(self.sess)(self.mgr)
        comm = await self.open(client)
        await database_sync_to_async(User.objects.filter(pk=self.mgr.pk).update)(is_active=False)
        self.assertFalse(await self.leaks_after(comm), "driver GPS still streams to a deactivated manager")

    async def test_stream_stops_after_booking_cancelled(self):
        client = await database_sync_to_async(self.sess)(self.owner)
        comm = await self.open(client)
        await database_sync_to_async(Booking.objects.filter(pk=self.booking.pk).update)(status='cancelled')
        self.assertFalse(await self.leaks_after(comm), "driver GPS still streams after the booking was cancelled")


@override_settings(CHANNEL_LAYERS=WS_LAYERS)
class FleetSocketsHold(TransactionTestCase):
    def setUp(self):
        self.a = Company.objects.create(name='FA', areas_served='N')
        self.b = Company.objects.create(name='FB', areas_served='N')
        self.route = Route.objects.create(company=self.a, name='R', start_point='A', end_point='B', price=Decimal('100'))
        self.route2 = Route.objects.create(company=self.a, name='R2', start_point='A', end_point='C', price=Decimal('100'))
        self.stage = PickupStage.objects.create(route=self.route, name='S', latitude=Decimal('-1.28'), longitude=Decimal('36.82'), order=1)
        self.d1 = Driver.objects.create(name='D1 Dee', phone_number='+254700000011', bus_number='K1', company=self.a)
        self.d2 = Driver.objects.create(name='D2 Dee', phone_number='+254700000012', bus_number='K2', company=self.a)

    def mk(self, name, phone, role, co, **kw):
        return User.objects.create_user(username=name, password='pw-123456', phone_number=phone, role=role, company=co, **kw)

    async def connect(self, user, path):
        from connect.ws_origin import build_websocket_application

        def cookie():
            c = Client(); c.force_login(user)
            return f'sessionid={c.cookies["sessionid"].value}'.encode()
        headers = [(b'origin', ORIGIN)] + ([(b'cookie', await database_sync_to_async(cookie)())] if user else [])
        comm = WebsocketCommunicator(build_websocket_application(), path, headers=headers)
        ok, code = await comm.connect()
        if ok:
            await comm.disconnect()
        return ok, code

    async def test_foreign_scoped_and_wrong_driver_are_refused(self):
        mk = database_sync_to_async(self.mk)
        stage_path, drv_path = f'/ws/fleet/stages/{self.stage.id}/', f'/ws/fleet/driver/{self.d1.id}/'
        mgr_a = await mk('fma', '+254711000021', 'company_manager', self.a)
        mgr_b = await mk('fmb', '+254711000022', 'company_manager', self.b)
        pax = await mk('fpx', '+254711000023', 'passenger', None)
        scoped = await mk('fso', '+254711000024', 'company_operator', self.a, all_routes=False)
        await database_sync_to_async(scoped.assigned_routes.add)(self.route2)
        own = await mk('fd1', '+254700000011', 'driver', self.a)
        other = await mk('fd2', '+254700000012', 'driver', self.a)
        self.assertEqual(await self.connect(mgr_a, stage_path), (True, None))
        self.assertEqual(await self.connect(own, drv_path), (True, None))
        for user, path in ((mgr_b, stage_path), (pax, stage_path), (scoped, stage_path), (other, drv_path),
                           (mgr_a, drv_path), (pax, drv_path), (None, stage_path), (None, drv_path)):
            ok, code = await self.connect(user, path)
            self.assertFalse(ok, (getattr(user, 'username', None), path))
