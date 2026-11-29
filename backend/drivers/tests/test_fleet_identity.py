"""P1 fleet identity: fleet_key, driver-bus link, stage type, migrations, duplicates."""
import importlib
from datetime import timedelta

from django.db import connection, IntegrityError, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from buses.models import Bus, fleet_key
from companies.fleet import driver_bus
from companies.models import Company, Route, Trip
from drivers.models import Driver
from users.models import CustomUser

OLD = [('buses', '0003_bus_plate_optional'), ('drivers', '0005_location_ping'),
       ('companies', '0024_company_booking_cutoff_minutes')]
NEW = [('buses', '0005_bus_unique_fleet_key'), ('drivers', '0007_link_drivers_to_buses'),
       ('companies', '0026_mark_main_stages')]


class FleetKeyTests(TestCase):
    def test_normalizer(self):
        for raw, key in (('kbe-465s', 'KBE465S'), (' KBE 465S ', 'KBE465S'), ('14', '14'),
                         ('---', None), ('', None), (None, None)):
            self.assertEqual(fleet_key(raw), key)

    def test_case_variant_is_a_duplicate_in_the_same_company_only(self):
        a, b = Company.objects.create(name='A'), Company.objects.create(name='B')
        Bus.objects.create(company=a, bus_number='K1', capacity=14)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Bus.objects.bulk_create([Bus(company=a, bus_number='k-1', capacity=14, fleet_key='K1')])
        Bus.objects.create(company=b, bus_number='k-1', capacity=14)  # other company is fine
        self.assertEqual(Bus.objects.get(company=b).fleet_key, 'K1')

    def test_old_clashing_row_stays_editable(self):
        a = Company.objects.create(name='A')
        Bus.objects.create(company=a, bus_number='K1', capacity=14)
        # As migration 0004 leaves a clash: a new clashing bus is refused on create.
        old = Bus.objects.create(company=a, bus_number='old', capacity=14)
        Bus.objects.filter(pk=old.pk).update(bus_number='k1', fleet_key=None)
        old.refresh_from_db()
        old.maintenance_status = 'maintenance'
        old.save()  # must not raise
        self.assertIsNone(old.fleet_key)


@override_settings(SECURE_SSL_REDIRECT=False)
class DuplicateRejectionTests(TestCase):
    def setUp(self):
        self.co = Company.objects.create(name='Co')
        self.other = Company.objects.create(name='Other')
        self.manager = CustomUser.objects.create_user(
            username='m', password='password123', phone_number='+254700000001',
            role='company_manager', company=self.co)
        self.c = APIClient()
        self.c.force_authenticate(self.manager)
        self.bus = Bus.objects.create(company=self.co, bus_number='KBE 465S', capacity=14)
        self.foreign = Bus.objects.create(company=self.other, bus_number='Z9', capacity=14)

    def driver(self, phone='0712345678', **extra):
        body = {'name': 'Jane Wanjiru', 'phone_number': phone, 'password': 'Str0ng!pass9', **extra}
        return self.c.post('/api/drivers/', body, format='json')

    def test_bus_numbers_differing_only_by_case_or_dashes_are_refused(self):
        r = self.c.post('/api/buses/', {'bus_number': 'kbe465s', 'registration_number': 'KDK 404M',
                                        'vehicle_type': 'matatu_14'}, format='json')
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn('fleet number', str(r.json()['bus_number']))

    def test_driver_with_bus_id_gets_the_fleet_number_written_through(self):
        r = self.driver(bus=self.bus.id)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual((r.json()['bus'], r.json()['bus_number']), (self.bus.id, 'KBE 465S'))

    def test_typed_fleet_number_links_the_existing_bus(self):
        r = self.driver(bus_number='kbe-465s')
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()['bus'], self.bus.id)

    def test_typed_number_with_no_bus_stays_text(self):
        r = self.driver(bus_number='NEW 77')
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIsNone(r.json()['bus'])

    def test_second_driver_on_the_same_bus_is_refused(self):
        self.assertEqual(self.driver(bus=self.bus.id).status_code, 201)
        r = self.driver(phone='0722333444', bus=self.bus.id)
        self.assertEqual(r.status_code, 400)
        self.assertIn('already belongs to', str(r.json()['bus']))
        r = self.driver(phone='0722333444', bus_number='KBE465S')
        self.assertEqual(r.status_code, 400)
        self.assertIn('already belongs to', str(r.json()['bus_number']))

    def test_unknown_or_foreign_bus_id_is_refused(self):
        self.assertEqual(self.driver(bus=999999).status_code, 400)
        r = self.driver(bus=self.foreign.id)
        self.assertEqual(r.status_code, 400)
        self.assertIn('company', str(r.json()['bus']))

    def test_update_to_another_conductors_bus_is_refused_and_own_bus_is_fine(self):
        first = self.driver(bus=self.bus.id).json()
        other = self.driver(phone='0722333444', bus_number='Q1').json()
        self.assertEqual(self.c.patch(f"/api/drivers/{other['id']}/", {'bus': self.bus.id}, format='json').status_code, 400)
        self.assertEqual(self.c.patch(f"/api/drivers/{first['id']}/", {'name': 'Jane Mwangi'}, format='json').status_code, 200)
        self.assertEqual(self.c.patch(f"/api/drivers/{first['id']}/", {'bus': self.bus.id}, format='json').status_code, 200)

    def test_driver_bus_follows_the_link_and_matches_on_fleet_key(self):
        d = Driver.objects.create(name='J', phone_number='+254700000099', company=self.co, bus_number='kbe 465s')
        bus, err = driver_bus(d, 'matatu_14')
        self.assertEqual((bus.pk, err), (self.bus.pk, None))
        self.assertEqual(Bus.objects.filter(company=self.co).count(), 1)


