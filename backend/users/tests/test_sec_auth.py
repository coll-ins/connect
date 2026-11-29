"""Breaker: authentication and account attacks (probe round)."""
import threading
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import Client, TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from companies.models import Company, Route
from drivers.models import Driver

User = get_user_model()
LOC = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
PW = 'Zx9-longer-pass'


def mk(username, phone, role='passenger', company=None, pw=PW, **kw):
    return User.objects.create_user(username=username, phone_number=phone, password=pw,
                                    role=role, company=company, **kw)


@override_settings(CACHES=LOC)
class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.co = Company.objects.create(name='A Co', areas_served='x')
        self.co2 = Company.objects.create(name='B Co', areas_served='x')

    def api(self, user=None):
        c = APIClient()
        if user:
            c.force_authenticate(user)
        c.raise_request_exception = False
        return c


class MassAssignment(Base):
    def test_signup_ignores_privileged_fields(self):
        r = Client().post('/api/users/signup/', {
            'phone_number': '0711777001', 'password': PW, 'name': 'Eve Mallory', 'accept_terms': True,
            'role': 'company_manager', 'company': self.co.id, 'is_staff': True, 'is_superuser': True,
            'is_active': True, 'boarded_count': 99, 'groups': [1], 'id': 1}, content_type='application/json')
        self.assertEqual(r.status_code, 201, r.content)
        u = User.objects.get(phone_number='+254711777001')
        self.assertEqual((u.role, u.company_id, u.is_staff, u.is_superuser, u.boarded_count),
                         ('passenger', None, False, False, 0))

    def test_profile_is_read_only(self):
        u = mk('p1', '+254711777002')
        for m in ('patch', 'put', 'post', 'delete'):
            r = getattr(self.api(u), m)('/api/users/profile/', {'role': 'company_manager', 'is_superuser': True}, format='json')
            self.assertEqual(r.status_code, 405, (m, r.status_code))
        u.refresh_from_db()
        self.assertEqual((u.role, u.is_superuser), ('passenger', False))

    def test_staff_create_ignores_flags(self):
        m = mk('m1', '+254711777003', 'company_manager', self.co)
        r = self.api(m).post('/api/users/company-staff/', {
            'phone_number': '0711777004', 'password': PW, 'role': 'company_operator', 'username': 'op1',
            'is_staff': True, 'is_superuser': True, 'company': self.co.id}, format='json')
        self.assertEqual(r.status_code, 201, r.content)
        u = User.objects.get(username='op1')
        self.assertEqual((u.is_staff, u.is_superuser, u.company_id), (False, False, self.co.id))

    def test_manager_cannot_cross_company_or_make_admin(self):
        m = mk('m2', '+254711777005', 'company_manager', self.co)
        other = mk('o2', '+254711777006', 'company_operator', self.co2)
        own = mk('o3', '+254711777007', 'company_operator', self.co)
        c = self.api(m)
        self.assertEqual(c.patch(f'/api/users/company-staff/{other.id}/', {'role': 'company_manager'}, format='json').status_code, 403)
        self.assertEqual(c.delete(f'/api/users/company-staff/{other.id}/').status_code, 403)
        for role in ('platform_admin', 'driver', 'passenger'):
            self.assertEqual(c.patch(f'/api/users/company-staff/{own.id}/', {'role': role}, format='json').status_code, 400, role)
        r = c.post('/api/users/company-staff/', {'phone_number': '0711777008', 'password': PW, 'role': 'company_operator', 'company': self.co2.id}, format='json')
        self.assertEqual(r.status_code, 403)

    def test_auditor_and_operator_cannot_write_staff(self):
        for role in ('company_auditor', 'company_operator'):
            u = mk(f'x{role}', '+254711777010' if role == 'company_auditor' else '+254711777011', role, self.co)
            tgt = mk(f't{role}', '+254711777012' if role == 'company_auditor' else '+254711777013', 'company_operator', self.co)
            c = self.api(u)
            self.assertEqual(c.post('/api/users/company-staff/', {'phone_number': '0711777019', 'password': PW, 'role': 'company_manager'}, format='json').status_code, 403)
            self.assertEqual(c.patch(f'/api/users/company-staff/{tgt.id}/', {'password': 'Evil-pass-99x'}, format='json').status_code, 403)
            self.assertEqual(c.delete(f'/api/users/company-staff/{tgt.id}/').status_code, 403)


