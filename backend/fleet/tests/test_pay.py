"""P4: pay by fleet number. Daraja client, STK callbacks, the USSD menu and Paybill remittances.
All HTTP is mocked: nothing here touches the network."""
import base64
import json
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from unittest import mock

import requests
from django.core.cache import cache
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from buses.models import Bus
from companies.models import Company, PickupStage, Trip
from fleet import cash, daraja, pay
from fleet.models import (C2BReceipt, CashRemittance, RouteStopFare, StageQueueEntry,
                          UssdPayment)

from .test_cash import CashWorld, app_queries, ledger_problems

D = Decimal
DJ, USSD_T = 'dj-token-for-tests-' + 'a' * 20, 'ussd-token-for-tests-' + 'b' * 20
SAFARICOM_IP, OTHER_IP = '196.201.214.5', '203.0.113.9'
PHONE = '+254712345678'
CONFIG = dict(
    DARAJA_ENABLED=True, USSD_ENABLED=True, DARAJA_ENV='sandbox', DARAJA_CONSUMER_KEY='test-key',
    DARAJA_CONSUMER_SECRET='test-secret', DARAJA_SHORTCODE='600111', DARAJA_PASSKEY='test-passkey',
    DARAJA_TRANSACTION_TYPE='CustomerPayBillOnline', DARAJA_PARTY_B='600111',
    DARAJA_CALLBACK_BASE='https://api.example.test', DARAJA_CALLBACK_TOKEN=DJ, DARAJA_CALLBACK_IPS=[],
    USSD_CALLBACK_TOKEN=USSD_T, AT_CALLBACK_IPS=[], USSD_FEE_PER_SEAT=D('30'))


def reply(status=200, body=None):
    r = mock.Mock(status_code=status)
    r.json.return_value = body if body is not None else {}
    return r


class PayWorld(CashWorld):
    def setUp(self):
        self.enterContext(override_settings(**CONFIG))
        cache.clear()
        self.make_cash_world()
        self.web = Client()

    # -- rows
    def payment(self, status='pending', checkout='ws_CO_1', age_min=0, seats=2, trip=None, **extra):
        trip = trip or self.trip
        fare, fee = D(70) * seats, D(30) * seats
        fields = dict(company=self.company, bus=self.driver.bus, trip=trip, from_stage=self.stage, to_stage=self.end,
                      seats=seats, fare=fare, fee=fee, amount=fare + fee, phone='254712345678', status=status,
                      checkout_request_id=checkout if status != 'pending' or checkout else None,
                      created_at=timezone.now() - timedelta(minutes=age_min))
        fields.update(extra)
        if status == 'paid':
            fields.setdefault('paid_at', timezone.now())
        return UssdPayment.objects.create(**fields)

    # -- http
    def post_json(self, url, body, ip=SAFARICOM_IP):
        return self.web.post(url, data=json.dumps(body), content_type='application/json', REMOTE_ADDR=ip)

    def stk_cb(self, checkout='ws_CO_1', code=0, token=DJ, ip=SAFARICOM_IP, receipt='QWE1234ABC'):
        cb = {'MerchantRequestID': 'MR1', 'CheckoutRequestID': checkout, 'ResultCode': code, 'ResultDesc': 'x'}
        if code == 0:
            cb['CallbackMetadata'] = {'Item': [{'Name': 'Amount', 'Value': 200.0},
                                               {'Name': 'MpesaReceiptNumber', 'Value': receipt},
                                               {'Name': 'PhoneNumber', 'Value': 254712345678}]}
        return self.post_json(f'/api/pay/dj/{token}/stk/', {'Body': {'stkCallback': cb}}, ip)

    def c2b(self, trans='ABC1234567', ref=None, amount='300.00', kind='confirm', token=DJ, ip=SAFARICOM_IP, **extra):
        body = {'TransactionType': 'Pay Bill', 'TransID': trans, 'TransTime': '20261130101010', 'TransAmount': amount,
                'BusinessShortCode': '600111', 'BillRefNumber': ref if ref is not None else self.fleet,
                'MSISDN': '2547 ***** 126', 'FirstName': 'Jane', **extra}
        return self.post_json(f'/api/pay/dj/{token}/c2b/{kind}/', body, ip)

    def dial(self, text='', phone=PHONE, session='S1', token=USSD_T, ip=SAFARICOM_IP, expect=200):
        r = self.web.post(f'/api/pay/ussd/{token}/', {'sessionId': session, 'serviceCode': '*384*1#',
                                                      'phoneNumber': phone, 'networkCode': '63902', 'text': text},
                          REMOTE_ADDR=ip)
        self.assertEqual(r.status_code, expect)
        return r.content.decode() if expect == 200 else None


# ------------------------------------------------------------------ Daraja client

