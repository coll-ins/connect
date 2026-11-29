"""Final breaker: migrate main's latest -> HEAD -> back over deliberately dirty rows.
Runs on whatever DATABASE_URL points at (SQLite and Postgres)."""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

OLD = [('buses', '0003_bus_plate_optional'), ('drivers', '0005_location_ping'),
       ('companies', '0024_company_booking_cutoff_minutes'), ('fleet', None)]


def migrate(targets):
    ex = MigrationExecutor(connection)
    ex.migrate(targets)
    return MigrationExecutor(connection).loader.project_state([t for t in targets if t[1]]).apps


class DirtyMigration(TransactionTestCase):
    def tearDown(self):
        migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def seed(self, apps):
        Company, Route = apps.get_model('companies', 'Company'), apps.get_model('companies', 'Route')
        Stage, Trip = apps.get_model('companies', 'PickupStage'), apps.get_model('companies', 'Trip')
        Bus, Driver = apps.get_model('buses', 'Bus'), apps.get_model('drivers', 'Driver')
        a = Company.objects.create(name='A SACCO', areas_served='x')
        b = Company.objects.create(name='B SACCO', areas_served='x')
        r1 = Route.objects.create(company=a, name='R1', start_point='a', end_point='b', price=100)
        Route.objects.create(company=a, name='NoStages', start_point='a', end_point='b', price=100)
        r3 = Route.objects.create(company=b, name='AllInactive', start_point='a', end_point='b', price=100)
        # tie on lowest order: lowest id must win; an inactive stage with a lower order must not
        Stage.objects.create(route=r1, name='inactive-first', order=0, is_active=False, latitude=-1.2, longitude=36.8)
        s_a = Stage.objects.create(route=r1, name='A', order=1, latitude=-1.2, longitude=36.8)
        Stage.objects.create(route=r1, name='B-tie', order=1, latitude=-1.21, longitude=36.8)
        Stage.objects.create(route=r3, name='dead', order=1, is_active=False, latitude=-1.2, longitude=36.8)
        nums = ['KB 1', 'kb-1', 'KB1',            # one clashing key (3 buses)
                'ＫＣ２', 'KC2',                   # fullwidth vs ascii, same key after NFKC
                '١٢٣', '', '---', 'é', 'Z' * 20,   # arabic digits, blank, symbols, non-ascii, max length
                'ok 7']
        buses = [Bus.objects.create(company=a, bus_number=n or f'blank{i}', capacity=14, registration_number=f'REG{i}')
                 for i, n in enumerate(nums)]
        Bus.objects.create(company=b, bus_number='KB1', capacity=14, registration_number='REGB')
        ds = []
        for i, n in enumerate(['KB1', 'kc2', 'ＫＣ２', 'ok-7', 'ok 7', 'nobus', '١٢٣', '']):
            ds.append(Driver.objects.create(name=f'd{i}', phone_number=f'+2547{i:08d}', bus_number=n or 'x', company=a))
        Trip.objects.create(route=r1, driver=ds[0], bus=buses[0], capacity=14, departure_at='2026-01-01T10:00:00Z',
                            status='cancelled')
        return s_a

    def test_forward_then_back_then_forward_on_dirty_data(self):
        apps = migrate(OLD)
        s_a = self.seed(apps)
        apps = migrate([('buses', '0005_bus_unique_fleet_key'), ('drivers', '0007_link_drivers_to_buses'),
                        ('companies', '0026_mark_main_stages'), ('fleet', '0003_cash_fixes')])
        Bus, Driver = apps.get_model('buses', 'Bus'), apps.get_model('drivers', 'Driver')
        Stage = apps.get_model('companies', 'PickupStage')
        # no two buses of a company share a key; nothing invented
        keys = [(b.company_id, b.fleet_key) for b in Bus.objects.exclude(fleet_key__isnull=True)]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(all(k[1] for k in keys))
        self.assertEqual(Bus.objects.filter(company__name__in=('A SACCO', 'B SACCO')).count(), 12)
        # a driver is linked at most once per bus and only to a bus of its own company
        for d in Driver.objects.exclude(bus__isnull=True):
            self.assertEqual(d.bus.company_id, d.company_id)
        # exactly one main stage per route with an active stage; none for routes without
        mains = list(Stage.objects.filter(stage_type='main', route__company__name__in=('A SACCO', 'B SACCO')).values_list('route__name', 'name'))
        self.assertEqual(sorted(mains), [('R1', 'A')])
        # reverse all the way and forward again must both work and not lose rows
        apps = migrate(OLD)
        self.assertEqual(apps.get_model('buses', 'Bus').objects.filter(company__name__in=('A SACCO', 'B SACCO')).count(), 12)
        self.assertEqual(apps.get_model('companies', 'Trip').objects.filter(route__company__name='A SACCO').count(), 1)
        migrate([('buses', '0005_bus_unique_fleet_key'), ('drivers', '0007_link_drivers_to_buses'),
                 ('companies', '0026_mark_main_stages'), ('fleet', '0003_cash_fixes')])