class Enumeration(Base):
    def test_login_failures_are_indistinguishable(self):
        mk('real', '+254711777020')
        mk('off', '+254711777021').__class__.objects.filter(username='off').update(is_active=False)
        walk = User.objects.create_user(username='walk', phone_number='+254711777022', password=None)
        bodies = set()
        for phone, pw in (('0711777020', 'wrong-Pass-1x'), ('0711777999', PW), ('0711777021', PW), ('0711777022', PW)):
            r = Client().post('/api/users/login/', {'phone_number': phone, 'password': pw}, content_type='application/json')
            bodies.add((r.status_code, r.content))
        self.assertEqual(len(bodies), 1, bodies)

    def test_signup_taken_phone_looks_like_other_validation(self):
        # Spelling variants of a taken phone all get the same answer.
        mk('real2', '+254711777030')
        outs = set()
        for ph in ('0711777030', '+254711777030', '254711777030', '711777030'):
            r = Client().post('/api/users/signup/', {'phone_number': ph, 'password': PW, 'name': 'Zed Zed', 'accept_terms': True}, content_type='application/json')
            outs.add((r.status_code, r.content))
        self.assertEqual(len(outs), 1, outs)


class LoginThrottle(Base):
    def fail(self, phone, xff=None):
        extra = {'HTTP_X_FORWARDED_FOR': xff} if xff else {}
        return Client().post('/api/users/login/', {'phone_number': phone, 'password': 'bad-Pass-1x'},
                             content_type='application/json', **extra)

    def test_phone_spellings_share_one_counter(self):
        mk('v', '+254711777040')
        spellings = ['0711777040', '+254711777040', '254711777040', '711777040', '0711 777 040', '+254 0711777040',
                     '+254-711-777-040', ' 0711777040 ', '(0711) 777040', '+254(0)711777040', '2540711777040']
        for i in range(10):
            self.fail(spellings[i % len(spellings)])
        for s in spellings:
            r = Client().post('/api/users/login/', {'phone_number': s, 'password': PW}, content_type='application/json')
            self.assertEqual(r.status_code, 429, (s, r.status_code))

    def test_unicode_digits_cannot_log_in_or_dodge(self):
        mk('v2', '+254711777041')
        full = ''.join(chr(0xFF10 + int(d)) for d in '0711777041')
        r = Client().post('/api/users/login/', {'phone_number': full, 'password': PW}, content_type='application/json')
        self.assertEqual(r.status_code, 401)

    @override_settings(REST_FRAMEWORK={**__import__('django.conf', fromlist=['settings']).settings.REST_FRAMEWORK, 'NUM_PROXIES': 1})
    def test_xff_rotation_does_not_reset_client_counter_behind_one_proxy(self):
        mk('v3', '+254711777042')
        for i in range(10):
            self.fail('0711777042', xff=f'9.9.9.{i}, 10.0.0.1')   # last hop is the real client
        r = Client().post('/api/users/login/', {'phone_number': '0711777042', 'password': PW},
                          content_type='application/json', HTTP_X_FORWARDED_FOR='9.9.9.200, 10.0.0.1')
        self.assertEqual(r.status_code, 429)

    def test_correct_password_during_lockout_does_not_log_in(self):
        mk('v4', '+254711777043')
        for _ in range(10):
            self.fail('0711777043')
        c = Client()
        r = c.post('/api/users/login/', {'phone_number': '0711777043', 'password': PW}, content_type='application/json')
        self.assertEqual(r.status_code, 429)
        self.assertNotIn('sessionid', c.cookies)