@override_settings(**CONFIG)
class DarajaClientTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_timestamp_is_nairobi_time_and_password_is_shortcode_passkey_timestamp(self):
        late_utc = datetime(2026, 11, 29, 21, 30, 15, tzinfo=dt_timezone.utc)   # already the 30th in Nairobi
        ts = daraja.timestamp(late_utc)
        self.assertEqual(ts, '20261130003015')
        self.assertEqual(base64.b64decode(daraja.password(ts)).decode(), '600111test-passkey20261130003015')

    def test_token_is_fetched_once_and_cached(self):
        with mock.patch('fleet.daraja.requests.get', return_value=reply(200, {'access_token': 'T1', 'expires_in': '3599'})) as get, \
                mock.patch('fleet.daraja.requests.post',
                           return_value=reply(200, {'ResponseCode': '0', 'CheckoutRequestID': 'c', 'MerchantRequestID': 'm'})):
            daraja.stk_push('254712345678', D(100), 'PF-1')
            daraja.stk_push('254712345678', D(100), 'PF-2')
        self.assertEqual(get.call_count, 1)
        args, kwargs = get.call_args
        self.assertEqual(args[0], 'https://sandbox.safaricom.co.ke/oauth/v1/generate')
        self.assertEqual(kwargs['params'], {'grant_type': 'client_credentials'})
        self.assertEqual(kwargs['auth'], ('test-key', 'test-secret'))
        self.assertIsNotNone(kwargs['timeout'])

    def test_stk_push_sends_exactly_the_documented_fields(self):
        cache.set(daraja.TOKEN_KEY, 'T1', 60)
        now = datetime(2026, 11, 29, 9, 0, 0, tzinfo=dt_timezone.utc)
        with mock.patch('fleet.daraja.requests.post', return_value=reply(200, {
                'MerchantRequestID': 'MR9', 'CheckoutRequestID': 'ws_CO_9', 'ResponseCode': '0',
                'ResponseDescription': 'ok', 'CustomerMessage': 'ok'})) as post:
            out = daraja.stk_push('254712345678', D('200.00'), 'PF-123456789012345', 'Bus fare to Rongai', now=now)
        self.assertEqual(out, ('MR9', 'ws_CO_9'))
        args, kwargs = post.call_args
        self.assertEqual(args[0], 'https://sandbox.safaricom.co.ke/mpesa/stkpush/v1/processrequest')
        self.assertEqual(kwargs['headers'], {'Authorization': 'Bearer T1'})
        self.assertEqual(kwargs['json'], {
            'BusinessShortCode': '600111', 'Password': daraja.password('20261129120000'),
            'Timestamp': '20261129120000', 'TransactionType': 'CustomerPayBillOnline', 'Amount': 200,
            'PartyA': '254712345678', 'PartyB': '600111', 'PhoneNumber': '254712345678',
            'CallBackURL': f'https://api.example.test/api/pay/dj/{DJ}/stk/',
            'AccountReference': 'PF-123456789', 'TransactionDesc': 'Bus fare to R'})
        self.assertIsInstance(kwargs['json']['Amount'], int)
        self.assertIsNotNone(kwargs['timeout'])

    def test_till_payments_use_buy_goods_and_the_till_as_party_b(self):
        cache.set(daraja.TOKEN_KEY, 'T1', 60)
        with override_settings(DARAJA_TRANSACTION_TYPE='CustomerBuyGoodsOnline', DARAJA_PARTY_B='555000'), \
                mock.patch('fleet.daraja.requests.post', return_value=reply(200, {
                    'ResponseCode': '0', 'CheckoutRequestID': 'c', 'MerchantRequestID': 'm'})) as post:
            daraja.stk_push('254712345678', D(50), 'PF-1')
        body = post.call_args.kwargs['json']
        self.assertEqual((body['TransactionType'], body['PartyB'], body['BusinessShortCode']),
                         ('CustomerBuyGoodsOnline', '555000', '600111'))

    def test_a_fractional_amount_is_refused_before_anything_is_sent(self):
        with mock.patch('fleet.daraja.requests.post') as post:
            with self.assertRaises(daraja.DarajaError):
                daraja.stk_push('254712345678', D('99.50'), 'PF-1')
        post.assert_not_called()

    def test_an_expired_token_is_replaced_once_and_the_call_retried(self):
        cache.set(daraja.TOKEN_KEY, 'OLD', 60)
        ok = {'ResponseCode': '0', 'CheckoutRequestID': 'c', 'MerchantRequestID': 'm'}
        with mock.patch('fleet.daraja.requests.get', return_value=reply(200, {'access_token': 'NEW'})), \
                mock.patch('fleet.daraja.requests.post', side_effect=[reply(401, {'errorMessage': 'bad token'}), reply(200, ok)]) as post:
            daraja.stk_push('254712345678', D(10), 'PF-1')
        self.assertEqual([c.kwargs['headers']['Authorization'] for c in post.call_args_list], ['Bearer OLD', 'Bearer NEW'])

    def test_refusals_and_network_failures_raise_daraja_error(self):
        cache.set(daraja.TOKEN_KEY, 'T1', 60)
        for result in (reply(400, {'errorMessage': 'Bad Request'}), reply(200, {'ResponseCode': '1'}),
                       reply(200, {'ResponseCode': '0'}), requests.Timeout('slow'), requests.ConnectionError()):
            kw = {'side_effect': result} if isinstance(result, Exception) else {'return_value': result}
            with mock.patch('fleet.daraja.requests.post', **kw):
                with self.assertRaises(daraja.DarajaError):
                    daraja.stk_push('254712345678', D(10), 'PF-1')
        with mock.patch('fleet.daraja.requests.get', return_value=reply(401, {})):
            cache.delete(daraja.TOKEN_KEY)
            with self.assertRaises(daraja.DarajaError):
                daraja.token()

    def test_failures_never_log_a_credential(self):
        cache.delete(daraja.TOKEN_KEY)
        with self.assertLogs('fleet.daraja', level='WARNING') as logs, \
                mock.patch('fleet.daraja.requests.get', return_value=reply(401, {'errorMessage': 'no'})):
            with self.assertRaises(daraja.DarajaError):
                daraja.token()
        text = '\n'.join(logs.output)
        for secret in ('test-key', 'test-secret', 'test-passkey', DJ):
            self.assertNotIn(secret, text)

    def test_query_returns_the_code_and_none_while_safaricom_is_still_working(self):
        cache.set(daraja.TOKEN_KEY, 'T1', 60)
        with mock.patch('fleet.daraja.requests.post', return_value=reply(200, {'ResponseCode': '0', 'ResultCode': '0', 'ResultDesc': 'done'})) as post:
            self.assertEqual(daraja.stk_query('ws_CO_1'), (0, 'done'))
        body = post.call_args.kwargs['json']
        self.assertEqual(set(body), {'BusinessShortCode', 'Password', 'Timestamp', 'CheckoutRequestID'})
        self.assertEqual(post.call_args.args[0], 'https://sandbox.safaricom.co.ke/mpesa/stkpushquery/v1/query')
        with mock.patch('fleet.daraja.requests.post', return_value=reply(500, {'errorCode': '500.001.1001', 'errorMessage': 'being processed'})):
            self.assertEqual(daraja.stk_query('ws_CO_1'), (None, ''))
        with mock.patch('fleet.daraja.requests.post', return_value=reply(200, {'ResultCode': '1032', 'ResultDesc': 'cancelled'})):
            self.assertEqual(daraja.stk_query('ws_CO_1'), (1032, 'cancelled'))

    def test_register_c2b_body(self):
        cache.set(daraja.TOKEN_KEY, 'T1', 60)
        with mock.patch('fleet.daraja.requests.post', return_value=reply(200, {'ResponseCode': '0'})) as post:
            daraja.register_c2b()
        self.assertEqual(post.call_args.args[0], 'https://sandbox.safaricom.co.ke/mpesa/c2b/v2/registerurl')
        self.assertEqual(post.call_args.kwargs['json'], {
            'ShortCode': '600111', 'ResponseType': 'Completed',
            'ConfirmationURL': f'https://api.example.test/api/pay/dj/{DJ}/c2b/confirm/',
            'ValidationURL': f'https://api.example.test/api/pay/dj/{DJ}/c2b/validate/'})

    def test_production_uses_the_live_host(self):
        with override_settings(DARAJA_ENV='production'):
            self.assertEqual(daraja._url('/x'), 'https://api.safaricom.co.ke/x')

    def test_register_command_dry_run_prints_without_calling_or_leaking_the_token(self):
        from io import StringIO
        out = StringIO()
        with mock.patch('fleet.daraja.requests.post') as post, mock.patch('fleet.daraja.requests.get') as get:
            call_command('register_c2b_urls', '--dry-run', stdout=out)
        post.assert_not_called()
        get.assert_not_called()
        self.assertIn('/c2b/confirm/', out.getvalue())
        self.assertNotIn(DJ, out.getvalue())


# ------------------------------------------------------------------ STK callbacks

