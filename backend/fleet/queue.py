"""The stage queue, driven by the conductors' GPS.

Rank is order by seq. The first two places must be buses inside the radius of
the main stage; places 3 and lower may be reserved from up to reserve_km away.
A top-2 bus that is not at the stage gets a traffic-aware grace before it is
demoted to the bottom. When the front bus leaves the stage it is marked
departed and the next bus is promoted in the same transaction.

Lock order everywhere: the PickupStage row, then its entries.
"""
import logging
import threading
from datetime import timedelta

from django.core.exceptions import ObjectDoesNotExist
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from bookings.departure import _metres
from companies.models import Company, PickupStage
from drivers.models import Driver

from . import cash
from .models import LIVE, BusShift, CompanyFleetSettings, QueueEvent, RouteTimeBand, StageQueueEntry

logger = logging.getLogger(__name__)

# Phone fixes are accepted up to 50 m accuracy: a bus must be twice that far past
# the radius before it counts as gone, so one noisy fix never departs it.
EXIT_MARGIN_M = 100
STALE_S = 180           # no fix for this long = no signal: the grace timer stops
HARD_DEMOTE_S = 20 * 60  # ...but a bus with no signal for this long is demoted anyway
ACK_S = 120             # a promoted conductor who has not confirmed by now shows red
ACK_DEMOTE_S = 300      # ...and one who also has no signal by now gives up the front
FALLBACK_KMH = 15.0
DETOUR = 1.3            # road distance over straight-line distance
TRAFFIC_KMH = {'heavy': 6.0, 'slow': 10.0}
CLOSING_FRACTION = 0.30  # closing in = distance down 30% per 5 minutes
CLOSING_WINDOW_S = 300
CLOSING_MIN_S = 60
APPROACH_M = 50         # a reserved bus this much closer than its last fix refreshes its hold
JOIN_BOX_DEG = 0.0095   # ~1 km: the largest stage radius, as a cheap bounding box
# A bus joins when it arrives: its previous fix was outside the radius or older
# than this. A bus with no live entry that stands inside also joins, unless an
# operator removed it or it already left (see _just_left_or_removed).
ARRIVAL_GAP_S = 600
SHIFT_MAX = timedelta(hours=16)


class QueueError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.message = message
        self.status = status


# ------------------------------------------------------------------ settings

def enabled_settings(driver):
    """The company's fleet settings when its queue is on, else None.

    No query when the caller already joined company and company__fleet_settings
    (the GPS ping view does), so a company with the queue off pays nothing.
    """
    if _settings_cached(driver):
        try:
            found = driver.company.fleet_settings
        except ObjectDoesNotExist:
            return None
        return found if found.queue_enabled else None
    return CompanyFleetSettings.objects.filter(company_id=driver.company_id, queue_enabled=True).first()


def _settings_cached(driver):
    return Driver.company.is_cached(driver) and Company.fleet_settings.is_cached(driver.company)


def company_settings(company_id):
    return CompanyFleetSettings.objects.filter(company_id=company_id, queue_enabled=True).first()


# ------------------------------------------------------------------ timing

def grace_s(settings, eta):
    low, high = settings.grace_min_minutes * 60, settings.grace_max_minutes * 60
    return round(min(high, max(low, 1.25 * eta + 120)))


def eta_s(stage, dist_m):
    """Seconds to reach the stage, from the measured road speed near it when known."""
    if dist_m <= stage.radius_m:
        return 0
    kmh = FALLBACK_KMH
    try:
        from drivers.traffic import route_traffic

        lat, lng = float(stage.latitude), float(stage.longitude)
        reach = dist_m + 200
        for segment in route_traffic(stage.route):
            slow = TRAFFIC_KMH.get(segment['level'])
            if slow and any(_metres(lat, lng, c[1], c[0]) <= reach for c in segment['coordinates']):
                kmh = min(kmh, slow)
    except Exception:
        logger.warning('traffic speed unavailable for stage %s', stage.pk, exc_info=True)
    return round(dist_m * DETOUR / (kmh / 3.6))


def _fresh(entry, now):
    return entry.last_fix_at is None or (now - entry.last_fix_at).total_seconds() <= STALE_S


def _timer_stop(entry):
    """When the grace clock stopped counting: STALE_S after the last fix, or when the grace began if later."""
    stop = entry.last_fix_at + timedelta(seconds=STALE_S)
    return max(stop, entry.grace_started_at) if entry.grace_started_at else stop


def grace_due(entry, now):
    if entry.grace_until is None:
        return False
    if _fresh(entry, now):
        return now >= entry.grace_until
    # No signal: the timer is stopped.
    return entry.grace_until <= _timer_stop(entry) or (now - entry.last_fix_at).total_seconds() >= HARD_DEMOTE_S


