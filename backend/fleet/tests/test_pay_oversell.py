"""USSD seats are sold seats: the booking paths and the USSD menu count the same ones, under the
same trip row lock. The races run on PostgreSQL only (SQLite serialises every write)."""
import unittest
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from bookings.services import seats_taken
from companies.models import Trip
from fleet import pay
from fleet.models import UssdPayment

from .test_pay import PHONE, PayWorld
from .test_queue_races import race

D = Decimal

class SaleWorld(PayWorld):
    """A scheduled trip a passenger can book online, on the conductor's bus."""

    def setUp(self):
        super().setUp()
        # patched for the whole test: patching inside racing threads is not thread-safe
        self.enterContext(mock.patch('fleet.daraja.stk_push', return_value=('MR1', 'ws_CO_1')))
        self.sale = Trip.objects.create(route=self.route, driver=self.driver, bus=self.driver.bus, capacity=14,
                                        status='scheduled', departure_at=timezone.now() + timedelta(hours=3))
        self.rider = get_user_model().objects.create_user(
            username='rider', password='pw-123456x', phone_number='+254744000001', role='passenger')

    def ussd(self, seats, status='paid', checkout=None, **extra):
        for left in range(seats, 0, -9):   # a row holds 1 to 9 seats
            self._n += 1
            row = self.payment(status=status, seats=min(left, 9), trip=self.sale,
                               checkout=f'{checkout or "ws_u"}{self._n}', **extra)
        return row

    def book_online(self, seats=1, user=None):
        client = APIClient()
        client.force_authenticate(user or self.rider)
        return client.post('/api/bookings/create/', {'trip_id': self.sale.pk, 'seats': seats,
                                                     'pickup_stage_id': self.stage.pk}, format='json')

    def dial_in(self, seats, session='S9'):
        return pay.start_payment(self.driver.bus, self.sale, self.stage, self.end, D(70), seats, '254712345678',
                                 session)


class UssdSeatCountTests(SaleWorld, TestCase):
    def test_paid_and_fresh_pending_count_others_do_not(self):
        self.ussd(2, 'paid')
        self.ussd(3, 'pending', checkout='ws_p', age_min=5)
        self.ussd(4, 'failed', checkout='ws_f')
        self.ussd(5, 'expired', checkout='ws_e')
        self.ussd(6, 'pending', checkout='ws_old', age_min=61)   # past the sweep's hour: holds nothing
        self.assertEqual(seats_taken(self.sale), 5)

    def test_online_booking_cannot_take_seats_a_ussd_passenger_paid(self):
        self.ussd(13)
        self.assertEqual(self.book_online(2).status_code, 400)
        self.assertEqual(self.book_online(1).status_code, 201)

    def test_walk_in_cannot_take_seats_a_ussd_passenger_paid(self):
        Trip.objects.filter(pk=self.sale.pk).update(status='boarding')
        self.ussd(14, 'pending', checkout='ws_p')
        staff = self.staff('company_manager')
        r = self.api(staff).post(f'/api/bookings/walk-in/{self.sale.pk}/',
                                 {'seats': 1, 'phone_number': '+254755000001'}, format='json')
        self.assertEqual(r.status_code, 400, r.content)
        self.assertIn('Not enough seats', r.json()['error'])

    def test_trip_list_shows_ussd_seats_as_booked(self):
        self.ussd(4)
        r = APIClient().get(f'/api/companies/trips/?route_id={self.route.pk}')
        body = r.json()
        rows = body.get('results', []) if isinstance(body, dict) else body
        mine = [t for t in rows if t.get('id') == self.sale.pk]
        self.assertTrue(mine, r.content[:200])
        self.assertEqual(mine[0]['booked_seats'], 4)

    def test_menu_refuses_when_online_bookings_took_the_seats(self):
        self.book(self.sale, 13, pay='confirmed', booking='confirmed', board=False)
        with self.assertRaises(pay.PayError):
            self.dial_in(2)
        self.assertEqual(UssdPayment.objects.count(), 0)
        self.assertEqual(self.dial_in(1).seats, 1)


@unittest.skipUnless(connection.vendor == 'postgresql', 'needs real row locks')
class UssdSeatRaceTests(SaleWorld, TransactionTestCase):
    def test_ussd_and_online_race_for_the_last_seat(self):
        self.ussd(13)

        def ussd_try():
            try:
                self.dial_in(1, session='R1')
                return 'ussd'
            except pay.PayError:
                return 'refused'

        results, errors = race([ussd_try, lambda: self.book_online(1).status_code])
        self.assertEqual(errors, [])
        winners = [r for r in results if r in ('ussd', 201)]
        self.assertEqual(len(winners), 1, results)
        self.assertEqual(seats_taken(self.sale), 14)

    def test_two_ussd_buyers_one_last_seat(self):
        self.ussd(13)

        def go(session):
            def run():
                try:
                    self.dial_in(1, session=session)
                    return 'ok'
                except pay.PayError:
                    return 'refused'
            return run

        results, errors = race([go('A'), go('B')])
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), ['ok', 'refused'])
        self.assertEqual(seats_taken(self.sale), 14)