class StkCallbackTests(PayWorld, TestCase):
    URL = f'/api/pay/dj/{DJ}/stk/'

    def test_success_is_credited_only_after_the_query_says_zero(self):
        p = self.payment()
        with mock.patch('fleet.daraja.stk_query', return_value=(0, 'done')) as query:
            r = self.stk_cb()
        self.assertEqual((r.status_code, r.json()), (200, {'ResultCode': 0, 'ResultDesc': 'Accepted'}))
        query.assert_called_once_with('ws_CO_1')
        p.refresh_from_db()
        self.assertEqual((p.status, p.receipt, p.result_code), ('paid', 'QWE1234ABC', 0))
        self.assertIsNotNone(p.paid_at)

    def test_a_success_callback_the_query_does_not_confirm_credits_nothing(self):
        p = self.payment()
        for answer in ((None, ''), (2001, 'wrong pin')):
            with mock.patch('fleet.daraja.stk_query', return_value=answer):
                self.assertEqual(self.stk_cb().status_code, 200)
            p.refresh_from_db()
            self.assertNotEqual(p.status, 'paid')
            p.status, p.result_code = 'pending', None
            p.save()
        with mock.patch('fleet.daraja.stk_query', side_effect=daraja.DarajaError('down')):
            self.assertEqual(self.stk_cb().status_code, 200)
        p.refresh_from_db()
        self.assertEqual(p.status, 'pending')   # left for the cron backstop

    def test_cancelled_by_the_customer_1032_is_failed(self):
        p = self.payment()
        with mock.patch('fleet.daraja.stk_query', return_value=(1032, 'cancelled')):
            self.assertEqual(self.stk_cb(code=1032).status_code, 200)
        p.refresh_from_db()
        self.assertEqual((p.status, p.result_code, p.receipt), ('failed', 1032, ''))

    def test_a_failure_callback_cannot_fail_a_payment_that_really_succeeded(self):
        p = self.payment()
        with mock.patch('fleet.daraja.stk_query', return_value=(0, 'done')):
            self.stk_cb(code=1032)
        p.refresh_from_db()
        self.assertEqual((p.status, p.receipt), ('paid', ''))

    def test_replay_does_nothing_and_never_queries_again(self):
        p = self.payment()
        with mock.patch('fleet.daraja.stk_query', return_value=(0, 'done')) as query:
            self.stk_cb()
            first = UssdPayment.objects.get(pk=p.pk)
            self.stk_cb(code=1032)
            self.stk_cb()
        self.assertEqual(query.call_count, 1)
        p.refresh_from_db()
        self.assertEqual((p.status, p.paid_at, p.receipt), ('paid', first.paid_at, 'QWE1234ABC'))

    def test_unknown_checkout_id_is_accepted_and_ignored(self):
        self.payment()
        with mock.patch('fleet.daraja.stk_query') as query:
            r = self.stk_cb(checkout='ws_CO_nope')
        self.assertEqual(r.status_code, 200)
        query.assert_not_called()
        self.assertEqual(UssdPayment.objects.filter(status='paid').count(), 0)

    def test_garbage_and_internal_failures_still_answer_200(self):
        self.payment()
        for raw in (b'', b'not json', b'[1,2]', b'{"Body": 5}', b'{"Body": {"stkCallback": {"CheckoutRequestID": 7}}}'):
            r = self.web.post(self.URL, data=raw, content_type='application/json', REMOTE_ADDR=SAFARICOM_IP)
            self.assertEqual((r.status_code, r.json()['ResultCode']), (200, 0), raw)
        with mock.patch('fleet.pay.settle', side_effect=RuntimeError('db down')), self.assertLogs('fleet.pay_views', 'ERROR'):
            self.assertEqual(self.stk_cb().status_code, 200)

    def test_wrong_token_and_wrong_method_are_404(self):
        p = self.payment()
        with mock.patch('fleet.daraja.stk_query', return_value=(0, 'done')) as query:
            self.assertEqual(self.stk_cb(token='x' * 40).status_code, 404)
            self.assertEqual(self.stk_cb(token='').status_code, 404)
            self.assertEqual(self.web.get(self.URL, REMOTE_ADDR=SAFARICOM_IP).status_code, 404)
        query.assert_not_called()
        p.refresh_from_db()
        self.assertEqual(p.status, 'pending')

    def test_an_address_outside_the_allowlist_is_404_and_inside_is_served(self):
        p = self.payment()
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']), \
                mock.patch('fleet.daraja.stk_query', return_value=(0, 'done')) as query:
            self.assertEqual(self.stk_cb(ip=OTHER_IP).status_code, 404)
            query.assert_not_called()
            self.assertEqual(self.stk_cb(ip=SAFARICOM_IP).status_code, 200)
        p.refresh_from_db()
        self.assertEqual(p.status, 'paid')

    def test_a_forged_forwarded_for_header_does_not_pass_the_allowlist(self):
        self.payment()
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            r = self.web.post(self.URL, data=json.dumps({}), content_type='application/json',
                              REMOTE_ADDR=OTHER_IP, HTTP_X_FORWARDED_FOR=SAFARICOM_IP)
        self.assertEqual(r.status_code, 404)   # NUM_PROXIES=0 in tests: the header is not believed

    def test_the_receipt_of_a_callback_is_ignored_if_another_payment_has_it(self):
        self.payment(status='paid', checkout='ws_CO_0', receipt='QWE1234ABC')
        p = self.payment(checkout='ws_CO_1')
        with mock.patch('fleet.daraja.stk_query', return_value=(0, 'done')):
            self.stk_cb()
        p.refresh_from_db()
        self.assertEqual((p.status, p.receipt), ('paid', ''))

    def test_a_malformed_receipt_is_not_stored(self):
        p = self.payment()
        with mock.patch('fleet.daraja.stk_query', return_value=(0, 'done')):
            self.stk_cb(receipt='bad receipt!')
        p.refresh_from_db()
        self.assertEqual((p.status, p.receipt), ('paid', ''))


class SweepTests(PayWorld, TestCase):
    def test_pushes_older_than_two_minutes_are_queried_and_credited(self):
        old, young = self.payment(age_min=3, checkout='a'), self.payment(age_min=1, checkout='b')
        with mock.patch('fleet.daraja.stk_query', return_value=(0, 'done')) as query:
            self.assertEqual(pay.sweep(), (1, 0))
        query.assert_called_once_with('a')
        self.assertEqual((UssdPayment.objects.get(pk=old.pk).status, UssdPayment.objects.get(pk=young.pk).status),
                         ('paid', 'pending'))

    def test_a_push_with_no_answer_is_kept_for_an_hour_then_expires(self):
        p = self.payment(age_min=11)
        with mock.patch('fleet.daraja.stk_query', return_value=(None, '')):
            self.assertEqual(pay.sweep(), (1, 0))
        self.assertEqual(UssdPayment.objects.get(pk=p.pk).status, 'pending')
        UssdPayment.objects.filter(pk=p.pk).update(created_at=timezone.now() - timedelta(minutes=61))
        with mock.patch('fleet.daraja.stk_query', return_value=(None, '')):
            self.assertEqual(pay.sweep(), (1, 1))
        self.assertEqual(UssdPayment.objects.get(pk=p.pk).status, 'expired')

    def test_a_push_that_was_never_sent_expires_after_ten_minutes(self):
        p = self.payment(age_min=11, checkout=None)
        pay.sweep()
        self.assertEqual(UssdPayment.objects.get(pk=p.pk).status, 'expired')

    def test_a_push_waiting_between_two_and_ten_minutes_stays_pending(self):
        p = self.payment(age_min=6)
        with mock.patch('fleet.daraja.stk_query', return_value=(None, '')):
            pay.sweep()
        self.assertEqual(UssdPayment.objects.get(pk=p.pk).status, 'pending')

    def test_a_confirmed_payment_is_credited_even_when_it_is_past_the_expiry(self):
        p = self.payment(age_min=30)
        with mock.patch('fleet.daraja.stk_query', return_value=(0, 'done')):
            pay.sweep()
        self.assertEqual(UssdPayment.objects.get(pk=p.pk).status, 'paid')

    def test_safaricom_down_does_not_expire_a_payment_until_an_hour(self):
        p, q = self.payment(age_min=15, checkout='a'), self.payment(age_min=90, checkout='b')
        with mock.patch('fleet.daraja.stk_query', side_effect=daraja.DarajaError('down')):
            pay.sweep()
        self.assertEqual((UssdPayment.objects.get(pk=p.pk).status, UssdPayment.objects.get(pk=q.pk).status),
                         ('pending', 'expired'))

    def test_a_push_that_never_got_a_checkout_id_expires_without_a_query(self):
        p = self.payment(age_min=11, checkout=None)
        with mock.patch('fleet.daraja.stk_query') as query:
            self.assertEqual(pay.sweep(), (0, 1))
        query.assert_not_called()
        self.assertEqual(UssdPayment.objects.get(pk=p.pk).status, 'expired')

    def test_paid_failed_and_expired_rows_are_never_touched(self):
        rows = [self.payment(status=s, checkout=f'c{s}', age_min=60) for s in ('paid', 'failed', 'expired')]
        with mock.patch('fleet.daraja.stk_query') as query:
            self.assertEqual(pay.sweep(), (0, 0))
        query.assert_not_called()
        self.assertEqual([UssdPayment.objects.get(pk=r.pk).status for r in rows], ['paid', 'failed', 'expired'])

    def test_command_runs_only_when_both_flags_are_on(self):
        from io import StringIO
        self.payment(age_min=61)
        for flags in (dict(DARAJA_ENABLED=False), dict(USSD_ENABLED=False)):
            with override_settings(**flags), mock.patch('fleet.daraja.stk_query') as query:
                out = StringIO()
                call_command('settle_ussd_payments', stdout=out)
            query.assert_not_called()
            self.assertIn('off', out.getvalue())
        with mock.patch('fleet.daraja.stk_query', return_value=(None, '')):
            out = StringIO()
            call_command('settle_ussd_payments', stdout=out)
        self.assertIn('expired 1', out.getvalue())