@override_settings(SECURE_SSL_REDIRECT=False)
class TripCardFleetNumberTests(TestCase):
    def build(self, n, off=0):
        co = Company.objects.get_or_create(name='Co')[0]
        for i in range(off, off + n):
            r = Route.objects.create(company=co, name=f'R{i}', start_point='A', end_point='B', price=100)
            d = Driver.objects.create(name=f'D{i}', phone_number=f'07000{i:05d}', bus_number=f'T{i}', company=co)
            b = Bus.objects.create(company=co, bus_number=f'F{i}', vehicle_type='matatu_14')
            Trip.objects.create(route=r, driver=d, bus=b, capacity=14,
                                departure_at=timezone.now() + timedelta(hours=i + 1))

    def hit(self):
        with CaptureQueriesContext(connection) as q:
            r = APIClient().get('/api/companies/trips/')
        return r.json(), len(q)

    def test_fleet_number_on_every_card_without_extra_queries(self):
        self.build(2)
        _, small = self.hit()
        self.build(10, 10)
        cards, big = self.hit()
        self.assertEqual(sorted(c['fleet_number'] for c in cards)[:2], ['F0', 'F1'])
        self.assertLessEqual(big, small + 2)

    def test_trip_without_bus_has_no_fleet_number(self):
        co = Company.objects.create(name='Co')
        r = Route.objects.create(company=co, name='R', start_point='A', end_point='B', price=100)
        d = Driver.objects.create(name='D', phone_number='+254700000010', bus_number='T1', company=co)
        Trip.objects.create(route=r, driver=d, capacity=14, departure_at=timezone.now() + timedelta(hours=1))
        self.assertIsNone(APIClient().get('/api/companies/trips/').json()[0]['fleet_number'])


