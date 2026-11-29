"""Breaker: a driver the company removed or deactivated must lose the login."""
import datetime as dt
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase, APIClient

from bookings.models import Booking
from companies.models import Company, PickupStage, Route, Trip
from drivers.models import Driver

User = get_user_model()
PW = 'Zx9-longer-pass'
LOC = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}


@override_settings(CACHES=LOC)
class DriverOffboarding(APITestCase):
    def setUp(self):
        cache.clear()
        self.co = Company.objects.create(name='A Line', areas_served='X')
        self.mgr = User.objects.create_user(username='mgr', password=PW, phone_number='+254711888001', role='company_manager', company=self.co)
        self.route = Route.objects.create(company=self.co, name='R', start_point='A', end_point='B', price=Decimal('100'))
        self.stage = PickupStage.objects.create(route=self.route, name='S1', latitude=Decimal('-1.28'), longitude=Decimal('36.82'), order=1)
        self.driver = Driver.objects.create(company=self.co, name='Dan', phone_number='+254711888002', bus_number='KA 1')
        self.login = User.objects.create_user(username='dan', password=PW, phone_number='+254711888002', role='driver', company=self.co)
        self.trip = Trip.objects.create(route=self.route, driver=self.driver, capacity=10, status='scheduled',
                                        departure_at=timezone.now() + dt.timedelta(hours=2))
        pax = User.objects.create_user(username='pax', password=PW, phone_number='+254711888003')
        Booking.objects.create(user=pax, route=self.route, trip=self.trip, driver=self.driver, pickup_stage=self.stage,
                               pickup_location='S1', seats=1, total_amount=Decimal('100'), status='confirmed')

    def test_deactivated_driver_cannot_keep_reading_passenger_data(self):
        # Signed in before the manager deactivates the driver (the session must die at once).
        c = Client()
        self.assertEqual(c.post('/api/users/login/', {'phone_number': '0711888002', 'password': PW},
                                content_type='application/json').status_code, 200)
        m = APIClient(); m.force_authenticate(self.mgr)
        r = m.patch(f'/api/drivers/{self.driver.id}/', {'is_available': False}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        r = c.get(f'/api/bookings/driver/{self.driver.id}/')
        self.assertIn(r.status_code, (401, 403), 'deactivated driver still reads the manifest: %s' % r.status_code)
        self.assertNotIn(b'254711888003', r.content, 'passenger phone number visible to a deactivated driver')
        # and a fresh sign-in is refused (the original asserted 200 here, which is the bug itself)
        self.assertEqual(Client().post('/api/users/login/', {'phone_number': '0711888002', 'password': PW},
                                       content_type='application/json').status_code, 401)
        # switching the driver back on restores the login
        m.patch(f'/api/drivers/{self.driver.id}/', {'is_available': True}, format='json')
        self.assertEqual(Client().post('/api/users/login/', {'phone_number': '0711888002', 'password': PW},
                                       content_type='application/json').status_code, 200)

    def test_manager_has_a_way_to_cut_a_drivers_login(self):
        m = APIClient(); m.force_authenticate(self.mgr)
        d = m.delete(f'/api/drivers/{self.driver.id}/')           # history -> refused
        self.assertEqual(d.status_code, 409)
        m.patch(f'/api/drivers/{self.driver.id}/', {'is_available': False}, format='json')
        # and the staff endpoint refuses driver accounts too
        r = m.patch(f'/api/users/company-staff/{self.login.id}/', {'is_active': False}, format='json')
        self.login.refresh_from_db()
        self.assertFalse(self.login.is_active, 'no endpoint disables a driver login (staff PATCH -> %s)' % r.status_code)

    def test_removed_drivers_phone_can_be_hired_again(self):
        d2 = Driver.objects.create(company=self.co, name='Eve', phone_number='+254711888010', bus_number='KA 2')
        User.objects.create_user(username='eve', password=PW, phone_number='+254711888010', role='driver', company=self.co)
        m = APIClient(); m.force_authenticate(self.mgr)
        self.assertEqual(m.delete(f'/api/drivers/{d2.id}/').status_code, 200)
        r = m.post('/api/drivers/', {'name': 'Eve Mwangi', 'phone_number': '0711888010', 'password': PW, 'bus_number': 'KA 3'}, format='json')
        self.assertEqual(r.status_code, 201, r.content[:120])

    def test_removed_driver_login_is_dead(self):
        d2 = Driver.objects.create(company=self.co, name='Fay', phone_number='+254711888011', bus_number='KA 4')
        User.objects.create_user(username='fay', password=PW, phone_number='+254711888011', role='driver', company=self.co)
        m = APIClient(); m.force_authenticate(self.mgr)
        self.assertEqual(m.delete(f'/api/drivers/{d2.id}/').status_code, 200)
        r = Client().post('/api/users/login/', {'phone_number': '0711888011', 'password': PW}, content_type='application/json')
        self.assertEqual(r.status_code, 401, 'a removed driver can still sign in: %s' % r.status_code)
