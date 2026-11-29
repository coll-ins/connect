"""Driver login lifecycle: staff switch, hiring over an unused passenger account."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from bookings.models import Booking
from companies.models import Company, Route
from drivers.models import Driver
from wallets.models import Wallet

User = get_user_model()
PW = 'Zx9-longer-pass'
LOC = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
NEW = {'name': 'Real Driver', 'phone_number': '0711999001', 'password': PW, 'bus_number': 'KAA 1A'}


@override_settings(CACHES=LOC)
class DriverAccounts(APITestCase):
    def setUp(self):
        cache.clear()
        self.co = Company.objects.create(name='A Line', areas_served='X')
        self.other = Company.objects.create(name='B Line', areas_served='X')
        self.mgr = User.objects.create_user(username='mgr', password=PW, phone_number='+254711999100',
                                            role='company_manager', company=self.co)
        self.c = APIClient()
        self.c.force_authenticate(self.mgr)

    def squatter(self):
        return User.objects.create_user(username='sq', password='Squat-pass-1', phone_number='+254711999001')

    def test_staff_patch_switches_a_drivers_login_but_nothing_else(self):
        login = User.objects.create_user(username='d', password=PW, phone_number='+254711999002', role='driver', company=self.co)
        foreign = User.objects.create_user(username='f', password=PW, phone_number='+254711999003', role='driver', company=self.other)
        url = f'/api/users/company-staff/{login.id}/'
        self.assertEqual(self.c.patch(url, {'is_active': False}, format='json').status_code, 200)
        login.refresh_from_db()
        self.assertFalse(login.is_active)
        self.assertEqual(self.c.patch(url, {'password': 'Evil-pass-99x'}, format='json').status_code, 400)
        self.assertEqual(self.c.delete(url).status_code, 400)
        self.assertEqual(self.c.patch(f'/api/users/company-staff/{foreign.id}/', {'is_active': False}, format='json').status_code, 403)

    def test_unused_passenger_account_does_not_block_hiring(self):
        sq = self.squatter()
        r = self.c.post('/api/drivers/', NEW, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        sq.refresh_from_db()
        self.assertEqual((sq.role, sq.company_id), ('driver', self.co.id))
        self.assertTrue(sq.check_password(PW))
        self.assertFalse(sq.check_password('Squat-pass-1'))
        self.assertEqual(User.objects.filter(phone_number='+254711999001').count(), 1)

    def test_passenger_with_a_booking_or_money_is_not_converted(self):
        sq = self.squatter()
        route = Route.objects.create(company=self.co, name='R', start_point='A', end_point='B', price=Decimal('100'))
        Booking.objects.create(user=sq, route=route, pickup_location='S', seats=1, total_amount=Decimal('100'), status='confirmed')
        r = self.c.post('/api/drivers/', NEW, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertIn('close it', r.json()['error'])
        self.assertFalse(Driver.objects.filter(phone_number='+254711999001').exists())
        sq.refresh_from_db()
        self.assertEqual(sq.role, 'passenger')
        Booking.objects.all().delete()
        Wallet.objects.update_or_create(user=sq, defaults={'available_balance': Decimal('50')})
        self.assertEqual(self.c.post('/api/drivers/', NEW, format='json').status_code, 400)