def _silent(entry, now):
    """A bus whose phone has sent nothing for HARD_DEMOTE_S: it cannot hold a top place."""
    return entry.last_fix_at is not None and (now - entry.last_fix_at).total_seconds() >= HARD_DEMOTE_S


def _front_unanswered(entry, now):
    """Promoted to the front, never confirmed the alarm, and no GPS: the phone is dead or
    the bus is gone, so it cannot keep the loading spot for the full silent window."""
    return (entry.promoted_at is not None and entry.acked_at is None
            and (now - entry.promoted_at).total_seconds() >= ACK_DEMOTE_S
            and not _fresh(entry, now))


def grace_left_s(entry, now):
    if entry.grace_until is None:
        return None
    at = now if _fresh(entry, now) else _timer_stop(entry)
    return max(0, int((entry.grace_until - at).total_seconds()))


# ------------------------------------------------------------------ one locked pass

class _Round:
    """The live entries of one stage, locked, and the changes to save."""

    def __init__(self, stage_id, settings, now):
        self.stage = PickupStage.objects.select_for_update(of=('self',)).select_related('route').get(pk=stage_id)
        self.settings = settings
        self.now = now
        self.entries = list(
            StageQueueEntry.objects.select_for_update()
            .filter(stage_id=stage_id, state__in=LIVE).order_by('seq', 'id'))
        self.front_before = self.entries[0].pk if self.entries else None
        self.dirty = {}
        self.events = []
        self.promoted = None
        self.ended = []

    # -- helpers
    def live(self):
        return [e for e in self.entries if e.state in LIVE]

    def rank(self, entry):
        return self.live().index(entry) + 1

    def find(self, bus_id=None, entry_id=None):
        return next((e for e in self.live() if e.bus_id == bus_id or e.pk == entry_id), None)

    def touch(self, entry):
        self.dirty[entry.pk] = entry

    def event(self, kind, entry=None, reason='', from_rank=None, to_rank=None, actor=None, bus_id=None):
        self.events.append(QueueEvent(
            stage=self.stage, entry=entry, bus_id=bus_id or (entry.bus_id if entry else None),
            actor=actor, kind=kind, reason=reason, from_rank=from_rank, to_rank=to_rank, created_at=self.now))

    def hold_until(self):
        return self.now + timedelta(minutes=self.settings.reserve_hold_minutes)

    def _clear_grace(self, e):
        e.grace_started_at = e.grace_until = e.grace_ref_dist_m = e.grace_ref_at = None
        e.grace_extended = False

    def _sort(self):
        self.entries.sort(key=lambda x: (x.seq, x.pk))

    def renumber(self, order):
        for i, e in enumerate(order, start=1):
            if e.seq != i:
                e.seq = i
                self.touch(e)
        self._sort()

    # -- transitions
    def add(self, bus_id, driver_id, state, dist=None, eta=None, fix_at=None, position=None):
        live = self.live()
        entry = StageQueueEntry.objects.create(
            stage=self.stage, bus_id=bus_id, driver_id=driver_id, state=state,
            seq=(max((e.seq for e in live), default=0) + 1),
            reserved_until=self.hold_until() if state == 'reserved' else None,
            grace_ref_dist_m=dist if state == 'reserved' else None,
            last_dist_m=dist, last_eta_s=eta, last_fix_at=fix_at, created_at=self.now)
        self.entries.append(entry)
        if position is not None and position < len(live) + 1:
            order = live[:]
            order.insert(position - 1, entry)
            self.renumber(order)
        return entry

    def end(self, e, state, kind, reason='', actor=None):
        rank = self.rank(e)
        e.state = state
        e.ended_at = self.now
        e.reserved_until = None
        self._clear_grace(e)
        self.touch(e)
        self.ended.append(e)
        self.event(kind, e, reason=reason, from_rank=rank, actor=actor)

    def start_grace(self, e):
        e.state = 'queued'
        e.reserved_until = None
        e.grace_started_at = e.grace_ref_at = self.now
        e.grace_until = self.now + timedelta(seconds=grace_s(self.settings, e.last_eta_s or 0))
        e.grace_ref_dist_m = e.last_dist_m
        e.grace_extended = False
        self.touch(e)
        self.event('grace_started', e, to_rank=self.rank(e))

    def to_reserved(self, e):
        e.state = 'reserved'
        e.reserved_until = self.hold_until()
        self._clear_grace(e)
        e.grace_ref_dist_m = e.last_dist_m  # a reserved entry keeps its best distance here
        self.touch(e)

    def demote(self, e, reason='Not at the stage in time'):
        live = self.live()
        rank = self.rank(e)
        if len(live) <= 2:
            # The bottom is still a top-2 place: it cannot be held from afar.
            self.end(e, 'lapsed', 'lapsed', reason=reason)
            return
        e.seq = max(x.seq for x in live) + 1
        self._sort()
        self.to_reserved(e)
        e.promoted_at = e.acked_at = None
        self.event('demoted', e, reason=reason, from_rank=rank, to_rank=self.rank(e))

    def fix(self, e, dist, eta, fix_at):
        """Apply one GPS fix of this entry's bus."""
        now, radius = self.now, self.stage.radius_m
        if e.grace_until and e.last_fix_at and (fix_at - e.last_fix_at).total_seconds() > STALE_S:
            # The time without signal does not count against the bus.
            e.grace_until += max(fix_at - _timer_stop(e), timedelta(0))
        was_in = e.state == 'present' and e.last_dist_m is not None and e.last_dist_m <= radius + EXIT_MARGIN_M
        prev_dist = e.last_dist_m
        rank = self.rank(e)
        e.last_dist_m, e.last_eta_s, e.last_fix_at = dist, eta, fix_at
        self.touch(e)

        if dist <= radius:
            if e.state != 'present':
                e.state = 'present'
                e.reserved_until = None
                self._clear_grace(e)
                self.event('arrived', e, to_rank=rank)
            return
        if was_in and dist <= radius + EXIT_MARGIN_M:
            return
        if was_in and rank == 1:
            self.end(e, 'departed', 'departed', reason='Left the stage')
            return
        if dist > self.settings.reserve_km * 1000:
            self.end(e, 'lapsed', 'lapsed', reason=f'More than {self.settings.reserve_km} km from the stage')
            return
        if e.state == 'present':
            if rank <= 2:
                self.start_grace(e)
            else:
                self.to_reserved(e)
            return
        if e.state == 'reserved':
            # Only a new best distance renews the hold, so GPS jitter in place cannot keep it.
            best = e.grace_ref_dist_m if e.grace_ref_dist_m is not None else prev_dist
            if best is not None and dist < best - APPROACH_M:
                e.reserved_until = self.hold_until()
                e.grace_ref_dist_m = dist
            return
        # queued: the deadline follows the latest ETA but never moves later by itself,
        # so a bus that parks near the stage cannot hold a top-2 place.
        # A bus granted the closing-in extension keeps its deadline while it keeps closing in.
        if not (e.grace_extended and self._still_closing(e, dist)):
            e.grace_until = min(e.grace_until, now + timedelta(seconds=grace_s(self.settings, eta)))
        self._closing_in(e, dist)

    def _still_closing(self, e, dist):
        if e.grace_ref_at is None or not e.grace_ref_dist_m:
            return False
        elapsed = (self.now - e.grace_ref_at).total_seconds()
        if elapsed < CLOSING_MIN_S:
            return True
        closing = (e.grace_ref_dist_m - dist) / e.grace_ref_dist_m * CLOSING_WINDOW_S / elapsed >= CLOSING_FRACTION
        if elapsed >= CLOSING_WINDOW_S:
            e.grace_ref_dist_m, e.grace_ref_at = dist, self.now
        return closing

    def _closing_in(self, e, dist):
        if e.grace_extended or e.grace_ref_at is None or not e.grace_ref_dist_m:
            return
        elapsed = (self.now - e.grace_ref_at).total_seconds()
        if elapsed < CLOSING_MIN_S:
            return
        shrink = (e.grace_ref_dist_m - dist) / e.grace_ref_dist_m
        if shrink * CLOSING_WINDOW_S / elapsed >= CLOSING_FRACTION:
            e.grace_extended = True
            cap = e.grace_started_at + timedelta(minutes=self.settings.grace_max_minutes)
            e.grace_until = max(e.grace_until, cap)
            self.event('extended', e, reason='Closing in on the stage', to_rank=self.rank(e))
        elif elapsed >= CLOSING_WINDOW_S:
            e.grace_ref_dist_m, e.grace_ref_at = dist, self.now

    def settle(self):
        """Time rules, the top-2 rule and promotion of the front bus."""
        now = self.now
        if self.stage.stage_type != 'main' or not self.stage.is_active:
            # The stage was closed or lost its main role: free its buses to queue elsewhere.
            for e in self.live():
                self.end(e, 'lapsed', 'lapsed', reason='Stage is no longer a main stage')
            return
        for e in self.live():
            if e.state == 'reserved' and e.reserved_until and now >= e.reserved_until:
                self.end(e, 'lapsed', 'lapsed', reason='Reservation ran out')
            elif e.state == 'queued' and grace_due(e, now) or e.state == 'present' and _silent(e, now):
                self.demote(e)
            elif e.state == 'present' and _front_unanswered(e, now):
                self.demote(e, reason='No answer to the front-of-line alarm and no signal')
        # A reserved bus silent this long cannot be given a grace to count down: release it,
        # or it would be demoted and re-promoted on every pass and its hold would never run out.
        while True:
            stuck = next((e for i, e in enumerate(self.live())
                          if i < 2 and e.state == 'reserved' and _silent(e, now)), None)
            if stuck is None:
                break
            self.end(stuck, 'lapsed', 'lapsed', reason='No signal for 20 minutes')
        for i, e in enumerate(self.live()):
            if i < 2 and e.state == 'reserved':
                self.start_grace(e)
            elif i >= 2 and e.state == 'queued':
                self.to_reserved(e)
        live = self.live()
        for e in live[1:]:
            if e.promoted_at or e.acked_at:
                e.promoted_at = e.acked_at = None
                self.touch(e)
        if live and live[0].promoted_at is None:
            front = live[0]
            front.promoted_at = now
            if self.front_before is not None and self.front_before != front.pk:
                front.acked_at = None
                self.promoted = front
                self.event('promoted', front, to_rank=1)
            else:
                front.acked_at = now  # first at an empty stage: nobody to warn
            self.touch(front)

    def flush(self):
        for e in self.dirty.values():
            e.save()
        QueueEvent.objects.bulk_create(self.events)
        stage, promoted = self.stage, self.promoted
        drivers = {e.driver_id for e in self.dirty.values()}
        transaction.on_commit(lambda: _after_commit(stage, promoted, drivers))


