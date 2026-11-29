import json

from django.core.management import call_command, CommandError
from django.test import SimpleTestCase, TestCase, override_settings

from companies.geo import haversine_m, orient_path, parse_geometry, point_along
from companies.management.commands.simulate_bus import path_length_m

LINE = {'type': 'LineString', 'coordinates': [[36.82, -1.28], [36.83, -1.29]]}


class SimulatorMathTests(SimpleTestCase):
    def test_geojson_is_read_as_lng_lat(self):
        self.assertEqual(parse_geometry(LINE), [(-1.28, 36.82), (-1.29, 36.83)])

    def test_feature_string_and_multiline_forms(self):
        feat = {'type': 'Feature', 'geometry': LINE}
        self.assertEqual(len(parse_geometry(feat)), 2)
        self.assertEqual(len(parse_geometry(json.dumps(feat))), 2)
        multi = {'type': 'MultiLineString', 'coordinates': [LINE['coordinates'], LINE['coordinates']]}
        self.assertEqual(len(parse_geometry(multi)), 4)

    def test_junk_geometry_is_rejected(self):
        for bad in (None, '', 'not json', {}, [], {'type': 'Point', 'coordinates': [1, 2]},
                    {'type': 'LineString', 'coordinates': [[1, 2]]}):
            self.assertIsNone(parse_geometry(bad), bad)

    def test_path_is_oriented_to_start_at_the_stage(self):
        path = [(-1.30, 36.80), (-1.29, 36.81), (-1.28, 36.82)]
        self.assertEqual(orient_path(path, (-1.2801, 36.8201))[0], (-1.28, 36.82))
        self.assertEqual(orient_path(path, (-1.30, 36.80))[0], (-1.30, 36.80))

    def test_point_along_walks_and_finishes(self):
        a, b = (-1.28, 36.82), (-1.28, 36.83)
        total = haversine_m(a, b)
        self.assertAlmostEqual(path_length_m([a, b]), total, places=3)
        (lat, lng), done = point_along([a, b], total / 2)
        self.assertFalse(done)
        self.assertAlmostEqual(lng, 36.825, places=4)
        self.assertTrue(point_along([a, b], total + 10)[1])


@override_settings(DEBUG=True, APP_ENVIRONMENT='development')
class SimulatorCommandSafetyTests(TestCase):
    def test_trip_option_is_required(self):
        with self.assertRaises(CommandError):
            call_command('simulate_bus')

    @override_settings(DEBUG=True, APP_ENVIRONMENT='production')
    def test_command_is_disabled_in_production_even_if_debug_is_enabled(self):
        with self.assertRaisesMessage(
            CommandError,
            'simulate_bus is limited to non-production DEBUG environments.',
        ):
            call_command('simulate_bus', trip=1)


@override_settings(DEBUG=True, APP_ENVIRONMENT='development')
class SimulatedBusMovesTests(TestCase):
    def test_a_simulated_bus_is_accepted_by_the_gps_endpoint_and_reaches_the_end(self):
        from datetime import timedelta
        from decimal import Decimal
        from unittest import mock

        from django.contrib.auth import get_user_model
        from django.utils import timezone

        from companies.models import Company, PickupStage, Route, Trip
        from drivers.models import Driver

        company = Company.objects.create(name='Sim SACCO', areas_served='Nairobi')
        route = Route.objects.create(company=company, name='A - B', start_point='A', end_point='B',
                                     price=Decimal('100'))
        PickupStage.objects.create(route=route, name='A', order=1, latitude=Decimal('-1.2800'),
                                   longitude=Decimal('36.8200'))
        PickupStage.objects.create(route=route, name='B', order=2, latitude=Decimal('-1.2800'),
                                   longitude=Decimal('36.8300'))
        phone = '+254711000123'
        driver = Driver.objects.create(name='Sim', phone_number=phone, bus_number='KB1', company=company)
        get_user_model().objects.create_user(username='simdrv', password='pw-123456x', phone_number=phone,
                                             role='driver', company=company)
        trip = Trip.objects.create(route=route, driver=driver, capacity=14,
                                   departure_at=timezone.now() + timedelta(hours=5))

        with mock.patch('companies.management.commands.simulate_bus.time.sleep'):
            call_command('simulate_bus', trip=trip.pk, in_process=True, no_wait=True, interval=3.0,
                         speed_kmh=40.0, stdout=mock.MagicMock())

        driver.refresh_from_db()
        self.assertIsNotNone(driver.latitude, 'every fix was ignored: the simulator sent no accuracy')
        self.assertAlmostEqual(driver.longitude, 36.83, places=3)
