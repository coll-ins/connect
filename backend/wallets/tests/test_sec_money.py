"""Breaker: wallet top-up and payout money, end to end through the signed webhook. A failing test is a reproduced bug.
All HTTP mocked; threaded tests need PostgreSQL."""
import hashlib
import hmac
import json
import threading
import unittest
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Sum
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from wallets import payouts, services
from wallets.gateway import FakeTransfers
from wallets.models import Wallet, WalletPayout, WalletTopUp, WalletTransaction

User = get_user_model()
PG = connection.vendor == 'postgresql'
LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
HOOK = '/api/bookings/webhooks/paystack/'
D = Decimal


def sign_post(client, event=None, raw=None, sig='valid'):
    body = raw if raw is not None else json.dumps(event).encode()
    headers = {}
    if sig == 'valid':
        headers['HTTP_X_PAYSTACK_SIGNATURE'] = hmac.new(settings.PAYSTACK_SECRET_KEY.encode(), body, hashlib.sha512).hexdigest()
    elif sig:
        headers['HTTP_X_PAYSTACK_SIGNATURE'] = sig
    return client.post(HOOK, data=body, content_type='application/json', **headers)


def fund(user, amount, ref):
    with transaction.atomic():
        services.credit(user, D(str(amount)), 'deposit', ref)


def balance(user):
    return Wallet.objects.get(user=user).available_balance


class Base:
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(CACHES=LOCMEM, WALLET_TOPUP_ENABLED=True, WALLET_PAYOUTS_ENABLED=True))
        cache.clear()
        self.user = User.objects.create_user(username='w1', password='pw-123456', phone_number='+254712345678', role='passenger')
        self.other = User.objects.create_user(username='w2', password='pw-123456', phone_number='+254712345679', role='passenger')
        self.gw = FakeTransfers()
        for p in (mock.patch('wallets.gateway.get_gateway', return_value=self.gw), mock.patch('wallets.alerts.send')):
            m = p.start()
            self.addCleanup(p.stop)
            if p.attribute == 'send':
                self.alert = m
        self.addCleanup(self.ledger_ok)
        for target in ('wallets.views.TopUpThrottle.allow_request', 'wallets.views.WithdrawThrottle.allow_request'):
            m = mock.patch(target, return_value=True)
            m.start()
            self.addCleanup(m.stop)

    def ledger_ok(self):
        for w in Wallet.objects.all():
            self.assertEqual(w.available_balance, w.transactions.aggregate(s=Sum('amount'))['s'] or D(0), 'ledger != balance')
            self.assertGreaterEqual(w.available_balance, 0)

    def api(self, user):
        c = APIClient()
        c.force_authenticate(user)
        return c

    def topup_row(self, user=None, amount='500.00'):
        user = user or self.user
        row = WalletTopUp.objects.create(user=user, amount=D(amount), reference='TOPUP-tmp')
        row.reference = f'TOPUP-{row.pk}-ABCDEFGHJK'
        row.save(update_fields=['reference'])
        return row

    def charge(self, row, amount=None, currency='KES', user_id=None, raw_amount='unset', metadata='unset'):
        data = {'reference': row.reference, 'status': 'success', 'currency': currency,
                'amount': int((D(amount) if amount is not None else row.amount) * 100),
                'metadata': {'purpose': 'wallet_topup', 'user_id': row.user_id if user_id is None else user_id}}
        if raw_amount != 'unset':
            data['amount'] = raw_amount
        if metadata != 'unset':
            data['metadata'] = metadata
        return {'event': 'charge.success', 'data': data}