def needs_round(entries, now, stage=None):
    live = [e for e in entries if e.state in LIVE]
    if live and stage is not None and (stage.stage_type != 'main' or not stage.is_active):
        return True
    for i, e in enumerate(live):
        if e.state == 'reserved' and (i < 2 or (e.reserved_until and now >= e.reserved_until)):
            return True
        if e.state == 'queued' and (i >= 2 or grace_due(e, now)):
            return True
        if e.state == 'present' and (_silent(e, now) or _front_unanswered(e, now)):
            return True
        if i == 0 and e.promoted_at is None:
            return True
        if i > 0 and (e.promoted_at or e.acked_at):
            return True
    return False


# ------------------------------------------------------------------ alerts

def _broadcast(group, payload):
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        layer = get_channel_layer()
        if layer is not None:
            async_to_sync(layer.group_send)(group, {'type': 'fleet.update', 'payload': payload})
    except Exception:
        logger.warning('queue broadcast to %s failed', group, exc_info=True)


def driver_accounts(driver):
    from users.identity import is_driver_account_for
    from users.models import CustomUser
    from users.phone import phone_variants

    users = CustomUser.objects.filter(role='driver', phone_number__in=phone_variants(driver.phone_number))
    return [u.pk for u in users if is_driver_account_for(u, driver)]


