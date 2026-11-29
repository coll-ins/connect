"""Breaker: every money path of bookings (Paystack init/verify/webhooks, price integrity, refunds, wallet,
cash, settlement). A test that FAILS here is a reproduced bug; a passing one documents an attack that held.
All HTTP goes through the in-process fake Paystack; nothing leaves the machine.

Threaded race tests need PostgreSQL (DATABASE_URL=postgres://postgres:postgres@localhost:5432/<db>)."""
import datetime as dt
import json
import unittest
from decimal import Decimal as D
from io import StringIO
from unittest import mock

from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from bookings.models import Booking, BookingHold, Payment, UnappliedPayment
from bookings.services import confirm_booking_payment
from bookings.tests.review_base import WorldMixin, run_together
from bookings.tests.sim import fake_gateway as fg
from companies.models import Trip
from wallets.models import Wallet, WalletTransaction

PG = connection.vendor == 'postgresql'
HOOK = '/api/bookings/webhooks/paystack/'
REFUND_HOOK = '/api/bookings/webhooks/paystack/refund/'


class Base(WorldMixin):
    def setUp(self):
        super().setUp()
        self.trip = Trip.objects.create(route=self.r1, driver=self.drv, capacity=14, status='scheduled',
                                        departure_at=timezone.now() + dt.timedelta(hours=3))

    def make_pending(self, user=None, seats=1, ref_digital=True):
        user = user or self.pax
        b = self.booking(user, self.trip, seats=seats, status='pending',
                         held_until=timezone.now() + dt.timedelta(minutes=10), route=self.r1, stage=self.s1)
        return b

    def init_digital(self, b, user=None, **data):
        r = self.api(user or b.user).post(f'/api/bookings/payments/{b.pk}/paystack/', data, format='json')
        return r

    def pay_digital(self, b, amount=None, currency='KES'):
        """init + customer pays + signed webhook. Returns (reference, webhook response)."""
        r = self.init_digital(b)
        assert r.status_code == 200, r.content
        ref = r.json()['reference']
        ev = self.fake.customer_pays(ref, amount if amount is not None else b.total_amount, currency)
        return ref, fg.post_event(self.api(b.user), ev)

    def hook(self, event, **kw):
        return fg.post_event(self.api(self.pax), event, **kw)

    def refunds(self):
        return self.fake.accepted_refunds()


# ------------------------------------------------------------------ webhook signature

class WebhookSignatureTests(Base, TestCase):
    def test_unsigned_badly_signed_or_cross_body_signature_never_confirms(self):
        b = self.make_pending()
        ref, _ = self.pay_digital(b)
        Payment.objects.filter(booking=b).update(status='pending')
        Booking.objects.filter(pk=b.pk).update(status='pending')
        ev = fg.charge_success(ref, b.total_amount)
        body = json.dumps(ev).encode()
        other = fg.sign(b'{"x":1}')
        for sig in (None, '', 'deadbeef', other, fg.sign(body).upper(), fg.sign(body)[:-1], fg.sign(body) + '0',
                    fg.sign(body).replace('a', 'g'), '\x00', 'é' * 128):
            try:
                r = fg.post_event(self.api(self.pax), ev, signature=sig, body=body)
            except Exception as exc:   # a header the test client itself refuses
                continue
            self.assertEqual(r.status_code, 400, repr(sig))
        self.assertEqual(Payment.objects.get(booking=b).status, 'pending')

    def test_signature_with_the_wrong_secret_is_refused(self):
        b = self.make_pending()
        ref = self.init_digital(b).json()['reference']
        body = json.dumps(fg.charge_success(ref, b.total_amount)).encode()
        import hashlib, hmac
        bad = hmac.new(b'sk_live_not_ours', body, hashlib.sha512).hexdigest()
        r = fg.post_event(self.api(self.pax), None, signature=bad, body=body)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(Payment.objects.get(booking=b).status, 'pending')

    def test_signed_non_object_bodies_are_400_not_500(self):
        for raw in (b'[]', b'null', b'"x"', b'12', b'{', b'\xff\xfe', b'{"event":"charge.success","data":[]}',
                    b'{"event":"charge.success","data":{"reference":["a"]}}', b'{"event":["charge.success"]}',
                    b'{"event":"charge.success"}', b'[' * 5000):
            r = fg.post_event(self.api(self.pax), None, body=raw)
            self.assertIn(r.status_code, (200, 400), raw[:30])

    def test_get_and_other_methods_are_refused(self):
        for m in ('get', 'put', 'delete'):
            r = getattr(self.api(self.pax), m)(HOOK)
            self.assertEqual(r.status_code, 405)


# ------------------------------------------------------------------ the one confirm path

