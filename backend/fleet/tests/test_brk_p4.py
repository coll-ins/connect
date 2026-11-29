"""Breaker round on P4 (pay by fleet number). A test that FAILS here is a reproduced bug; a test that passes
documents an attack that held. All HTTP is mocked.

Race tests need PostgreSQL: DATABASE_URL=postgres://postgres:postgres@localhost:5432/brk4 ..."""
import itertools
import logging
import random
import unittest
from datetime import timedelta
from decimal import Decimal as D
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from io import StringIO

from bookings.services import NotEnoughSeats, reserve_seats
from fleet import cash, daraja, pay
from fleet.models import C2BReceipt, CashRemittance, RouteStopFare, UssdPayment

from .test_pay import DJ, OTHER_IP, PHONE, USSD_T, PayWorld, reply
from .test_queue_races import race

LOW_ID = itertools.count(1)


def pushes():
    """A fake stk_push that hands out fresh checkout ids."""
    return mock.patch('fleet.pay.daraja.stk_push', side_effect=lambda *a, **k: (f'MR{next(LOW_ID)}', f'ws_CO_b{next(LOW_ID)}'))


# ------------------------------------------------------------------ forged / replayed STK callbacks

class ForgedStkTests(PayWorld, TestCase):
    def test_callback_says_success_but_query_says_failed_does_not_credit(self):
        p = self.payment(checkout='ws_CO_1')
        with mock.patch('fleet.pay.daraja.stk_query', return_value=(1, 'insufficient funds')):
            self.stk_cb('ws_CO_1', code=0)
        p.refresh_from_db()
        self.assertEqual((p.status, p.receipt), ('failed', ''))

    def test_callback_success_with_query_unanswered_or_unreachable_does_not_credit(self):
        p = self.payment(checkout='ws_CO_1')
        for answer in ((None, ''), daraja.DarajaError('down')):
            kw = {'side_effect': answer} if isinstance(answer, Exception) else {'return_value': answer}
            with mock.patch('fleet.pay.daraja.stk_query', **kw):
                self.stk_cb('ws_CO_1', code=0)
            p.refresh_from_db()
            self.assertEqual(p.status, 'pending')

    def test_wrong_or_odd_token_never_reaches_the_query(self):
        self.payment(checkout='ws_CO_1')
        with mock.patch('fleet.pay.daraja.stk_query') as q:
            for tok in ('wrong', DJ[:-1], DJ + 'x', '%ED%A0%80', '%00', DJ.upper()):
                r = self.web.post(f'/api/pay/dj/{tok}/stk/', data='{}', content_type='application/json')
                self.assertEqual(r.status_code, 404, tok)
        q.assert_not_called()

    def test_replayed_receipt_on_another_payment_pays_only_through_its_own_query(self):
        a = self.payment(checkout='ws_CO_A')
        b = self.payment(checkout='ws_CO_B')
        with mock.patch('fleet.pay.daraja.stk_query', return_value=(0, 'ok')):
            self.stk_cb('ws_CO_A', receipt='QWE1234ABC')
        with mock.patch('fleet.pay.daraja.stk_query', return_value=(1032, 'cancelled')):
            self.stk_cb('ws_CO_B', receipt='QWE1234ABC')   # same receipt replayed
        a.refresh_from_db(), b.refresh_from_db()
        self.assertEqual((a.status, a.receipt, b.status, b.receipt), ('paid', 'QWE1234ABC', 'failed', ''))

    def test_malformed_callback_bodies_never_500_and_credit_nothing(self):
        self.payment(checkout='ws_CO_1')
        bodies = [[], 'x', {'Body': 1}, {'Body': {'stkCallback': []}}, {'Body': {'stkCallback': {'CheckoutRequestID': ['ws_CO_1']}}},
                  {'Body': {'stkCallback': {'CheckoutRequestID': 'ws_CO_1', 'ResultCode': 0, 'CallbackMetadata': {'Item': 5}}}},
                  {'Body': {'stkCallback': {'CheckoutRequestID': 'ws_CO_1', 'ResultCode': 0,
                                            'CallbackMetadata': {'Item': [None, 3, {'Name': 'MpesaReceiptNumber', 'Value': {'a': 1}}]}}}}]
        with mock.patch('fleet.pay.daraja.stk_query', return_value=(None, '')):
            for b in bodies:
                self.assertEqual(self.post_json(f'/api/pay/dj/{DJ}/stk/', b).status_code, 200)
        self.assertEqual(UssdPayment.objects.get().status, 'pending')

    def test_callback_for_another_companys_checkout_id_cannot_touch_this_one(self):
        # Checkout ids are global and unique: a callback only ever settles the row that owns the id.
        p = self.payment(checkout='ws_CO_1')
        with mock.patch('fleet.pay.daraja.stk_query', return_value=(0, 'ok')) as q:
            self.stk_cb('ws_CO_other')
        q.assert_not_called()
        p.refresh_from_db()
        self.assertEqual(p.status, 'pending')