# ------------------------------------------------------------------ the USSD menu

class UssdMenuTests(PayWorld, TestCase):
    def setUp(self):
        super().setUp()
        self.bus_no = self.driver.bus.bus_number     # KB001

    def screens(self, *texts, **kw):
        return [self.dial(t, **kw) for t in texts]

    def test_the_whole_session_screen_by_screen(self):
        got = self.screens('', '1', f'1*{self.bus_no}', f'1*{self.bus_no}*2', f'1*{self.bus_no}*2*2')
        self.assertEqual(got[0], 'CON Pay your fare\nChoose company:\n1. Alpha SACCO')
        self.assertEqual(got[1], 'CON Fleet number of the bus\n(e.g. KBE465S):')
        self.assertEqual(got[2], f'CON {self.bus_no} from Kencom\nTo:\n1. Mid KES 40\n2. End KES 70')
        self.assertEqual(got[3], 'CON How many seats? (1-9)')
        self.assertEqual(got[4], f'CON {self.bus_no} to End\n2 seats KES 140\nConnect fee KES 60\nTotal KES 200\n1. Pay  2. Cancel')

    def test_paying_pushes_the_exact_amount_to_the_dialling_phone(self):
        with mock.patch('fleet.daraja.stk_push', return_value=('MR1', 'ws_CO_77')) as push:
            out = self.dial(f'1*{self.bus_no}*2*2*1')
        self.assertEqual(out, 'END Check your phone and enter your M-Pesa PIN to pay KES 200.')
        row = UssdPayment.objects.get()
        push.assert_called_once_with('254712345678', D(200), f'PF-{row.pk}')
        self.assertEqual((row.status, row.checkout_request_id, row.merchant_request_id, row.session_id),
                         ('pending', 'ws_CO_77', 'MR1', 'S1'))
        self.assertEqual((row.company, row.bus, row.trip, row.from_stage, row.to_stage, row.seats),
                         (self.company, self.driver.bus, self.trip, self.stage, self.end, 2))
        self.assertEqual((row.fare, row.fee, row.amount), (D(140), D(60), D(200)))

    def test_it_never_asks_for_an_amount_and_every_screen_fits(self):
        paths = ['', '1', f'1*{self.bus_no}', f'1*{self.bus_no}*1', f'1*{self.bus_no}*1*9', f'1*{self.bus_no}*1*9*1',
                 f'1*{self.bus_no}*1*9*2', '7', '1*ZZ9', f'1*{self.bus_no}*8', f'1*{self.bus_no}*1*0', f'1*{self.bus_no}*1*x',
                 f'1*{self.bus_no}*1*2*3', f'1*{self.bus_no}*0*1*2', '1*' + 'A' * 200, '1*<script>', '*', '0*0*0']
        with mock.patch('fleet.daraja.stk_push', return_value=('MR', 'ws')):
            for path in paths:
                out = self.dial(path, session=f's{path[:30]}')
                self.assertTrue(out.startswith(('CON ', 'END ')), (path, out))
                self.assertLessEqual(len(out), 160, (path, out))
                self.assertNotIn('amount', out.lower(), (path, out))
                self.assertNotIn('enter amount', out.lower())
                if out.startswith('CON '):
                    self.assertFalse(any(w in out.lower() for w in ('amount', 'how much', 'enter kes')), out)

    def test_every_error_ends_the_session(self):
        cases = {
            '9': 'Invalid choice.', 'x': 'Invalid choice.', '0': 'Invalid choice.', '1*ZZ9': 'No bus ZZ9 at Alpha SACCO.',
            '1*<b>': 'No bus <b> at', f'1*{self.bus_no}*9': 'Invalid choice.', f'1*{self.bus_no}*1*0': 'Seats must be 1 to 9.',
            f'1*{self.bus_no}*1*10': 'Seats must be 1 to 9.', f'1*{self.bus_no}*1*two': 'Seats must be 1 to 9.',
            f'1*{self.bus_no}*1*-1': 'Seats must be 1 to 9.', f'1*{self.bus_no}*1*1*3': 'Invalid choice.',
            f'1*{self.bus_no}*1*1*2': 'Cancelled.', f'1*{self.bus_no}*1*1*1*1': 'Invalid choice.',
        }
        for text, expect in cases.items():
            out = self.dial(text, session=f'e{text}')
            self.assertTrue(out.startswith('END '), (text, out))
            self.assertIn(expect, out, text)
        self.assertEqual(UssdPayment.objects.count(), 0)

    def test_fleet_numbers_match_the_way_conductors_write_them(self):
        for typed in (self.bus_no.lower(), f' {self.bus_no[:2]}-{self.bus_no[2:]} '):
            out = self.dial(f'1*{typed}')
            self.assertIn(f'{self.bus_no} from Kencom', out, typed)

    def test_a_bus_of_another_company_is_not_found_under_this_company(self):
        other = Company.objects.create(name='Beta', areas_served='Nairobi')
        rival = self.bus(other)
        out = self.dial(f'1*{rival.bus.bus_number}')
        self.assertTrue(out.startswith('END No bus'), out)

    def test_a_bus_with_no_trip_running_says_so(self):
        for status in ('scheduled', 'completed', 'cancelled'):
            Trip.objects.filter(pk=self.trip.pk).update(status=status)
            self.assertEqual(self.dial(f'1*{self.bus_no}'), f'END Bus {self.bus_no} has no trip running now.', status)
        Trip.objects.filter(pk=self.trip.pk).update(status='boarding', departure_at=self.noon(days=-1))
        self.assertEqual(self.dial(f'1*{self.bus_no}'), f'END Bus {self.bus_no} has no trip running now.')

    def test_a_departed_trip_of_today_sells_stops_after_the_main_stage(self):
        Trip.objects.filter(pk=self.trip.pk).update(status='departed')
        self.assertIn('1. Mid KES 40', self.dial(f'1*{self.bus_no}'))

    def test_a_bus_waiting_in_the_line_sells_its_scheduled_trip(self):
        Trip.objects.filter(pk=self.trip.pk).update(status='scheduled', departure_at=timezone.now() + timedelta(minutes=30))
        self.assertTrue(self.dial(f'1*{self.bus_no}').startswith('END '))
        StageQueueEntry.objects.create(stage=self.stage, bus=self.driver.bus, driver=self.driver, state='present', seq=1)
        self.assertIn('Mid KES 40', self.dial(f'1*{self.bus_no}'))

    def test_a_stop_without_a_stop_fare_costs_the_route_price(self):
        RouteStopFare.objects.filter(to_stage=self.end).delete()
        self.assertIn('2. End KES 100', self.dial(f'1*{self.bus_no}'))

    def test_a_fare_with_cents_is_rounded_up_to_a_whole_shilling(self):
        RouteStopFare.objects.filter(to_stage=self.mid).update(fare=D('40.20'))
        with override_settings(USSD_FEE_PER_SEAT=D('29.50')):
            out = self.dial(f'1*{self.bus_no}*1*1')
        self.assertIn('1 seat KES 41', out)
        self.assertIn('Connect fee KES 30', out)
        self.assertIn('Total KES 71', out)

    def test_the_fee_is_on_top_per_seat_and_comes_from_the_setting(self):
        with override_settings(USSD_FEE_PER_SEAT=D('50')):
            out = self.dial(f'1*{self.bus_no}*1*3')
        self.assertIn('3 seats KES 120', out)
        self.assertIn('Connect fee KES 150', out)
        self.assertIn('Total KES 270', out)

    def test_more_seats_than_are_left_is_refused_with_the_number_left(self):
        self.book(self.trip, 12, 'digital', board=False)
        self.assertEqual(self.dial(f'1*{self.bus_no}*1*3'), f'END Only 2 seats are left on {self.bus_no}.')
        self.assertIn('2 seats', self.dial(f'1*{self.bus_no}*1*2'))

    def test_pending_and_paid_ussd_seats_are_held_but_failed_ones_are_not(self):
        self.payment(status='paid', checkout='a', seats=6)
        self.payment(status='pending', checkout='b', seats=6)
        self.payment(status='failed', checkout='c', seats=6)
        self.assertEqual(self.dial(f'1*{self.bus_no}*1*3'), f'END Only 2 seats are left on {self.bus_no}.')

    def test_the_same_session_never_pushes_twice(self):
        with mock.patch('fleet.daraja.stk_push', return_value=('MR1', 'ws_1')) as push:
            first = self.dial(f'1*{self.bus_no}*2*1*1', session='SAME')
            again = self.dial(f'1*{self.bus_no}*2*1*1', session='SAME')
        self.assertEqual(first, again)
        self.assertEqual((push.call_count, UssdPayment.objects.count()), (1, 1))

    def test_a_phone_with_a_prompt_already_waiting_cannot_start_another(self):
        with mock.patch('fleet.daraja.stk_push', return_value=('MR1', 'ws_1')) as push:
            self.dial(f'1*{self.bus_no}*2*1*1', session='A')
            out = self.dial(f'1*{self.bus_no}*2*1*1', session='B')
        self.assertEqual(out, 'END You have a payment waiting. Check your phone and enter your PIN.')
        self.assertEqual(push.call_count, 1)

    def test_a_phone_mid_payment_on_another_bus_cannot_start_a_second_one(self):
        # Another session of this phone holds the per-phone lock (any trip): no second push.
        with mock.patch('fleet.daraja.stk_push', return_value=('MR1', 'ws_1')) as push:
            with mock.patch('fleet.pay.cache.add', return_value=False):
                out = self.dial(f'1*{self.bus_no}*2*1*1', session='OTHER')
        self.assertEqual(out, 'END You have a payment waiting. Check your phone and enter your PIN.')
        self.assertEqual((push.call_count, UssdPayment.objects.count()), (0, 0))

    def test_when_the_push_is_refused_the_session_ends_and_the_row_is_failed(self):
        with mock.patch('fleet.daraja.stk_push', side_effect=daraja.DarajaError('no')):
            out = self.dial(f'1*{self.bus_no}*2*1*1')
        self.assertEqual(out, 'END Could not start the payment. Try again later.')
        self.assertEqual(UssdPayment.objects.get().status, 'failed')

    def test_a_number_that_is_not_safaricom_is_refused(self):
        for phone in ('', '+254200000000', '+255712345678', '0712345678', 'abc', '+2547123456789'):
            out = self.dial('', phone=phone)
            self.assertEqual(out, 'END Pay by M-Pesa works on Safaricom numbers only.', phone)
        self.assertTrue(self.dial('', phone='+254112345678').startswith('CON '))

    def test_a_menu_error_is_an_end_not_a_500(self):
        with mock.patch('fleet.pay.current_trip', side_effect=RuntimeError('boom')), self.assertLogs('fleet.ussd', 'ERROR'):
            self.assertEqual(self.dial(f'1*{self.bus_no}'), 'END Something went wrong. Try again later.')

    def test_a_long_list_continues_after_more_and_every_stop_is_reachable(self):
        stages = [PickupStage.objects.create(route=self.route, name=f'Stop number {n:02d}', order=10 + n,
                                             latitude=D('-1.40'), longitude=D('36.90')) for n in range(14)]
        first = self.dial(f'1*{self.bus_no}')
        self.assertTrue(first.endswith('0. More'), first)
        reached = set()
        for pages in range(6):
            screen = self.dial(f'1*{self.bus_no}' + '*0' * pages)
            self.assertLessEqual(len(screen), 160, screen)
            for line in screen.splitlines():
                if line[:1].isdigit() and line[:2] != '0.':
                    reached.add(line.split('. ', 1)[1].rsplit(' KES', 1)[0])
            if not screen.endswith('0. More'):
                break
        self.assertTrue({s.name for s in stages} | {'Mid', 'End'} <= reached | {'Mid', 'End'}, reached)
        self.assertTrue({s.name[:16] for s in stages} <= {r for r in reached} | {r for r in reached}, reached)
        # Choosing the 1st item of page 2 means the stop after the last item of page 1.
        p1 = self.dial(f'1*{self.bus_no}')
        n1 = len([l for l in p1.splitlines() if l[:1].isdigit() and not l.startswith('0.')])
        out = self.dial(f'1*{self.bus_no}*0*1*1')
        names = ['Mid', 'End'] + [s.name for s in stages]
        self.assertIn(f'to {names[n1][:16]}', out)

    def test_company_list_pages_too(self):
        for n in range(12):
            c = Company.objects.create(name=f'Sacco number {n:02d} of Nairobi', areas_served='x')
            Bus.objects.create(company=c, bus_number=f'Z{n}', capacity=14)
        out = self.dial('')
        self.assertTrue(out.endswith('0. More'), out)
        self.assertLessEqual(len(out), 160)
        self.assertTrue(self.dial('0').startswith('CON '))

    def test_companies_without_an_active_bus_are_not_offered(self):
        Company.objects.create(name='Empty SACCO', areas_served='x')
        gone = Company.objects.create(name='Retired SACCO', areas_served='x')
        Bus.objects.create(company=gone, bus_number='R1', capacity=14, is_active=False)
        self.assertEqual(self.dial(''), 'CON Pay your fare\nChoose company:\n1. Alpha SACCO')

    def test_no_company_at_all_ends_politely(self):
        Bus.objects.update(is_active=False)
        self.assertTrue(self.dial('').startswith('END '))


