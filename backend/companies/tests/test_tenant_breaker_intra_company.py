"""
Breaker: INSIDE one company. A route-scoped operator must not touch a route they are not
assigned; a conductor must not read/act on another conductor's bus, bookings or GPS;
fleet WebSockets must refuse cross-company and cross-conductor listeners.
"""
import datetime as dt
import re
from decimal import Decimal

from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser
from django.test import TransactionTestCase
from django.urls import get_resolver, reverse
from django.utils import timezone
from rest_framework.test import APIClient

from bookings.models import Booking, Incident
from buses.models import Bus
from companies.models import PickupStage, Route, Trip, TripSchedule
from companies.tests.test_tenant_breaker_sweep import SKIP_NAMES, METHODS, SweepBase, User, walk
from deliveries.models import Parcel
from drivers.models import Driver
from fleet.consumers import DriverQueueConsumer, StageBoardConsumer


class IntraCompanyTests(SweepBase):
    def setUp(self):
        super().setUp()
        a = self.a
        self.route_a2 = Route.objects.create(company=a, name='YYA Route2', start_point='YYA1',
                                             end_point='YYA2', price=Decimal('90'))
        self.stage_a2 = PickupStage.objects.create(route=self.route_a2, name='YYA Stage', order=1,
                                                   stage_type='main', latitude=Decimal('-1.1'), longitude=Decimal('36.1'))
        self.bus_a2 = Bus.objects.create(company=a, registration_number='YYA-REG', bus_number='YYA-2', capacity=14)
        self.driver_a2 = Driver.objects.create(name='YYA Driver2', phone_number='+254700000033',
                                               bus_number='YYA-2', bus=self.bus_a2, company=a,
                                               latitude=-2.71828, longitude=32.71828)
        self.pax_a2 = User.objects.create_user(username='paxa2', password='pw-123456',
                                               phone_number='+254711900055', email='yya-secret@a.example')
        self.trip_a2 = Trip.objects.create(route=self.route_a2, driver=self.driver_a2, capacity=10,
                                           status='scheduled', departure_at=timezone.now() + dt.timedelta(hours=5))
        self.booking_a2 = Booking.objects.create(
            user=self.pax_a2, trip=self.trip_a2, route=self.route_a2, driver=self.driver_a2, seats=1,
            total_amount=Decimal('90'), status='confirmed', pickup_location='YYA Stage', pickup_stage=self.stage_a2)
        self.inc_a2 = Incident.objects.create(trip=self.trip_a2, incident_type='breakdown', description='YYA fire')
        self.sched_a2 = TripSchedule.objects.create(route=self.route_a2, driver=self.driver_a2,
                                                    days_of_week='0', departure_time=dt.time(9, 0))
        self.parcel_a2 = Parcel.objects.create(
            sender=self.pax_a2, trip=self.trip_a2, pickup_stage=self.stage_a2, dropoff_stage=self.stage_a2,
            description='YYA parcel', size='small', receiver_name='YYA Receiver',
            receiver_phone='+254711900056', price=Decimal('100'))
        self.yy = ['YYA', 'yya-secret@a.example', '711900055', '711900056', '700000033', '-2.71828',
                   '32.71828', f'"{self.booking_a2.verification_pin}"', f'"{self.parcel_a2.handover_pin}"']

    def kw(self, path):
        m = {'trip_id': self.trip_a2.id, 'booking_id': self.booking_a2.id, 'driver_id': self.driver_a2.id,
             'route_id': self.route_a2.id, 'stage_id': self.stage_a2.id, 'company_id': self.a.id,
             'bus_id': self.bus_a2.id, 'parcel_id': self.parcel_a2.id, 'incident_id': self.inc_a2.id,
             'schedule_id': self.sched_a2.id, 'staff_id': self.users['manager'].id,
             'user_id': self.users['manager'].id, 'seat_no': 1, 'fleet': 'YYA-2', 'charter_id': self.charter_b.id,
             'remittance_id': self.remit_b.id, 'reference': 'x', 'job': 'x', 'token': 'x',
             'receipt_id': 1, 'payment_id': 1, 'simulation_id': 1}
        return {k: m[k] for k in re.findall(r'<(?:\w+:)?(\w+)>', path)}

    # By design for any logged-in user: own-booking stub and the public seat map.
    BY_DESIGN = ('bookings:payment-status', 'bookings:trip-seat-map')

    def run_sweep(self, user, allowed=()):
        c = APIClient()
        c.force_authenticate(user)
        bad = []
        for name, path in sorted(set(walk(get_resolver().url_patterns))):
            if path.startswith('admin/') or name in SKIP_NAMES or '<' not in path:
                continue
            if name.startswith(('pay:', 'bookings:paystack', 'wallet', 'charters:', 'users:', 'get_company', 'get_trip',
                                'get-trip', 'route-map', 'update_company', 'list_', 'company_analytics',
                                'fleet:public', 'fleet:c2b', 'fleet:ussd', 'fleet:remit')) or 'simulation' in name:
                continue
            if name in self.BY_DESIGN or name in allowed:
                continue
            url = reverse(name, kwargs=self.kw(path))
            for m in METHODS:
                r = getattr(c, m)(url, {}, format='json')
                body = r.content.decode()
                leaked = [s for s in self.yy if s in body]
                if r.status_code >= 500 or leaked or 200 <= r.status_code < 300:
                    bad.append(f'{m} {name} {r.status_code} {leaked}')
        return bad

    def test_route_scoped_operator_cannot_touch_unassigned_route_objects(self):
        # driver/bus/stage reads are company-wide today: see the dedicated test below.
        bad = self.run_sweep(self.users['route-scoped operator'],
                             allowed=('drivers:driver-detail', 'buses:bus-detail', 'get_route_pickup_stages'))
        self.assertEqual(bad, [])

    def test_scoped_operator_cannot_read_phone_and_live_gps_of_unassigned_route_driver(self):
        c = APIClient()
        c.force_authenticate(self.users['route-scoped operator'])
        r = c.get(f'/api/drivers/{self.driver_a2.id}/')
        body = r.content.decode()
        self.assertFalse(r.status_code == 200 and ('700000033' in body or '-2.71828' in body),
                         'route-scoped operator got phone/GPS of a driver on a route they are not assigned')

    def test_scoped_operator_sees_phone_and_gps_once_they_handle_the_drivers_route(self):
        op = self.users['route-scoped operator']
        op.assigned_routes.add(self.route_a2)
        c = APIClient()
        c.force_authenticate(op)
        r = c.get(f'/api/drivers/{self.driver_a2.id}/')
        self.assertEqual(r.status_code, 200)
        self.assertIn('700000033', r.content.decode())
        listed = {d['id']: d for d in c.get('/api/drivers/').json()}
        self.assertTrue(listed[self.driver_a2.id]['phone_number'])

    def test_conductor_cannot_touch_other_conductors_bus_trip_booking(self):
        bad = self.run_sweep(self.drv_acct)
        self.assertEqual(bad, [])


