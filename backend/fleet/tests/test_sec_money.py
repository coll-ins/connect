"""Breaker: money paths of pay-by-fleet-number (USSD, STK, C2B). A test that FAILS is a reproduced bug.
All HTTP is mocked."""
from decimal import Decimal as D
from unittest import mock

from django.test import TestCase, override_settings

from fleet import pay
from fleet.models import C2BReceipt, CashRemittance, UssdPayment

from .test_pay import OTHER_IP, SAFARICOM_IP, PayWorld

ALLOWLIST = ['196.201.214.0/24']


class Allowlisted(PayWorld):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(DARAJA_CALLBACK_IPS=ALLOWLIST))


class ForgedC2BCreditsUssdTests(Allowlisted, TestCase):
    """The module says a forged callback can neither credit nor lose a USSD payment and that a C2B from an
    address outside the Safaricom list is stored but not confirmed automatically."""

    def test_c2b_from_outside_the_allowlist_does_not_turn_a_failed_push_into_a_paid_seat(self):
        p = self.payment(status='failed', checkout='ws_CO_F')
        r = self.c2b(trans='ZZZ1234567', ref=f'PF-{p.pk}', amount=str(p.amount), ip=OTHER_IP)
        self.assertEqual(r.status_code, 200)
        p.refresh_from_db()
        self.assertNotEqual(p.status, 'paid', 'untrusted C2B credited a USSD seat with no STK query and no allowlisted IP')

    def test_c2b_from_outside_the_allowlist_does_not_credit_an_expired_push(self):
        p = self.payment(status='expired', checkout='ws_CO_E')
        self.c2b(trans='ZZZ1234568', ref=f'PF-{p.pk}', amount=str(p.amount), ip=OTHER_IP)
        p.refresh_from_db()
        self.assertNotEqual(p.status, 'paid')

    def test_trusted_c2b_credit_of_a_late_push_is_fine(self):
        p = self.payment(status='expired', checkout='ws_CO_E2')
        self.c2b(trans='ZZZ1234569', ref=f'PF-{p.pk}', amount=str(p.amount), ip=SAFARICOM_IP)
        p.refresh_from_db()
        self.assertEqual(p.status, 'paid')


class C2BMoneyTests(Allowlisted, TestCase):
    def _owe(self, amount=D('1000')):
        from fleet.models import BusCashBalance
        BusCashBalance.objects.update_or_create(bus=self.driver.bus, defaults={'declared_total': amount})

    def test_weird_amounts_never_book_or_500(self):
        for bad in ('NaN', 'Infinity', '-Infinity', '-5', '0', '1e999', '100000000', '1E+8', '', None, '1,000', '0.001'):
            r = self.c2b(trans=f'BAD{abs(hash(str(bad))) % 10**7:07d}', amount=bad)
            self.assertEqual(r.status_code, 200, bad)
        self.assertEqual(CashRemittance.objects.count(), 0)

    def test_same_transid_twice_books_once(self):
        self._owe()
        self.c2b(trans='DUP1234567', amount='300.00')
        self.c2b(trans='DUP1234567', amount='300.00')
        self.assertEqual(CashRemittance.objects.filter(mpesa_ref='DUP1234567').count(), 1)
        self.assertEqual(C2BReceipt.objects.filter(trans_id='DUP1234567').count(), 1)
        from fleet.models import BusCashBalance
        self.assertEqual(BusCashBalance.objects.get(bus=self.driver.bus).confirmed_total, D('300'))

    def test_same_transid_with_a_bigger_amount_is_not_a_second_payment(self):
        self._owe()
        self.c2b(trans='DUP1234568', amount='300.00')
        self.c2b(trans='DUP1234568', amount='900.00')
        from fleet.models import BusCashBalance
        self.assertEqual(BusCashBalance.objects.get(bus=self.driver.bus).confirmed_total, D('300'))

    def test_untrusted_ip_only_claims(self):
        self._owe()
        self.c2b(trans='UNT1234567', amount='300.00', ip=OTHER_IP)
        row = CashRemittance.objects.get(mpesa_ref='UNT1234567')
        self.assertEqual(row.status, 'claimed')

    def test_more_than_owed_is_not_auto_confirmed(self):
        self._owe(D('100'))
        self.c2b(trans='OVR1234567', amount='300.00')
        self.assertEqual(CashRemittance.objects.get(mpesa_ref='OVR1234567').status, 'claimed')

    def test_conductor_claiming_a_ussd_receipt_cannot_steal_the_push_money(self):
        """A passenger's STK receipt claimed by a conductor as a remittance must not reduce what the bus owes."""
        self._owe()
        p = self.payment(status='paid', checkout='ws_CO_P', receipt='STK1234567')
        r = self.cond.post('/api/fleet/remit/', {'amount': str(p.amount), 'mpesa_ref': 'STK1234567'}, format='json')
        self.assertIn(r.status_code, (201, 200, 400, 409))
        self.c2b(trans='STK1234567', ref=f'PF-{p.pk}', amount=str(p.amount))
        from fleet.models import BusCashBalance
        self.assertEqual(BusCashBalance.objects.get(bus=self.driver.bus).confirmed_total, D('0'))

    def test_conductor_cannot_get_a_claim_confirmed_by_the_wrong_bus_payment(self):
        self._owe()
        other = self.bus()
        self.cond.post('/api/fleet/remit/', {'amount': '300', 'mpesa_ref': 'CLM1234567'}, format='json')
        self.c2b(trans='CLM1234567', ref=other.bus.bus_number, amount='300.00')
        self.assertEqual(CashRemittance.objects.get(mpesa_ref='CLM1234567').status, 'claimed')

    def test_pf_reference_with_wrong_amount_is_not_a_late_credit(self):
        p = self.payment(status='expired', checkout='ws_CO_W')
        self.c2b(trans='WRG1234567', ref=f'PF-{p.pk}', amount=str(p.amount - 1))
        p.refresh_from_db()
        self.assertNotEqual(p.status, 'paid')

    def test_second_c2b_for_an_already_paid_push_credits_nothing_more(self):
        p = self.payment(status='paid', checkout='ws_CO_Q', receipt='RCP1234567')
        self.c2b(trans='RCP7654321', ref=f'PF-{p.pk}', amount=str(p.amount))
        self.assertEqual(UssdPayment.objects.filter(status='paid').count(), 1)
        self.assertEqual(CashRemittance.objects.count(), 0)


