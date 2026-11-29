"""QR payloads, staff access, public pages."""
import io
import json
from datetime import timedelta

import segno
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from buses.models import Bus
from companies.models import Company, PickupStage, Route, Trip
from drivers.models import Driver
from fleet import qr
from users.models import CustomUser

FRONT = 'https://connect.example.co.ke'


@override_settings(SECURE_SSL_REDIRECT=False, FRONTEND_URL=FRONT)
class FleetQrTests(TestCase):
    def setUp(self):
        self.co = Company.objects.create(name='Alpha SACCO')
        self.other = Company.objects.create(name='Beta SACCO')
        mk = lambda co, role, n: CustomUser.objects.create_user(  # noqa: E731
            username=f'{role}{co.id}', password='password123', phone_number=f'+2547000000{n}',
            role=role, company=co)
        self.manager = mk(self.co, 'company_manager', '11')
        self.auditor = mk(self.co, 'company_auditor', '12')
        self.operator = mk(self.co, 'company_operator', '13')
        self.other_manager = mk(self.other, 'company_manager', '14')
        self.bus = Bus.objects.create(company=self.co, bus_number='KBE 465S', registration_number='KBE 465S',
                                      vehicle_type='matatu_14')
        self.foreign = Bus.objects.create(company=self.other, bus_number='B7', vehicle_type='matatu_14')
        self.route = Route.objects.create(company=self.co, name='CBD-Rongai', start_point='CBD',
                                          end_point='Rongai', price=100)
        self.stage = PickupStage.objects.create(route=self.route, name='Kencom', latitude=-1.28, longitude=36.82,
                                                order=1, stage_type='main')
        self.other_route = Route.objects.create(company=self.other, name='X', start_point='a', end_point='b', price=50)
        self.foreign_stage = PickupStage.objects.create(route=self.other_route, name='Far', latitude=-1.3,
                                                        longitude=36.8, order=1, stage_type='main')
        self.driver = Driver.objects.create(name='Secret Name', phone_number='+254799999999',
                                            bus_number='KBE 465S', company=self.co, bus=self.bus)
        self.trip = Trip.objects.create(route=self.route, driver=self.driver, bus=self.bus, capacity=14,
                                        departure_at=timezone.now() + timedelta(hours=1))

    def as_(self, user=None):
        c = APIClient()
        if user:
            c.force_authenticate(user)
        return c

    def test_payload_is_exact_and_uses_frontend_host(self):
        self.assertEqual(qr.bus_url(self.bus), f'{FRONT}/b/{self.co.id}/KBE465S')
        self.assertEqual(qr.stage_url(self.stage), f'{FRONT}/s/{self.co.id}/{self.stage.id}')

    @override_settings(FRONTEND_URL='https://other.example/')
    def test_trailing_slash_and_host_follow_the_setting(self):
        self.assertEqual(qr.bus_url(self.bus), f'https://other.example/b/{self.co.id}/KBE465S')

    def test_svg_is_the_qr_of_the_payload_and_deterministic(self):
        r1 = self.as_(self.manager).get(f'/api/fleet/qr/bus/{self.bus.id}.svg')
        r2 = self.as_(self.manager).get(f'/api/fleet/qr/bus/{self.bus.id}.svg')
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1['Content-Type'], 'image/svg+xml')
        self.assertEqual(r1.content, r2.content)
        expected = io.BytesIO()
        segno.make(qr.bus_url(self.bus), error='m', micro=False).save(
            expected, kind='svg', scale=6, border=2, xmldecl=False, nl=False)
        self.assertEqual(r1.content, expected.getvalue())
        s = self.as_(self.manager).get(f'/api/fleet/qr/stage/{self.stage.id}.svg')
        self.assertEqual(s.status_code, 200)
        self.assertNotEqual(s.content, r1.content)

    def test_other_companys_ids_are_404_for_every_role(self):
        for user in (self.manager, self.auditor):
            for url in (f'/api/fleet/qr/bus/{self.foreign.id}.svg', f'/api/fleet/qr/stage/{self.foreign_stage.id}.svg'):
                self.assertEqual(self.as_(user).get(url).status_code, 404, url)
        self.assertEqual(self.as_(self.other_manager).get(f'/api/fleet/qr/bus/{self.bus.id}.svg').status_code, 404)
        self.assertEqual(self.as_(self.manager).get('/api/fleet/qr/bus/99999.svg').status_code, 404)

    def test_roles(self):
        url = f'/api/fleet/qr/bus/{self.bus.id}.svg'
        self.assertEqual(self.as_(self.auditor).get(url).status_code, 200)
        self.assertEqual(self.as_(self.operator).get(url).status_code, 404)
        self.assertIn(self.as_().get(url).status_code, (401, 403))
        self.assertEqual(self.as_(self.manager).post(url).status_code, 405)

    def test_bus_with_clashing_fleet_number_gets_no_code(self):
        a = Bus.objects.create(company=self.co, bus_number='K1', vehicle_type='matatu_14')
        # As migration 0004 leaves a clash: a new clashing bus is refused on create.
        dup = Bus.objects.create(company=self.co, bus_number='old', vehicle_type='matatu_14')
        Bus.objects.filter(pk=dup.pk).update(bus_number='k1', fleet_key=None)
        self.assertEqual(self.as_(self.manager).get(f'/api/fleet/qr/bus/{dup.id}.svg').status_code, 409)
        self.assertEqual(self.as_(self.manager).get(f'/api/fleet/qr/bus/{a.id}.svg').status_code, 200)

    def test_sheet_lists_only_own_company(self):
        data = self.as_(self.auditor).get('/api/fleet/qr/sheet/').json()
        self.assertEqual([b['fleet_number'] for b in data['buses']], ['KBE 465S'])
        self.assertEqual([s['name'] for s in data['stages']], ['Kencom'])
        self.assertTrue(data['buses'][0]['svg'].startswith('<svg'))
        self.assertEqual(self.as_(self.operator).get('/api/fleet/qr/sheet/').status_code, 404)

    def test_public_bus_page_leaks_nothing(self):
        r = self.as_().get(f'/api/fleet/b/{self.co.id}/kbe465s/')
        self.assertEqual(r.status_code, 200, r.content)
        body = json.dumps(r.json())
        for secret in ('Secret Name', '254799999999', 'phone', 'driver', 'registration', 'plate'):
            self.assertNotIn(secret, body)
        data = r.json()
        self.assertEqual(data['bus']['fleet_number'], 'KBE 465S')
        self.assertEqual(data['trips'][0]['route'], 'CBD-Rongai')
        self.assertEqual(set(data), {'company', 'bus', 'trips'})
        self.assertEqual(set(data['trips'][0]), {'id', 'route', 'from', 'to', 'departure_at', 'price', 'status'})

    def test_public_stage_page_shows_top_three_and_leaks_nothing(self):
        for i in range(4):
            b = Bus.objects.create(company=self.co, bus_number=f'Q{i}', vehicle_type='matatu_14')
            d = Driver.objects.create(name=f'Hidden{i}', phone_number=f'+25471111111{i}', bus_number=f'Q{i}', company=self.co)
            Trip.objects.create(route=self.route, driver=d, bus=b, capacity=14,
                                departure_at=timezone.now() + timedelta(hours=2 + i))
        r = self.as_().get(f'/api/fleet/s/{self.co.id}/{self.stage.id}/')
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual([b['fleet_number'] for b in data['next_buses']], ['KBE 465S', 'Q0', 'Q1'])
        body = json.dumps(data)
        for secret in ('Hidden', '25471111', 'Secret Name', 'phone'):
            self.assertNotIn(secret, body)

    def test_public_pages_do_not_cross_companies_or_show_inactive(self):
        self.assertEqual(self.as_().get(f'/api/fleet/b/{self.other.id}/KBE465S/').status_code, 404)
        self.assertEqual(self.as_().get(f'/api/fleet/s/{self.other.id}/{self.stage.id}/').status_code, 404)
        self.assertEqual(self.as_().get(f'/api/fleet/b/{self.co.id}/NOPE/').status_code, 404)
        self.assertEqual(self.as_().get(f'/api/fleet/b/{self.co.id}/%20%20/').status_code, 404)
        self.stage.is_active = False
        self.stage.save()
        self.assertEqual(self.as_().get(f'/api/fleet/s/{self.co.id}/{self.stage.id}/').status_code, 404)
        self.bus.is_active = False
        self.bus.save()
        self.assertEqual(self.as_().get(f'/api/fleet/b/{self.co.id}/KBE465S/').status_code, 404)

    def test_public_pages_are_throttled(self):
        from django.core.cache import cache
        cache.clear()
        codes = {self.as_().get(f'/api/fleet/b/{self.co.id}/KBE465S/').status_code for _ in range(70)}
        self.assertIn(429, codes)
        cache.clear()