class UssdEndpointTests(PayWorld, TestCase):
    def test_reply_is_plain_text(self):
        r = self.web.post(f'/api/pay/ussd/{USSD_T}/', {'sessionId': 'x', 'phoneNumber': PHONE, 'text': ''})
        self.assertEqual((r.status_code, r['Content-Type']), (200, 'text/plain'))

    def test_missing_fields_end_the_session_instead_of_failing(self):
        r = self.web.post(f'/api/pay/ussd/{USSD_T}/', {})
        self.assertTrue(r.content.decode().startswith('END '))

    def test_wrong_token_wrong_method_and_foreign_address_are_404(self):
        self.dial(token='z' * 40, expect=404)
        self.assertEqual(self.web.get(f'/api/pay/ussd/{USSD_T}/').status_code, 404)
        with override_settings(AT_CALLBACK_IPS=['196.201.214.0/24']):
            self.dial(ip=OTHER_IP, expect=404)
            self.assertTrue(self.dial(ip=SAFARICOM_IP).startswith('CON '))

    def test_the_stk_url_does_not_serve_the_ussd_token_or_the_other_way_round(self):
        self.assertEqual(self.post_json(f'/api/pay/dj/{USSD_T}/stk/', {}).status_code, 404)
        self.assertEqual(self.web.post(f'/api/pay/ussd/{DJ}/', {}).status_code, 404)