def _after_commit(stage, promoted, driver_ids):
    try:
        _broadcast(f'fleet-stage-{stage.pk}', {'type': 'board', 'stage_id': stage.pk})
        for driver_id in driver_ids:
            if promoted is None or driver_id != promoted.driver_id:
                _broadcast(f'fleet-driver-{driver_id}', {'type': 'queue'})
        if promoted is not None:
            _alert_front(stage, promoted)
    except Exception:
        logger.exception('queue alerts failed for stage %s', stage.pk)


def _alert_front(stage, entry):
    from notifications import push, sms

    driver = Driver.objects.select_related('bus').get(pk=entry.driver_id)
    _broadcast(f'fleet-driver-{driver.pk}', {'type': 'queue', 'event': 'promoted', 'stage': stage.name})
    push.notify_users(
        driver_accounts(driver), 'You are first in line',
        f'{stage.name}: load passengers now. Open CONNECT and confirm.',
        url='/driver', tag=f'queue-front-{entry.pk}')
    if driver.phone_number:
        # SMS is a slow HTTP call: never on the GPS request's own time.
        threading.Thread(
            target=sms.send_queue_front_sms, daemon=True,
            args=(driver.phone_number, stage.name, driver.bus.bus_number if driver.bus else driver.bus_number),
        ).start()


# ------------------------------------------------------------------ shifts

def open_shift(bus_id, driver_id, now):
    """One open shift per bus and per conductor; a new pairing closes the old ones."""
    if BusShift.objects.filter(bus_id=bus_id, driver_id=driver_id, closed_at__isnull=True).exists():
        return
    try:
        with transaction.atomic():
            BusShift.objects.filter(Q(bus_id=bus_id) | Q(driver_id=driver_id), closed_at__isnull=True) \
                .update(closed_at=now)
            BusShift.objects.create(bus_id=bus_id, driver_id=driver_id, opened_at=now)
    except IntegrityError:
        pass  # a concurrent fix opened it


def close_shift_for_trip(trip):
    """Trip end closes its conductor's shift. Never raises."""
    try:
        BusShift.objects.filter(driver_id=trip.driver_id, closed_at__isnull=True).update(closed_at=timezone.now())
    except Exception:
        logger.exception('could not close shift for trip %s', trip.pk)


def close_stale_shifts(now):
    return BusShift.objects.filter(closed_at__isnull=True, opened_at__lt=now - SHIFT_MAX) \
        .update(closed_at=now, undeclared=True)