class SessionHygiene(Base):
    def test_session_key_rotates_on_login_and_old_cookie_dies_on_logout(self):
        mk('s1', '+254711777050')
        c = Client()
        c.get('/api/users/csrf/')
        c.cookies['sessionid'] = 'attackerchosen0000000000000000000000'
        r = c.post('/api/users/login/', {'phone_number': '0711777050', 'password': PW}, content_type='application/json')
        self.assertEqual(r.status_code, 200)
        key = c.cookies['sessionid'].value
        self.assertNotEqual(key, 'attackerchosen0000000000000000000000')
        c2 = Client(); c2.cookies['sessionid'] = key
        self.assertEqual(c2.get('/api/users/profile/').status_code, 200)
        self.assertEqual(c.post('/api/users/logout/').status_code, 200)
        self.assertIn(c2.get('/api/users/profile/').status_code, (401, 403))

    def test_deactivated_user_session_dies_at_once(self):
        u = mk('s2', '+254711777051', 'company_operator', self.co)
        m = mk('s3', '+254711777052', 'company_manager', self.co)
        c = Client(); c.force_login(u)
        self.assertEqual(c.get('/api/users/profile/').status_code, 200)
        r = self.api(m).patch(f'/api/users/company-staff/{u.id}/', {'is_active': False}, format='json')
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn(c.get('/api/users/profile/').status_code, (401, 403))

    def test_staff_password_reset_kills_their_session(self):
        u = mk('s4', '+254711777053', 'company_operator', self.co)
        m = mk('s5', '+254711777054', 'company_manager', self.co)
        c = Client(); c.force_login(u)
        self.api(m).patch(f'/api/users/company-staff/{u.id}/', {'password': 'New-Secret-77x'}, format='json')
        self.assertIn(c.get('/api/users/profile/').status_code, (401, 403))


class CsrfSweep(Base):
    """Every session-authenticated mutating endpoint must refuse a request without a CSRF token."""

    def test_no_session_endpoint_skips_csrf(self):
        from django.urls import get_resolver
        import re
        u = mk('c1', '+254711777060')
        c = Client(enforce_csrf_checks=True)
        c.force_login(u)
        c.raise_request_exception = False
        seen, bad = 0, []

        def walk(patterns, prefix=''):
            for p in patterns:
                route = prefix + str(p.pattern)
                if hasattr(p, 'url_patterns'):
                    yield from walk(p.url_patterns, route)
                else:
                    yield route, p.callback

        for route, cb in walk(get_resolver().url_patterns):
            if (getattr(cb, 'csrf_exempt', False) and not hasattr(cb, 'cls')) or route.startswith('admin'):
                continue
            url = '/' + re.sub(r'<int:\w+>', '1', re.sub(r'<(slug|str):\w+>', 'x', route.replace('^', '').replace('$', '')))
            if '<' in url:
                continue
            for m in ('post', 'put', 'patch', 'delete'):
                r = getattr(c, m)(url, '{}', content_type='application/json')
                if r.status_code == 405:
                    continue
                seen += 1
                if r.status_code != 403 or b'CSRF' not in r.content:
                    bad.append((m, url, r.status_code, r.content[:60]))
        self.assertGreater(seen, 40)
        self.assertEqual(bad, [])


