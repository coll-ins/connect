from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

LIVE = ('reserved', 'queued', 'present')


class CompanyFleetSettings(models.Model):
    """Per-company switches for the stage queue. No row = everything off."""

    company = models.OneToOneField(
        'companies.Company', on_delete=models.CASCADE, related_name='fleet_settings')
    queue_enabled = models.BooleanField(default=False)
    cash_gate_enabled = models.BooleanField(default=False)
    cash_gate_limit = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    reserve_km = models.PositiveSmallIntegerField(default=10)
    reserve_hold_minutes = models.PositiveSmallIntegerField(default=20)
    grace_min_minutes = models.PositiveSmallIntegerField(default=3)
    grace_max_minutes = models.PositiveSmallIntegerField(default=15)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(reserve_km__gte=1, reserve_km__lte=10),
                                   name='fleet_reserve_km_1_10'),
            models.CheckConstraint(condition=Q(reserve_hold_minutes__gte=5, reserve_hold_minutes__lte=60),
                                   name='fleet_reserve_hold_5_60'),
            models.CheckConstraint(
                condition=Q(grace_min_minutes__gte=1, grace_max_minutes__lte=30,
                            grace_min_minutes__lte=F('grace_max_minutes')),
                name='fleet_grace_bounds'),
            models.CheckConstraint(condition=Q(cash_gate_limit__gte=0), name='fleet_cash_gate_limit_gte_0'),
        ]


class StageQueueEntry(models.Model):
    """One bus's place in the line at a main stage. Rank = order by seq.

    present  - the bus's last fix was inside the stage radius (or an operator admitted it)
    queued   - holds a top-2 place but is not at the stage: its grace timer runs
    reserved - spot 3 or lower, booked from up to reserve_km away; lapses at reserved_until
    departed, lapsed - finished
    """

    STATES = [(s, s.title()) for s in ('reserved', 'queued', 'present', 'departed', 'lapsed')]

    stage = models.ForeignKey('companies.PickupStage', on_delete=models.CASCADE, related_name='queue_entries')
    bus = models.ForeignKey('buses.Bus', on_delete=models.CASCADE, related_name='queue_entries')
    driver = models.ForeignKey('drivers.Driver', on_delete=models.CASCADE, related_name='queue_entries')
    state = models.CharField(max_length=10, choices=STATES)
    seq = models.PositiveIntegerField()
    reserved_until = models.DateTimeField(null=True, blank=True)
    grace_started_at = models.DateTimeField(null=True, blank=True)
    grace_until = models.DateTimeField(null=True, blank=True)
    # Distance at the start of the current closing-in window, and when it began.
    grace_ref_dist_m = models.FloatField(null=True, blank=True)
    grace_ref_at = models.DateTimeField(null=True, blank=True)
    grace_extended = models.BooleanField(default=False)
    last_dist_m = models.FloatField(null=True, blank=True)
    last_eta_s = models.PositiveIntegerField(null=True, blank=True)
    last_fix_at = models.DateTimeField(null=True, blank=True)
    promoted_at = models.DateTimeField(null=True, blank=True)
    acked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['stage', 'state', 'seq'], name='fleet_entry_stage_state_seq'),
            models.Index(fields=['state', 'grace_until'], name='fleet_entry_state_grace'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['bus'], condition=Q(state__in=LIVE),
                                    name='fleet_one_live_entry_per_bus'),
            models.UniqueConstraint(fields=['stage', 'bus'], condition=Q(state__in=LIVE),
                                    name='fleet_one_live_entry_per_stage_bus'),
        ]


class QueueEvent(models.Model):
    """Audit trail of the queue. actor is null for automatic changes."""

    stage = models.ForeignKey('companies.PickupStage', on_delete=models.CASCADE, related_name='queue_events')
    entry = models.ForeignKey(StageQueueEntry, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name='events')
    bus = models.ForeignKey('buses.Bus', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name='+')
    kind = models.CharField(max_length=20)
    reason = models.CharField(max_length=200, blank=True, default='')
    from_rank = models.PositiveSmallIntegerField(null=True, blank=True)
    to_rank = models.PositiveSmallIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=['stage', 'created_at'], name='fleet_event_stage_created')]
        constraints = [
            # An operator change without a reason must never be stored.
            models.CheckConstraint(condition=~Q(kind__startswith='override') | ~Q(reason=''),
                                   name='fleet_override_has_reason'),
        ]


