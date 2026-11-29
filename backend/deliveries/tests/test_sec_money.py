"""Breaker: parcel money. A failing test is a reproduced bug. All HTTP mocked."""
import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from bookings.models import UnappliedPayment
from companies.models import Company, PickupStage, Route, Trip
from deliveries.models import Parcel
from drivers.models import Driver

User = get_user_model()
BASE = '/api/deliveries/'
WEBHOOK = '/api/bookings/webhooks/paystack/'
SECRET = 'sk_test_unit'


def resp(payload, code=200):
    m = MagicMock()
    m.status_code = code
    m.json.return_value = payload
    return m


def signed(reference, amount, currency='KES', secret=SECRET, raw=None):
    data = {'reference': reference, 'amount': amount, 'currency': currency}
    body = json.dumps({'event': 'charge.success', 'data': data}).encode() if raw is None else raw
    return body, hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()


@override_settings(PAYSTACK_SECRET_KEY=SECRET)
class ParcelMoneyAttackTests(APITestCase):
    def setUp(self):
        self.co = Company.objects.create(name='A Line', areas_served='X')
        self.sender = User.objects.create_user(username='s', password='x', phone_number='+254700000801')
        self.other = User.objects.create_user(username='o', password='x', phone_number='+254700000802')
        driver = Driver.objects.create(company=self.co, name='D', phone_number='+254712000031', bus_number='KA 1')
        self.route = Route.objects.create(company=self.co, name='R', price=Decimal('500'),
                                          parcel_price_small=Decimal('150.00'), parcel_price_large=Decimal('900.00'))
        self.s1 = PickupStage.objects.create(route=self.route, name='S1', order=1, latitude=Decimal('-1.2'), longitude=Decimal('36.8'))
        self.s2 = PickupStage.objects.create(route=self.route, name='S2', order=2, latitude=Decimal('-1.3'), longitude=Decimal('36.9'))
        self.trip = Trip.objects.create(route=self.route, driver=driver, departure_at=timezone.now() + timedelta(hours=5), capacity=5)
        self.parcel = self.make(self.sender, 'small', '150.00')
        self.expensive = self.make(self.other, 'large', '900.00')
        self.ref = f'PCL-{self.parcel.id}-ABCDEFGHJK'

    def make(self, sender, size, price):
        return Parcel.objects.create(sender=sender, trip=self.trip, pickup_stage=self.s1, dropoff_stage=self.s2, size=size,
                                     description='Box', receiver_name='R', receiver_phone='+254712345678', price=Decimal(price))

    def hook(self, ref=None, amount=15000, currency='KES', raw=None):
        body, sig = signed(ref or self.ref, amount, currency, raw=raw)
        return self.client.post(WEBHOOK, data=body, content_type='application/json', HTTP_X_PAYSTACK_SIGNATURE=sig)

    def st(self, p=None):
        return Parcel.objects.get(id=(p or self.parcel).id).status

    def test_cheap_parcels_money_cannot_pay_for_the_expensive_one(self):
        ref = f'PCL-{self.expensive.id}-ABCDEFGHJK'
        self.hook(ref, amount=15000)
        self.assertEqual(self.st(self.expensive), 'pending_payment')
        self.assertEqual(UnappliedPayment.objects.get(reference=ref).status, 'refund_due')

    def test_hostile_amounts_never_mark_paid(self):
        for bad in (None, True, '', 'x', [], -15000, 0, 14999, 15001, 1500000, 10 ** 30, 150.0 * 100 - 0.5):
            body, sig = signed(self.ref, bad)
            r = self.client.post(WEBHOOK, data=body, content_type='application/json', HTTP_X_PAYSTACK_SIGNATURE=sig)
            self.assertLess(r.status_code, 500, repr(bad))
            self.assertEqual(self.st(), 'pending_payment', repr(bad))
            UnappliedPayment.objects.all().delete()

    def test_wrong_currency_never_marks_paid(self):
        self.hook(currency='USD')
        self.assertEqual(self.st(), 'pending_payment')

    def test_infinite_amount_is_recorded_not_500(self):
        raw = ('{"event":"charge.success","data":{"reference":"%s","amount":1e999,"currency":"KES"}}' % self.ref).encode()
        r = self.hook(raw=raw)
        self.assertLess(r.status_code, 500)
        self.assertEqual(self.st(), 'pending_payment')

    def test_replays_apply_once_and_leave_no_refund_row(self):
        for _ in range(4):
            self.assertEqual(self.hook().status_code, 200)
        self.assertEqual(self.st(), 'paid')
        self.assertEqual(UnappliedPayment.objects.count(), 0)

    def test_second_checkout_for_same_parcel_is_refunded_not_double_applied(self):
        self.hook()
        ref2 = f'PCL-{self.parcel.id}-ZZZZZZZZZZ'
        self.hook(ref2)
        self.assertEqual(UnappliedPayment.objects.get(reference=ref2).status, 'refund_due')
        p = Parcel.objects.get(id=self.parcel.id)
        self.assertEqual(p.provider_reference, self.ref)

    def test_cancel_then_replay_does_not_repay_or_refund_twice(self):
        self.hook()
        self.client.force_authenticate(self.sender)
        self.assertEqual(self.client.post(f'{BASE}{self.parcel.id}/cancel/').status_code, 200)
        self.assertEqual(self.client.post(f'{BASE}{self.parcel.id}/cancel/').status_code, 409)
        for _ in range(3):
            self.hook()
        self.assertEqual(self.st(), 'cancelled')
        self.assertEqual(UnappliedPayment.objects.filter(reference=self.ref).count(), 1)
        self.assertEqual(UnappliedPayment.objects.get(reference=self.ref).amount, Decimal('150.00'))

    def test_trip_cancelled_sweep_twice_queues_one_refund(self):
        self.hook()
        Trip.objects.filter(pk=self.trip.pk).update(status='cancelled')
        from deliveries.services import settle_stale_parcels
        settle_stale_parcels()
        settle_stale_parcels()
        self.assertEqual(UnappliedPayment.objects.filter(reference=self.ref).count(), 1)

    @patch('connect.paystack_extra.requests.post')
    def test_pay_endpoints_refuse_other_senders_and_never_trust_client_price(self, post):
        post.return_value = resp({'status': True, 'data': {'authorization_url': 'https://pay.test/x'}})
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(f'{BASE}{self.parcel.id}/pay/', {'amount': 1}, format='json').status_code, 404)
        self.assertEqual(self.client.post(f'{BASE}{self.parcel.id}/verify/').status_code, 404)
        self.assertEqual(self.client.post(f'{BASE}{self.parcel.id}/cancel/').status_code, 404)
        post.assert_not_called()

    @patch('connect.paystack_extra.requests.post')
    def test_rate_change_after_creation_does_not_change_what_is_charged(self, post):
        post.return_value = resp({'status': True, 'data': {'authorization_url': 'https://pay.test/x'}})
        Route.objects.filter(pk=self.route.pk).update(parcel_price_small=Decimal('1.00'))
        self.client.force_authenticate(self.sender)
        self.client.post(f'{BASE}{self.parcel.id}/pay/')
        self.assertEqual(post.call_args.kwargs['json']['amount'], 15000)

    @patch('connect.paystack_extra.requests.get')
    def test_verify_with_a_cheaper_or_foreign_charge_does_not_mark_paid(self, get):
        self.client.force_authenticate(self.sender)
        Parcel.objects.filter(pk=self.parcel.pk).update(provider_reference=self.ref)
        for data in ({'status': 'success', 'amount': 100, 'currency': 'KES'},
                     {'status': 'success', 'amount': 15000, 'currency': 'USD'},
                     {'status': 'success', 'amount': None, 'currency': 'KES'},
                     {'status': 'abandoned', 'amount': 15000, 'currency': 'KES'}):
            get.return_value = resp({'status': True, 'data': data})
            r = self.client.post(f'{BASE}{self.parcel.id}/verify/')
            self.assertLess(r.status_code, 500, data)
            self.assertEqual(self.st(), 'pending_payment', data)
