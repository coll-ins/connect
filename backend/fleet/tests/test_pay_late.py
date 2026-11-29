"""Money that cannot become a seat: late payments, cancelled trips, and the admin's refund list."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from companies.models import Trip
from fleet import pay
from fleet.models import C2BReceipt, UssdPayment

from .test_pay import DJ, OTHER_IP, SAFARICOM_IP, PayWorld
from .test_pay_review import ReviewWorld

D = Decimal


class LatePaymentTests(PayWorld, TestCase):
    def setUp(self):
        super().setUp()
        # A late credit is only made on a confirmation from Safaricom's own addresses.
        self.enterContext(override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']))

    def late(self, status='expired', **extra):
        p = self.payment(status=status, checkout='ws_late', age_min=30, **extra)
        with mock.patch('notifications.push.notify_users') as push, \
                mock.patch('notifications.sms.send_admin_alert_sms') as sms, self.captureOnCommitCallbacks(execute=True):
            self.c2b(trans='LATE123456', ref=f'PF-{p.pk}', amount=str(p.amount))
        p.refresh_from_db()
        return p, push, sms

    def test_a_late_confirmation_gives_the_seat_back_when_it_is_free(self):
        p, push, _ = self.late()
        self.assertEqual((p.status, p.receipt), ('paid', 'LATE123456'))
        self.assertIsNotNone(p.paid_at)
        push.assert_not_called()
        self.assertEqual(C2BReceipt.objects.get().status, 'stk')

    def test_a_late_confirmation_with_the_seats_gone_waits_for_a_person_and_alerts(self):
        self.book(self.trip, 13, board=False, booking='confirmed')
        p, push, sms = self.late(status='failed')
        self.assertEqual(p.status, 'review')
        self.assertEqual(push.call_count, 2)   # the company's managers, then the platform admins
        sms.assert_called_once()
        self.assertIn('refunded by hand', sms.call_args[0][0])

    def test_a_late_confirmation_on_a_cancelled_trip_is_a_refund(self):
        Trip.objects.filter(pk=self.trip.pk).update(status='cancelled')
        p, _, _ = self.late()
        self.assertEqual(p.status, 'refund_due')

    def test_replaying_a_late_confirmation_changes_nothing(self):
        p, _, _ = self.late()
        self.c2b(trans='LATE123456', ref=f'PF-{p.pk}', amount=str(p.amount))
        p.refresh_from_db()
        self.assertEqual((p.status, UssdPayment.objects.filter(status='paid').count()), ('paid', 1))

    def test_a_query_answer_after_the_trip_was_cancelled_is_a_refund_not_a_seat(self):
        p = self.payment(checkout='ws_CO_9', age_min=3)
        Trip.objects.filter(pk=self.trip.pk).update(status='cancelled')
        with mock.patch('fleet.daraja.stk_query', return_value=(0, 'ok')):
            self.assertEqual(pay.settle(p.pk), 'refund_due')

    def test_a_phone_gets_three_prompts_an_hour_whatever_the_session(self):
        bus = self.driver.bus
        with mock.patch('fleet.daraja.stk_push', side_effect=lambda *a, **k: ('MR', f'ws{timezone.now().timestamp()}')):
            for i in range(3):
                UssdPayment.objects.update(created_at=timezone.now() - timedelta(minutes=3))
                pay.start_payment(bus, self.trip, self.stage, self.end, D(70), 1, '254712345678', f'S{i}')
            UssdPayment.objects.update(created_at=timezone.now() - timedelta(minutes=3))
            with self.assertRaises(pay.PayError):
                pay.start_payment(bus, self.trip, self.stage, self.end, D(70), 1, '254712345678', 'S9')


class CancelledTripTests(ReviewWorld, TestCase):
    def cancel(self, who=None):
        return self.api(who or self.manager).post(f'/api/companies/trips/{self.trip.pk}/status/',
                                                  {'status': 'cancelled'}, format='json')

    def test_cancelling_a_trip_marks_paid_ussd_fares_owed_and_tells_people(self):
        Trip.objects.filter(pk=self.trip.pk).update(status='scheduled', departure_at=timezone.now() + timedelta(hours=3))
        paid, waiting = self.payment(status='paid', checkout='a'), self.payment(checkout='b')
        with mock.patch('notifications.push.notify_users') as push, \
                mock.patch('notifications.sms.send_admin_alert_sms') as sms, self.captureOnCommitCallbacks(execute=True):
            r = self.cancel()
        self.assertEqual(r.status_code, 200, r.content)
        paid.refresh_from_db(), waiting.refresh_from_db()
        self.assertEqual((paid.status, waiting.status), ('refund_due', 'pending'))
        self.assertEqual(push.call_count, 2)
        sms.assert_called_once()

    def test_the_admin_sees_them_and_records_the_refund_once(self):
        p = self.payment(status='refund_due', checkout='a', receipt='NLJ7RT61SV')
        self.payment(status='paid', checkout='b')
        api = self.api(self.admin)
        rows = api.get('/api/fleet/platform/ussd-refunds/').json()['results']
        self.assertEqual([(r['id'], r['status'], r['receipt'], r['amount']) for r in rows],
                         [(p.pk, 'refund_due', 'NLJ7RT61SV', '200.00')])
        url = f'/api/fleet/platform/ussd-refunds/{p.pk}/refunded/'
        self.assertEqual(api.post(url, {'note': ''}, format='json').status_code, 400)
        self.assertEqual(api.post(url, {'note': 'Sent back by M-Pesa'}, format='json').status_code, 200)
        p.refresh_from_db()
        self.assertEqual((p.status, p.refunded_by, p.note), ('refunded', self.admin, 'Sent back by M-Pesa'))
        self.assertIsNotNone(p.refunded_at)
        self.assertEqual(api.post(url, {'note': 'again'}, format='json').status_code, 409)
        self.assertEqual(api.get('/api/fleet/platform/ussd-refunds/').json()['results'], [])

    def test_only_the_platform_admin_can_see_or_record_refunds(self):
        p = self.payment(status='review', checkout='a')
        for who in (self.manager, self.driver.account):
            api = self.api(who)
            self.assertEqual(api.get('/api/fleet/platform/ussd-refunds/').status_code, 403)
            self.assertEqual(api.post(f'/api/fleet/platform/ussd-refunds/{p.pk}/refunded/', {'note': 'abc'}, format='json').status_code, 403)

    def test_the_manager_sees_a_c2b_claimed_remittance_in_the_waiting_list_and_only_their_own(self):
        r = self.receipt('unmatched')
        self.assign(r)
        mine = self.api(self.manager).get('/api/fleet/remittances/').json()['remittances']
        self.assertEqual([x['mpesa_ref'] for x in mine], [r.trans_id])
        from companies.models import Company
        other = self.staff('company_manager', Company.objects.create(name='Beta SACCO', areas_served='x'))
        self.assertEqual(self.api(other).get('/api/fleet/remittances/').json()['remittances'], [])


class CallbackAddressTests(PayWorld, TestCase):
    """Only the entry Render's own proxy appended counts; a client's own X-Forwarded-For never does."""

    def confirm(self, hops, xff, remote=OTHER_IP):
        self.count(seats=5)
        self.declare('500.00')
        body = '{"TransID":"HOP1234567","TransAmount":"100","BillRefNumber":"%s"}' % self.fleet
        extra = {'HTTP_X_FORWARDED_FOR': xff} if xff else {}
        with override_settings(CALLBACK_PROXY_HOPS=hops, DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            self.web.post(f'/api/pay/dj/{DJ}/c2b/confirm/', data=body, content_type='application/json',
                          REMOTE_ADDR=remote, **extra)
        return C2BReceipt.objects.get().status

    def test_the_entry_the_proxy_appended_is_trusted_and_the_clients_own_is_not(self):
        self.assertEqual(self.confirm(1, f'198.51.100.7, {SAFARICOM_IP}'), 'confirmed')

    def test_a_client_that_lists_a_safaricom_address_first_gains_nothing(self):
        self.assertEqual(self.confirm(1, f'{SAFARICOM_IP}, 198.51.100.7'), 'claimed')

    def test_a_chain_shorter_than_the_hops_is_not_trusted(self):
        self.assertEqual(self.confirm(2, SAFARICOM_IP), 'claimed')

    def test_with_no_hops_the_header_is_ignored(self):
        self.assertEqual(self.confirm(0, SAFARICOM_IP), 'claimed')