# ------------------------------------------------------------------ lost money: paid at Safaricom, never credited

class LostPaymentTests(PayWorld, TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']))

    def test_http_5xx_from_the_query_for_ten_minutes_must_not_expire_a_payment_that_may_be_paid(self):
        """Daraja answers HTTP 5xx while it is still processing or down. stk_query turns that into (None, '') and
        sweep() then EXPIRES the row at 10 minutes; a later ResultCode 0 can never be credited."""
        p = self.payment(checkout='ws_CO_1', age_min=11)
        with mock.patch('fleet.daraja._post', return_value={'_http_error': 500, 'errorMessage': 'processing'}):
            pay.sweep()
        p.refresh_from_db()
        self.assertEqual(p.status, 'pending', 'expired although Safaricom never gave an answer')

    def test_an_expired_payment_that_safaricom_reports_paid_is_not_silently_ignored(self):
        """Money left the passenger's phone, the push was expired, then Safaricom's own C2B confirmation arrives
        with our PF-<id> reference. It is stored as 'stk' and nothing flags or credits the expired payment."""
        p = self.payment(status='expired', checkout='ws_CO_1', age_min=30)
        self.c2b(trans='STK1234567', ref=f'PF-{p.pk}', amount=str(p.amount))
        p.refresh_from_db()
        self.assertIn(p.status, ('paid', 'review'), 'passenger charged KES %s, seat never credited, nobody told' % p.amount)

    def test_trip_cancelled_by_the_company_leaves_paid_ussd_fares_without_a_refund_path(self):
        p = self.payment(status='paid', checkout='ws_CO_1')
        self.trip.status = 'scheduled'
        self.trip.save()
        r = self.api(self.manager).patch(f'/api/companies/trips/{self.trip.pk}/', {'status': 'cancelled'}, format='json') \
            if hasattr(self, 'api') else None
        if r is None or r.status_code >= 400:
            self.skipTest('trip cancel endpoint not reachable from this world')
        p.refresh_from_db()
        self.assertNotEqual(p.status, 'paid', 'a cancelled trip still holds a paid USSD fare with no refund or flag')


# ------------------------------------------------------------------ oversell

class OversellTests(PayWorld, TestCase):
    def test_online_booking_cannot_take_seats_already_paid_by_ussd(self):
        self.payment(status='paid', checkout='ws_CO_1', seats=9)
        self.payment(status='paid', checkout='ws_CO_2', seats=5)     # 14 of 14 seats sold by USSD
        with self.assertRaises(NotEnoughSeats):
            reserve_seats(self.trip, 1)

    def test_online_booking_cannot_take_seats_held_by_a_pending_ussd_push(self):
        self.payment(status='pending', checkout='ws_CO_1', seats=9)
        self.payment(status='pending', checkout='ws_CO_2', seats=5)
        with self.assertRaises(NotEnoughSeats):
            reserve_seats(self.trip, 1)

    def test_ussd_respects_online_bookings(self):
        self.book(self.trip, 12, board=False, booking='confirmed')
        self.assertEqual(pay.seats_left(self.trip), 2)
        with pushes(), self.assertRaises(pay.PayError):
            pay.start_payment(self.driver.bus, self.trip, self.stage, self.end, D(70), 3, '254712345678', 'S1')

    def test_full_bus_and_no_trip_end_cleanly(self):
        self.payment(status='paid', checkout='ws_CO_1', seats=9)
        self.payment(status='paid', checkout='ws_CO_2', seats=5)
        out = self.dial(f'1*{self.fleet}*1*1*1')
        self.assertTrue(out.startswith('END ') and 'Only 0 seats' in out, out)
        self.trip.delete() if not UssdPayment.objects.filter(trip=self.trip).exists() else None
        Trip_ = type(self.trip)
        Trip_.objects.filter(pk=self.trip.pk).update(status='completed')
        self.assertIn('no trip running', self.dial(f'1*{self.fleet}'))


@unittest.skipUnless(connection.vendor == 'postgresql', 'needs real row locks')
class OversellRaceTests(PayWorld, TransactionTestCase):
    def test_two_phones_racing_for_the_last_seat_do_not_both_get_it(self):
        self.payment(status='paid', checkout='ws_CO_1', seats=9)
        self.payment(status='paid', checkout='ws_CO_2', seats=4)     # one seat left
        bus = type(self.driver.bus).objects.get(pk=self.driver.bus_id)

        def go(phone, sess):
            def job():
                try:
                    return pay.start_payment(bus, self.trip, self.stage, self.end, D(70), 1, phone, sess).pk
                except pay.PayError:
                    return None
            return job
        with pushes():
            results, errors = race([go('254712000001', 'A'), go('254712000002', 'B')])
        self.assertEqual(errors, [])
        self.assertEqual(len([r for r in results if r]), 1, 'one seat left, two payments pushed (oversold)')

    def test_two_sessions_of_one_phone_racing_push_only_once(self):
        bus = type(self.driver.bus).objects.get(pk=self.driver.bus_id)

        def go(sess):
            def job():
                try:
                    return pay.start_payment(bus, self.trip, self.stage, self.end, D(70), 1, '254712000001', sess).pk
                except pay.PayError:
                    return None
            return job
        with pushes() as push:
            race([go('A'), go('B')])
        self.assertEqual(push.call_count, 1, 'victim phone got two prompts at once')

    def test_two_callbacks_and_the_cron_at_once_credit_once(self):
        p = self.payment(checkout='ws_CO_1')
        with mock.patch('fleet.pay.daraja.stk_query', return_value=(0, 'ok')):
            _, errors = race([lambda: pay.on_stk_callback({'Body': {'stkCallback': {'CheckoutRequestID': 'ws_CO_1', 'ResultCode': 0}}}),
                              lambda: pay.on_stk_callback({'Body': {'stkCallback': {'CheckoutRequestID': 'ws_CO_1', 'ResultCode': 0}}}),
                              lambda: pay.sweep(timezone.now() + timedelta(minutes=3))])
        self.assertEqual(errors, [])
        self.assertEqual(UssdPayment.objects.filter(status='paid').count(), 1)
        self.assertEqual(sum(u.seats for u in UssdPayment.objects.filter(status='paid')), p.seats)

    def test_the_same_transid_delivered_twice_at_once_books_one_remittance(self):
        self.count(seats=5)
        self.declare('500.00')
        body = {'TransID': 'RACE123456', 'TransAmount': '100.00', 'BillRefNumber': self.fleet}
        _, errors = race([lambda: pay.on_c2b_confirmation(dict(body), True), lambda: pay.on_c2b_confirmation(dict(body), True)])
        self.assertEqual(errors, [])
        self.assertEqual(CashRemittance.objects.filter(mpesa_ref='RACE123456').count(), 1)
        self.assertEqual(cash.outstanding(self.driver.bus_id), D('400.00'))


# ------------------------------------------------------------------ USSD menu abuse

class UssdAbuseTests(PayWorld, TestCase):
    def ok(self, out):
        self.assertTrue(out.startswith(('CON ', 'END ')), out)
        self.assertLessEqual(len(out), 160, out)

    def test_fuzz_every_reply_is_con_or_end_within_160_and_never_a_500(self):
        rnd = random.Random(4)
        alphabet = ['*', '#', '0', '1', '2', '9', '99', '', ' ', self.fleet, 'ＫＢＥ', '١', '-', 'é', '😀', '\x00', '\n', 'a' * 50, '%s', "'; DROP TABLE x;--"]
        with pushes():
            for _ in range(300):
                text = '*'.join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 9)))
                self.ok(self.dial(text, session=f'F{_}'))
            for text in ('*' * 500, 'x' * 5000, '1*' * 100, '#', '*', '**', '1**', '*1'):
                self.ok(self.dial(text))
        self.assertEqual(UssdPayment.objects.count(), UssdPayment.objects.exclude(status='expired').count())

    def test_missing_and_junk_form_fields_still_answer_con_or_end(self):
        url = f'/api/pay/ussd/{USSD_T}/'
        for data in ({}, {'text': '1'}, {'phoneNumber': PHONE}, {'phoneNumber': ['x'] * 3, 'text': '1*2'},
                     {'phoneNumber': '+254712345678\n', 'text': ''}, {'phoneNumber': '+254٧١٢٣٤٥٦٧٨', 'text': ''}):
            r = self.web.post(url, data)
            self.assertEqual(r.status_code, 200)
            self.ok(r.content.decode())

    def test_arabic_indic_digits_in_the_phone_are_not_accepted_as_a_safaricom_number(self):
        with pushes() as push:
            out = self.dial(f'1*{self.fleet}*1*1*1', phone='+25471٢٣٤٥٦٧٨', session='U1')
        self.assertIn('Safaricom numbers only', out)
        push.assert_not_called()

    def test_same_session_replayed_pushes_once_and_other_session_within_two_minutes_is_refused(self):
        with pushes() as push:
            self.dial(f'1*{self.fleet}*1*1*1', session='S1')
            self.dial(f'1*{self.fleet}*1*1*1', session='S1')
            second = self.dial(f'1*{self.fleet}*1*1*1', session='S2')
        self.assertEqual(push.call_count, 1)
        self.assertIn('payment waiting', second)

    def test_a_failed_session_replay_does_not_claim_a_prompt_was_sent(self):
        with pushes():
            self.dial(f'1*{self.fleet}*1*1*1', session='S1')
        UssdPayment.objects.update(status='failed')
        out = self.dial(f'1*{self.fleet}*1*1*1', session='S1')
        self.assertNotIn('enter your M-Pesa PIN', out)

    def test_victim_prompt_spam_is_bounded_per_phone_per_hour(self):
        """Fresh session each time, each pushed prompt is cancelled by the victim: no cap beyond 1 per 2 minutes."""
        pushed = 0
        with pushes() as push:
            for i in range(10):
                UssdPayment.objects.update(created_at=timezone.now() - timedelta(minutes=3))
                self.dial(f'1*{self.fleet}*1*1*1', session=f'SP{i}')
            pushed = push.call_count
        self.assertLessEqual(pushed, 3, f'{pushed} STK prompts to one phone with fresh sessions')

    def test_the_price_charged_is_the_price_shown_when_a_fare_changes_mid_session(self):
        shown = self.dial(f'1*{self.fleet}*1*2')            # the confirm screen
        RouteStopFare.objects.filter(to_stage=self.end).update(fare=D(500))
        self.route.price = D(500)
        self.route.save()
        with pushes():
            self.dial(f'1*{self.fleet}*1*2*1', session='S1')
        total = int(shown.split('Total KES ')[1].split('\n')[0])
        self.assertEqual(int(UssdPayment.objects.get().amount), total, f'screen said {total}')

    def test_destination_choice_cannot_shift_to_another_stop_between_screens(self):
        """Choices are indexes into a list rebuilt on each request: deactivate a stop and '1' means another stop."""
        first = self.dial(f'1*{self.fleet}', session='S9')   # one AT dialog = one session id
        self.mid.is_active = False
        self.mid.save()
        with pushes():
            self.dial(f'1*{self.fleet}*1*1*1', session='S9')
        paid = UssdPayment.objects.get()
        self.assertEqual(paid.to_stage_id, self.mid.pk, f'passenger chose from: {first!r}')

    def test_other_companys_bus_is_never_reachable_through_my_company_choice(self):
        from companies.models import Company
        other = Company.objects.exclude(pk=self.company.pk).first()
        if other is None:
            self.skipTest('single-company world')
        with pushes():
            self.dial(f'1*{self.fleet}*1*1*1')
        for p in UssdPayment.objects.all():
            self.assertEqual(p.company_id, p.bus.company_id)

    def test_fee_arithmetic_is_exact_for_odd_settings(self):
        with override_settings(USSD_FEE_PER_SEAT=D('29.50')):
            self.assertEqual(pay.quote(D(70), 3), {'fare': D(210), 'fee': D(90), 'amount': D(300)})
        with override_settings(USSD_FEE_PER_SEAT=D('0')):
            q = pay.quote(D(0), 1)
            with self.assertRaises(daraja.DarajaError):
                daraja.stk_push('254712345678', q['amount'], 'PF-1')


