"""Final breaker: the queue backstop is reachable only through the cron endpoint, with the secret,
and really advances queues and closes stale shifts (no mocks of the command)."""
from datetime import timedelta

from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from fleet.models import LIVE, BusShift, StageQueueEntry

from .world import QueueWorld

SECRET = 'final-secret-' + 'x' * 30
URL = '/api/internal/cron/advance-queues/'


@override_settings(CRON_SECRET=SECRET)
class FinalCron(QueueWorld, TestCase):
    def setUp(self):
        cache.clear()
        self.make_world()

    def stale_state(self):
        d = self.bus()
        e = StageQueueEntry.objects.create(stage=self.stage, bus=d.bus, driver=d, state='reserved', seq=1,
                                           reserved_until=timezone.now() - timedelta(minutes=1))
        s = BusShift.objects.create(bus=d.bus, driver=d, opened_at=timezone.now() - timedelta(hours=20))
        return e, s

    def test_refused_without_or_with_wrong_secret_and_by_get(self):
        e, s = self.stale_state()
        c = Client()
        self.assertEqual(c.post(URL).status_code, 404)
        self.assertEqual(c.post(URL, HTTP_X_CRON_SECRET='x' * len(SECRET)).status_code, 404)
        self.assertEqual(c.post(URL + '?secret=' + SECRET).status_code, 404)
        self.assertEqual(c.get(URL, HTTP_X_CRON_SECRET=SECRET).status_code, 404)
        e.refresh_from_db(); s.refresh_from_db()
        self.assertIn(e.state, LIVE)
        self.assertIsNone(s.closed_at)

    def test_with_secret_runs_the_real_backstop(self):
        e, s = self.stale_state()
        r = Client().post(URL, HTTP_X_CRON_SECRET=SECRET)
        self.assertEqual(r.status_code, 200, r.content)
        e.refresh_from_db(); s.refresh_from_db()
        self.assertEqual(e.state, 'lapsed')
        self.assertTrue(s.undeclared and s.closed_at)
        self.assertIn('advanced 1 stage', r.json()['output'])

    def test_run_with_no_fleet_settings_at_all_is_a_clean_200(self):
        from fleet.models import CompanyFleetSettings
        CompanyFleetSettings.objects.all().delete()
        r = Client().post(URL, HTTP_X_CRON_SECRET=SECRET)
        self.assertEqual(r.status_code, 200, r.content)
