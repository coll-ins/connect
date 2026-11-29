"""Signup phone proof: the SMS code for walk-in phones, and SIGNUP_OTP_REQUIRED for everyone."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

User = get_user_model()
LOC = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}
BODY = {'password': 'Zx9-longer-pass', 'name': 'Alice Wanjiru', 'accept_terms': True}
SEND = 'notifications.sms.send_signup_code_sms'


@override_settings(CACHES=LOC)
class SignupCode(TestCase):
    def setUp(self):
        cache.clear()
        self.walk_in = User.objects.create_user(username='walkin_254722000111', phone_number='+254722000111', password=None)
        self.c = APIClient()

    def ask(self, phone):
        with mock.patch(SEND) as sms:
            r = self.c.post('/api/users/signup/code/', {'phone_number': phone}, format='json')
        return r, (sms.call_args.args[1] if sms.called else None)

    def signup(self, phone='0722000111', **extra):
        return self.c.post('/api/users/signup/', {'phone_number': phone, **BODY, **extra}, format='json')

    def test_walk_in_phone_needs_a_code_and_history_is_not_attached_without_one(self):
        r = self.signup()
        self.assertEqual(r.status_code, 400)
        self.assertTrue(r.json()['code_required'])
        self.assertIn('code', r.json()['error'])
        self.assertEqual(self.signup(code='123456').status_code, 400)
        self.walk_in.refresh_from_db()
        self.assertFalse(self.walk_in.has_usable_password())

    def test_the_right_code_claims_once_and_is_cached_hashed(self):
        r, code = self.ask('0722000111')
        self.assertEqual(r.status_code, 200)
        self.assertRegex(code, r'^\d{6}$')
        self.assertNotIn(code, str(cache.get('signup_otp:722000111')))
        self.assertEqual(self.signup(code=code).status_code, 201)
        self.assertEqual(User.objects.get(phone_number='+254722000111').pk, self.walk_in.pk)
        self.assertEqual(self.signup(code=code).status_code, 400)       # used up

    def test_five_wrong_tries_kill_the_code(self):
        _, code = self.ask('0722000111')
        wrong = '000000' if code != '000000' else '111111'
        for _ in range(5):
            self.assertEqual(self.signup(code=wrong).status_code, 400)
        self.assertEqual(self.signup(code=code).status_code, 400)
        self.walk_in.refresh_from_db()
        self.assertFalse(self.walk_in.has_usable_password())

    def test_a_new_code_replaces_the_old_one(self):
        _, first = self.ask('0722000111')
        _, second = self.ask('0722000111')
        if first != second:
            self.assertEqual(self.signup(code=first).status_code, 400)
        self.assertEqual(self.signup(code=second).status_code, 201)

    def test_no_text_for_a_new_or_taken_number_and_the_answer_is_the_same(self):
        User.objects.create_user(username='real', phone_number='+254722000222', password='pw-123456')
        bodies = set()
        for phone in ('0722000999', '0722000222', '0722000111'):
            r, _ = self.ask(phone)
            bodies.add((r.status_code, r.content))
        self.assertEqual(len(bodies), 1)
        self.assertEqual(self.ask('0722000999')[1], None)
        self.assertEqual(self.ask('0722000222')[1], None)

    def test_bad_phone_is_400_and_requests_are_limited_per_phone(self):
        self.assertEqual(self.ask('hello')[0].status_code, 400)
        self.assertEqual(self.ask('+441234567890')[0].status_code, 400)
        codes = [self.ask('0722000111')[0].status_code for _ in range(6)]
        self.assertEqual(codes[-1], 429)

    def test_junk_posts_do_not_lock_the_owner_out_of_signup(self):
        for i in range(8):
            self.c.post('/api/users/signup/', {'phone_number': '0722000555', 'password': 'x'}, format='json')
        self.assertEqual(self.signup('0722000555').status_code, 201)

    def test_chosen_username_is_ignored(self):
        r = self.signup('0722000556', username='admin722000556')
        self.assertEqual(r.json()['user']['username'], 'user_254722000556')


@override_settings(CACHES=LOC, SIGNUP_OTP_REQUIRED=True)
class SignupCodeRequired(TestCase):
    def setUp(self):
        cache.clear()
        self.c = APIClient()

    def test_every_signup_needs_the_code(self):
        with mock.patch(SEND) as sms:
            self.assertEqual(self.c.post('/api/users/signup/code/', {'phone_number': '0722000777'}, format='json').status_code, 200)
        code = sms.call_args.args[1]
        r = self.c.post('/api/users/signup/', {'phone_number': '0722000777', **BODY}, format='json')
        self.assertEqual((r.status_code, r.json().get('code_required')), (400, True))
        self.assertFalse(User.objects.filter(phone_number='+254722000777').exists())
        r = self.c.post('/api/users/signup/', {'phone_number': '0722000777', **BODY, 'code': code}, format='json')
        self.assertEqual(r.status_code, 201)

    def test_a_code_for_one_phone_does_not_work_for_another(self):
        with mock.patch(SEND) as sms:
            self.c.post('/api/users/signup/code/', {'phone_number': '0722000777'}, format='json')
        r = self.c.post('/api/users/signup/', {'phone_number': '0722000778', **BODY, 'code': sms.call_args.args[1]}, format='json')
        self.assertEqual(r.status_code, 400)

    def test_a_taken_phone_gets_no_text_and_the_usual_answer(self):
        User.objects.create_user(username='real', phone_number='+254722000888', password='pw-123456')
        with mock.patch(SEND) as sms:
            self.c.post('/api/users/signup/code/', {'phone_number': '0722000888'}, format='json')
        self.assertFalse(sms.called)
        r = self.c.post('/api/users/signup/', {'phone_number': '0722000888', **BODY}, format='json')
        self.assertEqual(r.status_code, 400)
        self.assertNotIn('code_required', r.json())