class TopupAttackTests(Base, TestCase):
    def test_signature_is_mandatory(self):
        row = self.topup_row()
        for sig in (None, '', 'bad'):
            self.assertEqual(sign_post(APIClient(), self.charge(row), sig=sig).status_code, 400)
        self.assertEqual(balance(self.user) if Wallet.objects.filter(user=self.user).exists() else D(0), 0)

    def test_replays_credit_exactly_once(self):
        row = self.topup_row()
        for _ in range(5):
            self.assertEqual(sign_post(APIClient(), self.charge(row)).status_code, 200)
        self.assertEqual(balance(self.user), D('500.00'))
        self.assertEqual(WalletTransaction.objects.filter(type='deposit').count(), 1)

    def test_charge_of_one_user_cannot_credit_another(self):
        row = self.topup_row()
        for md in ({'user_id': self.other.pk}, {'user_id': None}, {}, None, 'x', [], {'user_id': str(self.user.pk) + '0'}):
            sign_post(APIClient(), self.charge(row, metadata=md))
        self.assertFalse(Wallet.objects.filter(user=self.other, available_balance__gt=0).exists())
        row.refresh_from_db()
        self.assertIn(row.status, ('review', 'pending'))

    def test_hostile_amounts_and_currency_credit_nothing_and_never_500(self):
        for bad in (None, '', 'x', [], {}, 0, -50000, 0.5):
            row = self.topup_row()
            r = sign_post(APIClient(), raw=json.dumps(self.charge(row, raw_amount=bad)).encode().replace(b'Infinity', b'1e999'))
            self.assertLess(r.status_code, 500, repr(bad))
            self.assertEqual(balance(self.user) if Wallet.objects.filter(user=self.user).exists() else D(0), 0, repr(bad))
        row = self.topup_row()
        sign_post(APIClient(), self.charge(row, currency='USD'))
        self.assertFalse(WalletTransaction.objects.exists())

    def test_infinite_or_absurd_amount_in_a_signed_topup_event_is_not_a_500(self):
        for literal in (b'1e999', b'10000000000000000000000000000000000000000'):
            row = self.topup_row()
            raw = json.dumps(self.charge(row, raw_amount=0)).encode().replace(b'"amount": 0', b'"amount": ' + literal)
            r = sign_post(APIClient(), raw=raw)
            self.assertLess(r.status_code, 500, literal)
            self.assertFalse(WalletTransaction.objects.exists(), literal)

    def test_unknown_topup_reference_changes_nothing_and_does_not_500(self):
        ev = {'event': 'charge.success', 'data': {'reference': 'TOPUP-424242-ABCDEFGHJK', 'status': 'success', 'amount': 100000, 'currency': 'KES',
                                                   'metadata': {'user_id': self.user.pk}}}
        self.assertEqual(sign_post(APIClient(), ev).status_code, 200)
        self.assertFalse(WalletTransaction.objects.exists())

    def test_other_users_topup_is_invisible(self):
        row = self.topup_row(self.other)
        r = self.api(self.user).get(f'/api/wallet/topup/{row.reference}/')
        self.assertEqual(r.status_code, 404)

    def test_start_topup_hostile_amounts_flags_and_roles(self):
        with mock.patch('connect.paystack_extra.requests.post') as post:
            for bad in ('NaN', 'Infinity', '-5', '0', '1e3', ' 100 x', '100.999', '٥٠٠', '99999999999', None, True, [], {'a': 1}, '0.00'):
                r = self.api(self.user).post('/api/wallet/topup/', {'amount': bad}, format='json')
                self.assertIn(r.status_code, (400,), repr(bad))
            self.assertEqual(post.call_count, 0)
            with override_settings(WALLET_TOPUP_ENABLED=False):
                self.assertEqual(self.api(self.user).post('/api/wallet/topup/', {'amount': '100'}, format='json').status_code, 503)
            mgr = User.objects.create_user(username='mg', password='pw-123456', phone_number='+254700099111', role='company_manager')
            self.assertEqual(self.api(mgr).post('/api/wallet/topup/', {'amount': '100'}, format='json').status_code, 403)


