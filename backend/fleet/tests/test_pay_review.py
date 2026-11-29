"""The platform admin's Paybill review: list, assign to a bus, resolve with a note."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from buses.models import Bus
from companies.models import Company
from fleet.models import C2BReceipt, CashRemittance

from .test_cash import app_queries
from .test_pay import PayWorld

D = Decimal
URL = '/api/fleet/platform/c2b/'


class ReviewWorld(PayWorld):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.admin = get_user_model().objects.create_superuser(
            username='root', password='pw-123456x', phone_number='+254700000099')
        self.n = 0

    def receipt(self, status='unmatched', ref='NOSUCH', amount='250.00', age_min=10, **extra):
        self.n += 1
        return C2BReceipt.objects.create(trans_id=f'RV{self.n:08d}', amount=D(amount), bill_ref=ref, status=status,
                                         created_at=timezone.now() - timedelta(minutes=age_min), **extra)

    def assign(self, receipt, bus=None, who=None, **extra):
        return self.api(who or self.admin).post(f'{URL}{receipt.pk}/assign/',
                                               {'bus_id': (bus or self.driver.bus).pk, **extra}, format='json')

    def resolve(self, receipt, note='Refunded by hand', who=None):
        return self.api(who or self.admin).post(f'{URL}{receipt.pk}/resolve/', {'note': note}, format='json')


class ReviewAccessTests(ReviewWorld, TestCase):
    def test_only_the_platform_admin_gets_in(self):
        r = self.receipt()
        for who in (self.manager, self.operator, self.auditor, self.driver.account):
            api = self.api(who)
            self.assertEqual(api.get(URL).status_code, 403)
            self.assertEqual(api.get(URL + 'buses/?q=KB').status_code, 403)
            self.assertEqual(self.assign(r, who=who).status_code, 403)
            self.assertEqual(self.resolve(r, who=who).status_code, 403)
        self.assertEqual(self.client.get(URL).status_code, 403)   # DRF answers an anonymous caller 403 here
        r.refresh_from_db()
        self.assertEqual((r.status, r.resolved_by), ('unmatched', None))

    def test_it_is_throttled(self):
        api = self.api(self.admin)
        codes = {api.get(URL + 'buses/?q=KB').status_code for _ in range(65)}
        self.assertIn(429, codes)


class ReviewListTests(ReviewWorld, TestCase):
    def test_lists_what_needs_a_person_and_nothing_else(self):
        for st in ('new', 'unmatched', 'ambiguous', 'conflict', 'claimed', 'confirmed', 'stk', 'resolved'):
            self.receipt(st)
        body = self.api(self.admin).get(URL).json()
        self.assertEqual(sorted(x['status'] for x in body['results']),
                         ['ambiguous', 'claimed', 'conflict', 'new', 'unmatched'])
        self.assertEqual(body['counts'], {'new': 1, 'unmatched': 1, 'ambiguous': 1, 'conflict': 1, 'claimed': 1})
        row = next(x for x in body['results'] if x['status'] == 'unmatched')
        self.assertEqual((row['amount'], row['bill_ref']), ('250.00', 'NOSUCH'))
        self.assertNotIn('raw', row)
        only = self.api(self.admin).get(URL, {'status': 'claimed'}).json()
        self.assertEqual([x['status'] for x in only['results']], ['claimed'])
        self.assertEqual(self.api(self.admin).get(URL, {'status': 'confirmed'}).status_code, 400)

    def test_pages_newest_first_and_costs_a_flat_number_of_queries(self):
        for _ in range(60):
            self.receipt('unmatched')
        api = self.api(self.admin)
        with CaptureQueriesContext(connection) as q:
            first = api.get(URL).json()
        self.assertEqual(len(first['results']), 50)
        self.assertLessEqual(len(app_queries(q)), 6, len(app_queries(q)))
        second = api.get(URL, {'before': first['next_before']}).json()
        self.assertEqual(len(second['results']), 10)
        self.assertIsNone(second['next_before'])
        ids = [x['id'] for x in first['results'] + second['results']]
        self.assertEqual(ids, sorted(ids, reverse=True))

    def test_finds_buses_of_every_company_by_fleet_number(self):
        other = Company.objects.create(name='Beta SACCO', areas_served='x')
        Bus.objects.create(company=other, bus_number='ZZ77', capacity=14)
        body = self.api(self.admin).get(URL + 'buses/', {'q': 'zz7'}).json()
        self.assertEqual([(b['bus_number'], b['company']) for b in body['results']], [('ZZ77', 'Beta SACCO')])
        self.assertEqual(self.api(self.admin).get(URL + 'buses/', {'q': 'z'}).status_code, 400)


class ReviewActionTests(ReviewWorld, TestCase):
    def test_assign_books_a_claimed_remittance_the_manager_then_sees_on_the_desk(self):
        self.count(seats=5)
        self.declare('500.00')
        r = self.receipt('unmatched', ref='TYPO1')
        resp = self.assign(r, note='Typed KB1 as TYPO1')
        self.assertEqual(resp.status_code, 200, resp.content)
        r.refresh_from_db()
        rem = CashRemittance.objects.get(bus=self.driver.bus)
        self.assertEqual((r.status, r.bus, r.remittance, r.resolved_by, r.note),
                         ('claimed', self.driver.bus, rem, self.admin, 'Typed KB1 as TYPO1'))
        self.assertIsNotNone(r.resolved_at)
        self.assertEqual((rem.status, rem.mpesa_ref, rem.amount, rem.company), ('claimed', r.trans_id, D('250.00'),
                                                                               self.company))
        desk = self.api(self.manager).get('/api/fleet/desk/', {'fleet': self.fleet}).json()
        text = str(desk)
        self.assertIn(r.trans_id, text)
        self.assertEqual(self.owed(), D('500.00'))   # claimed money reduces nothing until the manager confirms

    def owed(self):
        from fleet import cash
        return cash.outstanding(self.driver.bus_id)

    def test_assign_works_for_ambiguous_and_conflict_and_only_once(self):
        a, c = self.receipt('ambiguous'), self.receipt('conflict', amount='80.00')
        self.assertEqual(self.assign(a).status_code, 200)
        self.assertEqual(self.assign(a).status_code, 409)
        self.assertEqual(self.assign(c).status_code, 200)

    def test_a_trans_id_already_booked_for_another_payment_stays_a_conflict(self):
        r = self.receipt('conflict')
        CashRemittance.objects.create(company=self.company, bus=self.driver.bus, amount=D('999.00'),
                                      mpesa_ref=r.trans_id)
        resp = self.assign(r)
        self.assertEqual(resp.status_code, 409)
        r.refresh_from_db()
        self.assertEqual((r.status, r.resolved_by), ('conflict', None))
        self.assertEqual(CashRemittance.objects.count(), 1)

    def test_assign_refuses_missing_inactive_bad_and_settled_input(self):
        r = self.receipt()
        api = self.api(self.admin)
        self.assertEqual(api.post(f'{URL}{r.pk}/assign/', {}, format='json').status_code, 400)
        self.assertEqual(api.post(f'{URL}{r.pk}/assign/', {'bus_id': 'x'}, format='json').status_code, 400)
        self.assertEqual(api.post(f'{URL}{r.pk}/assign/', {'bus_id': 999999}, format='json').status_code, 404)
        Bus.objects.filter(pk=self.driver.bus_id).update(is_active=False)
        self.assertEqual(self.assign(r).status_code, 404)
        self.assertEqual(api.post(f'{URL}999999/assign/', {'bus_id': 1}, format='json').status_code, 404)
        fresh = self.receipt('new', age_min=0)
        Bus.objects.filter(pk=self.driver.bus_id).update(is_active=True)
        self.assertEqual(self.assign(fresh).status_code, 409)   # its callback may still be booking it
        for done in ('confirmed', 'claimed', 'stk', 'resolved'):
            self.assertEqual(self.assign(self.receipt(done)).status_code, 409)
        self.assertEqual(CashRemittance.objects.count(), 0)

    def test_resolve_needs_a_note_and_happens_once(self):
        r = self.receipt()
        self.assertEqual(self.resolve(r, note='').status_code, 400)
        self.assertEqual(self.resolve(r, note='x' * 201).status_code, 400)
        self.assertEqual(self.resolve(r).status_code, 200)
        r.refresh_from_db()
        self.assertEqual((r.status, r.resolved_by, r.note), ('resolved', self.admin, 'Refunded by hand'))
        self.assertIsNotNone(r.resolved_at)
        self.assertEqual(self.resolve(r).status_code, 409)
        self.assertEqual(self.resolve(self.receipt('claimed')).status_code, 409)
        self.assertEqual(CashRemittance.objects.count(), 0)