class BusShift(models.Model):
    """A conductor working a bus, from the first stage fix or queue join to trip end."""

    bus = models.ForeignKey('buses.Bus', on_delete=models.CASCADE, related_name='shifts')
    driver = models.ForeignKey('drivers.Driver', on_delete=models.CASCADE, related_name='shifts')
    opened_at = models.DateTimeField(default=timezone.now)
    closed_at = models.DateTimeField(null=True, blank=True)
    # Closed by the 16-hour rule, not by a trip ending.
    undeclared = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['bus'], condition=Q(closed_at__isnull=True),
                                    name='fleet_one_open_shift_per_bus'),
            models.UniqueConstraint(fields=['driver'], condition=Q(closed_at__isnull=True),
                                    name='fleet_one_open_shift_per_driver'),
        ]


class RouteTimeBand(models.Model):
    """Target service for part of the day. Advice only: nothing is blocked."""

    route = models.ForeignKey('companies.Route', on_delete=models.CASCADE, related_name='time_bands')
    days = models.PositiveSmallIntegerField(help_text='Bit mask, Monday = 1 ... Sunday = 64.')
    start = models.TimeField()
    end = models.TimeField()
    target_gap_min = models.PositiveSmallIntegerField()
    min_load_pct = models.PositiveSmallIntegerField()
    max_wait_min = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ['start', 'id']
        constraints = [
            models.CheckConstraint(condition=Q(days__gte=1, days__lte=127), name='fleet_band_days_mask'),
            models.CheckConstraint(condition=Q(start__lt=F('end')), name='fleet_band_start_before_end'),
            models.CheckConstraint(condition=Q(target_gap_min__gte=1, target_gap_min__lte=180),
                                   name='fleet_band_gap_1_180'),
            models.CheckConstraint(condition=Q(min_load_pct__lte=100), name='fleet_band_load_0_100'),
            models.CheckConstraint(condition=Q(max_wait_min__gte=1, max_wait_min__lte=240),
                                   name='fleet_band_wait_1_240'),
        ]


# ------------------------------------------------------------------ cash

class Immutable(models.Model):
    """Ledger rows are written once. A correction is a new row that supersedes the old one."""

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError(f'{type(self).__name__} rows cannot be edited; add a correcting row.')
        super().save(*args, **kwargs)


class ShiftCashEntry(Immutable):
    """Seats the conductor counted on a trip, priced at the fare in force when counted."""

    shift = models.ForeignKey(BusShift, on_delete=models.CASCADE, related_name='cash_entries')
    trip = models.ForeignKey('companies.Trip', on_delete=models.CASCADE, related_name='cash_entries')
    seats = models.PositiveSmallIntegerField()
    # Both or neither: the stop pair these seats travel between. Neither = the route price.
    from_stage = models.ForeignKey('companies.PickupStage', null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='+')
    to_stage = models.ForeignKey('companies.PickupStage', null=True, blank=True,
                                 on_delete=models.SET_NULL, related_name='+')
    fare = models.DecimalField(max_digits=10, decimal_places=2)
    supersedes = models.OneToOneField('self', null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name='superseded_by')
    counted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=['trip'], name='fleet_cashentry_trip')]
        constraints = [
            models.CheckConstraint(condition=Q(seats__gte=0, seats__lte=60), name='fleet_cashentry_seats_0_60'),
            models.CheckConstraint(condition=Q(fare__gte=0), name='fleet_cashentry_fare_gte_0'),
            models.CheckConstraint(
                condition=Q(from_stage__isnull=True, to_stage__isnull=True)
                | Q(from_stage__isnull=False, to_stage__isnull=False),
                name='fleet_cashentry_stops_both_or_none'),
        ]


class ShiftDeclaration(Immutable):
    """The cash a conductor says they hold for a shift. Re-declaring adds a row."""

    shift = models.ForeignKey(BusShift, on_delete=models.CASCADE, related_name='declarations')
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    supersedes = models.OneToOneField('self', null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name='superseded_by')
    declared_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(amount__gte=0), name='fleet_declaration_gte_0')]