class ConfirmAmountTests(Base, TestCase):
    def _pay(self, b, amount=None, currency='KES', raw_amount='unset'):
        ref = self.init_digital(b).json()['reference']
        ev = fg.charge_success(ref, amount if amount is not None else b.total_amount, currency)
        if raw_amount != 'unset':
            ev['data']['amount'] = raw_amount
        return ref, self.hook(ev)

    def test_underpayment_in_kes_never_confirms_and_is_queued_for_refund(self):
        b = self.make_pending()
        ref, r = self._pay(b, amount=D('99.99'))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Payment.objects.get(booking=b).status, 'failed')
        self.assertEqual(Booking.objects.get(pk=b.pk).status, 'pending')
        self.assertEqual(UnappliedPayment.objects.get(reference=ref).status, 'refund_due')

    def test_wrong_currency_never_confirms(self):
        b = self.make_pending()
        ref, r = self._pay(b, currency='USD')
        self.assertEqual(Payment.objects.get(booking=b).status, 'failed')
        self.assertEqual(UnappliedPayment.objects.get(reference=ref).status, 'review')

    def test_lowercase_kes_is_accepted_but_ngn_and_empty_are_not(self):
        for cur in ('NGN', '', 'KES ', 'K E S'):
            b = self.make_pending()
            ref, r = self._pay(b, currency=cur)
            exp = 'confirmed' if cur.strip().upper() == 'KES' else 'failed'
            self.assertEqual(Payment.objects.get(booking=b).status, exp, repr(cur))
            Booking.objects.filter(pk=b.pk).update(status='cancelled')

    def test_hostile_amount_values_never_confirm_and_never_500(self):
        for bad in (None, True, False, '', 'abc', [], {}, -10000, 0, '0', 1, 99.99, '9999', 10 ** 30, -10 ** 30,
                    '1e3', ' 10000 x'):
            b = self.make_pending()
            Payment.objects.filter(booking=b).delete()
            ref, r = self._pay(b, raw_amount=bad)
            self.assertLess(r.status_code, 500, repr(bad))
            self.assertNotEqual(Payment.objects.get(booking=b).status, 'confirmed', repr(bad))
            Booking.objects.filter(pk=b.pk).update(status='cancelled')

    def test_string_amount_equal_to_price_confirms_exactly_once(self):
        b = self.make_pending()
        self._pay(b, raw_amount='10000')
        self.assertEqual(Payment.objects.get(booking=b).status, 'confirmed')

    def test_float_amount_with_fraction_does_not_round_up_into_a_confirmation(self):
        b = self.make_pending()
        self._pay(b, raw_amount=9999.9)
        self.assertNotEqual(Payment.objects.get(booking=b).status, 'confirmed')

    def test_overpayment_confirms_and_refunds_only_the_difference_once(self):
        b = self.make_pending()
        ref = self.init_digital(b).json()['reference']
        ev = self.fake.customer_pays(ref, D('250'))
        for _ in range(3):
            self.hook(ev)
        self.assertEqual(Payment.objects.get(booking=b).status, 'confirmed')
        self.assertEqual(self.fake.refunded_subunits(ref), 15000)
        self.assertEqual(len(self.refunds()), 1)

    def test_infinite_amount_in_a_signed_event_does_not_500(self):
        """json.loads accepts 1e999 -> float inf; int(inf) raises OverflowError."""
        b = self.make_pending()
        ref = self.init_digital(b).json()['reference']
        body = ('{"event":"charge.success","data":{"reference":"%s","amount":1e999,"currency":"KES"}}' % ref).encode()
        r = fg.post_event(self.api(self.pax), None, body=body)
        self.assertLess(r.status_code, 500)