class C2BStorageTests(Allowlisted, TestCase):
    def test_a_real_payment_with_odd_characters_in_a_text_field_is_still_stored(self):
        for i, extra in enumerate(({'FirstName': 'Jane\x00Doe'}, {'BillRefNumber': 'KB\x00001'}, {'TransTime': 'x' * 10 ** 5})):
            trans = f'ODD123456{i}'
            self.c2b(trans=trans, amount='300.00', **extra)
            self.assertTrue(C2BReceipt.objects.filter(trans_id=trans).exists(), f'money received and not recorded: {list(extra)}')


class UssdMoneyTests(PayWorld, TestCase):
    def test_stk_callback_replay_after_paid_changes_nothing(self):
        p = self.payment(checkout='ws_CO_R')
        with mock.patch('fleet.pay.daraja.stk_query', return_value=(0, 'ok')):
            self.stk_cb('ws_CO_R', receipt='AAA1234567')
            self.stk_cb('ws_CO_R', receipt='BBB1234567')
        p.refresh_from_db()
        self.assertEqual((p.status, p.receipt), ('paid', 'AAA1234567'))

    def test_failed_after_paid_never_downgrades_and_paid_never_resurrects(self):
        p = self.payment(checkout='ws_CO_S')
        with mock.patch('fleet.pay.daraja.stk_query', return_value=(1032, 'x')):
            self.stk_cb('ws_CO_S', code=1032)
        with mock.patch('fleet.pay.daraja.stk_query', return_value=(0, 'ok')):
            self.stk_cb('ws_CO_S')
        p.refresh_from_db()
        self.assertEqual(p.status, 'failed')

    def test_stk_paid_for_a_cancelled_trip_is_refund_due_not_a_seat(self):
        from companies.models import Trip
        p = self.payment(checkout='ws_CO_T')
        Trip.objects.filter(pk=self.trip.pk).update(status='cancelled')
        with mock.patch('fleet.pay.daraja.stk_query', return_value=(0, 'ok')):
            self.stk_cb('ws_CO_T')
        p.refresh_from_db()
        self.assertEqual(p.status, 'refund_due')

    def test_mark_refunded_only_once_and_only_by_admin(self):
        p = self.payment(status='refund_due', checkout='ws_CO_U')
        r = self.api(self.manager).post(f'/api/fleet/platform/ussd-refunds/{p.pk}/refunded/', {'note': 'sent by mpesa'}, format='json')
        self.assertEqual(r.status_code, 403)
        admin = self.staff('company_manager')
        admin.is_superuser = True
        admin.save()
        a = self.api(admin).post(f'/api/fleet/platform/ussd-refunds/{p.pk}/refunded/', {'note': 'sent by mpesa'}, format='json')
        b = self.api(admin).post(f'/api/fleet/platform/ussd-refunds/{p.pk}/refunded/', {'note': 'sent again'}, format='json')
        self.assertEqual((a.status_code, b.status_code), (200, 409))

    def test_paid_ussd_payment_cannot_be_marked_refunded(self):
        p = self.payment(status='paid', checkout='ws_CO_V')
        admin = self.staff('company_manager')
        admin.is_superuser = True
        admin.save()
        r = self.api(admin).post(f'/api/fleet/platform/ussd-refunds/{p.pk}/refunded/', {'note': 'oops no'}, format='json')
        self.assertEqual(r.status_code, 409)

    def test_seats_outside_1_to_9_are_refused(self):
        for s in (0, -1, 10, 10 ** 9):
            with self.assertRaises(pay.PayError):
                pay.start_payment(self.driver.bus, self.trip, self.stage, self.end, D(70), s, '254712345678')

    def test_same_session_never_pushes_twice(self):
        with mock.patch('fleet.pay.daraja.stk_push', return_value=('MR1', 'ws_CO_X')) as push:
            a = pay.start_payment(self.driver.bus, self.trip, self.stage, self.end, D(70), 1, '254712345678', 'SESS1')
            b = pay.start_payment(self.driver.bus, self.trip, self.stage, self.end, D(70), 1, '254712345678', 'SESS1')
        self.assertEqual(a.pk, b.pk)
        self.assertEqual(push.call_count, 1)

    def test_ussd_cannot_oversell_with_a_live_booking(self):
        """Same seat sold by two rails: 14 seats, 13 held by bookings, USSD may take only one."""
        self.book(self.trip, 13, method='digital', pay='confirmed', booking='confirmed', board=False)
        with mock.patch('fleet.pay.daraja.stk_push', return_value=('MR1', 'ws_CO_Y')):
            pay.start_payment(self.driver.bus, self.trip, self.stage, self.end, D(70), 1, '254712345671')
            with self.assertRaises(pay.PayError):
                pay.start_payment(self.driver.bus, self.trip, self.stage, self.end, D(70), 1, '254712345672')