class CashRemittance(models.Model):
    """Cash handed to the company. claimed = the conductor sent M-Pesa and gave the code;
    confirmed = the manager saw the money. Only confirmed rows reduce what a bus owes."""

    STATUSES = [('claimed', 'Claimed'), ('confirmed', 'Confirmed'), ('rejected', 'Rejected')]

    company = models.ForeignKey('companies.Company', on_delete=models.CASCADE, related_name='cash_remittances')
    bus = models.ForeignKey('buses.Bus', on_delete=models.CASCADE, related_name='cash_remittances')
    driver = models.ForeignKey('drivers.Driver', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    mpesa_ref = models.CharField(max_length=10, blank=True, default='')
    status = models.CharField(max_length=10, choices=STATUSES, default='claimed')
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)
    decided_at = models.DateTimeField(null=True, blank=True)
    # Sent by the manager's screen so a double click on "Mark received" books the cash once.
    idempotency_key = models.UUIDField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['bus', 'status'], name='fleet_remit_bus_status')]
        constraints = [
            models.UniqueConstraint(fields=['company', 'idempotency_key'], condition=Q(idempotency_key__isnull=False),
                                    name='fleet_remit_key_once_per_company'),
            models.UniqueConstraint(fields=['company', 'mpesa_ref'], condition=~Q(mpesa_ref=''),
                                    name='fleet_remit_ref_once_per_company'),
            models.CheckConstraint(condition=Q(amount__gt=0), name='fleet_remit_amount_gt_0'),
        ]


class BusCashBalance(models.Model):
    """What a bus has declared and what the manager has confirmed, kept in step with the
    ledgers by F() updates in the same transaction so the queue gate reads one row."""

    bus = models.OneToOneField('buses.Bus', on_delete=models.CASCADE, related_name='cash_balance')
    declared_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    confirmed_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    @property
    def outstanding(self):
        return self.declared_total - self.confirmed_total


class CashSpotCheck(Immutable):
    """An operator counted the seats themselves. It never changes the conductor's count or any money."""

    trip = models.ForeignKey('companies.Trip', on_delete=models.CASCADE, related_name='cash_spot_checks')
    counted = models.PositiveSmallIntegerField()
    # The conductor's count when this was taken; null = not counted yet.
    system_expected = models.PositiveSmallIntegerField(null=True, blank=True)
    note = models.CharField(max_length=200, blank=True, default='')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                              on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=['trip', 'created_at'], name='fleet_spot_trip_created')]
        constraints = [
            models.CheckConstraint(condition=Q(counted__gte=1, counted__lte=60), name='fleet_spot_counted_1_60'),
            # A count that disagrees with the conductor's must say why.
            models.CheckConstraint(condition=Q(system_expected__isnull=False, system_expected=F('counted')) | ~Q(note=''),
                                   name='fleet_spot_mismatch_has_note'),
        ]


class RouteStopFare(models.Model):
    """Cash fare between two stops. It prices cash seats only: online prices stay route.price."""

    route = models.ForeignKey('companies.Route', on_delete=models.CASCADE, related_name='stop_fares')
    from_stage = models.ForeignKey('companies.PickupStage', on_delete=models.CASCADE, related_name='+')
    to_stage = models.ForeignKey('companies.PickupStage', on_delete=models.CASCADE, related_name='+')
    fare = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['route', 'from_stage', 'to_stage'], name='fleet_stopfare_pair_once'),
            models.CheckConstraint(condition=Q(fare__gt=0), name='fleet_stopfare_gt_0'),
            models.CheckConstraint(condition=~Q(from_stage=F('to_stage')), name='fleet_stopfare_two_stops'),
        ]


class FareChange(Immutable):
    """Who set or removed a stop fare, and what it was."""

    route = models.ForeignKey('companies.Route', on_delete=models.CASCADE, related_name='fare_changes')
    from_stage = models.ForeignKey('companies.PickupStage', null=True, on_delete=models.SET_NULL, related_name='+')
    to_stage = models.ForeignKey('companies.PickupStage', null=True, on_delete=models.SET_NULL, related_name='+')
    old_fare = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    new_fare = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=['route', 'created_at'], name='fleet_farechange_route')]


# ------------------------------------------------------------------ pay by fleet number