class PayoutAttackTests(Base, TestCase):
    def wd(self, user=None, amount='100', key='key-12345678', pw='pw-123456', **extra):
        return self.api(user or self.user).post('/api/wallet/withdraw/', {'amount': amount, 'idempotency_key': key, 'password': pw, **extra}, format='json')

    def test_flag_off_and_roles_and_destination_override(self):
        fund(self.user, 1000, 'dep:1')
        with override_settings(WALLET_PAYOUTS_ENABLED=False):
            self.assertEqual(self.wd().status_code, 503)
        for field in ('phone', 'phone_number', 'destination', 'msisdn', 'recipient', 'account_number'):
            self.assertEqual(self.wd(**{field: '0700000000'}).status_code, 400, field)
        self.assertEqual(balance(self.user), D('1000.00'))

    def test_hostile_amounts_overdraft_and_idempotency(self):
        fund(self.user, 1000, 'dep:2')
        for bad in ('NaN', 'Infinity', '-100', '0', '49.99', '20000.01', '1e3', '100.001', None, True, [], '1000000000000'):
            self.assertIn(self.wd(amount=bad).status_code, (400,), repr(bad))
        self.assertEqual(self.wd(amount='5000', key='key-aaaaaaaa').status_code, 400)       # more than balance
        self.assertEqual(self.wd(amount='100', key='key-bbbbbbbb').status_code, 201)
        self.assertEqual(self.wd(amount='100', key='key-bbbbbbbb').status_code, 200)         # replay: no second debit
        self.assertEqual(self.wd(amount='200', key='key-bbbbbbbb').status_code, 409)         # key reuse, other amount
        self.assertEqual(balance(self.user), D('900.00'))

    def test_wrong_password_locks_after_five(self):
        fund(self.user, 1000, 'dep:3')
        codes = [self.wd(pw='nope', key=f'key-{i:08d}').status_code for i in range(7)]
        self.assertEqual(codes[:5], [403] * 5)
        self.assertEqual(codes[5:], [429, 429])
        self.assertEqual(self.wd(pw='pw-123456', key='key-zzzzzzzz').status_code, 429)
        self.assertEqual(balance(self.user), D('1000.00'))

    def transfer_event(self, kind, p, amount=None, currency='KES', ref=None):
        return {'event': f'transfer.{kind}', 'data': {'reference': ref or p.reference, 'amount': int((amount or p.amount) * 100),
                                                      'currency': currency, 'transfer_code': 'TRF_x', 'status': kind}}

    def test_transfer_events_reverse_once_and_never_both_pay_and_reverse(self):
        fund(self.user, 1000, 'dep:4')
        self.assertEqual(self.wd(amount='300').status_code, 201)
        p = WalletPayout.objects.get()
        self.assertEqual(sign_post(APIClient(), self.transfer_event('failed', p), sig=None).status_code, 400)
        for _ in range(3):
            sign_post(APIClient(), self.transfer_event('failed', p))
        self.assertEqual(balance(self.user), D('1000.00'))
        sign_post(APIClient(), self.transfer_event('success', p))          # late success after reversal: a human decides
        self.assertEqual(balance(self.user), D('1000.00'))
        self.assertEqual(WalletTransaction.objects.filter(type='withdrawal_reversal').count(), 1)

    def test_mismatched_amount_currency_or_reference_changes_nothing(self):
        fund(self.user, 1000, 'dep:5')
        self.wd(amount='300')
        p = WalletPayout.objects.get()
        for ev in (self.transfer_event('failed', p, amount=D('1')), self.transfer_event('failed', p, currency='USD'),
                   self.transfer_event('failed', p, ref='wd-' + 'f' * 32), self.transfer_event('failed', p, ref='wd-'),
                   {'event': 'transfer.failed', 'data': []}, {'event': 'transfer.failed', 'data': {'reference': ['wd-x']}}):
            self.assertLess(sign_post(APIClient(), ev).status_code, 500)
        self.assertEqual(balance(self.user), D('700.00'))
        self.assertEqual(WalletPayout.objects.get().status in ('requested', 'submitted'), True)

    def test_paid_then_reversed_credits_back_once(self):
        fund(self.user, 1000, 'dep:6')
        self.wd(amount='300')
        p = WalletPayout.objects.get()
        sign_post(APIClient(), self.transfer_event('success', p))
        for _ in range(3):
            sign_post(APIClient(), self.transfer_event('reversed', p))
        self.assertEqual(balance(self.user), D('1000.00'))

    def test_transfer_webhooks_still_finalise_when_the_flag_is_off(self):
        fund(self.user, 1000, 'dep:7')
        self.wd(amount='300')
        p = WalletPayout.objects.get()
        with override_settings(WALLET_PAYOUTS_ENABLED=False, WALLET_TOPUP_ENABLED=False):
            sign_post(APIClient(), self.transfer_event('failed', p))
        self.assertEqual(balance(self.user), D('1000.00'))

    def test_daily_limit_cannot_be_split_around(self):
        fund(self.user, 20000 * 3, 'dep:8')
        with override_settings(WALLET_WITHDRAW_DAILY_LIMIT_KES=500):
            first = self.wd(amount='300', key='key-lim00001')
            p = WalletPayout.objects.get()
            WalletPayout.objects.filter(pk=p.pk).update(status='paid')
            self.assertEqual(self.wd(amount='300', key='key-lim00002').status_code, 400)
            self.assertEqual(self.wd(amount='200', key='key-lim00003').status_code, 201)