# ------------------------------------------------------------------ GPS hooks

def on_fix(driver, lat, lng, prev=None):
    """Called for every accepted real GPS fix. prev = (lat, lng, at) of the fix
    before it, or None. Never raises."""
    try:
        settings = enabled_settings(driver)
        if settings is None or driver.bus_id is None or lat is None or lng is None:
            return
        _on_fix(settings, driver, float(lat), float(lng), prev, timezone.now())
    except Exception:
        logger.exception('stage queue hook failed for driver %s', driver.pk)


def _on_fix(settings, driver, lat, lng, prev, now):
    fix_at = driver.location_updated_at or now
    entry = (StageQueueEntry.objects.filter(bus_id=driver.bus_id, state__in=LIVE)
             .select_related('stage__route').first())
    if entry is None:
        _arrive(settings, driver, lat, lng, prev, fix_at, now)
        return
    stage = entry.stage
    dist = _metres(lat, lng, float(stage.latitude), float(stage.longitude))
    eta = eta_s(stage, dist)  # outside the lock: it may read traffic
    with transaction.atomic():
        rnd = _Round(stage.pk, settings, now)
        e = rnd.find(bus_id=driver.bus_id)
        if e is None:
            return
        if e.driver_id != driver.pk:
            e.driver_id = driver.pk
        rnd.fix(e, dist, eta, fix_at)
        rnd.settle()
        rnd.flush()


def _arrived(stage, prev, fix_at):
    if not prev or None in prev:
        return True
    p_lat, p_lng, p_at = prev
    if (fix_at - p_at).total_seconds() > ARRIVAL_GAP_S:
        return True
    return _metres(float(p_lat), float(p_lng), float(stage.latitude), float(stage.longitude)) > stage.radius_m


def _just_left_or_removed(bus_id):
    """The bus's last queue entry ended by departing or by an operator's removal: standing there
    does not rejoin it. Any other end (alarm lapse, cash gate, lost signal) lets the next fix join."""
    last = StageQueueEntry.objects.filter(bus_id=bus_id).order_by('-id').first()
    return last is not None and (last.state == 'departed' or (
        last.state == 'lapsed' and last.events.filter(kind='override_remove').exists()))


def _arrive(settings, driver, lat, lng, prev, fix_at, now):
    nearby = PickupStage.objects.filter(
        route__company_id=driver.company_id, is_active=True,
        latitude__range=(lat - JOIN_BOX_DEG, lat + JOIN_BOX_DEG),
        longitude__range=(lng - JOIN_BOX_DEG, lng + JOIN_BOX_DEG),
    ).select_related('route')
    inside = sorted(
        ((d, s) for s in nearby
         for d in [_metres(lat, lng, float(s.latitude), float(s.longitude))] if d <= s.radius_m),
        key=lambda pair: (pair[0], pair[1].pk))
    if not inside:
        return
    main = next((s for d, s in inside if s.stage_type == 'main'), None)
    if main is None:
        open_shift(driver.bus_id, driver.pk, now)
        return
    arrived = _arrived(main, prev, fix_at)
    if not arrived and _just_left_or_removed(driver.bus_id):
        return
    blocked = cash.gate(settings, driver.bus_id)
    if blocked:
        if arrived:  # one event per arrival, not one per fix of a bus standing there
            QueueEvent.objects.create(stage=main, bus_id=driver.bus_id, kind='blocked_cash',
                                      reason=f'KES {blocked["outstanding"]} unremitted, limit KES {blocked["limit"]}')
        return
    dist = _metres(lat, lng, float(main.latitude), float(main.longitude))
    try:
        with transaction.atomic():
            rnd = _Round(main.pk, settings, now)
            e = rnd.add(driver.bus_id, driver.pk, 'present', dist, 0, fix_at)
            rnd.event('joined', e, to_rank=rnd.rank(e))
            rnd.settle()
            rnd.flush()
            open_shift(driver.bus_id, driver.pk, now)
    except IntegrityError:
        pass  # this bus joined a queue in a concurrent request


def on_trip_departed(driver, trip):
    """auto_depart moved the trip to departed: the bus has left its stage.

    Runs inside the departure transaction, in its own savepoint. Never raises.
    """
    try:
        if _settings_cached(driver) and enabled_settings(driver) is None:
            return  # queue off: not even a savepoint
        # Every query in the savepoint: a failure here must not break the departure.
        with transaction.atomic():
            settings = enabled_settings(driver)
            bus_id = trip.bus_id or driver.bus_id
            if settings is None or bus_id is None:
                return
            entry = StageQueueEntry.objects.filter(bus_id=bus_id, state__in=LIVE).only('stage_id').first()
            if entry is None:
                return
            rnd = _Round(entry.stage_id, settings, timezone.now())
            e = rnd.find(bus_id=bus_id)
            if e is not None:
                rnd.end(e, 'departed', 'departed', reason='Trip departed')
                rnd.settle()
                rnd.flush()
    except Exception:
        logger.exception('stage queue departure hook failed for trip %s', trip.pk)


