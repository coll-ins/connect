"""
Breaker sweep: EVERY url pattern x {anon, passenger A, driver A, manager A, auditor A,
operator A, route-scoped operator A} x {GET,POST,PUT,PATCH,DELETE} with company B's ids.

A call is a failure when it is 2xx on a non-public route, a 5xx, or its body carries a
company-B secret (phones, PINs, emails, GPS, money refs, names) on any route.
"""
import datetime as dt
import re
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.urls import get_resolver, reverse
from rest_framework.test import APIClient

from companies.models import PickupStage
from companies.tests.test_company_isolation_matrix import (
    ADMIN, CLASSIFICATION, INBOUND, PUBLIC, MatrixBase,
)
from drivers.models import Driver
from wallets.models import Wallet, WalletTopUp, WalletTransaction

User = get_user_model()
SECRETS_FIELD = {}
SKIP_NAMES = {'users:logout', 'users:delete-account', 'cron-job', 'users:login',
              'users:signup', 'users:register', 'users:admin-signup'}
METHODS = ('get', 'post', 'put', 'patch', 'delete')


def walk(patterns, prefix='', ns=''):
    for e in patterns:
        if hasattr(e, 'url_patterns'):
            yield from walk(e.url_patterns, prefix + str(e.pattern),
                            ns + (e.namespace + ':' if e.namespace else ''))
        else:
            yield ns + (e.name or '?'), prefix + str(e.pattern)


class SweepBase(MatrixBase):
    def setUp(self):
        super().setUp()
        self.driver_b.latitude, self.driver_b.longitude = -3.14159, 31.41592
        self.driver_b.save()
        self.pax_b.email = 'zzb-secret@victim.example'
        self.pax_b.first_name = 'ZZBFirst'
        self.pax_b.save()
        self.pax_a = User.objects.create_user(
            username='paxa', password='pw-123456', phone_number='+254711900077')
        self.drv_acct = User.objects.create_user(
            username='drva', password='pw-123456', phone_number='+254700000011',
            role='driver', company=self.a)
        self.wallet_b = Wallet.objects.create(user=self.pax_b, available_balance=Decimal('777.00'))
        WalletTransaction.objects.create(wallet=self.wallet_b, type='topup', amount=Decimal('777'),
                                         reference='ZZBTXREF1')
        self.topup_b = WalletTopUp.objects.create(user=self.pax_b, amount=Decimal('777'),
                                                  reference='ZZBTOPUP1')
        self.secrets = [
            'zzb-secret@victim.example', '711900001', '711900009', '711900008', '700000022',
            self.booking_b.verification_pin and f'"{self.booking_b.verification_pin}"',
            f'"{self.parcel_b.handover_pin}"', '-3.14159', '31.41592',
            'ZZBTXREF1', 'ZZBTOPUP1', 'ZZBREF0001', 'ZZBFirst', 'ZZB engine fire',
            self.booking_b.booking_id if hasattr(self.booking_b, 'booking_id') else None,
            self.parcel_b.tracking_code, self.charter_b.reference if hasattr(self.charter_b, 'reference') else None,
        ]
        self.secrets = [s for s in self.secrets if s]
        self.actors = {
            'anon': None, 'passenger A': self.pax_a, 'driver A': self.drv_acct,
            **self.users,
        }

    def kwargs_for(self, pattern_name, path):
        b = self
        mapping = {
            'trip_id': b.trip_b.id, 'booking_id': b.booking_b.id, 'driver_id': b.driver_b.id,
            'route_id': b.route_b.id, 'stage_id': b.stage_b.id, 'company_id': b.b.id,
            'bus_id': b.bus_b.id, 'parcel_id': b.parcel_b.id, 'charter_id': b.charter_b.id,
            'incident_id': b.incident_b.id, 'remittance_id': b.remit_b.id,
            'schedule_id': b.schedule_b.id, 'staff_id': b.staff_b.id, 'user_id': b.staff_b.id,
            'reference': 'ZZBTOPUP1', 'seat_no': 1, 'fleet': 'ZZB-9', 'job': 'nothing',
            'token': 'x', 'receipt_id': 999999, 'payment_id': 999999, 'simulation_id': 999999,
        }
        return {k: mapping[k] for k in re.findall(r'<(?:\w+:)?(\w+)>', path)}

    def sweep(self):
        results = []
        before = self.snapshot_b()
        for name, path in sorted(set(walk(get_resolver().url_patterns))):
            if path.startswith('admin/') or name in SKIP_NAMES:
                continue
            url = reverse(name, kwargs=self.kwargs_for(name, path))
            for role, user in self.actors.items():
                client = APIClient()
                if user:
                    client.force_authenticate(user)
                for m in METHODS:
                    try:
                        r = getattr(client, m)(url, {}, format='json')
                    except Exception as exc:  # noqa
                        results.append((role, m, name, 'EXC', repr(exc)[:80]))
                        continue
                    body = r.content.decode('utf-8', 'ignore')
                    leaked = [s for s in self.secrets if s in body]
                    results.append((role, m, name, r.status_code, leaked))
        return results, before


class SweepTests(SweepBase):
    """Every route x 7 actors x 5 methods with company B ids: no B secret in any body, no 5xx
    (503 = feature flag off), no 2xx on an id route that is not public/own-scoped by design."""
    ID_ROUTES_OK = {'bookings:payment-status', 'bookings:trip-seat-map'}  # own stub / seat map

    def test_every_route_every_role_with_company_b_ids(self):
        from companies.tests.test_tenant_breaker_sweep import walk as _walk
        has_id = {n for n, p in _walk(get_resolver().url_patterns) if '<' in p}
        results, before = self.sweep()
        bad = []
        for role, m, name, status, leaked in results:
            kind = CLASSIFICATION.get(name)
            if status == 'EXC' or (isinstance(status, int) and status >= 500 and status != 503):
                bad.append(f'5XX {role} {m} {name} {status}')
            elif leaked:
                bad.append(f'LEAK {role} {m} {name} {status} {leaked}')
            elif (name in has_id and isinstance(status, int) and 200 <= status < 300
                  and kind not in (PUBLIC, INBOUND) and name not in self.ID_ROUTES_OK):
                bad.append(f'2XX {role} {m} {name} {status} [{kind}]')
        self.assertEqual(bad, [])
        self.assertEqual(self.snapshot_b(), before)
