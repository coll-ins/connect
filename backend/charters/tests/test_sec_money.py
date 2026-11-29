"""Breaker: bus-hire money (quotes, payment, refunds). A failing test is a reproduced bug. All HTTP mocked."""
import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from bookings.models import UnappliedPayment
from charters.models import CharterRequest
from companies.models import Company
from drivers.models import Driver

User = get_user_model()
BASE = '/api/charters/'
WEBHOOK = '/api/bookings/webhooks/paystack/'
SECRET = 'sk_test_unit'


def resp(payload, code=200):
    m = MagicMock()
    m.status_code = code
    m.json.return_value = payload
    return m


def signed(reference, amount, currency='KES', raw=None):
    body = raw or json.dumps({'event': 'charge.success',
                              'data': {'reference': reference, 'amount': amount, 'currency': currency}}).encode()
    return body, hmac.new(SECRET.encode(), body, hashlib.sha512).hexdigest()


@override_settings(PAYSTACK_SECRET_KEY=SECRET)
class CharterMoneyAttackTests(APITestCase):
    def setUp(self):
        self.co = Company.objects.create(name='A Line', areas_served='X', accepts_charters=True)
        self.co2 = Company.objects.create(name='B Line', areas_served='X', accepts_charters=True)
        mk = User.objects.create_user
        self.pax = mk(username='p', password='x', phone_number='+254700000901')
        self.other = mk(username='o', password='x', phone_number='+254700000902')
        self.mgr = mk(username='m', password='x', phone_number='+254700000903', role='company_manager', company=self.co)
        self.mgr2 = mk(username='m2', password='x', phone_number='+254700000904', role='company_manager', company=self.co2)
        self.driver = Driver.objects.create(company=self.co, name='D', phone_number='+254712000041', bus_number='KA 1')
        self.driver2 = Driver.objects.create(company=self.co, name='D2', phone_number='+254712000042', bus_number='KA 2')
        self.charter = self.make()
        self.ref = f'CHT-{self.charter.id}-ABCDEFGHJK'

    def make(self, **over):
        f = dict(passenger=self.pax, company=self.co, driver=self.driver, purpose='School trip', pickup_location='Karen',
                 destination='Nakuru', depart_at=timezone.now() + timedelta(days=3), passenger_count=40, contact_name='T',
                 contact_phone='+254712345678', status='quoted', quote_price=Decimal('20000.00'),
                 quote_valid_until=timezone.now() + timedelta(hours=48))
        f.update(over)
        return CharterRequest.objects.create(**f)

    def hook(self, ref=None, amount=2000000, currency='KES', raw=None):
        body, sig = signed(ref or self.ref, amount, currency, raw)
        return self.client.post(WEBHOOK, data=body, content_type='application/json', HTTP_X_PAYSTACK_SIGNATURE=sig)

    def st(self, c=None):
        return CharterRequest.objects.get(id=(c or self.charter).id).status

    def test_underpay_overpay_and_foreign_currency_never_confirm(self):
        for amount, cur in ((1999999, 'KES'), (2000001, 'KES'), (2000000, 'USD'), (None, 'KES'), (-2000000, 'KES'), (True, 'KES')):
            self.hook(amount=amount, currency=cur)
            self.assertEqual(self.st(), 'quoted', (amount, cur))
            UnappliedPayment.objects.all().delete()

    def test_requote_after_checkout_started_cannot_be_paid_at_the_old_price(self):
        """Quote 20000 -> company re-quotes 30000 -> a checkout opened at 20000 is paid: must not confirm."""
        CharterRequest.objects.filter(pk=self.charter.pk).update(quote_price=Decimal('30000.00'))
        self.hook(amount=2000000)
        self.assertEqual(self.st(), 'quoted')
        self.assertEqual(UnappliedPayment.objects.get(reference=self.ref).status, 'refund_due')

    def test_expired_quote_and_past_departure_are_refunded_not_confirmed(self):
        CharterRequest.objects.filter(pk=self.charter.pk).update(quote_valid_until=timezone.now() - timedelta(minutes=1))
        self.hook()
        self.assertNotEqual(self.st(), 'confirmed')
        self.assertEqual(UnappliedPayment.objects.get(reference=self.ref).status, 'refund_due')

    def test_replay_and_cancel_flow_refund_once_and_never_reapply(self):
        for _ in range(3):
            self.hook()
        self.assertEqual(self.st(), 'confirmed')
        self.assertEqual(UnappliedPayment.objects.count(), 0)
        self.client.force_authenticate(self.pax)
        self.assertEqual(self.client.post(f'{BASE}{self.charter.id}/cancel/').status_code, 200)
        self.assertEqual(self.client.post(f'{BASE}{self.charter.id}/cancel/').status_code, 409)
        for _ in range(3):
            self.hook()
        self.assertEqual(self.st(), 'cancelled')
        self.assertEqual(UnappliedPayment.objects.filter(reference=self.ref).count(), 1)
        self.client.force_authenticate(self.mgr)
        self.assertEqual(self.client.post(f'{BASE}{self.charter.id}/company-cancel/', {'reason': 'again'}, format='json').status_code, 409)
        self.assertEqual(UnappliedPayment.objects.filter(reference=self.ref).count(), 1)

    def test_two_paid_hires_cannot_share_one_bus_window(self):
        second = self.make(depart_at=self.charter.depart_at + timedelta(hours=1))
        self.hook()
        self.hook(ref=f'CHT-{second.id}-ABCDEFGHJK')
        self.assertEqual((self.st(), self.st(second)), ('confirmed', 'quoted'))
        self.assertEqual(UnappliedPayment.objects.get(reference=f'CHT-{second.id}-ABCDEFGHJK').status, 'refund_due')

    @patch('connect.paystack_extra.requests.post')
    def test_only_the_owner_pays_and_amount_is_the_server_quote(self, post):
        post.return_value = resp({'status': True, 'data': {'authorization_url': 'https://pay.test/x'}})
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post(f'{BASE}{self.charter.id}/pay/', {'amount': 1}, format='json').status_code, 404)
        self.assertEqual(self.client.post(f'{BASE}{self.charter.id}/verify/').status_code, 404)
        post.assert_not_called()
        self.client.force_authenticate(self.pax)
        self.client.post(f'{BASE}{self.charter.id}/pay/', {'amount': 1, 'quote_price': 1}, format='json')
        self.assertEqual(post.call_args.kwargs['json']['amount'], 2000000)

    def test_quote_authorisation_and_hostile_prices(self):
        url = f'{BASE}{self.charter.id}/quote/'
        for u in (self.pax, self.other, self.mgr2):
            self.client.force_authenticate(u)
            self.assertIn(self.client.post(url, {'price': '1', 'driver_id': self.driver.id}, format='json').status_code, (403, 404), u.username)
        self.client.force_authenticate(self.mgr)
        for bad in ('NaN', 'Infinity', '-5', '0', '0.99', '1000000.01', '1e9', '12.345', '', None, [], '1' * 400):
            r = self.client.post(url, {'price': bad, 'driver_id': self.driver.id}, format='json')
            self.assertLess(r.status_code, 500, repr(bad))
            if r.status_code == 200:
                self.assertLessEqual(CharterRequest.objects.get(pk=self.charter.pk).quote_price, Decimal('1000000.00'), repr(bad))
        r = self.client.post(url, {'price': '100', 'driver_id': self.driver.id}, format='json')
        self.assertEqual(self.client.post(url, {'price': '100', 'driver_id': 99999999}, format='json').status_code, 400)

    def test_paid_hire_cannot_be_requoted_or_declined_into_a_free_ride(self):
        self.hook()
        self.client.force_authenticate(self.mgr)
        self.assertEqual(self.client.post(f'{BASE}{self.charter.id}/quote/', {'price': '1', 'driver_id': self.driver.id}, format='json').status_code, 409)
        self.assertEqual(self.client.post(f'{BASE}{self.charter.id}/decline/', {'reason': 'nope nope'}, format='json').status_code, 409)
        self.assertEqual(CharterRequest.objects.get(pk=self.charter.pk).quote_price, Decimal('20000.00'))

    def test_cancel_inside_48h_is_refused_online(self):
        near = self.make(depart_at=timezone.now() + timedelta(hours=30))
        ref = f'CHT-{near.id}-ABCDEFGHJK'
        self.hook(ref=ref)
        self.client.force_authenticate(self.pax)
        self.assertEqual(self.client.post(f'{BASE}{near.id}/cancel/').status_code, 409)
        self.assertEqual(UnappliedPayment.objects.filter(reference=ref).count(), 0)