# ------------------------------------------------------------------ cash accounting and the desk

class UssdCashTests(PayWorld, TestCase):
    def test_confirmed_ussd_seats_count_as_paid_in_app(self):
        self.count(seats=10)
        self.payment(status='paid', checkout='a', seats=2)
        t = self.desk()['totals']
        self.assertEqual((t['seats_counted'], t['seats_paid_app'], t['seats_cash']), (10, 2, 8))
        self.assertEqual(D(t['expected_cash']), D('800.00'))      # 8 cash seats at the counted fare of 100
        self.assertEqual(ledger_problems(self.driver.bus, timezone.localdate()), [])

    def test_pending_failed_and_expired_seats_change_nothing(self):
        self.count(seats=10)
        before = self.desk()['totals']
        for s in ('pending', 'failed', 'expired'):
            self.payment(status=s, checkout=f'c{s}', seats=2)
        self.assertEqual(self.desk()['totals'], before)

    def test_the_desk_lists_the_ussd_seats_of_each_trip(self):
        self.count(seats=10)
        self.payment(status='paid', checkout='a', seats=2, receipt='QWE1234ABC')
        other = self.make_trip(hours=3)
        self.payment(status='paid', checkout='b', seats=1, trip=other)
        rows = {r['trip_id']: r for r in self.desk()['trips']}
        row = rows[self.trip.pk]
        self.assertEqual((row['seats_paid_ussd'], row['seats_paid_app']), (2, 2))
        self.assertEqual(len(row['ussd_payments']), 1)
        p = row['ussd_payments'][0]
        self.assertEqual((p['seats'], p['from'], p['to'], p['fare'], p['fee'], p['amount'], p['receipt'], p['phone_end']),
                         (2, 'Kencom', 'End', '140.00', '60.00', '200.00', 'QWE1234ABC', '678'))
        self.assertNotIn('254712345678', json.dumps(self.desk()))
        self.assertEqual(rows[other.pk]['seats_paid_ussd'], 1)

    def test_a_trip_with_no_ussd_payments_shows_zero_and_the_old_numbers(self):
        self.book(self.trip, 3, 'digital')
        self.count(seats=5)
        row = self.desk()['trips'][0]
        self.assertEqual((row['seats_paid_ussd'], row['ussd_payments'], row['seats_paid_app']), (0, [], 3))

    def test_the_cash_a_conductor_owes_drops_by_the_ussd_seats_even_before_declaring(self):
        self.count(seats=10)
        owed = cash.outstanding(self.driver.bus_id)
        self.payment(status='paid', checkout='a', seats=4)
        self.assertEqual(cash.outstanding(self.driver.bus_id), owed - D(400))

    def test_ussd_seats_beyond_the_count_are_flagged_not_hidden(self):
        self.count(seats=1)
        self.payment(status='paid', checkout='a', seats=3)
        row = self.desk()['trips'][0]
        self.assertTrue(row['paid_exceeds_count'])
        self.assertEqual(row['seats_cash'], 0)

    def test_the_desk_of_another_company_never_shows_these_payments(self):
        self.count(seats=5)
        self.payment(status='paid', checkout='a')
        other = Company.objects.create(name='Beta', areas_served='Nairobi')
        rival = self.bus(other)
        mgr = self.staff('company_manager', company=other)
        body = self.desk(fleet=rival.bus.bus_number, user=mgr)
        self.assertEqual(body['trips'], [])
        self.desk(fleet=self.fleet, user=mgr, expect=404)

    def test_desk_stays_flat_in_queries_with_ussd_payments(self):
        self.count(seats=10)
        self.payment(status='paid', checkout='a')
        with CaptureQueriesContext(connection) as small:
            self.desk()
        for h in range(4, 12):
            t = self.make_trip(hours=h, status='completed')
            self.count(t, seats=4)
            self.payment(status='paid', checkout=f'x{h}', trip=t)
        with CaptureQueriesContext(connection) as big:
            self.desk()
        self.assertEqual(len(app_queries(big)), len(app_queries(small)))
        self.assertLessEqual(len(app_queries(big)), 11)

    def test_the_conductor_screen_shows_paybill_only_when_it_is_set_up(self):
        self.assertEqual(self.cond.get('/api/fleet/shift/').json()['paybill'], {'paybill': '600111', 'account': self.fleet})
        for flags in (dict(DARAJA_ENABLED=False), dict(DARAJA_TRANSACTION_TYPE='CustomerBuyGoodsOnline'),
                      dict(DARAJA_SHORTCODE='')):
            with override_settings(**flags):
                self.assertIsNone(self.cond.get('/api/fleet/shift/').json()['paybill'], flags)
        body = json.dumps(self.cond.get('/api/fleet/shift/').json())
        for secret in ('test-key', 'test-secret', 'test-passkey', DJ, USSD_T):
            self.assertNotIn(secret, body)

    def test_database_rules_on_the_payment_row(self):
        self.payment(status='paid', checkout='a', receipt='QWE1234ABC')
        for fields in (dict(receipt='QWE1234ABC', checkout='b'), dict(checkout='a'), dict(seats=10, checkout='c'),
                       dict(amount=D(5), checkout='d')):
            with self.assertRaises(IntegrityError), transaction.atomic():
                self.payment(status='paid', **fields)
        self.payment(status='paid', checkout='e')          # no receipt yet is fine, twice
        self.payment(status='paid', checkout='f')


# ------------------------------------------------------------------ Paybill (C2B)