import unittest

from django.db import connection
from django.test import TransactionTestCase

from .test_queue_races import race


@unittest.skipUnless(connection.vendor == 'postgresql', 'needs real row locks')
class CrossRailRaceTests(Allowlisted, TransactionTestCase):
    def test_last_seat_sold_by_ussd_and_by_online_booking_at_once_goes_to_one(self):
        from django.contrib.auth import get_user_model
        from rest_framework.test import APIClient
        self.payment(status='paid', checkout='ws_CO_L', seats=9)
        self.payment(status='paid', checkout='ws_CO_M', seats=4)      # 13 of 14 taken, one left
        bus = type(self.driver.bus).objects.get(pk=self.driver.bus_id)
        user = get_user_model().objects.create_user(username='railpax', password='pw-123456x', phone_number='+254733777001', role='passenger')
        api = APIClient()
        api.force_authenticate(user)

        def ussd():
            try:
                with mock.patch('fleet.pay.daraja.stk_push', return_value=('MR9', 'ws_CO_Z9')):
                    return 'ussd' if pay.start_payment(bus, self.trip, self.stage, self.end, D(70), 1, '254712000009', 'RS1') else None
            except pay.PayError:
                return None

        def book():
            r = api.post('/api/bookings/create/', {'trip_id': self.trip.pk, 'seats': 1, 'pickup_stage_id': self.stage.pk}, format='json')
            return 'book' if r.status_code == 201 else None

        results, errors = race([ussd, book])
        self.assertEqual(errors, [])
        self.assertEqual(len([r for r in results if r]), 1, f'one seat, two rails sold it: {results}')

    def test_eight_simultaneous_deliveries_of_one_transid_book_once(self):
        from fleet.models import BusCashBalance
        BusCashBalance.objects.update_or_create(bus=self.driver.bus, defaults={'declared_total': D('1000')})
        from django.test import Client
        import json

        def hit():
            body = {'TransID': 'RAC1234567', 'TransAmount': '300.00', 'BillRefNumber': self.fleet, 'BusinessShortCode': '600111'}
            return Client().post(f'/api/pay/dj/{__import__("fleet.tests.test_pay", fromlist=["DJ"]).DJ}/c2b/confirm/', data=json.dumps(body),
                                 content_type='application/json', REMOTE_ADDR=SAFARICOM_IP).status_code
        results, errors = race([hit] * 8)
        self.assertEqual(errors, [])
        self.assertEqual(CashRemittance.objects.filter(mpesa_ref='RAC1234567').count(), 1)
        self.assertEqual(BusCashBalance.objects.get(bus=self.driver.bus).confirmed_total, D('300'))