# ------------------------------------------------------------------ lazy / cron

def advance(stage, settings, now=None, entries=None):
    """Apply the time rules to one stage. Returns True if anything changed."""
    now = now or timezone.now()
    if entries is None:
        entries = list(StageQueueEntry.objects.filter(stage=stage, state__in=LIVE).order_by('seq', 'id'))
    if not needs_round(entries, now, stage):
        return False
    with transaction.atomic():
        rnd = _Round(stage.pk, settings, now)
        rnd.settle()
        rnd.flush()
        return bool(rnd.dirty or rnd.events)


def advance_all(now=None):
    now = now or timezone.now()
    changed = 0
    enabled = CompanyFleetSettings.objects.filter(queue_enabled=True).select_related('company')
    by_company = {s.company_id: s for s in enabled}
    stage_ids = (StageQueueEntry.objects.filter(state__in=LIVE, stage__route__company_id__in=list(by_company))
                 .values_list('stage_id', 'stage__route__company_id').distinct())
    for stage_id, company_id in stage_ids:
        stage = PickupStage.objects.select_related('route').filter(pk=stage_id).first()
        if stage is None:  # deleted while this run was going; its entries went with it
            continue
        if advance(stage, by_company[company_id], now):
            changed += 1
    return changed, close_stale_shifts(now)


# ------------------------------------------------------------------ conductor actions

def _live_entry(bus_id):
    return StageQueueEntry.objects.filter(bus_id=bus_id, state__in=LIVE).select_related('stage').first()


def reserve(settings, driver, stage, actor):
    now = timezone.now()
    if driver.bus_id is None:
        raise QueueError('Link this conductor to a bus first.')
    blocked = cash.gate(settings, driver.bus_id)
    if blocked:
        raise QueueError(cash.gate_message(blocked))
    if (driver.latitude is None or driver.location_updated_at is None
            or (now - driver.location_updated_at).total_seconds() > STALE_S):
        raise QueueError('Turn on GPS so the stage can see where the bus is.')
    dist = _metres(driver.latitude, driver.longitude, float(stage.latitude), float(stage.longitude))
    if dist > settings.reserve_km * 1000:
        raise QueueError(
            f'You can reserve from {settings.reserve_km} km or closer. The bus is {dist / 1000:.1f} km away.', 400)
    if _live_entry(driver.bus_id) is not None:
        raise QueueError('This bus is already in a queue.')
    eta = eta_s(stage, dist)
    inside = dist <= stage.radius_m
    try:
        with transaction.atomic():
            rnd = _Round(stage.pk, settings, now)
            if not inside and len(rnd.live()) < 2:
                raise QueueError('The first two places are for buses at the stage. Drive in to take one.')
            e = rnd.add(driver.bus_id, driver.pk, 'present' if inside else 'reserved',
                        dist, eta, driver.location_updated_at)
            rnd.event('joined' if inside else 'reserved', e, to_rank=rnd.rank(e), actor=actor)
            rnd.settle()
            rnd.flush()
            open_shift(driver.bus_id, driver.pk, now)
            return e
    except IntegrityError:
        raise QueueError('This bus is already in a queue.')


def _own_round(settings, driver):
    if driver.bus_id is None:
        raise QueueError('This conductor is not linked to a bus.', 404)
    entry = _live_entry(driver.bus_id)
    if entry is None:
        raise QueueError('This bus is not in a queue.', 404)
    rnd = _Round(entry.stage_id, settings, timezone.now())
    e = rnd.find(bus_id=driver.bus_id)
    if e is None:
        raise QueueError('This bus is not in a queue.', 404)
    return rnd, e


def leave(settings, driver, actor):
    with transaction.atomic():
        rnd, e = _own_round(settings, driver)
        rnd.end(e, 'lapsed', 'left', actor=actor)
        rnd.settle()
        rnd.flush()


def ack(settings, driver, actor):
    with transaction.atomic():
        rnd, e = _own_round(settings, driver)
        if e.promoted_at is None:
            raise QueueError('There is nothing to confirm: this bus is not first in line.')
        if e.acked_at is None:
            e.acked_at = rnd.now
            rnd.touch(e)
            rnd.event('acked', e, to_rank=1, actor=actor)
            rnd.flush()
        return e


# ------------------------------------------------------------------ operator overrides