class PaybillTests(PayWorld, TestCase):
    def setUp(self):
        super().setUp()
        self.count(seats=5)            # 5 seats at 100 owed once declared
        self.declare('500.00')

    def remittances(self):
        return list(CashRemittance.objects.filter(bus=self.driver.bus))

    def owed(self):
        return cash.outstanding(self.driver.bus_id)

    def test_a_payment_from_a_safaricom_address_within_what_is_owed_is_confirmed_by_itself(self):
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            r = self.c2b(amount='300.00')
        self.assertEqual((r.status_code, r.json()), (200, {'ResultCode': 0, 'ResultDesc': 'Accepted'}))
        rem, = self.remittances()
        self.assertEqual((rem.status, rem.mpesa_ref, rem.amount, rem.driver, rem.decided_by),
                         ('confirmed', 'ABC1234567', D('300.00'), None, None))
        self.assertIsNotNone(rem.decided_at)
        self.assertEqual(self.owed(), D('200.00'))
        rec = C2BReceipt.objects.get()
        self.assertEqual((rec.status, rec.bus, rec.remittance, rec.amount, rec.bill_ref),
                         ('confirmed', self.driver.bus, rem, D('300.00'), self.fleet))
        self.assertEqual(ledger_problems(self.driver.bus, timezone.localdate()), [])

    def test_without_an_allowlist_it_is_booked_but_left_claimed_for_the_manager(self):
        self.c2b(amount='300.00')
        rem, = self.remittances()
        self.assertEqual(rem.status, 'claimed')
        self.assertEqual(self.owed(), D('500.00'))
        self.assertEqual(C2BReceipt.objects.get().status, 'claimed')
        self.confirm(rem.pk)                                   # the manager's usual button
        self.assertEqual(self.owed(), D('200.00'))

    def test_an_address_outside_the_allowlist_is_stored_and_claimed_not_dropped_or_confirmed(self):
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            self.assertEqual(self.c2b(ip=OTHER_IP).status_code, 200)
        self.assertEqual([r.status for r in self.remittances()], ['claimed'])
        self.assertEqual(self.owed(), D('500.00'))

    def test_more_than_the_bus_owes_stays_claimed(self):
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            self.c2b(amount='900.00')
        rem, = self.remittances()
        self.assertEqual(rem.status, 'claimed')
        self.assertEqual(self.owed(), D('500.00'))
        self.assertEqual(C2BReceipt.objects.get().status, 'claimed')
        self.confirm(rem.pk, expect=400)                       # and the manager cannot over-confirm it either

    def test_the_same_transid_twice_books_once(self):
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            for _ in range(3):
                self.assertEqual(self.c2b(amount='300.00').status_code, 200)
            self.assertEqual(self.c2b(amount='50.00').status_code, 200)   # same id, different body: still the first
        self.assertEqual((C2BReceipt.objects.count(), len(self.remittances())), (1, 1))
        self.assertEqual(self.owed(), D('200.00'))

    def test_unmatched_and_empty_accounts_are_stored_for_review(self):
        for n, ref in enumerate(('NOSUCH', '', 'KB999')):
            self.assertEqual(self.c2b(trans=f'UNM123456{n}', ref=ref).status_code, 200)
        self.assertEqual(list(C2BReceipt.objects.values_list('status', flat=True)), ['unmatched'] * 3)
        self.assertEqual(self.remittances(), [])

    def test_a_fleet_number_two_companies_share_is_ambiguous_and_never_guessed(self):
        other = Company.objects.create(name='Beta', areas_served='Nairobi')
        Bus.objects.create(company=other, bus_number=self.fleet.lower(), capacity=14)
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            self.c2b()
        rec = C2BReceipt.objects.get()
        self.assertEqual((rec.status, rec.bus, rec.remittance), ('ambiguous', None, None))
        self.assertEqual(CashRemittance.objects.count(), 0)

    def test_an_inactive_bus_is_not_a_match(self):
        Bus.objects.filter(pk=self.driver.bus_id).update(is_active=False)
        self.c2b()
        self.assertEqual(C2BReceipt.objects.get().status, 'unmatched')

    def test_the_account_is_matched_the_way_the_fleet_number_is(self):
        self.c2b(ref=f' {self.fleet[:2].lower()}-{self.fleet[2:]} ')
        self.assertEqual(C2BReceipt.objects.get().bus, self.driver.bus)

    def test_the_callers_phone_number_is_not_kept(self):
        self.c2b(MSISDN='254712345678')
        rec = C2BReceipt.objects.get()
        self.assertNotIn('MSISDN', rec.raw)
        self.assertNotIn('254712345678', json.dumps(rec.raw))
        self.assertEqual(rec.raw['TransID'], 'ABC1234567')

    def test_a_code_the_conductor_already_claimed_is_the_same_payment(self):
        self.remit('300.00', ref='ABC1234567')
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            self.c2b(amount='300.00')
        rem, = self.remittances()
        self.assertEqual((rem.status, rem.driver is not None), ('confirmed', True))
        self.assertEqual(C2BReceipt.objects.get().remittance, rem)
        self.assertEqual(self.owed(), D('200.00'))

    def test_a_claimed_code_with_a_different_amount_or_bus_is_a_conflict_for_a_person(self):
        self.remit('250.00', ref='ABC1234567')
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            self.c2b(amount='300.00')
        self.assertEqual(C2BReceipt.objects.get().status, 'conflict')
        self.assertEqual([(r.status, r.amount) for r in self.remittances()], [('claimed', D('250.00'))])
        self.assertEqual(self.owed(), D('500.00'))

    def test_our_own_stk_payments_reported_here_are_never_conductor_remittances(self):
        p = self.payment(status='paid', checkout='a', receipt='PAY1234567')
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']):
            self.c2b(trans='STK1234567', ref=f'PF-{p.pk}', amount='200.00')
            self.c2b(trans='PAY1234567', ref=self.fleet, amount='200.00')      # matched by its receipt
        self.assertEqual(list(C2BReceipt.objects.order_by('id').values_list('status', flat=True)), ['stk', 'stk'])
        self.assertEqual(self.remittances(), [])
        self.assertEqual(self.owed(), D('500.00'))

    def test_a_bad_body_is_acknowledged_and_nothing_is_stored(self):
        for body in ({}, {'TransID': 'short', 'TransAmount': '5'}, {'TransID': 'ABC1234567', 'TransAmount': 'x'},
                     {'TransID': 'ABC1234567', 'TransAmount': '-5'}, {'TransID': 'ABC1234567', 'TransAmount': '0'}):
            r = self.post_json(f'/api/pay/dj/{DJ}/c2b/confirm/', body)
            self.assertEqual((r.status_code, r.json()['ResultCode']), (200, 0), body)
        self.assertEqual(C2BReceipt.objects.count(), 0)

    def test_a_failure_while_booking_still_answers_200_and_keeps_the_receipt(self):
        with mock.patch('fleet.pay._book_remittance', side_effect=RuntimeError('boom')), self.assertLogs('fleet.pay_views', 'ERROR'):
            self.assertEqual(self.c2b().status_code, 200)
        self.assertEqual(C2BReceipt.objects.get().status, 'new')
        self.c2b()                                             # Safaricom (or a person) retries: now it is booked
        self.assertEqual(C2BReceipt.objects.get().status, 'claimed')

    def test_validation_accepts_a_bus_and_our_pushes_and_rejects_the_rest(self):
        p = self.payment()
        ok = {'ResultCode': '0', 'ResultDesc': 'Accepted'}
        bad = {'ResultCode': 'C2B00012', 'ResultDesc': 'Invalid Account Number'}
        self.assertEqual(self.c2b(kind='validate').json(), ok)
        self.assertEqual(self.c2b(kind='validate', ref=f'PF-{p.pk}', amount=str(p.amount)).json(), ok)
        self.assertEqual(self.c2b(kind='validate', ref=f'PF-{p.pk}', amount='1.00').json(), bad)   # not the amount we pushed
        self.assertEqual(self.c2b(kind='validate', ref='NOSUCH').json(), bad)
        self.assertEqual(self.c2b(kind='validate', ref='PF-99999').json(), bad)
        self.assertEqual(self.c2b(kind='validate', amount='0').json(), bad)
        other = Company.objects.create(name='Beta', areas_served='Nairobi')
        Bus.objects.create(company=other, bus_number=self.fleet, capacity=14)
        self.assertEqual(self.c2b(kind='validate').json(), bad)
        self.assertEqual(C2BReceipt.objects.count(), 0)         # validation stores nothing

    def test_wrong_token_is_404_and_stores_nothing(self):
        self.assertEqual(self.c2b(token='q' * 40).status_code, 404)
        self.assertEqual(self.c2b(token='q' * 40, kind='validate').status_code, 404)
        self.assertEqual(C2BReceipt.objects.count(), 0)

    def test_confirmation_stays_inside_a_query_budget(self):
        with override_settings(DARAJA_CALLBACK_IPS=['196.201.214.0/24']), CaptureQueriesContext(connection) as q:
            self.c2b(amount='100.00')
        self.assertLessEqual(len(app_queries(q)), 22, len(app_queries(q)))


