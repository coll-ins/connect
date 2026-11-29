"""Breaker: production-shaped (DEBUG=False) behaviour of auth surfaces, run in a throwaway subprocess."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

BACKEND_DIR = Path(__file__).resolve().parent.parent

PROD_ENV = {
    'DEBUG': 'False', 'SECRET_KEY': 'x' * 64, 'PAYSTACK_SECRET_KEY': 'sk_test_x', 'BEHIND_TLS_PROXY': 'True',
    'NUM_PROXIES': '1', 'ALLOWED_HOSTS': 'connect.example.com', 'CORS_ALLOWED_ORIGINS': 'https://connect.example.com',
    'FRONTEND_URL': 'https://connect.example.com', 'ADMIN_ALERT_PHONE_NUMBERS': '+254700000000',
    'ADMIN_SIGNUP_CODE': 'a-long-random-admin-signup-code-123', 'REDIS_URL': 'redis://127.0.0.1:6379/0',
    'REDIS_CACHE_URL': 'redis://127.0.0.1:6379/1', 'AT_API_KEY': 'live_key_x', 'AT_USERNAME': 'connect',
    'CRON_SECRET': 'c' * 32,
}

SCRIPT = r'''
import json, os, sys
sys.path.insert(0, sys.argv[1])
os.environ["DJANGO_SETTINGS_MODULE"] = "connect.settings"
import django; django.setup()
from django.conf import settings
from django.core.management import call_command
from django.test import Client, override_settings
LOC = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
out = {}
with override_settings(CACHES=LOC):
    call_command("migrate", verbosity=0)
    from django.contrib.auth import get_user_model
    U = get_user_model()
    U.objects.create_user(username="p", password="Zx9-longer-pass", phone_number="+254711555001")
    H = dict(HTTP_HOST="connect.example.com", HTTP_X_FORWARDED_PROTO="https", HTTP_ORIGIN="https://connect.example.com")
    c = Client(enforce_csrf_checks=True, raise_request_exception=False)
    r = c.get("/api/users/csrf/", **H)
    tok = r.json()["csrfToken"]
    out["csrf_cookie"] = {k: dict(v) for k, v in c.cookies.items()}
    r = c.post("/api/users/login/", {"phone_number": "0711555001", "password": "Zx9-longer-pass"},
               content_type="application/json", HTTP_X_CSRFTOKEN=tok, **H)
    out["login"] = r.status_code
    out["session_cookie"] = {k: dict(v) for k, v in c.cookies.items() if k == "sessionid"}
    out["admin"] = Client(raise_request_exception=False).get("/admin/login/", **H).status_code
    out["admin_signup"] = Client(raise_request_exception=False).post(
        "/api/users/admin-signup/", {"admin_code": settings.ADMIN_SIGNUP_CODE}, content_type="application/json", **H).status_code
    out["http_redirects"] = Client(raise_request_exception=False).get("/api/users/csrf/", HTTP_HOST="connect.example.com").status_code
    out["bad_host"] = Client(raise_request_exception=False).get("/api/health/", HTTP_HOST="evil.example", HTTP_X_FORWARDED_PROTO="https").status_code
    out["diag_anon"] = Client(raise_request_exception=False).get("/api/system/diagnostics/", **H).status_code
    r = Client(raise_request_exception=False).post("/api/users/login/", "{bad", content_type="application/json", **H)
    out["bad_json_body"] = r.content.decode()[:200]
    out["settings"] = {"session_age": settings.SESSION_COOKIE_AGE, "csrf_httponly": settings.CSRF_COOKIE_HTTPONLY,
                       "session_httponly": settings.SESSION_COOKIE_HTTPONLY, "token_auth": "rest_framework.authentication.TokenAuthentication" in
                       settings.REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"], "debug": settings.DEBUG}
print("RESULT" + json.dumps(out))
'''


class ProdAuthSurface(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if k not in PROD_ENV}
            env.update(PROD_ENV, DATABASE_URL=f'sqlite:///{tmp}/prod.sqlite3')
            res = subprocess.run([sys.executable, '-c', SCRIPT, str(BACKEND_DIR)], cwd=BACKEND_DIR, env=env,
                                 capture_output=True, text=True, timeout=240)
        line = [ln for ln in res.stdout.splitlines() if ln.startswith('RESULT')]
        assert line, res.stderr[-1500:]
        cls.out = json.loads(line[0][6:])

    def test_session_cookie_is_secure_httponly_lax(self):
        self.assertEqual(self.out['login'], 200)
        c = self.out['session_cookie']['sessionid']
        self.assertTrue(c['secure'])
        self.assertTrue(c['httponly'])
        self.assertEqual(c['samesite'], 'Lax')

    def test_csrf_cookie_is_secure(self):
        c = self.out['csrf_cookie']['csrftoken']
        self.assertTrue(c['secure'])
        self.assertEqual(c['samesite'], 'Lax')

    def test_admin_and_admin_signup_are_not_exposed(self):
        self.assertEqual(self.out['admin'], 404)
        self.assertEqual(self.out['admin_signup'], 404)

    def test_no_token_auth_and_debug_off(self):
        self.assertFalse(self.out['settings']['token_auth'])
        self.assertFalse(self.out['settings']['debug'])

    def test_plain_http_is_redirected_and_foreign_host_refused(self):
        self.assertEqual(self.out['http_redirects'], 301)
        self.assertEqual(self.out['bad_host'], 400)

    def test_diagnostics_need_login_and_bad_json_leaks_nothing(self):
        self.assertEqual(self.out['diag_anon'], 401)
        self.assertNotIn('Traceback', self.out['bad_json_body'])