class FleetMigrationTests(TransactionTestCase):
    """Up, down and twice, on dirty data: dupes, case variants, blanks, cross-company."""

    def migrate(self, targets):
        ex = MigrationExecutor(connection)
        ex.migrate(targets)
        return ex.loader.project_state(targets).apps

    def tearDown(self):
        ex = MigrationExecutor(connection)
        ex.migrate(ex.loader.graph.leaf_nodes())

    def seed(self, apps):
        Company, Route = apps.get_model('companies', 'Company'), apps.get_model('companies', 'Route')
        Stage, Bus, Driver = (apps.get_model('companies', 'PickupStage'),
                              apps.get_model('buses', 'Bus'), apps.get_model('drivers', 'Driver'))
        a, b = Company.objects.create(name='A'), Company.objects.create(name='B')
        for co, num in ((a, 'KBE 465S'), (b, 'KBE 465S'), (a, 'k1'), (a, 'K1'), (a, '-'), (a, ''), (a, 'ZZ1')):
            Bus.objects.create(company=co, bus_number=num, vehicle_type='other', capacity=10)
        n = iter(range(10))

        def drv(co, num):
            return Driver.objects.create(name=f'D{num}', phone_number=f'07100000{next(n)}', bus_number=num, company=co)
        self.d = {
            'plain': drv(a, 'kbe-465s'), 'cross': drv(b, 'KBE465S'), 'dupe_bus': drv(a, 'k1'),
            'no_bus': drv(a, 'X9'), 'claim1': drv(a, 'zz1'), 'claim2': drv(a, 'ZZ-1'), 'blank': drv(a, ''),
        }
        route = Route.objects.create(company=a, name='R', start_point='s', end_point='e', price=100)
        mk = lambda name, order, active: Stage.objects.create(  # noqa: E731
            route=route, name=name, latitude=-1, longitude=36, order=order, is_active=active)
        self.stages = {'gone': mk('gone', 0, False), 'first': mk('first', 1, True),
                       'tie': mk('tie', 1, True), 'last': mk('last', 5, True)}

    def test_up_down_up_on_dirty_data(self):
        old = self.migrate(OLD)
        self.seed(old)
        new = self.migrate(NEW)
        Bus, Driver, Stage = (new.get_model('buses', 'Bus'), new.get_model('drivers', 'Driver'),
                              new.get_model('companies', 'PickupStage'))

        keys = sorted(Bus.objects.values_list('company__name', 'bus_number', 'fleet_key'))
        by = {(c, n): k for c, n, k in keys}
        self.assertEqual(by[('A', 'KBE 465S')], 'KBE465S')
        self.assertEqual(by[('B', 'KBE 465S')], 'KBE465S')
        self.assertIsNone(by[('A', 'k1')]); self.assertIsNone(by[('A', 'K1')])
        self.assertIsNone(by[('A', '-')]); self.assertIsNone(by[('A', '')])

        linked = {k: Driver.objects.get(pk=v.pk).bus_id for k, v in self.d.items()}
        self.assertIsNotNone(linked['plain'])
        self.assertIsNotNone(linked['cross'])
        self.assertNotEqual(linked['plain'], linked['cross'])
        for k in ('dupe_bus', 'no_bus', 'claim1', 'claim2', 'blank'):
            self.assertIsNone(linked[k], k)
        self.assertEqual(Bus.objects.filter(company__name__in=['A', 'B']).count(), 7)  # nothing created

        mine = Stage.objects.filter(route__name='R', route__company__name='A')
        types = {s.name: s.stage_type for s in mine}
        self.assertEqual(types, {'gone': 'stop', 'first': 'main', 'tie': 'stop', 'last': 'stop'})
        self.assertEqual({s.radius_m for s in mine}, {150})

        # idempotent: run each data step again, nothing changes
        before = (sorted(Bus.objects.values_list('pk', 'fleet_key')), sorted(Driver.objects.values_list('pk', 'bus_id')),
                  sorted(Stage.objects.values_list('pk', 'stage_type')))
        importlib.import_module('buses.migrations.0004_bus_fleet_key').backfill_keys(new, None)
        importlib.import_module('drivers.migrations.0007_link_drivers_to_buses').link_drivers(new, None)
        importlib.import_module('companies.migrations.0026_mark_main_stages').mark_main(new, None)
        after = (sorted(Bus.objects.values_list('pk', 'fleet_key')), sorted(Driver.objects.values_list('pk', 'bus_id')),
                 sorted(Stage.objects.values_list('pk', 'stage_type')))
        self.assertEqual(before, after)

        # down, then up again
        back = self.migrate(OLD)
        self.assertEqual(back.get_model('buses', 'Bus').objects.filter(company__name__in=['A', 'B']).count(), 7)
        self.assertEqual(back.get_model('drivers', 'Driver').objects.filter(company__name__in=['A', 'B']).count(), 7)
        again = self.migrate(NEW)
        self.assertEqual(again.get_model('buses', 'Bus').objects.filter(fleet_key='KBE465S').count(), 2)
        self.assertEqual(again.get_model('drivers', 'Driver').objects.filter(bus__isnull=False).count(), 2)