# ------------------------------------------------------------------ flags off, budgets, secrets

class FlagsOffTests(PayWorld, TestCase):
    def urls(self):
        return [f'/api/pay/dj/{DJ}/stk/', f'/api/pay/dj/{DJ}/c2b/validate/', f'/api/pay/dj/{DJ}/c2b/confirm/',
                f'/api/pay/ussd/{USSD_T}/']

    def test_with_the_flags_off_every_endpoint_is_404_even_with_the_right_token(self):
        for flags in (dict(DARAJA_ENABLED=False, USSD_ENABLED=False), dict(DARAJA_ENABLED=False)):
            with override_settings(**flags):
                for url in self.urls():
                    if url.endswith('/c2b/confirm/'):
                        continue   # answered and stored, never 404: Safaricom does not retry (next test)
                    self.assertEqual(self.web.post(url, {'x': 1}, REMOTE_ADDR=SAFARICOM_IP).status_code, 404, (flags, url))
        with override_settings(USSD_ENABLED=False):
            self.assertEqual(self.web.post(self.urls()[3], {}).status_code, 404)
            self.assertNotEqual(self.web.post(self.urls()[0], '{}', content_type='application/json').status_code, 404)

    def test_with_daraja_off_a_confirmation_is_stored_but_never_booked_and_a_wrong_token_is_404(self):
        with override_settings(DARAJA_ENABLED=False):
            r = self.c2b(trans='OFF1234567')
            self.assertEqual(r.status_code, 200)
            self.assertEqual(self.c2b(trans='OFF7654321', token='wrong').status_code, 404)
        rec = C2BReceipt.objects.get()
        self.assertEqual((rec.trans_id, rec.status, rec.remittance), ('OFF1234567', 'new', None))

    def test_with_the_flags_off_an_empty_token_setting_never_matches_an_empty_path_token(self):
        with override_settings(DARAJA_CALLBACK_TOKEN='', USSD_CALLBACK_TOKEN=''):
            self.assertEqual(self.web.post('/api/pay/ussd//', {}).status_code, 404)

    def test_nothing_else_changes_with_the_flags_off(self):
        self.book(self.trip, 3, 'digital')
        self.count(seats=5)
        self.declare('200.00')
        with override_settings(DARAJA_ENABLED=False, USSD_ENABLED=False), mock.patch('fleet.daraja.requests') as http:
            body = self.desk()
            self.assertEqual(self.cond.get('/api/fleet/shift/').json()['paybill'], None)
            call_command('settle_ussd_payments')
        http.get.assert_not_called()
        http.post.assert_not_called()
        t = body['totals']
        self.assertEqual((t['seats_paid_app'], t['seats_cash'], D(t['expected_cash'])), (3, 2, D('200.00')))
        self.assertEqual(ledger_problems(self.driver.bus, timezone.localdate()), [])


class BudgetTests(PayWorld, TestCase):
    def test_ussd_screens_cost_a_flat_number_of_queries_however_many_companies_and_stops(self):
        bus_no = self.driver.bus.bus_number
        paths = ['', '1', f'1*{bus_no}', f'1*{bus_no}*2', f'1*{bus_no}*2*2']
        def cost():
            out = []
            for p in paths:
                with CaptureQueriesContext(connection) as q:
                    self.dial(p)
                out.append(len(app_queries(q)))
            return out
        cache.clear()
        small = cost()
        for n in range(30):
            c = Company.objects.create(name=f'Co {n}', areas_served='x')
            Bus.objects.create(company=c, bus_number=f'Q{n}', capacity=14)
        for n in range(20):
            PickupStage.objects.create(route=self.route, name=f'S{n}', order=10 + n, latitude=D('-1.4'), longitude=D('36.9'))
        cache.clear()
        big = cost()
        self.assertEqual(small, big)
        self.assertLessEqual(max(big), 12, big)

    def test_the_callback_and_the_sweep_cost_a_flat_number_of_queries(self):
        for n in range(10):
            self.payment(checkout=f'c{n}', age_min=5)
        with mock.patch('fleet.daraja.stk_query', return_value=(0, 'x')), CaptureQueriesContext(connection) as q:
            self.stk_cb(checkout='c0')
        self.assertLessEqual(len(app_queries(q)), 8, len(app_queries(q)))


class NoSecretsInCodeTests(TestCase):
    FILES = ['fleet/daraja.py', 'fleet/pay.py', 'fleet/ussd.py', 'fleet/pay_views.py', 'fleet/pay_urls.py',
             'fleet/management/commands/register_c2b_urls.py', 'fleet/management/commands/settle_ussd_payments.py']

    def test_no_string_in_the_new_code_looks_like_a_key_token_or_passkey(self):
        import ast
        import re
        from pathlib import Path
        from django.conf import settings
        base = Path(settings.BASE_DIR)
        looks_secret = re.compile(r'[^\s/]{24,}')   # one long word that is not a path or a sentence
        for name in self.FILES:
            for node in ast.walk(ast.parse((base / name).read_text(encoding='utf-8'))):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if not node.value.startswith(('/', 'http')):
                        self.assertIsNone(looks_secret.fullmatch(node.value), f'{name}: {node.value[:20]}...')
                    self.assertNotRegex(node.value, r'(?i)^(sk_|pk_|bearer\s+[a-z0-9]{16,})', name)

    def test_every_credential_setting_defaults_to_empty(self):
        import re
        from pathlib import Path
        from django.conf import settings
        text = (Path(settings.BASE_DIR) / 'connect' / 'settings.py').read_text(encoding='utf-8')
        for name in ('DARAJA_CONSUMER_KEY', 'DARAJA_CONSUMER_SECRET', 'DARAJA_SHORTCODE', 'DARAJA_PASSKEY',
                     'DARAJA_CALLBACK_TOKEN', 'USSD_CALLBACK_TOKEN', 'DARAJA_CALLBACK_BASE'):
            self.assertRegex(text, rf"{name} = os\.getenv\('{name}', ''\)", name)
        with_default = set(re.findall(r"os\.getenv\('((?:DARAJA|USSD)_[A-Z_]+)', '[^']+'\)", text))
        self.assertEqual(with_default, {'DARAJA_ENV', 'DARAJA_TRANSACTION_TYPE'})   # the only non-empty defaults, and neither is a secret

    def test_nothing_is_logged_with_a_url_that_holds_a_token(self):
        from pathlib import Path
        from django.conf import settings
        text = (Path(settings.BASE_DIR) / 'fleet' / 'pay_views.py').read_text(encoding='utf-8')
        self.assertNotIn('request.path', text)
        self.assertNotIn('get_full_path', text)