class Crashes(Base):
    """Hostile input must be a 4xx, never an unhandled 500."""

    def test_login_odd_types_and_nul(self):
        mk('k1', '+254711777070')
        bodies = [
            {'phone_number': '0711777070\x00', 'password': PW},
            {'phone_number': ['0711777070'], 'password': PW},
            {'phone_number': {'a': 1}, 'password': PW},
            {'phone_number': 711777070, 'password': 12345678},
            {'phone_number': '0711777070', 'password': {'x': 1}},
            {'phone_number': '0711777070', 'password': 'a\x00b'},
            {'phone_number': '9' * 100000, 'password': PW},
            {'phone_number': '0711777070', 'password': 'p' * 100000},
        ]
        crashed = []
        for b in bodies:
            r = Client(raise_request_exception=False).post('/api/users/login/', b, content_type='application/json')
            if r.status_code >= 500:
                crashed.append((str(b)[:50], r.status_code))
        self.assertEqual(crashed, [])

    def test_signup_odd_input(self):
        bodies = [
            {'phone_number': '0711777071\x00', 'password': PW, 'name': 'A B', 'accept_terms': True},
            {'phone_number': '0711777072', 'password': PW, 'name': 'A\x00B', 'accept_terms': True},
            {'phone_number': '0711777073', 'password': PW, 'name': 'A B', 'email': 'a\x00@b.co', 'accept_terms': True},
            {'phone_number': '0711777074', 'password': PW, 'name': 'A B', 'username': '\x00', 'accept_terms': True},
            {'phone_number': '0711777075', 'password': PW, 'name': 'A B', 'username': 'x' * 1000, 'accept_terms': True},
            {'phone_number': '0711777076', 'password': PW, 'name': 'A B', 'location': 'a\x00b', 'accept_terms': True},
            {'phone_number': ['0711777077'], 'password': [PW], 'name': 'A B', 'accept_terms': True},
            {'phone_number': '0711777078', 'password': PW, 'name': ['A B'], 'accept_terms': True},
            {'phone_number': '0711777079', 'password': PW, 'name': 'A B', 'email': ['x@y.co'], 'accept_terms': True},
        ]
        for b in bodies:
            cache.clear()
            r = Client(raise_request_exception=False).post('/api/users/signup/', b, content_type='application/json')
            self.assertLess(r.status_code, 500, (str(b)[:90], r.status_code))

    def test_staff_create_hostile(self):
        m = mk('k2', '+254711777080', 'company_manager', self.co)
        c = self.api(m)
        cases = [
            {'password': PW, 'role': 'company_operator'},                                   # no username, no phone
            {'password': PW, 'role': 'company_operator', 'phone_number': ''},
            {'password': PW, 'role': 'company_operator', 'phone_number': '', 'username': 'e1'},
            {'password': PW, 'role': 'company_operator', 'phone_number': '', 'username': 'e2'},  # second blank phone
            {'password': PW, 'role': 'company_operator', 'phone_number': 'x\x00y', 'username': 'e3'},
            {'password': PW, 'role': 'company_operator', 'username': 'e4\x00'},
            {'password': [PW], 'role': 'company_operator', 'phone_number': '0711777081'},
            {'password': PW, 'role': ['company_operator'], 'phone_number': '0711777082'},
        ]
        crashed = []
        for b in cases:
            r = c.post('/api/users/company-staff/', b, format='json')
            if r.status_code >= 500:
                crashed.append((b, r.status_code))
        self.assertEqual(crashed, [])

    def test_staff_phone_is_validated_like_every_other_phone(self):
        m = mk('k3', '+254711777090', 'company_manager', self.co)
        c = self.api(m)
        for bad in ('hello', '12345', '+٢٥٤٧١١٧٧٧٠٩١', '+254700000000'):
            r = c.post('/api/users/company-staff/', {'password': PW, 'role': 'company_operator',
                                                     'username': f'g{abs(hash(bad))}', 'phone_number': bad}, format='json')
            self.assertEqual(r.status_code, 400, (bad, r.status_code, r.content[:80]))


@override_settings(CACHES=LOC)
class ParallelBruteForce(TransactionTestCase):
    def test_parallel_wrong_passwords_cannot_outrun_the_10_failure_lockout(self):
        mk('pb', '+254711777100')
        results = []
        barrier = threading.Barrier(40)

        def hit():
            try:
                barrier.wait()
                r = Client().post('/api/users/login/', {'phone_number': '0711777100', 'password': 'bad-Pass-1x'},
                                  content_type='application/json')
                results.append(r.status_code)
            finally:
                connection.close()

        ts = [threading.Thread(target=hit) for _ in range(40)]
        [t.start() for t in ts]; [t.join() for t in ts]
        checked = results.count(401)
        self.assertLessEqual(checked, 12, f'{checked} password checks ran in one burst; the limit is 10')


