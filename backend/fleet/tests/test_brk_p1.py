"""Breaker round on P1 fleet identity. Each test here reproduces a bug: it fails
until the app is fixed. Never edit these to pass; fix the app."""
import re
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from buses.models import Bus
from buses.serializers import BusSerializer
from companies.models import Company
from drivers.models import Driver
from drivers.serializers import DriverSerializer
from fleet import qr
from users.models import CustomUser

FRONT = 'https://connect.example.co.ke'
OLD = [('buses', '0003_bus_plate_optional'), ('drivers', '0005_location_ping'),
       ('companies', '0024_company_booking_cutoff_minutes')]
NEW = [('buses', '0005_bus_unique_fleet_key'), ('drivers', '0007_link_drivers_to_buses'),
       ('companies', '0026_mark_main_stages')]


def _user(co, role, phone, name=None):
    return CustomUser.objects.create_user(
        username=name or f'{role}{phone}', password='password123', phone_number=phone, role=role, company=co)


@override_settings(SECURE_SSL_REDIRECT=False, FRONTEND_URL=FRONT)
class BrkFleetP1Tests(TestCase):
    def setUp(self):
        cache.clear()
        self.a = Company.objects.create(name='Alpha SACCO')
        self.b = Company.objects.create(name='Beta SACCO')
        self.manager_a = _user(self.a, 'company_manager', '+254700000101')
        self.manager_b = _user(self.b, 'company_manager', '+254700000102')
        self.bus_a = Bus.objects.create(company=self.a, bus_number='KBE 465S', capacity=14)
        self.bus_b = Bus.objects.create(company=self.b, bus_number='B7', capacity=14)
        self.driver_a = Driver.objects.create(name='Alpha Conductor', phone_number='+254711000001',
                                              bus_number='A1', company=self.a)
        self.driver_b = Driver.objects.create(name='Beta Conductor', phone_number='+254711000002',
                                              bus_number='X', company=self.b)

    def as_(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    # HIGH: cross-company bus link through the writable `company` field.
    def test_brk_driver_patch_with_foreign_company_links_foreign_bus(self):
        r = self.as_(self.manager_a).patch(f'/api/drivers/{self.driver_a.id}/',
                                           {'company': self.b.id, 'bus': self.bus_b.id}, format='json')
        self.driver_a.refresh_from_db()
        self.assertEqual(self.driver_a.company_id, self.a.id)
        self.assertNotEqual(self.driver_a.bus_id, self.bus_b.id,
                            f'company A conductor now owns company B bus ({r.status_code} {r.content!r})')
        # and company B can no longer put its own conductor on its own bus
        r2 = self.as_(self.manager_b).patch(f'/api/drivers/{self.driver_b.id}/', {'bus': self.bus_b.id}, format='json')
        self.assertEqual(r2.status_code, 200, r2.content)

    # MEDIUM: fullwidth / Arabic-Indic digits pass isalnum() and are not folded.
    def test_brk_lookalike_unicode_fleet_number_is_not_a_duplicate(self):
        Bus.objects.create(company=self.a, bus_number='14', capacity=14)
        c = self.as_(self.manager_a)
        for lookalike in ('ＫＢＥ４６５Ｓ', '١٤'):
            with self.subTest(lookalike=lookalike):
                r = c.post('/api/buses/', {'bus_number': lookalike, 'registration_number': 'KDK 404M',
                                           'vehicle_type': 'matatu_14'}, format='json')
                self.assertEqual(r.status_code, 400, f'{lookalike!r} accepted as a new fleet number: {r.content!r}')

    # MEDIUM: a non-ASCII fleet_key makes a QR payload the public endpoint can never resolve.
    def test_brk_unicode_fleet_number_qr_points_at_404(self):
        bus = Bus.objects.create(company=self.a, bus_number='Ｚ９', capacity=14)
        tail = qr.bus_url(bus).rsplit('/', 1)[1]
        self.assertRegex(tail, r'^[A-Z0-9]{1,20}$', f'QR payload tail {tail!r} is rejected by public_bus')
        r = APIClient().get(f'/api/fleet/b/{self.a.id}/Z9/')
        self.assertEqual(r.status_code, 200, r.content)

    # MEDIUM: 'ß'.upper() == 'SS' so a 20-char number gives a key longer than the
    # varchar(20) column (Postgres: DataError -> 500; SQLite stores it silently).
    def test_brk_sharp_s_fleet_key_overflows_column(self):
        c = self.as_(self.manager_a)
        c.raise_request_exception = False
        r = c.post('/api/buses/', {'bus_number': 'ß' * 11, 'registration_number': 'KDK 405M',
                                   'vehicle_type': 'matatu_14'}, format='json')
        self.assertNotEqual(r.status_code, 500, r.content)
        if r.status_code == 201:
            key = Bus.objects.get(pk=r.json()['id']).fleet_key or ''
            self.assertLessEqual(len(key), Bus._meta.get_field('fleet_key').max_length, key)

    # MEDIUM: AnonRateThrottle skips authenticated users, so any signed-up
    # passenger can enumerate every company's buses and stages without limit.
    def test_brk_authenticated_user_bypasses_public_throttle(self):
        passenger = _user(None, 'passenger', '+254700000199')
        c = self.as_(passenger)
        codes = {c.get(f'/api/fleet/b/{self.a.id}/N{i}/').status_code for i in range(70)}
        self.assertIn(429, codes, f'70 public lookups in a burst, never throttled: {codes}')

    # MEDIUM: race -- two managers pick the same bus for two new conductors at once.
    # Validation passes for both; the loser hits unique_driver_per_bus -> unhandled 500.
    def test_brk_concurrent_driver_create_on_same_bus_is_500(self):
        original = DriverSerializer.validate

        def racing(self_, attrs):
            out = original(self_, attrs)
            Driver.objects.create(name='Other Tab', phone_number='+254711000009', bus_number='KBE 465S',
                                  company_id=self.a.id, bus=self.bus_a)  # the other request commits first
            return out

        c = self.as_(self.manager_a)
        c.raise_request_exception = False
        with mock.patch.object(DriverSerializer, 'validate', racing):
            r = c.post('/api/drivers/', {'name': 'Jane Wanjiru', 'phone_number': '0712345678',
                                         'password': 'Str0ng!pass9', 'bus': self.bus_a.id}, format='json')
        self.assertEqual(r.status_code, 400, f'got {r.status_code}: {r.content[:200]!r}')

    # MEDIUM: race -- two buses created with the same fleet number at once. Bus.save()
    # nulls the clashing key instead of letting the unique constraint fire, so the
    # duplicate is stored (no QR, 409 on its code, ambiguous iexact match).
    def test_brk_concurrent_bus_create_stores_duplicate_fleet_number(self):
        original = BusSerializer.validate_bus_number

        def racing(self_, value):
            out = original(self_, value)
            Bus.objects.create(company=self.a, bus_number='K-77', capacity=14)  # other request commits first
            return out

        c = self.as_(self.manager_a)
        c.raise_request_exception = False
        with mock.patch.object(BusSerializer, 'validate_bus_number', racing):
            r = c.post('/api/buses/', {'bus_number': 'k77', 'registration_number': 'KDK 406M',
                                       'vehicle_type': 'matatu_14'}, format='json')
        same = [b for b in Bus.objects.filter(company=self.a) if re.sub(r'[^A-Z0-9]', '', b.bus_number.upper()) == 'K77']
        self.assertEqual(len(same), 1, f'{r.status_code}: two buses share fleet number K77 {[b.fleet_key for b in same]}')

    # LOW: bus-id oracle -- a foreign bus id and a non-existent id answer differently.
    def test_brk_foreign_bus_id_distinguishable_from_missing(self):
        c = self.as_(self.manager_a)
        foreign = c.patch(f'/api/drivers/{self.driver_a.id}/', {'bus': self.bus_b.id}, format='json').json()
        missing = c.patch(f'/api/drivers/{self.driver_a.id}/', {'bus': 999999}, format='json').json()
        self.assertEqual(foreign, missing)


class BrkFleetMigrationTests(TransactionTestCase):
    """Dirty live data: a number whose upper-case form is longer than 20 chars."""

    def tearDown(self):
        ex = MigrationExecutor(connection)
        ex.migrate(ex.loader.graph.leaf_nodes())

    def test_brk_backfill_sharp_s_number_overflows_fleet_key(self):
        ex = MigrationExecutor(connection)
        ex.migrate(OLD)
        old = ex.loader.project_state(OLD).apps
        co = old.get_model('companies', 'Company').objects.create(name='A')
        old.get_model('buses', 'Bus').objects.create(company=co, bus_number='STRAßE' + 'ß' * 9,
                                                     vehicle_type='other', capacity=10)
        ex = MigrationExecutor(connection)
        ex.migrate(NEW)  # Postgres: DataError value too long for type character varying(20)
        new = ex.loader.project_state(NEW).apps
        key = new.get_model('buses', 'Bus').objects.get(company__name='A').fleet_key or ''
        self.assertLessEqual(len(key), 20, key)