class ReplayAndReuseTests(Base, TestCase):
    def test_replayed_success_webhook_is_one_confirmation_one_hold(self):
        b = self.make_pending()
        ref = self.init_digital(b).json()['reference']
        ev = self.fake.customer_pays(ref, b.total_amount)
        for _ in range(4):
            self.assertEqual(self.hook(ev).status_code, 200)
        self.assertEqual(BookingHold.objects.filter(booking=b).count(), 1)
        self.assertEqual(self.refunds(), [])
        self.assertEqual(Payment.objects.get(booking=b).paid_amount, None)

    def test_replay_after_cancel_and_refund_never_resurrects_the_booking_or_refunds_twice(self):
        b = self.make_pending()
        ref, _ = self.pay_digital(b)
        r = self.api(self.pax).post(f'/api/bookings/{b.pk}/cancel/', {}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        n = len(self.refunds())
        ev = fg.charge_success(ref, b.total_amount)
        for _ in range(3):
            self.hook(ev)
        self.assertEqual(len(self.refunds()), n)
        self.assertEqual(Booking.objects.get(pk=b.pk).status, 'cancelled')
        self.assertLessEqual(self.fake.refunded_subunits(ref), 10000)

    def test_old_reference_paid_after_reinit_is_refunded_and_never_confirms_the_booking(self):
        b = self.make_pending()
        ref1 = self.init_digital(b).json()['reference']
        Payment.objects.filter(booking=b).update(status='failed')          # first attempt died
        ref2 = self.init_digital(b).json()['reference']
        self.assertNotEqual(ref1, ref2)
        self.hook(self.fake.customer_pays(ref1, b.total_amount))            # the abandoned checkout is paid
        self.assertEqual(Payment.objects.get(booking=b).status, 'pending')
        self.assertEqual(UnappliedPayment.objects.get(reference=ref1).status, 'refund_due')
        self.hook(self.fake.customer_pays(ref2, b.total_amount))
        self.assertEqual(Payment.objects.get(booking=b).status, 'confirmed')

    def test_reference_of_booking_a_cannot_confirm_booking_b(self):
        a, c = self.make_pending(), self.make_pending(self.pax2)
        ra = self.init_digital(a).json()['reference']
        rc = self.init_digital(c).json()['reference']
        self.hook(self.fake.customer_pays(ra, a.total_amount))
        self.assertEqual(Payment.objects.get(booking=c).status, 'pending')
        self.assertEqual(Payment.objects.get(booking=a).status, 'confirmed')

    def test_unknown_connect_reference_is_refunded_once_and_other_junk_is_only_alerted(self):
        ref = 'CONNECT-999-' + 'f' * 32
        ev = fg.charge_success(ref, 100)
        for _ in range(3):
            self.assertEqual(self.hook(ev).status_code, 200)
        self.assertEqual(UnappliedPayment.objects.filter(reference=ref).count(), 1)
        self.assertEqual(self.hook(fg.charge_success('whatever', 100)).status_code, 200)
        self.assertEqual(UnappliedPayment.objects.filter(reference='whatever').count(), 0)

    def test_non_charge_events_change_nothing(self):
        b = self.make_pending()
        ref = self.init_digital(b).json()['reference']
        for name in ('charge.failed', 'charge.dispute.create', 'customeridentification.success', 'invoice.update', ''):
            ev = fg.charge_success(ref, b.total_amount)
            ev['event'] = name
            self.assertEqual(self.hook(ev).status_code, 200)
        self.assertEqual(Payment.objects.get(booking=b).status, 'pending')


# ------------------------------------------------------------------ init / price integrity

class InitIntegrityTests(Base, TestCase):
    def test_client_sent_amounts_that_differ_are_refused_before_any_gateway_call(self):
        b = self.make_pending()
        for bad in ('1', '99.99', '0', '-100', 'NaN', 'Infinity', [100], {'a': 1}, '1e2x', '100.0001'):
            for url in ('paystack', 'mpesa', 'wallet', 'cash'):
                for field in ('amount', 'total_amount'):
                    r = self.api(self.pax).post(f'/api/bookings/payments/{b.pk}/{url}/', {field: bad}, format='json')
                    self.assertLess(r.status_code, 500, (url, field, bad))
                    self.assertNotEqual(r.status_code, 200, (url, field, bad))
        self.assertEqual(self.fake.calls_to('initialize') + self.fake.calls_to('charge'), [])
        self.assertEqual(Payment.objects.filter(booking=b).count(), 0)

    def test_create_booking_ignores_client_price_route_and_driver(self):
        r = self.api(self.pax).post('/api/bookings/create/', {
            'trip_id': self.trip.pk, 'seats': 2, 'pickup_stage_id': self.s1.pk, 'total_amount': '1', 'amount': '1',
            'price': '1', 'route': self.r2.pk, 'route_id': self.r2.pk, 'driver': self.drv2.pk, 'status': 'confirmed',
            'user': self.pax2.pk}, format='json')
        self.assertIn(r.status_code, (201, 400), r.content)
        if r.status_code == 201:
            b = Booking.objects.get(pk=r.json()['booking_id'])
            self.assertEqual((b.total_amount, b.route_id, b.driver_id, b.user_id, b.status), (D('200'), self.r1.pk, self.drv.pk, self.pax.pk, 'pending'))

    def test_create_booking_hostile_seats(self):
        for bad in (0, -1, 7, 10 ** 12, '1.5', '1e1', ' 1', '٣', None, [], True, 'NaN', '0x2', '-0'):
            r = self.api(self.pax).post('/api/bookings/create/', {'trip_id': self.trip.pk, 'seats': bad,
                                                                   'pickup_stage_id': self.s1.pk}, format='json')
            self.assertLess(r.status_code, 500, repr(bad))
            if r.status_code == 201:
                self.assertIn(Booking.objects.get(pk=r.json()['booking_id']).seats, (1,), repr(bad))
                Booking.objects.all().delete()

    def test_fare_is_snapshotted_when_the_route_price_changes_after_booking(self):
        b = self.make_pending()
        self.r1.price = D('1.00')
        self.r1.save()
        ref = self.init_digital(b).json()['reference']
        self.assertEqual(self.fake.charges[ref]['amount'], 10000)
        # and a cheap-fare checkout cannot confirm the dearer booking
        r = self.api(self.pax).post(f'/api/bookings/payments/{b.pk}/wallet/', {}, format='json')
        self.assertIn(r.status_code, (400, 402, 409))

    def test_other_users_booking_is_invisible_on_every_money_endpoint(self):
        b = self.make_pending()
        mal = self.api(self.pax2)
        for method, url in (('post', 'paystack'), ('post', 'mpesa'), ('post', 'wallet'), ('post', 'cash'), ('get', 'status'),
                            ('post', 'verify'), ('post', 'cash/confirm')):
            r = getattr(mal, method)(f'/api/bookings/payments/{b.pk}/{url}/', {}, format='json')
            if url == 'status':
                self.assertEqual(r.json().get('payment_status'), 'unpaid')
                continue
            self.assertIn(r.status_code, (403, 404), (url, r.status_code))
        self.assertEqual(Payment.objects.filter(booking=b).count(), 0)

    def test_double_init_gives_one_live_reference(self):
        b = self.make_pending()
        r1 = self.init_digital(b)
        self.fake.fault('verify', fg.HTTP_500, times=None)   # Paystack cannot say the first checkout is dead
        r2 = self.init_digital(b)
        self.assertEqual((r1.status_code, r2.status_code), (200, 409))
        self.assertEqual(len(self.fake.calls_to('initialize')), 1)

    def test_cancelled_departed_and_paid_bookings_cannot_start_a_checkout(self):
        b = self.make_pending()
        Booking.objects.filter(pk=b.pk).update(status='cancelled')
        self.assertEqual(self.init_digital(b).status_code, 400)
        Booking.objects.filter(pk=b.pk).update(status='pending')
        Trip.objects.filter(pk=self.trip.pk).update(status='departed')
        self.assertEqual(self.init_digital(b).status_code, 400)

    def test_gateway_down_leaves_a_payable_booking_and_no_phantom_confirmation(self):
        b = self.make_pending()
        self.fake.fault('initialize', fg.TIMEOUT)
        r = self.init_digital(b)
        self.assertEqual(r.status_code, 502)
        self.assertNotEqual(Payment.objects.get(booking=b).status, 'confirmed')
        self.assertEqual(Booking.objects.get(pk=b.pk).status, 'pending')


class VerifyTests(Base, TestCase):
    def test_verify_with_underpaid_or_foreign_currency_charge_does_not_confirm(self):
        for amount, cur in ((D('50'), 'KES'), (D('100'), 'USD')):
            b = self.make_pending()
            Payment.objects.filter(booking=b).delete()
            ref = self.init_digital(b).json()['reference']
            self.fake.customer_pays(ref, amount, cur)
            r = self.api(self.pax).post(f'/api/bookings/payments/{b.pk}/verify/', {}, format='json')
            self.assertLess(r.status_code, 500)
            self.assertNotEqual(Payment.objects.get(booking=b).status, 'confirmed', (amount, cur))
            Booking.objects.filter(pk=b.pk).update(status='cancelled')

    def test_status_poll_and_webhook_and_verify_together_confirm_once(self):
        b = self.make_pending()
        ref = self.init_digital(b).json()['reference']
        ev = self.fake.customer_pays(ref, b.total_amount)
        c = self.api(self.pax)
        c.get(f'/api/bookings/payments/{b.pk}/status/')
        c.post(f'/api/bookings/payments/{b.pk}/verify/', {}, format='json')
        self.hook(ev)
        self.assertEqual(BookingHold.objects.filter(booking=b).count(), 1)
        self.assertEqual(self.refunds(), [])


# ------------------------------------------------------------------ same booking, two rails

class TwoRailTests(Base, TestCase):
    def test_wallet_pay_then_abandoned_checkout_paid_is_refunded_not_double_booked(self):
        from bookings.tests.review_base import fund
        b = self.make_pending()
        ref = self.init_digital(b).json()['reference']
        fund(self.pax, 500, 'topup:x1')
        r = self.api(self.pax).post(f'/api/bookings/payments/{b.pk}/wallet/', {}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.hook(self.fake.customer_pays(ref, b.total_amount))
        p = Payment.objects.get(booking=b)
        self.assertEqual((p.method, p.status), ('wallet', 'confirmed'))
        self.assertEqual(UnappliedPayment.objects.get(reference=ref).status, 'refund_due')
        self.assertEqual(Wallet.objects.get(user=self.pax).available_balance, D('400.00'))

    def test_cash_selected_after_checkout_then_checkout_paid_is_refunded(self):
        b = self.make_pending()
        ref = self.init_digital(b).json()['reference']
        self.fake.charges[ref]['paid'] = None
        r = self.api(self.pax).post(f'/api/bookings/payments/{b.pk}/cash/', {}, format='json')   # dead attempt released first
        self.hook(self.fake.customer_pays(ref, b.total_amount))
        p = Payment.objects.get(booking=b)
        if p.method == 'cash':
            self.assertNotEqual(p.status, 'confirmed')
            self.assertEqual(UnappliedPayment.objects.get(reference=ref).status, 'refund_due')

    def test_wallet_pay_twice_debits_once(self):
        from bookings.tests.review_base import fund
        b = self.make_pending()
        fund(self.pax, 500, 'topup:x2')
        c = self.api(self.pax)
        self.assertEqual(c.post(f'/api/bookings/payments/{b.pk}/wallet/', {}, format='json').status_code, 200)
        self.assertEqual(c.post(f'/api/bookings/payments/{b.pk}/wallet/', {}, format='json').status_code, 200)
        self.assertEqual(Wallet.objects.get(user=self.pax).available_balance, D('400.00'))
        self.assertEqual(WalletTransaction.objects.filter(type='spend').count(), 1)

    def test_wallet_pay_without_funds_changes_nothing(self):
        b = self.make_pending()
        r = self.api(self.pax).post(f'/api/bookings/payments/{b.pk}/wallet/', {}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertEqual(Booking.objects.get(pk=b.pk).status, 'pending')
        self.assertEqual(Payment.objects.filter(booking=b).count(), 0)

    def test_staff_cannot_wallet_pay_and_drivers_have_no_wallet_spend(self):
        b = self.booking(self.mgr, self.trip, status='pending', held_until=timezone.now() + dt.timedelta(minutes=5), route=self.r1, stage=self.s1)
        r = self.api(self.mgr).post(f'/api/bookings/payments/{b.pk}/wallet/', {}, format='json')
        self.assertEqual(r.status_code, 403)

    def test_passenger_cannot_confirm_own_cash_and_other_company_cannot_either(self):
        b = self.make_pending()
        Payment.objects.create(booking=b, amount=b.total_amount, method='cash', status='pending', refund_status='not_requested')
        outsider_mgr = self.mgr.__class__.objects.create_user(username='othermgr', password='pw-123456', phone_number='+254722009999',
                                                              role='company_manager', company=self.co2)
        for u in (self.pax, self.pax2, outsider_mgr):
            r = self.api(u).post(f'/api/bookings/payments/{b.pk}/cash/confirm/', {}, format='json')
            self.assertIn(r.status_code, (403, 404), u.username)
        self.assertEqual(Payment.objects.get(booking=b).status, 'pending')

    def test_operator_cash_confirm_is_off_by_default_and_manager_is_idempotent(self):
        b = self.make_pending()
        Payment.objects.create(booking=b, amount=b.total_amount, method='cash', status='pending', refund_status='not_requested')
        self.assertEqual(self.api(self.op_all).post(f'/api/bookings/payments/{b.pk}/cash/confirm/', {}, format='json').status_code, 403)
        for _ in range(2):
            self.assertEqual(self.api(self.mgr).post(f'/api/bookings/payments/{b.pk}/cash/confirm/', {}, format='json').status_code, 200)
        self.assertEqual(Payment.objects.get(booking=b).status, 'confirmed')

    def test_card_payment_cannot_be_cash_confirmed(self):
        b = self.make_pending()
        self.pay_digital(b)
        r = self.api(self.mgr).post(f'/api/bookings/payments/{b.pk}/cash/confirm/', {}, format='json')
        self.assertIn(r.status_code, (200, 400))
        self.assertEqual(Payment.objects.get(booking=b).method, 'digital')


# ------------------------------------------------------------------ refunds

class RefundAbuseTests(Base, TestCase):
    def paid(self, **kw):
        b = self.make_pending(**kw)
        ref, _ = self.pay_digital(b)
        return b, ref

    def cancel(self, user, b, **data):
        return self.api(user).post(f'/api/bookings/{b.pk}/cancel/', data, format='json')

    def test_passenger_cannot_pick_company_fault_or_a_made_up_party(self):
        b, ref = self.paid()
        for party in ('company', 'passenger_early', 'staff', '', None, ['company'], 1):
            r = self.cancel(self.pax, b, fault_party=party)
            self.assertNotEqual(r.status_code, 500, party)
            if party == 'company':
                self.assertEqual(r.status_code, 403)
        self.assertEqual(Booking.objects.get(pk=b.pk).status, 'confirmed') if self.refunds() == [] else None

    def test_second_cancel_is_refused_and_refund_is_one(self):
        b, ref = self.paid()
        self.assertEqual(self.cancel(self.pax, b).status_code, 200)
        self.assertEqual(self.cancel(self.pax, b).status_code, 400)
        self.assertEqual(len(self.refunds()), 1)
        self.assertLessEqual(self.fake.refunded_subunits(ref), 10000)

    def test_other_users_and_other_company_staff_cannot_cancel_or_refund(self):
        b, ref = self.paid()
        outsider = self.mgr.__class__.objects.create_user(username='om', password='pw-123456', phone_number='+254722008888',
                                                          role='company_manager', company=self.co2)
        for u in (self.pax2, outsider):
            self.assertIn(self.cancel(u, b, fault_party='company').status_code, (403, 404))
        self.assertEqual(self.refunds(), [])

    def test_refund_total_never_exceeds_what_was_paid_across_cancel_noshow_and_webhook_replays(self):
        b, ref = self.paid()
        self.cancel(self.pax, b)
        for _ in range(3):
            self.hook(fg.charge_success(ref, b.total_amount))
        call_command('process_noshows', stdout=StringIO())
        self.assertLessEqual(self.fake.refunded_subunits(ref), 10000)

    def test_refund_is_not_sent_when_paystack_refuses_and_booking_is_not_left_half_cancelled_without_a_record(self):
        b, ref = self.paid()
        self.fake.fault('refund', fg.HTTP_400)
        r = self.cancel(self.pax, b)
        self.assertEqual(r.status_code, 409)
        self.assertEqual(Booking.objects.get(pk=b.pk).status, 'confirmed')
        self.assertEqual(Payment.objects.get(booking=b).refund_status, 'not_requested')

    def test_timeout_after_accept_cannot_become_a_second_refund(self):
        b, ref = self.paid()
        self.fake.fault('refund', fg.TIMEOUT_AFTER_ACCEPT)
        self.cancel(self.pax, b)
        for _ in range(3):
            call_command('process_noshows', stdout=StringIO())
            call_command('reconcile_refunds', stdout=StringIO()) if True else None
        self.assertLessEqual(self.fake.refunded_subunits(ref), 10000)
        self.assertLessEqual(len(self.refunds()), 1)

    def test_wallet_cancel_credits_once_even_if_repeated(self):
        from bookings.tests.review_base import fund
        b = self.make_pending()
        fund(self.pax, 300, 'topup:r1')
        self.api(self.pax).post(f'/api/bookings/payments/{b.pk}/wallet/', {}, format='json')
        self.cancel(self.pax, b)
        self.cancel(self.pax, b)
        self.assertEqual(Wallet.objects.get(user=self.pax).available_balance, D('300.00'))
        self.assertEqual(WalletTransaction.objects.filter(type='refund').count(), 1)

    def test_odd_cent_fares_never_refund_more_than_paid(self):
        from bookings.services import claim_booking_refund
        for cents in ('0.01', '0.03', '5.01', '9.99', '10.01', '1234.57'):
            b = self.make_pending(self.passenger())
            Booking.objects.filter(pk=b.pk).update(total_amount=D(cents))
            b.refresh_from_db()
            Payment.objects.create(booking=b, amount=D(cents), method='wallet', status='confirmed', refund_status='not_requested')
            amount, _ = claim_booking_refund(b, 'passenger')
            self.assertLessEqual(amount, D(cents), cents)

    def test_digital_fare_whose_half_is_under_the_gateway_minimum_is_not_stranded_forever(self):
        """KES 9 card fare, passenger fault: 4.50 < 5 cannot be sent; settlement must still pay the company
        or the platform keeps the money. Documents what happens to the payment row."""
        from bookings.services import claim_booking_refund
        b = self.make_pending()
        Booking.objects.filter(pk=b.pk).update(total_amount=D('9.00'))
        b.refresh_from_db()
        p = Payment.objects.create(booking=b, amount=D('9.00'), method='digital', status='confirmed',
                                   provider_reference='CONNECT-1-' + 'a' * 32, refund_status='not_requested')
        amount, claim = claim_booking_refund(b, 'passenger')
        self.assertIsNone(claim)
        p.refresh_from_db()
        Booking.objects.filter(pk=b.pk).update(status='cancelled')
        from bookings.management.commands import settle_company as sc
        out = StringIO()
        call_command('settle_company', self.co.pk, stdout=out)
        self.assertIn('Seats:    1 payment', out.getvalue(), 'cancelled booking with an unsendable refund is neither refunded nor settled')


class RefundExtraTests(Base, TestCase):
    def test_overpaid_then_cancelled_refunds_exactly_what_was_paid_in_total(self):
        b = self.make_pending()
        ref = self.init_digital(b).json()['reference']
        for _ in range(3):
            self.hook(self.fake.customer_pays(ref, D('250')))
        self.assertEqual(self.api(self.pax).post(f'/api/bookings/{b.pk}/cancel/', {}, format='json').status_code, 200)
        for _ in range(3):
            self.hook(self.fake.customer_pays(ref, D('250')))
            call_command('process_unapplied', stdout=StringIO())
        self.assertEqual(self.fake.refunded_subunits(ref), 25000)

    def test_incident_refund_needs_the_owner_and_a_live_incident(self):
        b = self.make_pending()
        self.pay_digital(b)
        url = f'/api/bookings/{b.pk}/resolve-incident/'
        self.assertEqual(self.api(self.pax).post(url, {'resolution': 'refund'}, format='json').status_code, 409)   # no incident
        self.assertEqual(self.api(self.pax2).post(url, {'resolution': 'refund'}, format='json').status_code, 403)
        self.assertEqual(self.api(self.mgr).post(url, {'resolution': 'refund'}, format='json').status_code, 403)
        self.assertEqual(self.refunds(), [])

    def test_a_boarded_and_settled_booking_cannot_be_cancelled_resolved_or_swept_into_a_refund(self):
        b = self.make_pending()
        self.pay_digital(b)
        Booking.objects.filter(pk=b.pk).update(status='completed')
        Payment.objects.filter(booking=b).update(settlement_status='settled')
        for who in (self.pax, self.mgr):
            self.assertEqual(self.api(who).post(f'/api/bookings/{b.pk}/cancel/', {'fault_party': 'company'}, format='json').status_code, 400)
        call_command('process_noshows', stdout=StringIO())
        self.assertEqual(self.refunds(), [])


# ------------------------------------------------------------------ settlement and fee math

class SettlementTests(Base, TestCase):
    def settle(self, apply=True, ref='PAY-1'):
        out = StringIO()
        args = [self.co.pk] + (['--apply', '--reference', ref] if apply else [])
        call_command('settle_company', *args, stdout=out)
        return out.getvalue()

    def boarded_digital(self, seats=1):
        b = self.make_pending(self.passenger(), seats=seats)
        self.pay_digital(b)
        self.api(self.mgr).post(f'/api/bookings/{b.pk}/verify-boarding/', {'verification_pin': Booking.objects.get(pk=b.pk).verification_pin}, format='json')
        return Booking.objects.get(pk=b.pk)

    def test_company_share_never_negative_and_fee_is_per_seat(self):
        for price in ('1.00', '29.99', '30.00', '31.00'):
            Payment.objects.all().delete()
            Booking.objects.all().delete()
            self.r1.price = D(price)
            self.r1.save()
            b = self.make_pending(self.passenger())
            Payment.objects.create(booking=b, amount=b.total_amount, method='digital', status='confirmed',
                                   settlement_status='eligible', provider_reference=f'CONNECT-{b.pk}-' + 'a' * 32, refund_status='not_requested')
            self.settle(ref=f'R-{price}')
            from bookings.models import Payout
            payout = Payout.objects.order_by('-id').first()
            self.assertGreaterEqual(payout.net_amount, 0, price)
            self.assertEqual(payout.gross_amount, payout.fee_amount + payout.net_amount)

    def test_second_run_and_reused_reference_pay_nothing_twice(self):
        from bookings.models import Payout
        b = self.make_pending(self.passenger())
        Payment.objects.create(booking=b, amount=b.total_amount, method='digital', status='confirmed',
                               settlement_status='eligible', provider_reference='CONNECT-9-' + 'b' * 32, refund_status='not_requested')
        self.settle(ref='ONE')
        self.settle(ref='TWO')
        self.assertEqual(Payout.objects.count(), 1)

    def test_refund_in_flight_or_failed_holds_the_payment_back(self):
        from bookings.models import Payout
        for state in ('pending', 'processing', 'failed'):
            Payout.objects.all().delete()
            Payment.objects.all().delete()
            Booking.objects.all().delete()
            b = self.make_pending(self.passenger())
            Payment.objects.create(booking=b, amount=b.total_amount, method='digital', status='confirmed',
                                   settlement_status='eligible', provider_reference=f'CONNECT-{b.pk}-' + 'c' * 32,
                                   refund_status=state, refund_amount=D('50'))
            self.settle(ref=f'H-{state}')
            self.assertEqual(Payout.objects.count(), 0, state)

    def test_cash_and_pending_and_failed_payments_are_never_paid_out(self):
        from bookings.models import Payout
        for method, status, settle_state in (('cash', 'confirmed', 'eligible'), ('digital', 'pending', 'eligible'),
                                              ('digital', 'failed', 'eligible'), ('digital', 'confirmed', 'not_ready'),
                                              ('digital', 'refunded', 'eligible')):
            b = self.make_pending(self.passenger())
            Payment.objects.create(booking=b, amount=b.total_amount, method=method, status=status,
                                   settlement_status=settle_state, refund_status='not_requested')
        self.settle()
        self.assertEqual(Payout.objects.count(), 0)

    def test_other_companys_payments_are_not_in_this_payout(self):
        from bookings.models import Payout
        from companies.models import Route
        other_route = Route.objects.create(company=self.co2, name='X', start_point='a', end_point='b', price=D('100'))
        b = self.booking(self.pax, self.trip, status='completed', route=other_route, stage=self.s1)
        Payment.objects.create(booking=b, amount=D('100'), method='digital', status='confirmed', settlement_status='eligible',
                               refund_status='not_requested')
        self.settle()
        self.assertEqual(Payout.objects.count(), 0)


# ------------------------------------------------------------------ walk-ins and cash

class WalkInTests(Base, TestCase):
    def setUp(self):
        super().setUp()
        Trip.objects.filter(pk=self.trip.pk).update(status='boarding')

    def walk(self, user, **data):
        data.setdefault('phone_number', '0712345601')
        return self.api(user).post(f'/api/bookings/walk-in/{self.trip.pk}/', data, format='json')

    def test_passengers_and_other_company_staff_cannot_walk_in(self):
        outsider = self.mgr.__class__.objects.create_user(username='om2', password='pw-123456', phone_number='+254722007777',
                                                          role='company_manager', company=self.co2)
        for u in (self.pax, outsider, self.op_r2):
            self.assertEqual(self.walk(u).status_code, 403, u.username)
        self.assertEqual(Booking.objects.count(), 0)

    def test_walk_in_price_and_status_are_server_side(self):
        r = self.walk(self.mgr, seats=2, total_amount='1', amount='1', price='1', status='pending')
        self.assertEqual(r.status_code, 201, r.content)
        b = Booking.objects.get(pk=r.json()['booking_id'])
        self.assertEqual(b.total_amount, D('200'))
        self.assertEqual(Payment.objects.get(booking=b).amount, D('200'))

    def test_walk_in_hostile_seats_and_phones(self):
        for seats in (0, -3, 7, 10 ** 12, '1.5', '٣', None, True, [], 'NaN'):
            r = self.walk(self.mgr, seats=seats)
            self.assertLess(r.status_code, 500, repr(seats))
        for phone in ('', None, '123', '+1' + '9' * 30, '0' * 12, '<script>', 'x' * 500, 12345):
            self.assertLess(self.walk(self.mgr, phone_number=phone).status_code, 500, repr(phone))

    def test_walk_in_cannot_oversell_the_last_seat(self):
        Trip.objects.filter(pk=self.trip.pk).update(capacity=1)
        a = self.walk(self.mgr, phone_number='0712345602')
        b = self.walk(self.mgr, phone_number='0712345603')
        self.assertEqual((a.status_code, b.status_code), (201, 400))

    def test_walk_in_to_a_staff_phone_is_refused(self):
        r = self.walk(self.mgr, phone_number=self.op_all.phone_number)
        self.assertEqual(r.status_code, 400)


# ------------------------------------------------------------------ races (PostgreSQL only)

@unittest.skipUnless(PG, 'needs real row locks')
class MoneyRaceTests(Base, TransactionTestCase):
    def post(self, user, url, data=None):
        return lambda: self.api(user).post(url, data or {}, format='json').status_code

    def assert_money_consistent(self, b, ref=None):
        """No state may leave the passenger charged for nothing, or the company/seat double-sold."""
        p = Payment.objects.filter(booking=b).first()
        b = Booking.objects.get(pk=b.pk)
        if ref:
            self.assertLessEqual(self.fake.refunded_subunits(ref), 10000, 'refunded more than paid')
        if p is not None and p.status == 'confirmed' and b.status == 'cancelled':
            self.assertIn(p.refund_status, ('processing', 'pending', 'processed', 'not_requested'),
                          'cancelled + paid + no refund claim')
            if p.refund_status == 'not_requested' and p.method == 'digital':
                self.assertIsNotNone(p.refund_reason, 'paid and cancelled with no refund path')
        self.assertEqual(BookingHold.objects.filter(booking=b).count() <= 1, True)

    def test_eight_simultaneous_cancels_send_one_refund(self):
        b = self.make_pending()
        ref, _ = self.pay_digital(b)
        codes, errs = run_together([self.post(self.pax, f'/api/bookings/{b.pk}/cancel/')] * 8)
        self.assertEqual(errs, [])
        self.assertEqual(codes.count(200), 1, codes)
        self.assertEqual(len(self.refunds()), 1)

    def test_cancel_racing_the_success_webhook_never_strands_the_money(self):
        for i in range(5):
            self.fake.refunds.clear()
            b = self.make_pending(self.passenger())
            r = self.init_digital(b)
            ref = r.json()['reference']
            ev = self.fake.customer_pays(ref, b.total_amount)
            out, errs = run_together([lambda ev=ev: self.hook(ev).status_code,
                                      self.post(b.user, f'/api/bookings/{b.pk}/cancel/')])
            self.assertEqual(errs, [], errs)
            self.assert_money_consistent(b, ref)
            p = Payment.objects.get(booking=b)
            bk = Booking.objects.get(pk=b.pk)
            if bk.status == 'cancelled':
                self.assertEqual(p.status in ('confirmed', 'refunded', 'pending'), True)
                if p.status != 'pending':
                    self.assertGreaterEqual(self.fake.refunded_subunits(ref), 5000, f'run {i}: cancelled+charged, refunded {self.fake.refunded_subunits(ref)}')
            else:
                self.assertEqual((p.status, bk.status), ('confirmed', 'confirmed'))

    def test_wallet_pay_racing_card_webhook_charges_once(self):
        from bookings.tests.review_base import fund
        for i in range(4):
            b = self.make_pending(self.passenger())
            fund(b.user, 300, f'topup:race{i}')
            ref = self.init_digital(b).json()['reference']
            ev = self.fake.customer_pays(ref, b.total_amount)
            out, errs = run_together([lambda ev=ev: self.hook(ev).status_code,
                                      self.post(b.user, f'/api/bookings/payments/{b.pk}/wallet/')])
            self.assertEqual(errs, [], errs)
            p = Payment.objects.get(booking=b)
            bal = Wallet.objects.get(user=b.user).available_balance
            refunded = self.fake.refunded_subunits(ref)
            self.assertEqual(Booking.objects.get(pk=b.pk).status, 'confirmed')
            if p.method == 'wallet':
                self.assertEqual(bal, D('200.00'))
                self.assertEqual(UnappliedPayment.objects.get(reference=ref).status in ('refund_due', 'refunding', 'refunded'), True)
            else:
                self.assertEqual(bal, D('300.00'), 'card paid AND wallet debited')
                self.assertEqual(refunded, 0)

    def test_wallet_pay_eight_times_at_once_debits_once(self):
        from bookings.tests.review_base import fund
        b = self.make_pending()
        fund(self.pax, 1000, 'topup:big')
        codes, errs = run_together([self.post(self.pax, f'/api/bookings/payments/{b.pk}/wallet/')] * 8)
        self.assertEqual(errs, [])
        self.assertEqual(Wallet.objects.get(user=self.pax).available_balance, D('900.00'))
        self.assertEqual(WalletTransaction.objects.filter(type='spend').count(), 1)

    def test_wallet_pay_racing_cancel_leaves_wallet_and_booking_consistent(self):
        from bookings.tests.review_base import fund
        for i in range(4):
            b = self.make_pending(self.passenger())
            fund(b.user, 300, f'topup:wc{i}')
            out, errs = run_together([self.post(b.user, f'/api/bookings/payments/{b.pk}/wallet/'),
                                      self.post(b.user, f'/api/bookings/{b.pk}/cancel/')])
            self.assertEqual(errs, [], errs)
            bk = Booking.objects.get(pk=b.pk)
            bal = Wallet.objects.get(user=b.user).available_balance
            p = Payment.objects.filter(booking=b).first()
            if bk.status == 'cancelled':
                self.assertEqual(bal, D('300.00'), f'cancelled but wallet {bal}: {out}')
            else:
                self.assertEqual(bk.status, 'confirmed')
                self.assertEqual(bal, D('200.00'))

    def test_eight_simultaneous_success_webhooks_and_status_polls_confirm_once(self):
        b = self.make_pending()
        ref = self.init_digital(b).json()['reference']
        ev = self.fake.customer_pays(ref, b.total_amount)
        jobs = [lambda: self.hook(ev).status_code] * 5 + [self.post(self.pax, f'/api/bookings/payments/{b.pk}/verify/')] * 3
        out, errs = run_together(jobs)
        self.assertEqual(errs, [], errs)
        self.assertEqual(BookingHold.objects.filter(booking=b).count(), 1)
        self.assertEqual(self.refunds(), [])

    def test_two_passengers_one_last_seat_one_booking_wins(self):
        Trip.objects.filter(pk=self.trip.pk).update(capacity=1)
        def book(u):
            return lambda: self.api(u).post('/api/bookings/create/', {'trip_id': self.trip.pk, 'seats': 1, 'pickup_stage_id': self.s1.pk}, format='json').status_code
        codes, errs = run_together([book(self.pax), book(self.pax2)])
        self.assertEqual(errs, [])
        self.assertEqual(sorted(codes), [201, 400])
