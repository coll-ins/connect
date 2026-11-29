"""Turning the queue off frees its entries; an override on a vanished stage is a clean error;
a long GPS gap is checked for speed but never refuses a real drive."""
from unittest import mock

from django.test import TestCase

from companies.models import PickupStage
from fleet import queue
from fleet.models import LIVE, QueueEvent, StageQueueEntry

from .world import QueueWorld, north


class OffAndOverride(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()
        self.a, self.b, self.c = self.bus(), self.bus(), self.bus()
        self.fix(self.a, 0, at=0)
        self.fix(self.b, 0, at=1)
        self.reserve(self.c, 800, at=2)

    def live(self):
        return StageQueueEntry.objects.filter(state__in=LIVE).count()

    def test_turning_the_queue_off_frees_every_entry_and_on_starts_clean(self):
        manager = self.staff('company_manager')
        self.assertEqual(self.live(), 3)
        r = self.api(manager).put('/api/fleet/settings/', {'queue_enabled': False}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.live(), 0)
        self.assertEqual(QueueEvent.objects.filter(reason='Queue turned off').count(), 3)
        self.api(manager).put('/api/fleet/settings/', {'queue_enabled': True}, format='json')
        self.assertEqual(self.live(), 0)
        self.fix(self.a, 0, at=700)                       # last fix was over 10 min ago: arrives fresh
        self.assertEqual(self.line(), [(self.a.bus.bus_number, 'present')])

    def test_saving_other_settings_leaves_the_queue_alone(self):
        manager = self.staff('company_manager')
        self.api(manager).put('/api/fleet/settings/', {'reserve_km': 5}, format='json')
        self.assertEqual(self.live(), 3)

    def test_override_on_a_deleted_stage_is_404_not_500(self):
        op = self.staff('company_operator')
        stale = PickupStage.objects.select_related('route').get(pk=self.stage.pk)
        entry = self.entry(self.a)
        self.stage.delete()
        with mock.patch('fleet.views._main_stage', return_value=stale):
            r = self.api(op).post(f'/api/fleet/stages/{stale.pk}/override/',
                                  {'action': 'remove', 'entry_id': entry.pk, 'reason': 'test reason'}, format='json')
        self.assertEqual(r.status_code, 404, r.content)

    def test_override_on_a_stage_that_stopped_being_main_is_409(self):
        op = self.staff('company_operator')
        stale = PickupStage.objects.select_related('route').get(pk=self.stage.pk)
        entry = self.entry(self.a)
        PickupStage.objects.filter(pk=stale.pk).update(stage_type='stop')
        with mock.patch('fleet.views._main_stage', return_value=stale):
            r = self.api(op).post(f'/api/fleet/stages/{stale.pk}/override/',
                                  {'action': 'remove', 'entry_id': entry.pk, 'reason': 'test reason'}, format='json')
        self.assertEqual(r.status_code, 409, r.content)
        self.assertEqual(self.entry(self.a).state, 'present')

    def test_clear_is_a_noop_when_the_queue_is_empty(self):
        StageQueueEntry.objects.update(state='lapsed')
        queue.clear(self.settings)
        self.assertEqual(self.live(), 0)


class LongGap(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()

    def post(self, driver, metres, at):
        lat, lng = north(metres)
        self.at(at)
        with self.frozen():
            return self.api(driver.account).post(
                f'/api/drivers/{driver.pk}/location/',
                {'latitude': lat, 'longitude': lng, 'accuracy_m': 10, 'fix_at': self.now.isoformat()}, format='json')

    def test_9km_after_30_minutes_is_a_real_drive(self):
        a = self.bus()
        self.post(a, 0, 0)
        r = self.post(a, 9000, 30 * 60)                   # 18 km/h
        self.assertFalse(r.json().get('ignored'), r.content)

    def test_teleport_inside_the_long_window_is_refused(self):
        a = self.bus()
        self.post(a, 0, 0)
        r = self.post(a, 60000, 25 * 60)                  # 144 km/h
        self.assertEqual(r.json().get('ignored'), 'jump', r.content)


class AdvanceAllSkipsVanishedStage(QueueWorld, TestCase):
    def test_stage_deleted_during_the_cron_run_is_skipped(self):
        self.make_world()
        self.fix(self.bus(), 0, at=0)
        # The stage disappears between listing live entries and loading the stage.
        with mock.patch.object(PickupStage.objects, 'select_related',
                               side_effect=lambda *a: PickupStage.objects.none()):
            queue.advance_all()  # must not raise


class AdmitKeepsTheLatestFix(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()
        self.a = self.bus()
        self.op = self.staff('company_operator')

    def admit(self):
        with self.frozen():
            r = self.api(self.op).post(f'/api/fleet/stages/{self.stage.pk}/override/',
                                       {'action': 'admit', 'bus_id': self.a.bus_id, 'reason': 'Let it in'}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()['entries'][0]

    def test_an_admitted_bus_that_just_pinged_is_not_shown_as_silent(self):
        self.settings.queue_enabled = False                    # the fix arrives while the queue is off: no entry
        self.settings.save()
        self.fix(self.a, 60, at=0)
        self.settings.queue_enabled = True
        self.settings.save()
        self.at(10)
        row = self.admit()
        self.assertFalse(row['no_signal'])
        self.assertEqual((row['distance_m'], row['eta_s']), (60, 0))

    def test_an_admitted_bus_with_an_old_fix_has_no_signal_until_it_pings(self):
        self.settings.queue_enabled = False
        self.settings.save()
        self.fix(self.a, 60, at=0)
        self.settings.queue_enabled = True
        self.settings.save()
        self.at(400)
        row = self.admit()
        self.assertTrue(row['no_signal'])
        self.assertIsNone(row['distance_m'])


class SilentPhones(QueueWorld, TestCase):
    def setUp(self):
        self.make_world()

    def state(self):
        return (list(StageQueueEntry.objects.order_by('id').values_list('state', 'seq', 'promoted_at', 'grace_until')),
                QueueEvent.objects.count())

    def test_a_line_of_silent_buses_clears_once_and_stays_put(self):
        for i in range(4):
            self.fix(self.bus(), 40, at=i)
        self.assertTrue(self.advance(at=1500))
        self.assertEqual(self.line(), [])
        after = self.state()
        self.assertFalse(self.advance(at=1500))
        self.assertEqual(self.state(), after)
        self.assertEqual(QueueEvent.objects.filter(reason='No signal for 20 minutes').count(), 4)

    def test_a_silent_bus_given_a_grace_late_shows_the_whole_grace_and_loses_none_of_it(self):
        a, b, c = self.bus(), self.bus(), self.bus()
        self.fix(a, 40, at=0)
        self.fix(b, 40, at=1)
        self.reserve(c, 800, at=2)                        # then c's phone goes quiet
        self.fix(a, 400, at=599)
        self.fix(a, 1200, at=600)                         # a leaves; c reaches place 2 with no signal
        entry = self.entry(c)
        self.assertEqual(entry.state, 'queued')
        grace = int((entry.grace_until - entry.grace_started_at).total_seconds())
        with self.frozen():
            self.assertEqual(queue.grace_left_s(entry, self.now), grace)
        self.fix(c, 790, at=700)                          # signal back: the silent 100 s were not counted
        entry.refresh_from_db()
        with self.frozen():
            self.assertAlmostEqual(queue.grace_left_s(entry, self.now), grace, delta=10)


class FrontAlarmUnanswered(QueueWorld, TestCase):
    """A bus promoted to the front with a dead phone gives the spot up after ACK_DEMOTE_S,
    not after the full 20 minute silent window; a bus still sending GPS keeps it."""

    def setUp(self):
        self.make_world()
        self.a, self.b, self.c = self.bus(), self.bus(), self.bus()
        self.fix(self.a, 0, at=0)
        self.fix(self.b, 0, at=1)
        self.fix(self.c, 0, at=2)

    def leave_front(self, at):
        self.fix(self.c, 0, at=at - 1)
        self.fix(self.a, 400, at=at)                # past radius + exit margin: departed

    def test_dead_phone_at_the_front_is_demoted_after_the_ack_window(self):
        self.leave_front(600)                       # b is promoted; its last fix was at t=1
        self.assertEqual(self.line()[0][0], self.b.bus.bus_number)
        self.fix(self.c, 0, at=600 + queue.ACK_DEMOTE_S - 10)
        self.advance(at=600 + queue.ACK_DEMOTE_S - 5)
        self.assertEqual(self.line()[0][0], self.b.bus.bus_number)
        self.fix(self.c, 0, at=600 + queue.ACK_DEMOTE_S)
        self.advance(at=600 + queue.ACK_DEMOTE_S + 1)
        self.assertEqual(self.line()[0][0], self.c.bus.bus_number)
        # Two buses left, so the bottom is still top-2: it is released rather than demoted.
        self.assertTrue(QueueEvent.objects.filter(
            bus_id=self.b.bus_id, reason='No answer to the front-of-line alarm and no signal').exists())

    def test_front_bus_still_sending_gps_keeps_the_spot_without_an_ack(self):
        self.leave_front(600)
        for t in range(630, 600 + queue.ACK_DEMOTE_S * 2, 30):
            self.fix(self.b, 0, at=t)
            self.fix(self.c, 0, at=t)
        self.advance(at=600 + queue.ACK_DEMOTE_S * 2)
        self.assertEqual(self.line()[0][0], self.b.bus.bus_number)