class WalkInClaim(Base):
    def test_unverified_phone_cannot_inherit_someone_elses_history(self):
        from bookings.models import Booking
        from companies.models import Route, Trip
        from django.utils import timezone
        import datetime as dt
        route = Route.objects.create(company=self.co, name='R', start_point='A', end_point='B', price=Decimal('100'))
        d = Driver.objects.create(name='D', phone_number='+254700000001', bus_number='K1', company=self.co)
        trip = Trip.objects.create(route=route, driver=d, capacity=10, status='scheduled',
                                   departure_at=timezone.now() + dt.timedelta(days=1))
        victim = User.objects.create_user(username='walkin_254711777110', phone_number='+254711777110', password=None)
        Booking.objects.create(user=victim, route=route, trip=trip, driver=d, pickup_location='Stage',
                               seats=1, total_amount=Decimal('100'), status='confirmed')
        # An attacker who merely knows the number signs up with it: no SMS code, no proof of ownership.
        c = Client()
        r = c.post('/api/users/signup/', {'phone_number': '0711777110', 'password': PW, 'name': 'Mal Lory', 'accept_terms': True},
                   content_type='application/json')
        self.assertEqual(r.status_code, 400, 'attacker was handed the victim\'s account: %s' % r.content[:100])


class SquatAndLockout(Base):
    def test_anyone_can_block_a_phones_real_owner_from_signing_up(self):
        # 5/hour per phone counts attempts, not successes: 5 junk requests lock the real owner out.
        for i in range(5):
            Client().post('/api/users/signup/', {'phone_number': '0711777120', 'password': 'x'},
                          content_type='application/json', REMOTE_ADDR=f'10.1.0.{i}')
        r = Client().post('/api/users/signup/', {'phone_number': '0711777120', 'password': PW, 'name': 'Real Owner', 'accept_terms': True},
                          content_type='application/json', REMOTE_ADDR='10.1.0.99')
        self.assertEqual(r.status_code, 201, r.content[:100])

    def test_passenger_cannot_pre_register_a_drivers_phone_to_block_onboarding(self):
        m = mk('sq', '+254711777130', 'company_manager', self.co)
        Client().post('/api/users/signup/', {'phone_number': '0711777131', 'password': PW, 'name': 'Rival Co', 'accept_terms': True},
                      content_type='application/json')
        r = self.api(m).post('/api/drivers/', {'name': 'Real Driver', 'phone_number': '0711777131', 'password': PW,
                                                'bus_number': 'KAA 1A'}, format='json')
        self.assertIn(r.status_code, (200, 201), r.content[:120])


class AdminSignup(TestCase):
    @override_settings(ALLOW_ADMIN_SIGNUP=True, CACHES=LOC)
    def test_admin_code_guessing_is_throttled(self):
        codes = []
        for i in range(60):
            r = Client().post('/api/users/admin-signup/', {'admin_code': f'guess{i}', 'phone_number': '0711777140', 'password': PW, 'name': 'A B'},
                              content_type='application/json')
            codes.append(r.status_code)
        self.assertIn(429, codes, 'unlimited admin-code guesses: %s' % set(codes))


class UsernameSquat(Base):
    def test_chosen_signup_username_cannot_block_the_platform_admin_bootstrap(self):
        import io
        import os
        from unittest import mock
        from django.core.management import call_command
        from users.management.commands.ensure_superuser import Command
        # Default admin username is derivable from ADMIN_PHONE: admin + last 9 digits.
        r = Client().post('/api/users/signup/', {'phone_number': '0711777150', 'password': PW, 'name': 'Sq Uatter',
                                                 'username': 'admin711777151', 'accept_terms': True}, content_type='application/json')
        self.assertEqual(r.status_code, 201, r.content[:100])
        cmd = Command()
        with mock.patch.dict(os.environ, {'ADMIN_PHONE': '0711777151', 'ADMIN_PASSWORD': 'Adm1n-Strong-Pass!', 'ADMIN_USERNAME': ''}):
            call_command(cmd, stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(cmd.outcome, 'ready', 'a self-chosen username stopped the admin from being created')

    def test_chosen_signup_username_cannot_block_staff_creation_for_a_free_phone(self):
        m = mk('us', '+254711777160', 'company_manager', self.co)
        Client().post('/api/users/signup/', {'phone_number': '0711777161', 'password': PW, 'name': 'Sq Uatter',
                                             'username': 'user_254711777162', 'accept_terms': True}, content_type='application/json')
        r = self.api(m).post('/api/users/company-staff/', {'phone_number': '0711777162', 'password': PW, 'role': 'company_operator'}, format='json')
        self.assertEqual(r.status_code, 201, r.content[:100])