# ------------------------------------------------------------------ Paybill (C2B)

class PaybillAbuseTests(PayWorld, TestCase):
    def setUp(self):
        super().setUp()
        self.count(seats=5)
        self.declare('500.00')

    def remits(self):
        return CashRemittance.objects.filter(bus=self.driver.bus)

    def test_garbage_amounts_book_nothing(self):
        for i, amt in enumerate(['1e9', '1E+27', '-5', '0', '0.001', 'NaN', 'Infinity', '', 'abc', '99999999.99999', [1], {'a': 1}, None]):
            r = self.c2b(trans=f'GARB12345{i % 10}', amount=amt)
            self.assertEqual(r.status_code, 200)
        self.assertEqual(self.remits().count(), 0)

    def test_nan_amount_is_rejected_cleanly_not_with_an_exception(self):
        """_money(): Decimal('NaN').quantize() returns NaN and `0 < NaN` raises InvalidOperation outside the try."""
        self.assertIsNone(pay.on_c2b_confirmation({'TransID': 'NAN1234567', 'TransAmount': 'NaN', 'BillRefNumber': self.fleet}, False))
        self.assertFalse(pay.validate_c2b({'TransAmount': 'NaN', 'BillRefNumber': self.fleet}))

    def test_over_outstanding_from_a_listed_address_is_left_for_the_manager(self):
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            self.c2b(trans='BIG1234567', amount='99999.00')
        rem, = self.remits()
        self.assertEqual(rem.status, 'claimed')
        self.assertEqual(cash.outstanding(self.driver.bus_id), D('500.00'))

    def test_duplicate_transid_with_other_amount_or_ref_changes_nothing(self):
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            self.c2b(trans='DUP1234567', amount='100.00')
            self.c2b(trans='dup1234567', amount='400.00')
            self.c2b(trans='DUP1234567', amount='100.00', ref='nothing')
        self.assertEqual(self.remits().count(), 1)
        self.assertEqual(cash.outstanding(self.driver.bus_id), D('400.00'))

    def test_lookalike_refs_do_not_hit_a_bus_by_accident(self):
        for ref in (self.fleet + ' ', self.fleet.lower(), self.fleet.replace(self.fleet[0], 'К' if self.fleet[0] == 'K' else 'А', 1),
                    self.fleet + '0', '0' + self.fleet, ''):
            r = self.c2b(trans='LOOK' + ''.join(random.Random(ref).choices('ABCDEF0123456789', k=6)), ref=ref)
            self.assertEqual(r.status_code, 200)
        by_ref = {c.bill_ref: c.status for c in C2BReceipt.objects.all()}
        for ref, status in by_ref.items():
            if fleet_equal(ref, self.fleet):
                continue
            self.assertIn(status, ('unmatched', 'ambiguous'), ref)

    def test_a_bus_called_pf_something_is_not_swallowed_as_an_stk_payment(self):
        """STK_REF matches any 'PF-<digits>' account. A real bus whose fleet number looks like that loses
        its Paybill remittances as soon as a USSD payment with that id exists."""
        bus = self.driver.bus
        bus.bus_number = 'PF-1'
        bus.save()
        self.payment(checkout='ws_CO_1')           # a USSD payment gets some id
        p = UssdPayment.objects.order_by('pk').first()
        bus.bus_number = f'PF-{p.pk}'
        bus.save()
        self.c2b(trans='PFBUS12345', ref=f'PF-{p.pk}', amount='100.00')
        self.assertEqual(C2BReceipt.objects.get().status, 'claimed', 'remittance for a real bus dropped as an STK fare')
        self.assertEqual(self.remits().count(), 1)

    def test_stk_generated_confirmations_are_never_booked_as_remittances(self):
        p = self.payment(checkout='ws_CO_1')
        self.c2b(trans='STKOK12345', ref=f'PF-{p.pk}', amount=str(p.amount))
        self.assertEqual(self.remits().count(), 0)
        self.assertEqual(C2BReceipt.objects.get().status, 'stk')

    def test_spoofed_xff_cannot_get_a_forged_confirmation_auto_confirmed_behind_two_proxies(self):
        """Docs say NUM_PROXIES=2 behind Vercel+Render. A client calling Render directly sends one XFF entry:
        get_ident() takes addrs[-min(2, 1)] = the attacker's own value."""
        rest = {**settings.REST_FRAMEWORK, 'NUM_PROXIES': 2}
        with override_settings(REST_FRAMEWORK=rest, DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            body = {'TransID': 'SPOOF12345', 'TransAmount': '300.00', 'BillRefNumber': self.fleet}
            self.web.post(f'/api/pay/dj/{DJ}/c2b/confirm/', data=__import__('json').dumps(body),
                          content_type='application/json', REMOTE_ADDR=OTHER_IP, HTTP_X_FORWARDED_FOR='196.201.214.5')
        self.assertEqual(cash.outstanding(self.driver.bus_id), D('500.00'), 'money-less confirmation auto-confirmed')

    def test_spoofed_xff_is_ignored_with_zero_proxies_and_one_proxy_overwrites(self):
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            self.web.post(f'/api/pay/dj/{DJ}/c2b/confirm/', data='{"TransID":"SPOOF22222","TransAmount":"300","BillRefNumber":"%s"}' % self.fleet,
                          content_type='application/json', REMOTE_ADDR=OTHER_IP, HTTP_X_FORWARDED_FOR='196.201.214.5')
        self.assertEqual(cash.outstanding(self.driver.bus_id), D('500.00'))

    def test_confirmation_while_daraja_is_switched_off_is_not_thrown_away(self):
        """Safaricom does not retry a confirmation. A 404 while the flag is off loses the record of real money."""
        with override_settings(DARAJA_ENABLED=False):
            r = self.c2b(trans='OFF1234567')
        self.assertEqual(r.status_code, 200)
        self.assertTrue(C2BReceipt.objects.filter(trans_id='OFF1234567').exists())

    def test_ambiguous_across_companies_is_stored_and_never_booked(self):
        from buses.models import Bus
        from companies.models import Company
        other = Company.objects.create(name='Other SACCO', **{k: v for k, v in _company_defaults(self.company).items()})
        Bus.objects.create(company=other, bus_number=self.fleet, capacity=14, registration_number='KZZ999Z')
        self.c2b(trans='AMBI123456')
        self.assertEqual(C2BReceipt.objects.get().status, 'ambiguous')
        self.assertEqual(self.remits().count(), 0)


def fleet_equal(a, b):
    from buses.models import fleet_key
    return fleet_key(a) == fleet_key(b)


def _company_defaults(c):
    return {}


# ------------------------------------------------------------------ secrets

class SecretLeakTests(PayWorld, TestCase):
    SECRETS = ('test-key', 'test-secret', 'test-passkey', DJ, USSD_T, 'TOKEN-ABC')

    def blob(self, caplog_text, *responses):
        return caplog_text + ''.join(getattr(r, 'content', b'').decode() if not isinstance(r, str) else r for r in responses)

    def test_failures_and_dry_run_never_print_credentials(self):
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.DEBUG)
        try:
            cache.set(daraja.TOKEN_KEY, 'TOKEN-ABC', 60)
            for resp in (reply(401, {'errorMessage': 'Invalid Access Token'}), reply(500, {'errorMessage': 'boom'}),
                         reply(200, 'not-a-dict')):
                with mock.patch('fleet.daraja.requests.post', return_value=resp):
                    try:
                        daraja.stk_push('254712345678', D(100), 'PF-1')
                    except daraja.DarajaError as exc:
                        stream.write(str(exc) + repr(exc))
            with mock.patch('fleet.daraja.requests.post', side_effect=__import__('requests').ConnectionError('x TOKEN-ABC test-secret')):
                try:
                    daraja.stk_push('254712345678', D(100), 'PF-1')
                except daraja.DarajaError as exc:
                    stream.write(str(exc) + repr(exc) + repr(exc.__cause__) + repr(exc.__context__ is not None))
            out = StringIO()
            call_command('register_c2b_urls', '--dry-run', stdout=out)
            stream.write(out.getvalue())
            self.payment(checkout='ws_CO_1')
            with mock.patch('fleet.pay.daraja.stk_query', side_effect=RuntimeError('Bearer TOKEN-ABC test-secret')):
                r = self.stk_cb('ws_CO_1')
            stream.write(r.content.decode())
            r = self.cond.get('/api/fleet/shift/')
            stream.write(r.content.decode())
        finally:
            logging.getLogger().removeHandler(handler)
        text = stream.getvalue()
        for s in ('test-key', 'test-passkey', DJ, USSD_T):
            self.assertNotIn(s, text, s)
        self.assertNotIn('Bearer TOKEN-ABC', text.replace('Bearer TOKEN-ABC test-secret', ''))

    def test_wrong_method_with_the_right_token_does_not_echo_the_token_in_the_body(self):
        r = self.web.get(f'/api/pay/dj/{DJ}/stk/')
        self.assertEqual(r.status_code, 404)
        self.assertNotIn(DJ, r.content.decode())


# ------------------------------------------------------------------ settings guards

class GuardBypassTests(TestCase):
    def test_production_with_daraja_on_and_the_default_sandbox_env_is_refused(self):
        """DARAJA_ENV defaults to sandbox; sandbox 'pays' for anyone, so a prod box left on it hands out free seats."""
        from connect.test_settings import PROD_ENV, load_settings
        from .test_pay_settings import DARAJA, USSD
        sandbox = {k: v for k, v in DARAJA.items() if k != 'DARAJA_ENV'}   # the shared fixture now sets production
        proc = load_settings({**PROD_ENV, **sandbox, **USSD})
        self.assertNotEqual(proc.returncode, 0, 'prod started with DARAJA_ENABLED and DARAJA_ENV=sandbox')

    def test_production_refuses_a_callback_token_that_cannot_sit_in_a_url_path(self):
        from connect.test_settings import PROD_ENV, load_settings
        from .test_pay_settings import DARAJA
        proc = load_settings({**PROD_ENV, **{**DARAJA, 'DARAJA_CALLBACK_TOKEN': 'a/b?c#' + 'd' * 40}})
        self.assertNotEqual(proc.returncode, 0, 'token with / ? # silently makes every callback a 404')