class FleetWsTests(TransactionTestCase):
    def setUp(self):
        from fleet.tests.world import QueueWorld
        self.w = QueueWorld()
        self.w.make_world()
        self.other_company = __import__('companies.models', fromlist=['Company']).Company.objects.create(
            name='Rival', areas_served='X')
        self.d1 = self.w.bus()
        self.d2 = self.w.bus()
        self.rival = self.w.bus(company=self.other_company)
        self.pax = User.objects.create_user(username='wsp', password='pw-123456', phone_number='+254733000001')
        self.rival_mgr = self.w.staff('company_manager', company=self.other_company)

    async def attempt(self, consumer, pk, user):
        comm = WebsocketCommunicator(consumer.as_asgi(), '/x/')
        comm.scope['user'] = user or AnonymousUser()
        comm.scope['url_route'] = {'kwargs': {'pk': pk}}
        ok, code = await comm.connect()
        if ok:
            await comm.disconnect()
        return ok, code

    async def test_stage_board_refuses_outsiders(self):
        for who in (None, self.pax, self.rival_mgr, self.rival.account, self.d1.account):
            ok, code = await self.attempt(StageBoardConsumer, self.w.stage.id, who)
            self.assertFalse(ok, f'{who} joined another stage board')

    async def test_driver_channel_refuses_other_conductor_rival_and_passenger(self):
        for who in (None, self.pax, self.rival_mgr, self.rival.account, self.d2.account):
            ok, code = await self.attempt(DriverQueueConsumer, self.d1.id, who)
            self.assertFalse(ok, f'{who} joined conductor 1 channel')
        ok, _ = await self.attempt(DriverQueueConsumer, self.d1.id, self.d1.account)
        self.assertTrue(ok)