@unittest.skipUnless(PG, 'needs real row locks')
class WalletRaceTests(Base, TransactionTestCase):
    def together(self, jobs):
        barrier = threading.Barrier(len(jobs))
        out, errs = [None] * len(jobs), []

        def go(i, j):
            try:
                barrier.wait()
                out[i] = j()
            except Exception as exc:
                errs.append(repr(exc))
            finally:
                connection.close()
        ts = [threading.Thread(target=go, args=(i, j)) for i, j in enumerate(jobs)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        return out, errs

    def test_eight_simultaneous_withdrawals_with_different_keys_take_at_most_one_and_never_overdraw(self):
        fund(self.user, 500, 'dep:r1')
        def wd(i):
            return lambda: self.api(self.user).post('/api/wallet/withdraw/', {'amount': '500', 'idempotency_key': f'key-race{i:04d}', 'password': 'pw-123456'}, format='json').status_code
        out, errs = self.together([wd(i) for i in range(8)])
        self.assertEqual(errs, [])
        self.assertEqual(out.count(201), 1, out)
        self.assertEqual(balance(self.user), D('0.00'))
        self.assertEqual(WalletPayout.objects.count(), 1)

    def test_eight_simultaneous_topup_webhooks_and_status_polls_credit_once(self):
        row = self.topup_row()
        ev = self.charge(row)
        def hook():
            return sign_post(APIClient(), ev).status_code
        with mock.patch('wallets.topup.paystack.verify', return_value=ev['data']):
            poll = lambda: self.api(self.user).get(f'/api/wallet/topup/{row.reference}/').status_code
            out, errs = self.together([hook] * 6 + [poll] * 2)
        self.assertEqual(errs, [])
        self.assertEqual(balance(self.user), D('500.00'))
        self.assertEqual(WalletTransaction.objects.filter(type='deposit').count(), 1)

    def test_spend_and_withdraw_racing_for_the_same_money(self):
        fund(self.user, 300, 'dep:r3')
        def spend():
            def f():
                with transaction.atomic():
                    services.debit(self.user, D('300'), 'spend', 'spend:race')
                return 'spent'
            return f
        def wd():
            return self.api(self.user).post('/api/wallet/withdraw/', {'amount': '300', 'idempotency_key': 'key-race-wd1', 'password': 'pw-123456'}, format='json').status_code
        def safe_spend():
            try:
                return spend()()
            except services.InsufficientFunds:
                return 'insufficient'
        out, errs = self.together([safe_spend, wd])
        self.assertEqual(errs, [])
        self.assertEqual(balance(self.user), D('0.00'))
        self.assertEqual(sorted(map(str, out)).count('201') + out.count('spent'), 1, out)