def override(settings, stage, actor, action, reason, entry_id=None, bus_id=None, position=None):
    from buses.models import Bus

    now = timezone.now()
    try:
        with transaction.atomic():
            rnd = _Round(stage.pk, settings, now)
            if rnd.stage.stage_type != 'main' or not rnd.stage.is_active:
                raise QueueError('This stage is no longer a main stage.')
            live = rnd.live()
            if action == 'admit':
                bus = Bus.objects.filter(pk=bus_id, company_id=stage.route.company_id, is_active=True).first()
                if bus is None:
                    raise QueueError('Bus not found.', 404)
                driver = Driver.objects.filter(bus=bus).first()
                if driver is None:
                    raise QueueError(f'Link a conductor to bus {bus.bus_number} first.')
                if position is not None and position > len(live) + 1:
                    raise QueueError(f'Choose a place from 1 to {len(live) + 1}.', 400)
                blocked = cash.gate(settings, bus.pk)
                if blocked:  # an operator may admit anyway; the log says so
                    reason = (f'{reason[:120]} | cash gate overridden: KES {blocked["outstanding"]} '
                              f'unremitted, limit KES {blocked["limit"]}')
                # Carry the phone's latest fix over so the board does not show a talking bus as silent.
                dist = fix_at = None
                if (driver.latitude is not None and driver.location_updated_at is not None
                        and (now - driver.location_updated_at).total_seconds() <= STALE_S):
                    dist = _metres(driver.latitude, driver.longitude, float(stage.latitude), float(stage.longitude))
                    fix_at = driver.location_updated_at
                e = rnd.add(bus.pk, driver.pk, 'present', dist, 0 if dist is not None and dist <= stage.radius_m else None,
                            fix_at, position=position)
                rnd.event('override_admit', e, reason=reason, to_rank=rnd.rank(e), actor=actor)
                rnd.settle()
                rnd.flush()
                open_shift(bus.pk, driver.pk, now)
                return e
            e = rnd.find(entry_id=entry_id)
            if e is None:
                raise QueueError('That bus is no longer in this queue.', 404)
            if action == 'remove':
                rnd.end(e, 'lapsed', 'override_remove', reason=reason, actor=actor)
            else:
                if position is None or not 1 <= position <= len(live):
                    raise QueueError(f'Choose a place from 1 to {len(live)}.', 400)
                rank = rnd.rank(e)
                order = [x for x in live if x is not e]
                order.insert(position - 1, e)
                rnd.renumber(order)
                rnd.touch(e)
                rnd.event('override_move', e, reason=reason, from_rank=rank, to_rank=position, actor=actor)
            rnd.settle()
            rnd.flush()
            return e
    except PickupStage.DoesNotExist:
        raise QueueError('Stage not found.', 404)
    except IntegrityError:
        raise QueueError('That bus is already in a queue.')


def clear(settings, now=None):
    """Queue turned off: free every live entry so turning it on again starts clean."""
    now = now or timezone.now()
    stage_ids = (StageQueueEntry.objects.filter(state__in=LIVE, stage__route__company_id=settings.company_id)
                 .values_list('stage_id', flat=True).distinct())
    for stage_id in sorted(stage_ids):
        try:
            with transaction.atomic():
                rnd = _Round(stage_id, settings, now)
                for e in rnd.live():
                    rnd.end(e, 'lapsed', 'lapsed', reason='Queue turned off')
                rnd.flush()
        except PickupStage.DoesNotExist:
            continue  # deleted meanwhile: its entries went with it


# ------------------------------------------------------------------ reads

def _entry_json(e, rank, now, staff=True):
    out = {
        'id': e.pk,
        'rank': rank,
        'fleet_number': e.bus.bus_number,
        'state': e.state,
        'distance_m': None if e.last_dist_m is None else int(round(e.last_dist_m)),
        'eta_s': e.last_eta_s,
        'grace_left_s': grace_left_s(e, now),
        'reserved_left_s': (max(0, int((e.reserved_until - now).total_seconds()))
                            if e.reserved_until else None),
        'no_signal': e.last_fix_at is None or (now - e.last_fix_at).total_seconds() > STALE_S,
        'promoted_at': e.promoted_at,
        'acked_at': e.acked_at,
        'ack_overdue': bool(e.promoted_at and e.acked_at is None
                            and (now - e.promoted_at).total_seconds() > ACK_S),
        'joined_at': e.created_at,
    }
    if staff:
        out['conductor'] = e.driver.name
    return out


def active_band(route_id, now):
    local = timezone.localtime(now)
    bit, t = 1 << local.weekday(), local.time()
    return next((b for b in RouteTimeBand.objects.filter(route_id=route_id)
                 if b.days & bit and b.start <= t < b.end), None)


