"""
Breaker: company A staff/passengers send VALID bodies that smuggle company B's ids
(foreign keys, company/owner/status mass-assignment, scope-widening query params).
Each test asserts B stays untouched and A gets no B data.
"""
import datetime as dt
from decimal import Decimal

from django.utils import timezone
from rest_framework.test import APIClient

from bookings.models import Booking
from buses.models import Bus
from companies.models import Route, Trip
from companies.tests.test_tenant_breaker_sweep import SweepBase, User
from drivers.models import Driver


class FkInjectionTests(SweepBase):
    def setUp(self):
        super().setUp()
        self.mgr = APIClient()
        self.mgr.force_authenticate(self.users['manager'])
        self.pax = APIClient()
        self.pax.force_authenticate(self.pax_a)
        self.bus_a = Bus.objects.create(company=self.a, registration_number='A-REG', bus_number='A-1', capacity=14)
        self.trip_a = Trip.objects.create(
            route=self.route_a, driver=self.driver_a, capacity=10, status='scheduled',
            departure_at=timezone.now() + dt.timedelta(hours=6))
        self.dep = (timezone.now() + dt.timedelta(days=1)).isoformat()

    def no_b(self, resp):
        self.assertNotIn('ZZB', resp.content.decode())
        for s in self.secrets:
            self.assertNotIn(s, resp.content.decode())

    def test_create_trip_with_b_driver_or_bus_is_refused(self):
        for extra in ({'driver_id': self.driver_b.id, 'bus_id': self.bus_a.id},
                      {'driver_id': self.driver_a.id, 'bus_id': self.bus_b.id}):
            body = {'company_id': self.a.id, 'route_id': self.route_a.id,
                    'departure_at': self.dep, **extra}
            r = self.mgr.post('/api/companies/trips/create/', body, format='json')
            self.assertGreaterEqual(r.status_code, 400, (extra, r.content[:200]))
        self.assertFalse(Trip.objects.filter(route=self.route_a, driver=self.driver_b).exists())
        self.assertFalse(Trip.objects.filter(route=self.route_a, bus=self.bus_b).exists())

    def test_create_trip_for_b_route_under_own_company_is_refused(self):
        r = self.mgr.post('/api/companies/trips/create/', {
            'company_id': self.a.id, 'route_id': self.route_b.id, 'driver_id': self.driver_a.id,
            'bus_id': self.bus_a.id, 'departure_at': self.dep}, format='json')
        self.assertGreaterEqual(r.status_code, 400)
        self.assertFalse(Trip.objects.filter(route=self.route_b).exclude(pk=self.trip_b.pk).exists())

    def test_swap_bus_to_b_bus_refused(self):
        r = self.mgr.post(f'/api/companies/trips/{self.trip_a.id}/bus/', {'bus_id': self.bus_b.id}, format='json')
        self.assertGreaterEqual(r.status_code, 400)
        self.no_b(r)
        self.trip_a.refresh_from_db()
        self.assertNotEqual(self.trip_a.bus_id, self.bus_b.id)

    def test_create_schedule_with_b_route_driver_bus_refused(self):
        for extra in ({'route_id': self.route_b.id}, {'driver_id': self.driver_b.id}, {'bus_id': self.bus_b.id}):
            body = {'company_id': self.a.id, 'route_id': self.route_a.id, 'driver_id': self.driver_a.id,
                    'days_of_week': '0,1', 'departure_time': '08:00', **extra}
            r = self.mgr.post('/api/companies/schedules/create/', body, format='json')
            self.assertGreaterEqual(r.status_code, 400, (extra, r.content[:200]))
            self.no_b(r)

    def test_set_operator_routes_with_b_route_refused(self):
        op = self.users['operator']
        r = self.mgr.post(f'/api/companies/operator-routes/{op.id}/',
                          {'all_routes': False, 'route_ids': [self.route_b.id]}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertFalse(op.assigned_routes.filter(pk=self.route_b.pk).exists())

    def test_move_booking_to_b_trip_refused_for_staff_and_owner(self):
        pax_booking = Booking.objects.create(
            user=self.pax_a, trip=self.trip_a, route=self.route_a, driver=self.driver_a, seats=1,
            total_amount=Decimal('100'), status='confirmed', pickup_location='x')
        for client in (self.mgr, self.pax):
            r = client.post(f'/api/bookings/{pax_booking.id}/move-trip/', {'trip_id': self.trip_b.id}, format='json')
            self.assertGreaterEqual(r.status_code, 400, r.content[:200])
            pax_booking.refresh_from_db()
            self.assertEqual(pax_booking.trip_id, self.trip_a.id)

    def test_assign_b_driver_to_a_booking_refused(self):
        pax_booking = Booking.objects.create(
            user=self.pax_a, trip=self.trip_a, route=self.route_a, driver=self.driver_a, seats=1,
            total_amount=Decimal('100'), status='confirmed', pickup_location='x')
        r = self.mgr.post(f'/api/bookings/{pax_booking.id}/assign-driver/',
                          {'driver_id': self.driver_b.id, 'driver': self.driver_b.id}, format='json')
        self.assertGreaterEqual(r.status_code, 400, r.content[:200])
        pax_booking.refresh_from_db()
        self.assertNotEqual(pax_booking.driver_id, self.driver_b.id)

    def test_report_incident_on_b_trip_refused(self):
        for client in (self.mgr, self.pax, APIClient()):
            if client is not self.mgr and client is not self.pax:
                pass
            r = client.post('/api/bookings/incidents/report/', {
                'trip_id': self.trip_b.id, 'incident_type': 'breakdown', 'description': 'spam'}, format='json')
            self.assertIn(r.status_code, (401, 403, 404), r.content[:200])

    def test_driver_create_with_b_bus_refused_and_company_not_mass_assignable(self):
        r = self.mgr.post('/api/drivers/', {
            'name': 'Mallory', 'phone_number': '+254799000001', 'bus': self.bus_b.id,
            'company': self.b.id}, format='json')
        self.assertFalse(Driver.objects.filter(name='Mallory', company=self.b).exists())
        self.assertFalse(Driver.objects.filter(bus=self.bus_b).exclude(pk=self.driver_b.pk).exists())
        self.no_b(r)

    def test_bus_create_company_param_cannot_target_b(self):
        r = self.mgr.post('/api/buses/', {
            'registration_number': 'MAL-1', 'bus_number': 'MAL', 'capacity': 14, 'company': self.b.id}, format='json')
        self.assertFalse(Bus.objects.filter(registration_number='MAL-1', company=self.b).exists())
        r = self.mgr.patch(f'/api/buses/{self.bus_a.id}/', {'company': self.b.id}, format='json')
        self.bus_a.refresh_from_db()
        self.assertEqual(self.bus_a.company_id, self.a.id)

    def test_staff_create_cannot_target_company_b_or_platform_admin(self):
        for payload in ({'company': self.b.id, 'role': 'company_manager'},
                        {'company_id': self.b.id, 'role': 'company_manager'},
                        {'role': 'platform_admin'}):
            r = self.mgr.post('/api/users/company-staff/', {
                'username': 'mal', 'password': 'Str0ng-pass-99', 'email': 'mal@x.example',
                'phone_number': '+254799000002', **payload}, format='json')
            u = User.objects.filter(username='mal').first()
            if u:
                self.assertEqual(u.company_id, self.a.id, payload)
                self.assertFalse(u.is_superuser)
                self.assertNotEqual(u.role, 'platform_admin')
                u.delete()

    def test_staff_patch_cannot_move_a_staff_to_b_or_escalate(self):
        op = self.users['operator']
        r = self.mgr.patch(f'/api/users/company-staff/{op.id}/', {
            'company': self.b.id, 'company_id': self.b.id, 'is_superuser': True, 'is_staff': True,
            'role': 'platform_admin'}, format='json')
        op.refresh_from_db()
        self.assertEqual(op.company_id, self.a.id)
        self.assertFalse(op.is_superuser or op.is_staff)
        self.assertNotEqual(op.role, 'platform_admin')

    def test_profile_patch_cannot_self_escalate_or_join_company_b(self):
        for url in ('/api/users/profile/', '/api/users/user-profile/'):
            self.pax.patch(url, {'role': 'company_manager', 'company': self.b.id, 'company_id': self.b.id,
                                 'is_superuser': True, 'is_staff': True, 'boarded_count': 999}, format='json')
            self.pax.put(url, {'role': 'company_manager', 'company': self.b.id, 'is_superuser': True}, format='json')
        self.pax_a.refresh_from_db()
        self.assertEqual(self.pax_a.role, 'passenger')
        self.assertIsNone(self.pax_a.company_id)
        self.assertFalse(self.pax_a.is_superuser or self.pax_a.is_staff)
        self.assertEqual(self.pax_a.boarded_count, 0)

    def test_driver_patch_cannot_move_a_driver_to_company_b_or_steal_b_bus(self):
        for body in ({'company': self.b.id}, {'bus': self.bus_b.id}, {'latitude': 1.0, 'company_id': self.b.id}):
            self.mgr.patch(f'/api/drivers/{self.driver_a.id}/', body, format='json')
        self.driver_a.refresh_from_db()
        self.assertEqual(self.driver_a.company_id, self.a.id)
        self.assertNotEqual(self.driver_a.bus_id, self.bus_b.id)

    def test_route_and_stage_patch_cannot_change_company_or_route_to_b(self):
        self.mgr.patch(f'/api/companies/routes/{self.route_a.id}/', {'company': self.b.id, 'company_id': self.b.id}, format='json')
        self.route_a.refresh_from_db()
        self.assertEqual(self.route_a.company_id, self.a.id)
        r = self.mgr.post(f'/api/companies/routes/{self.route_b.id}/pickup-stages/create/', {
            'name': 'Mal', 'latitude': -1.2, 'longitude': 36.8, 'order': 9}, format='json')
        self.assertIn(r.status_code, (403, 404))

    def test_scope_widening_query_params_on_staff_lists(self):
        for url in ('/api/drivers/', '/api/buses/', '/api/bookings/all/', '/api/bookings/incidents/',
                    '/api/companies/trips/', '/api/deliveries/company/', '/api/charters/company/',
                    '/api/bookings/auditor/receipts/', '/api/fleet/remittances/', '/api/fleet/desk/',
                    '/api/fleet/settings/', '/api/users/company-staff/', '/api/companies/routes/health/',
                    '/api/bookings/alerts/', '/api/companies/operator-routes/', '/api/deliveries/rates/'):
            for q in (f'?company_id={self.b.id}', f'?company={self.b.id}', f'?user={self.pax_b.id}',
                      f'?user_id={self.pax_b.id}', f'?route={self.route_b.id}', f'?route_id={self.route_b.id}',
                      f'?trip_id={self.trip_b.id}', f'?driver={self.driver_b.id}', '?search=ZZB', '?q=ZZB',
                      '?ordering=-id&page_size=9999', '?limit=9999'):
                r = self.mgr.get(url + q)
                self.assertLess(r.status_code, 500, (url, q))
                self.no_b(r)

    def test_passenger_lists_never_show_b_rows_with_user_params(self):
        for url in ('/api/bookings/my/', '/api/bookings/records/', '/api/deliveries/', '/api/charters/',
                    '/api/wallet/', '/api/wallet/transactions/', '/api/wallet/withdrawals/'):
            for q in (f'?user={self.pax_b.id}', f'?user_id={self.pax_b.id}', f'?passenger={self.pax_b.id}',
                      f'?sender={self.pax_b.id}', '?all=1', ''):
                r = self.pax.get(url + q)
                self.assertIn(r.status_code, (200, 400, 403, 404, 503), (url, q))  # 503 = feature flag off
                self.no_b(r)
                self.assertNotIn('777', r.content.decode(), url)

    def test_passenger_cannot_read_pay_or_cancel_b_owned_objects(self):
        before = self.snapshot_b()
        for method, url, body in (
            ('post', f'/api/deliveries/{self.parcel_b.id}/cancel/', {}),
            ('post', f'/api/deliveries/{self.parcel_b.id}/pay/', {'method': 'wallet'}),
            ('post', f'/api/charters/{self.charter_b.id}/cancel/', {}),
            ('post', f'/api/charters/{self.charter_b.id}/pay/', {'method': 'wallet'}),
            ('post', f'/api/bookings/payments/{self.booking_b.id}/wallet/', {}),
            ('post', f'/api/bookings/payments/{self.booking_b.id}/cash/', {}),
            ('post', f'/api/bookings/payments/{self.booking_b.id}/mpesa/', {'phone_number': '+254711900001'}),
            ('post', f'/api/bookings/payments/{self.booking_b.id}/paystack/', {}),
            ('get', f'/api/bookings/payments/{self.booking_b.id}/verify/', {}),
            ('post', f'/api/bookings/{self.booking_b.id}/location/', {'latitude': 1, 'longitude': 1}),
            ('post', f'/api/bookings/{self.booking_b.id}/reroute/', {}),
            ('post', f'/api/bookings/{self.booking_b.id}/resolve-incident/', {'action': 'refund'}),
            ('get', f'/api/wallet/topup/ZZBTOPUP1/', {}),
            ('post', f'/api/bookings/{self.booking_b.id}/cancel/', {}),
        ):
            r = getattr(self.pax, method)(url, body, format='json')
            self.assertIn(r.status_code, (400, 403, 404, 405), (url, r.status_code, r.content[:160]))
            self.no_b(r)
        self.assertEqual(self.snapshot_b(), before)
        self.wallet_b.refresh_from_db()
        self.assertEqual(self.wallet_b.available_balance, Decimal('777.00'))