class RemittanceMoneyTests(PayWorld, TestCase):
    def owe(self, amount='1000'):
        from fleet.models import BusCashBalance
        BusCashBalance.objects.update_or_create(bus=self.driver.bus, defaults={'declared_total': D(amount)})

    def confirmed(self):
        from fleet.models import BusCashBalance
        return BusCashBalance.objects.get(bus=self.driver.bus).confirmed_total

    def remit(self, amount='300', ref='REM1234567', user=None):
        return (user or self.cond).post('/api/fleet/remit/', {'amount': amount, 'mpesa_ref': ref}, format='json')

    def test_hostile_remit_and_declare_values_are_refused(self):
        for bad in ('NaN', 'Infinity', '-1', '0', '0.001', '99999999999', '1e3x', None, [], True):
            self.assertEqual(self.remit(amount=bad).status_code, 400, repr(bad))
            r = self.cond.post('/api/fleet/shift/close/', {'amount': bad}, format='json')
            self.assertIn(r.status_code, (400, 404, 409), repr(bad))
        for ref in ('short', 'has space 12', '0123456789ABC', '<script>12', '', None, 'ÅÅÅÅÅÅÅÅÅÅ'):
            self.assertEqual(self.remit(ref=ref).status_code, 400, repr(ref))

    def test_manager_confirm_twice_and_concurrently_books_once_and_cannot_overpay(self):
        self.owe('500')
        rid = self.remit('300').json()['id']
        self.confirm(rid)
        self.confirm(rid)
        self.assertEqual(self.confirmed(), D('300'))
        rid2 = self.remit('300', 'REM7654321').json()['id']
        self.confirm(rid2, expect=400)            # only 200 is still owed
        self.assertEqual(self.confirmed(), D('300'))

    def test_reject_then_confirm_is_refused_and_confirmed_cannot_be_rejected(self):
        self.owe()
        a = self.remit('100', 'REJ1234567').json()['id']
        self.api(self.manager).post(f'/api/fleet/remittance/{a}/reject/', {}, format='json')
        self.confirm(a, expect=409)
        b = self.remit('100', 'REJ7654321').json()['id']
        self.confirm(b)
        r = self.api(self.manager).post(f'/api/fleet/remittance/{b}/reject/', {}, format='json')
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.confirmed(), D('100'))

    def test_other_company_manager_operator_conductor_cannot_confirm(self):
        from companies.models import Company
        self.owe()
        rid = self.remit('100', 'XCO1234567').json()['id']
        other_co = Company.objects.create(name='Other SACCO', areas_served='X')
        other_mgr = self.staff('company_manager', company=other_co)
        for u in (other_mgr, self.operator, self.auditor, self.driver.account):
            r = self.api(u).post(f'/api/fleet/remittance/{rid}/confirm/', {}, format='json')
            self.assertIn(r.status_code, (403, 404), u.username)
        self.assertEqual(self.confirmed(), D('0'))

    def test_mark_received_cannot_exceed_debt_replay_by_key_and_wrong_company_bus(self):
        import uuid
        self.owe('500')
        key = str(uuid.uuid4())
        body = {'fleet_number': self.fleet, 'amount': '300', 'idempotency_key': key}
        a = self.api(self.manager).post('/api/fleet/remittance/mark-received/', body, format='json')
        b = self.api(self.manager).post('/api/fleet/remittance/mark-received/', body, format='json')
        self.assertEqual((a.status_code, b.status_code), (201, 200))
        over = self.api(self.manager).post('/api/fleet/remittance/mark-received/', {**body, 'idempotency_key': str(uuid.uuid4()), 'amount': '300'}, format='json')
        self.assertEqual(over.status_code, 400)
        self.assertEqual(self.confirmed(), D('300'))
        for u in (self.operator, self.auditor, self.pax if hasattr(self.pax, 'pk') else self.manager):
            if u is self.manager:
                continue
            self.assertEqual(self.api(u).post('/api/fleet/remittance/mark-received/', body, format='json').status_code, 403)

    def test_one_conductor_cannot_remit_on_another_buses_behalf_or_reuse_its_code(self):
        other = self.bus()
        self.owe()
        self.remit('100', 'BUS1234567')
        r = other.account and self.api(other.account).post('/api/fleet/remit/', {'amount': '100', 'mpesa_ref': 'BUS1234567'}, format='json')
        self.assertEqual(r.status_code, 409)