class UssdPayment(models.Model):
    """A seat payment started from a USSD menu. It is credited only when an STK query
    confirms it: pending -> paid | failed | expired. Money taken for a seat we cannot give is
    review (it arrived late and the seat is gone) or refund_due (the trip was cancelled); a person
    sends it back by hand and records it as refunded."""

    STATUSES = [(s, s.replace('_', ' ').title()) for s in
                ('pending', 'paid', 'failed', 'expired', 'review', 'refund_due', 'refunded')]

    company = models.ForeignKey('companies.Company', on_delete=models.PROTECT, related_name='ussd_payments')
    bus = models.ForeignKey('buses.Bus', on_delete=models.PROTECT, related_name='ussd_payments')
    trip = models.ForeignKey('companies.Trip', on_delete=models.PROTECT, related_name='ussd_payments')
    from_stage = models.ForeignKey('companies.PickupStage', null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name='+')
    to_stage = models.ForeignKey('companies.PickupStage', null=True, blank=True,
                                 on_delete=models.SET_NULL, related_name='+')
    seats = models.PositiveSmallIntegerField()
    fare = models.DecimalField(max_digits=10, decimal_places=2)    # all seats, the company's share
    fee = models.DecimalField(max_digits=10, decimal_places=2)     # all seats, Connect's share
    amount = models.DecimalField(max_digits=10, decimal_places=2)  # fare + fee, what the phone is charged
    phone = models.CharField(max_length=12)                        # 2547XXXXXXXX
    # The AT session that asked for it: the same session cannot push twice.
    session_id = models.CharField(max_length=64, blank=True, default='')
    checkout_request_id = models.CharField(max_length=64, null=True, blank=True, unique=True)
    merchant_request_id = models.CharField(max_length=64, blank=True, default='')
    status = models.CharField(max_length=10, choices=STATUSES, default='pending')
    receipt = models.CharField(max_length=10, blank=True, default='')
    refunded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name='+')
    refunded_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=200, blank=True, default='')
    result_code = models.IntegerField(null=True, blank=True)
    result_desc = models.CharField(max_length=200, blank=True, default='')
    created_at = models.DateTimeField(default=timezone.now)
    last_queried_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['status', 'created_at'], name='fleet_ussd_status_created'),
            models.Index(fields=['trip', 'status'], name='fleet_ussd_trip_status'),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(seats__gte=1, seats__lte=9), name='fleet_ussd_seats_1_9'),
            models.CheckConstraint(condition=Q(amount__gt=0, amount=F('fare') + F('fee')),
                                   name='fleet_ussd_amount_is_fare_plus_fee'),
            models.UniqueConstraint(fields=['receipt'], condition=~Q(receipt=''), name='fleet_ussd_receipt_once'),
            models.UniqueConstraint(fields=['session_id'], condition=~Q(session_id=''),
                                    name='fleet_ussd_session_once'),
        ]


class C2BReceipt(models.Model):
    """One Paybill payment as Safaricom reported it. Stored before anything else is done with
    it, whatever happens next, so a payment is never dropped."""

    STATUSES = [(s, s.title()) for s in ('new', 'confirmed', 'claimed', 'stk', 'unmatched', 'ambiguous', 'conflict',
                                          'resolved')]

    trans_id = models.CharField(max_length=10, unique=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    bill_ref = models.CharField(max_length=40, blank=True, default='')
    bus = models.ForeignKey('buses.Bus', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    remittance = models.ForeignKey(CashRemittance, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')
    # The body Safaricom sent, without the caller's phone number.
    raw = models.JSONField(default=dict)
    # new = stored, not yet matched; confirmed/claimed = booked as a remittance; stk = the fare of one of
    # our own USSD pushes (Safaricom reports those here too), accounted by its UssdPayment;
    # unmatched/ambiguous/conflict = needs a person; resolved = a platform admin closed it with a note.
    status = models.CharField(max_length=10, choices=STATUSES, default='new')
    created_at = models.DateTimeField(default=timezone.now)
    # Who dealt with it by hand (assign to a bus, or resolve), when, and why.
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name='+')
    resolved_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=200, blank=True, default='')

    class Meta:
        indexes = [models.Index(fields=['status', 'created_at'], name='fleet_c2b_status_created')]