def release_advice(stage, entries, now):
    """Whether the operator should send the front bus now. Advice only."""
    from bookings.services import seats_taken
    from companies.models import Trip

    band = active_band(stage.route_id, now)
    if band is None:
        return {'band': None, 'release_now': False, 'reasons': ['No time band covers this hour.']}
    out = {'band': {'id': band.id, 'start': band.start.strftime('%H:%M'), 'end': band.end.strftime('%H:%M'),
                    'target_gap_min': band.target_gap_min, 'min_load_pct': band.min_load_pct,
                    'max_wait_min': band.max_wait_min},
           'release_now': False, 'reasons': [], 'load_pct': None, 'gap_min': None, 'wait_min': None}
    front = entries[0] if entries else None
    if front is None or front.state != 'present':
        out['reasons'].append('No bus is loading at the stage.')
        return out
    last = (QueueEvent.objects.filter(stage=stage, kind='departed')
            .order_by('-created_at').values_list('created_at', flat=True).first())
    gap = None if last is None else int((now - last).total_seconds() // 60)
    wait = int((now - (front.promoted_at or front.created_at)).total_seconds() // 60)
    trip = (Trip.objects.filter(bus_id=front.bus_id, route_id=stage.route_id, status__in=('scheduled', 'boarding'),
                                departure_at__gte=now - timedelta(hours=2), departure_at__lte=now + timedelta(hours=2))
            .order_by('departure_at').first())
    load = int(100 * seats_taken(trip) / trip.capacity) if trip and trip.capacity else None
    out.update(load_pct=load, gap_min=gap, wait_min=wait)
    gap_ok = gap is None or gap >= band.target_gap_min
    load_ok = load is not None and load >= band.min_load_pct
    wait_ok = wait >= band.max_wait_min
    if not gap_ok:
        out['reasons'].append(f'Last bus left {gap} min ago; the target gap is {band.target_gap_min} min.')
    if load_ok:
        out['reasons'].append(f'{load}% full, the target is {band.min_load_pct}%.')
    elif wait_ok:
        out['reasons'].append(f'Loading for {wait} min, the limit is {band.max_wait_min} min.')
    else:
        out['reasons'].append('Not full enough yet and still within the waiting time.')
    out['release_now'] = gap_ok and (load_ok or wait_ok)
    return out


def board(stage, settings, now=None, advance_first=True):
    """advance_first=False for read-only viewers: a GET by them must not write."""
    now = now or timezone.now()

    def read():
        return list(StageQueueEntry.objects.filter(stage=stage, state__in=LIVE)
                    .select_related('bus', 'driver').order_by('seq', 'id'))

    entries = read()
    if advance_first and settings is not None and advance(stage, settings, now, entries):
        entries = read()
    events = (QueueEvent.objects.filter(stage=stage).select_related('bus', 'actor')
              .order_by('-created_at', '-id')[:20])
    return {
        'stage': {'id': stage.id, 'name': stage.name, 'route': stage.route.name, 'route_id': stage.route_id,
                  'radius_m': stage.radius_m},
        'queue_enabled': settings is not None,
        'entries': [_entry_json(e, i, now) for i, e in enumerate(entries, start=1)],
        'advice': release_advice(stage, entries, now),
        'events': [{'id': ev.id, 'kind': ev.kind, 'fleet_number': ev.bus.bus_number if ev.bus else None,
                    'actor': ev.actor.username if ev.actor else None, 'reason': ev.reason,
                    'from_rank': ev.from_rank, 'to_rank': ev.to_rank, 'at': ev.created_at} for ev in events],
        'server_time': now,
    }


def conductor_status(settings, driver, now=None):
    Entry = StageQueueEntry
    now = now or timezone.now()
    out = {'enabled': settings is not None, 'fleet_number': driver.bus.bus_number if driver.bus else None,
           'entry': None, 'stages': []}
    if settings is None or driver.bus_id is None:
        return out
    entry = Entry.objects.filter(bus_id=driver.bus_id, state__in=LIVE).select_related('stage', 'bus').first()
    if entry is not None:
        rank = Entry.objects.filter(stage_id=entry.stage_id, state__in=LIVE).filter(
            Q(seq__lt=entry.seq) | Q(seq=entry.seq, id__lt=entry.id)).count() + 1
        item = _entry_json(entry, rank, now, staff=False)
        item.update(stage={'id': entry.stage_id, 'name': entry.stage.name},
                    needs_ack=bool(entry.promoted_at and entry.acked_at is None))
        out['entry'] = item
    else:
        blocked = cash.gate(settings, driver.bus_id)
        out['cash_block'] = cash.gate_message(blocked) if blocked else None
    if entry is None and driver.latitude is not None:
        limit = settings.reserve_km * 1000
        for s in PickupStage.objects.filter(route__company_id=driver.company_id, is_active=True,
                                            stage_type='main').select_related('route'):
            d = _metres(driver.latitude, driver.longitude, float(s.latitude), float(s.longitude))
            if d <= limit:
                out['stages'].append({'id': s.id, 'name': s.name, 'route': s.route.name,
                                      'distance_m': int(round(d))})
        out['stages'].sort(key=lambda s: s['distance_m'])
    return out
