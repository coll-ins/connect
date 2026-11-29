from pathlib import Path
from dotenv import load_dotenv
import os
import dj_database_url

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

# Enforce secure secret key in production
DEBUG = os.getenv('DEBUG', 'False').lower() == 'true'
APP_ENVIRONMENT = os.getenv(
    'APP_ENVIRONMENT',
    'development' if DEBUG else 'production',
).strip().lower()

SECRET_KEY = os.getenv('SECRET_KEY')
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = 'django-insecure-development-key-123456789'
    else:
        raise ValueError("CRITICAL: SECRET_KEY environment variable must be set in production.")

ALLOWED_HOSTS = [
    host.strip()
    for host in os.getenv(
        'ALLOWED_HOSTS',
        'localhost,127.0.0.1,testserver'
    ).split(',')
    if host.strip()
]

INSTALLED_APPS = [
    'daphne',
    'channels',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    'rest_framework',
    'deliveries',
    'charters',
    'corsheaders',

    'users',
    'companies',
    'bookings',
    'drivers',
    'buses',
    'wallets',
    'fleet',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.gzip.GZipMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'connect.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR.parent / 'frontend'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'connect.wsgi.application'
ASGI_APPLICATION = 'connect.asgi.application'

# Live-location push. In-memory works for one server process only.
# Set REDIS_URL (e.g. redis://127.0.0.1:6379) to share it across processes.
import os as _os
_REDIS_URL = _os.environ.get('REDIS_URL')
if _REDIS_URL:
    CHANNEL_LAYERS = {
        'default': {
            'BACKEND': 'channels_redis.core.RedisChannelLayer',
            'CONFIG': {'hosts': [_REDIS_URL]},
        },
    }
else:
    CHANNEL_LAYERS = {
        'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'},
    }

# Flexible database configuration (SQLite locally, dynamic URL in production)
DATABASES = {
    'default': dj_database_url.config(
        default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}",
        conn_max_age=600
    )
}

DATABASES['default']['CONN_HEALTH_CHECKS'] = True
DATABASES['default']['DISABLE_SERVER_SIDE_CURSORS'] = True

AUTH_USER_MODEL = 'users.CustomUser'

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.SessionAuthentication',  # Mandatory for Django Admin access
        'rest_framework.authentication.TokenAuthentication',    # (Or JWT authentication if you use it)
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_PARSER_CLASSES': [
        'connect.parsers.ObjectJSONParser',
        'rest_framework.parsers.FormParser',
        'rest_framework.parsers.MultiPartParser',
    ],
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': '120/minute',
        'user': '300/minute',
            'driver_location': '60/minute',
        'boarding_verify': '5/minute',
    }
}

CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        'CORS_ALLOWED_ORIGINS',
        'http://localhost:5500,'
        'http://127.0.0.1:5500,'
        'http://localhost:8000,'
        'http://127.0.0.1:8000,'
        'http://localhost:5173,'
        'http://127.0.0.1:5173,'
        'http://localhost:5174,'
        'http://127.0.0.1:5174,'
        'http://localhost:5175,'
        'http://127.0.0.1:5175',
    ).split(',')
    if origin.strip()
]

CORS_ALLOW_CREDENTIALS = True
FRONTEND_URL = os.getenv('FRONTEND_URL', 'http://localhost:5173')

CSRF_TRUSTED_ORIGINS = CORS_ALLOWED_ORIGINS
CORS_ALLOWED_ORIGIN_REGEXES = [
    r'^https?://(localhost|127\.0\.0\.1|192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}):5173$',
]

# Email is optional; reports remain available in-app when SMTP is not configured.
EMAIL_HOST = os.getenv('EMAIL_HOST', '')
EMAIL_PORT = int(os.getenv('EMAIL_PORT', '587'))
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '')
EMAIL_USE_TLS = os.getenv('EMAIL_USE_TLS', 'True').lower() == 'true'
EMAIL_USE_SSL = os.getenv('EMAIL_USE_SSL', 'False').lower() == 'true'
DEFAULT_FROM_EMAIL = os.getenv('DEFAULT_FROM_EMAIL', '')

# Static files
STATIC_URL = '/static/'

LEGACY_FRONTEND_STATIC = BASE_DIR.parent / 'frontend' / 'static'
STATICFILES_DIRS = [LEGACY_FRONTEND_STATIC] if LEGACY_FRONTEND_STATIC.exists() else []

STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')

STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

TIME_ZONE = 'Africa/Nairobi'
USE_TZ = True

# Africa's Talking settings
AT_USERNAME = os.getenv('AT_USERNAME', 'sandbox')
AT_API_KEY = os.getenv('AT_API_KEY', '')

# True: every signup must confirm its phone with an SMS code (stops number
# squatting). False: only a phone that holds a walk-in account needs one.
SIGNUP_OTP_REQUIRED = os.getenv('SIGNUP_OTP_REQUIRED', 'False').lower() == 'true'

# Critical environment variables validation
ADMIN_SIGNUP_CODE = os.getenv('ADMIN_SIGNUP_CODE')
if not ADMIN_SIGNUP_CODE:
    raise ValueError("CRITICAL: ADMIN_SIGNUP_CODE environment variable must be set.")

ADMIN_ALERT_PHONE_NUMBERS = [
    number.strip()
    for number in os.getenv(
        'ADMIN_ALERT_PHONE_NUMBERS',
        ''
    ).split(',')
    if number.strip()
]

PAYSTACK_SECRET_KEY = os.getenv('PAYSTACK_SECRET_KEY')
if not PAYSTACK_SECRET_KEY:
    if DEBUG:
        PAYSTACK_SECRET_KEY = 'sk_test_fallback_key_for_local_dev'
    else:
        raise ValueError("CRITICAL: PAYSTACK_SECRET_KEY environment variable must be set in production.")

    # Force Django to look back at the admin dashboard upon successful admin panel auth
LOGIN_REDIRECT_URL = '/admin/'
LOGOUT_REDIRECT_URL = '/admin/'


# Installed app: people stay signed in like a ride app (Django's default is 14 days).
SESSION_COOKIE_AGE = 60 * 60 * 24 * 90

# --- production security ---
# Only active when DEBUG is off (i.e. on the live server).
if not DEBUG:
    SECURE_SSL_REDIRECT = os.getenv('SECURE_SSL_REDIRECT', 'True').lower() == 'true'
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = int(
        os.getenv('SECURE_HSTS_SECONDS', '31536000')
    )
    SECURE_HSTS_INCLUDE_SUBDOMAINS = (
        os.getenv(
            'SECURE_HSTS_INCLUDE_SUBDOMAINS',
            'False'
        ).lower() == 'true'
    )
    SECURE_HSTS_PRELOAD = (
        os.getenv(
            'SECURE_HSTS_PRELOAD',
            'False'
        ).lower() == 'true'
    )


CROSS_SITE_COOKIE_AUTH = (
    os.getenv('CROSS_SITE_COOKIE_AUTH', 'False').lower() == 'true'
)
if CROSS_SITE_COOKIE_AUTH:
    if DEBUG:
        raise ValueError(
            'CROSS_SITE_COOKIE_AUTH requires HTTPS and DEBUG=False.'
        )
    SESSION_COOKIE_SAMESITE = 'None'
    CSRF_COOKIE_SAMESITE = 'None'


# Self-service platform-admin signup. On for local dev, off by default in
# production: create the first admin with `manage.py createsuperuser`.
# The Django admin is mounted only when asked for in production.
ADMIN_SITE_ENABLED = os.getenv(
    'ADMIN_SITE_ENABLED', 'True' if DEBUG else 'False'
).lower() == 'true'

ALLOW_ADMIN_SIGNUP = os.getenv(
    'ALLOW_ADMIN_SIGNUP', 'True' if DEBUG else 'False'
).lower() == 'true'


# Throttle counters must be shared across workers and survive restarts.
REDIS_CACHE_URL = (
    os.getenv('REDIS_CACHE_URL', '').strip()
    or _REDIS_URL
)

if REDIS_CACHE_URL:
    CACHES = {
        'default': {
            'BACKEND': (
                'django.core.cache.backends.redis.RedisCache'
            ),
            'LOCATION': REDIS_CACHE_URL,
        }
    }
else:
    CACHES = {
        'default': {
            'BACKEND': (
                'django.core.cache.backends.db.DatabaseCache'
            ),
            'LOCATION': 'django_cache',
        }
    }


# --- round-2 hardening ---
# Sessions + CSRF are the only auth in use (rest_framework.authtoken is not installed).
REST_FRAMEWORK['DEFAULT_PARSER_CLASSES'] = [
    'connect.parsers.ObjectJSONParser',
    'rest_framework.parsers.FormParser',
    'rest_framework.parsers.MultiPartParser',
]
REST_FRAMEWORK['DEFAULT_AUTHENTICATION_CLASSES'] = [
    'rest_framework.authentication.SessionAuthentication',
]
# 0 = never trust X-Forwarded-For. Set NUM_PROXIES=1 in production behind nginx.
REST_FRAMEWORK['NUM_PROXIES'] = int(os.getenv('NUM_PROXIES', '0'))

if not DEBUG:
    # Private-network CORS is for local development only.
    CORS_ALLOWED_ORIGIN_REGEXES = []
    # NUM_PROXIES must be explicit: left at 0 behind a proxy, every client
    # shares the proxy's IP and per-IP login/anon throttles stop working.
    # One error naming every missing variable, so a first deploy is not a loop of
    # fix-one-redeploy-find-the-next.
    _missing = [
        _required for _required in (
            'ALLOWED_HOSTS', 'CORS_ALLOWED_ORIGINS', 'FRONTEND_URL', 'DATABASE_URL',
            'NUM_PROXIES', 'REDIS_URL', 'AT_API_KEY', 'ADMIN_ALERT_PHONE_NUMBERS',
        )
        if not (os.getenv(_required) or '').strip()
    ]
    if _missing:
        raise ValueError(
            'CRITICAL: missing required environment variables in production: '
            + ', '.join(_missing) + '. See backend/.env.example.'
        )
    if REST_FRAMEWORK['NUM_PROXIES'] < 1:
        raise ValueError(
            'CRITICAL: NUM_PROXIES must be 1 or more in production '
            '(the app always runs behind a proxy or load balancer).'
        )
    if not ADMIN_ALERT_PHONE_NUMBERS:
        raise ValueError(
            'CRITICAL: ADMIN_ALERT_PHONE_NUMBERS must be set in production '
            '(unapplied payments are reported there).'
        )

REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['login_ip'] = '60/minute'
REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['signup_ip'] = '20/hour'
REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['signup_code'] = '5/hour'
REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['signup_code_ip'] = '20/hour'
REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['admin_signup'] = '10/hour'
REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['delete_account'] = '5/hour'
REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['bus_reroute'] = '12/minute'
REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['mpesa_push'] = '10/hour'
REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['fleet_public'] = '60/minute'
REST_FRAMEWORK['DEFAULT_THROTTLE_RATES']['platform_review'] = '60/minute'

from decimal import Decimal
PLATFORM_FEE_PER_SEAT = Decimal("30.00")  # KES the platform keeps per seat
PLATFORM_CHARTER_FEE_PERCENT = Decimal("10.00")  # percent of a completed bus-hire quote kept by the platform
PLATFORM_PARCEL_FEE_PERCENT = Decimal("10.00")  # percent of a delivered parcel price kept by the platform

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
     'OPTIONS': {'min_length': 8}},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
    {'NAME': 'users.validators.PasswordComplexityValidator'},
]

import sys
if 'test' in sys.argv:
    # Tests only: fast hashing makes the suite several times quicker.
    PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

# Bump when the Terms/Privacy text changes materially (and LAST_UPDATED in frontend src/legal/business.js).
TERMS_VERSION = '2026-11-09'
MAX_PENDING_BOOKINGS_PER_USER = 3   # unpaid bookings one user may hold at once
# Launch is M-Pesa/card only. Cash stays off until CASH_ENABLED=true, and even
# then only for proven riders: 30+ finished trips, 95%+ boarded (at most one
# no-show in 30) and an account at least 60 days old, so trips can't be farmed fast.
CASH_ENABLED = os.getenv('CASH_ENABLED', 'false').lower() == 'true'
CASH_MIN_TRIPS = int(os.getenv('CASH_MIN_TRIPS', '30'))
CASH_MIN_INTEGRITY = float(os.getenv('CASH_MIN_INTEGRITY', '95'))
CASH_MIN_ACCOUNT_DAYS = int(os.getenv('CASH_MIN_ACCOUNT_DAYS', '60'))
# Up to this many minutes before departure a passenger may cancel for a full
# refund or move to another bus on the route. After it the seat is committed:
# no moves, and cancelling refunds 50%.
BOOKING_CHANGE_CUTOFF_MINUTES = int(os.getenv('BOOKING_CHANGE_CUTOFF_MINUTES', '15'))
PENDING_BOOKING_TTL_MINUTES = 20    # expire_pending_bookings cancels unpaid bookings older than this
MAX_SEATS_PER_BOOKING = 6          # seats in one booking, on every path that creates one
MAX_PENDING_SEATS_PER_TRIP = 6     # unpaid seats one user may hold on one trip
PAYMENT_HOLD_MINUTES = 10          # a pending booking holds its seat this long (never extended)
CASH_PENDING_TTL_MINUTES = 20       # pay-at-stage bookings get this long instead
TRIP_AUTO_CLOSE_AFTER_HOURS = int(os.getenv('TRIP_AUTO_CLOSE_AFTER_HOURS', '12'))


# --- tunables read by other packages with getattr; every one is an env var so the
# Render dashboard can change it without a deploy. Money flags default OFF. ---
def _env_flag(name):
    raw = os.getenv(name, 'False').strip().lower()
    if raw not in ('true', 'false'):
        # A typo like "yes" must not silently leave a money feature off (or on).
        raise ValueError(f'CRITICAL: {name} must be true or false, got {raw!r}.')
    return raw == 'true'


def _env_number(name, default, cast=int):
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = cast(raw.strip())
    except (ValueError, ArithmeticError):
        raise ValueError(f'CRITICAL: {name} must be a number, got {raw!r}.') from None
    if value <= 0:
        raise ValueError(f'CRITICAL: {name} must be greater than 0, got {raw!r}.')
    return value


PAYMENT_ARRIVAL_TOLERANCE_SECONDS = _env_number('PAYMENT_ARRIVAL_TOLERANCE_SECONDS', 60)
PAYMENT_STATUS_VERIFY_TIMEOUT_SECONDS = _env_number('PAYMENT_STATUS_VERIFY_TIMEOUT_SECONDS', 10)
BOOKING_CUTOFF_MAX_MINUTES = _env_number('BOOKING_CUTOFF_MAX_MINUTES', 240)

# Driver GPS: a fix older than this is ignored (the 50 m accuracy limit is MAX_FIX_ACCURACY_M in drivers/views.py).
GPS_FIX_MAX_AGE_SECONDS = _env_number('GPS_FIX_MAX_AGE_SECONDS', 120)

# Wallet. Limits are placeholders until Collins sets them (docs/plan.md V3, D11).
WALLET_TOPUP_ENABLED = _env_flag('WALLET_TOPUP_ENABLED')
WALLET_PAYOUTS_ENABLED = _env_flag('WALLET_PAYOUTS_ENABLED')
WALLET_TOPUP_CHANNELS = [
    channel.strip()
    for channel in os.getenv('WALLET_TOPUP_CHANNELS', 'mobile_money').split(',')
    if channel.strip()
]
WALLET_TOPUP_MIN_KES = _env_number('WALLET_TOPUP_MIN_KES', 50)
WALLET_TOPUP_MAX_KES = _env_number('WALLET_TOPUP_MAX_KES', 20000)
WALLET_MAX_BALANCE_KES = _env_number('WALLET_MAX_BALANCE_KES', 50000)
WALLET_WITHDRAW_MIN_KES = _env_number('WALLET_WITHDRAW_MIN_KES', 50)
WALLET_WITHDRAW_MAX_KES = _env_number('WALLET_WITHDRAW_MAX_KES', 20000)
WALLET_WITHDRAW_DAILY_LIMIT_KES = _env_number('WALLET_WITHDRAW_DAILY_LIMIT_KES', 30000)


# --- pay by fleet number: Daraja (M-Pesa) STK push + C2B Paybill, and Africa's Talking USSD.
# Everything is off until switched on; with the flags off the endpoints answer 404. Every credential is env only. ---
def _env_networks(name):
    import ipaddress
    nets = []
    for part in os.getenv(name, '').split(','):
        if part.strip():
            try:
                nets.append(str(ipaddress.ip_network(part.strip(), strict=False)))
            except ValueError:
                raise ValueError(f'CRITICAL: {name} must be comma-separated IP addresses or CIDRs, got {part.strip()!r}.') from None
    return nets


DARAJA_ENABLED = _env_flag('DARAJA_ENABLED')
USSD_ENABLED = _env_flag('USSD_ENABLED')
DARAJA_ENV = os.getenv('DARAJA_ENV', 'sandbox').strip().lower()
DARAJA_TRANSACTION_TYPE = os.getenv('DARAJA_TRANSACTION_TYPE', 'CustomerPayBillOnline').strip()
if DARAJA_ENV not in ('sandbox', 'production'):
    raise ValueError(f'CRITICAL: DARAJA_ENV must be sandbox or production, got {DARAJA_ENV!r}.')
if DARAJA_TRANSACTION_TYPE not in ('CustomerPayBillOnline', 'CustomerBuyGoodsOnline'):
    raise ValueError('CRITICAL: DARAJA_TRANSACTION_TYPE must be CustomerPayBillOnline or CustomerBuyGoodsOnline.')
DARAJA_CONSUMER_KEY = os.getenv('DARAJA_CONSUMER_KEY', '').strip()
DARAJA_CONSUMER_SECRET = os.getenv('DARAJA_CONSUMER_SECRET', '').strip()
DARAJA_SHORTCODE = os.getenv('DARAJA_SHORTCODE', '').strip()
DARAJA_PASSKEY = os.getenv('DARAJA_PASSKEY', '').strip()
DARAJA_PARTY_B = os.getenv('DARAJA_PARTY_B', '').strip() or DARAJA_SHORTCODE
DARAJA_CALLBACK_BASE = os.getenv('DARAJA_CALLBACK_BASE', '').strip().rstrip('/')
DARAJA_CALLBACK_TOKEN = os.getenv('DARAJA_CALLBACK_TOKEN', '').strip()
DARAJA_CALLBACK_IPS = _env_networks('DARAJA_CALLBACK_IPS')
USSD_CALLBACK_TOKEN = os.getenv('USSD_CALLBACK_TOKEN', '').strip()
AT_CALLBACK_IPS = _env_networks('AT_CALLBACK_IPS')
# X-Forwarded-For entries the platform's own proxy adds between Safaricom/Africa's Talking and this app
# (Render: 1). 0 = ignore the header: the allowlists then compare the socket address only.
CALLBACK_PROXY_HOPS = int(os.getenv('CALLBACK_PROXY_HOPS', '0') or 0)
USSD_FEE_PER_SEAT = _env_number('USSD_FEE_PER_SEAT', Decimal('30'), Decimal)


# --- Production hardening (active only when DEBUG is off) ---
if not DEBUG:
    if len(SECRET_KEY or '') < 50 or SECRET_KEY.startswith('django-insecure-'):
        raise ValueError('CRITICAL: SECRET_KEY must be long and random in production.')
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = os.getenv('SECURE_SSL_REDIRECT', 'True').lower() == 'true'
    # HTTPS is live on Render and Vercel, so a year. Override with SECURE_HSTS_SECONDS.
    SECURE_HSTS_SECONDS = int(os.getenv('SECURE_HSTS_SECONDS', '31536000'))
    # W005/W021 are deliberate: no includeSubDomains/preload until HTTPS is proven on every
    # subdomain. Any OTHER deploy warning still fails the release check.
    SILENCED_SYSTEM_CHECKS = ['security.W005', 'security.W021']
    if os.getenv('BEHIND_TLS_PROXY', 'False').lower() == 'true':
        SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')

if not DEBUG and (
    len(ADMIN_SIGNUP_CODE) < 20
    or 'your_secure' in ADMIN_SIGNUP_CODE
    or 'replace-with' in ADMIN_SIGNUP_CODE
):
    raise ValueError('CRITICAL: ADMIN_SIGNUP_CODE is a placeholder or too short.')


# --- round 22: lockout counters need an atomic shared cache ---
if not DEBUG and not _REDIS_URL:
    raise ValueError("CRITICAL: REDIS_URL must be set in production (shared WebSocket channel layer and lockout counters).")
if not DEBUG and not REDIS_CACHE_URL:
    raise ValueError("CRITICAL: REDIS_CACHE_URL must be set in production (atomic PIN/QR lockout counters).")


# --- round 28: money alerts are SMS; silently not sending them is a production failure ---
if not DEBUG and (not AT_API_KEY or AT_USERNAME == 'sandbox'):
    raise ValueError("CRITICAL: AT_API_KEY and a live AT_USERNAME (not 'sandbox') must be set in production (refund/payment alerts are SMS).")


# --- round 31: redirect without a trusted proxy header loops forever behind nginx ---
if not DEBUG and SECURE_SSL_REDIRECT and not globals().get('SECURE_PROXY_SSL_HEADER'):
    raise ValueError("CRITICAL: SECURE_SSL_REDIRECT is on but no TLS proxy header is trusted; set BEHIND_TLS_PROXY=True behind nginx (otherwise every request redirects in a loop).")

CRON_SECRET = __import__('os').environ.get('CRON_SECRET', '')
# Unset stays allowed in development (the cron endpoint then answers 404); production needs a strong one.
if not DEBUG and len(CRON_SECRET) < 32:
    raise ValueError("CRITICAL: CRON_SECRET must be at least 32 characters in production and cannot be left unset (the scheduled jobs call the cron endpoint with it).")

# --- pay by fleet number: a half-configured money flow must not start ---
import re as _re
_CALLBACK_TOKEN_RE = _re.compile(r'[A-Za-z0-9_-]{32,}')
if not DEBUG and DARAJA_ENABLED:
    _daraja_missing = [_n for _n, _v in (
        ('DARAJA_CONSUMER_KEY', DARAJA_CONSUMER_KEY), ('DARAJA_CONSUMER_SECRET', DARAJA_CONSUMER_SECRET),
        ('DARAJA_SHORTCODE', DARAJA_SHORTCODE), ('DARAJA_PASSKEY', DARAJA_PASSKEY),
        ('DARAJA_CALLBACK_BASE', DARAJA_CALLBACK_BASE), ('DARAJA_CALLBACK_TOKEN', DARAJA_CALLBACK_TOKEN),
    ) if not _v]
    if _daraja_missing:
        raise ValueError('CRITICAL: DARAJA_ENABLED needs ' + ', '.join(_daraja_missing) + ' in production.')
    if not DARAJA_CALLBACK_BASE.startswith('https://'):
        raise ValueError('CRITICAL: DARAJA_CALLBACK_BASE must be an https:// URL in production.')
    if DARAJA_ENV != 'production':
        raise ValueError('CRITICAL: DARAJA_ENV must be production when DARAJA_ENABLED in production (sandbox accepts payments that never happened).')
    if not _CALLBACK_TOKEN_RE.fullmatch(DARAJA_CALLBACK_TOKEN):
        raise ValueError('CRITICAL: DARAJA_CALLBACK_TOKEN must be at least 32 characters of A-Z a-z 0-9 _ - (it is the only secret in the callback URL).')
if USSD_ENABLED and not DEBUG:
    if not DARAJA_ENABLED:
        raise ValueError('CRITICAL: USSD_ENABLED pushes the payment through Daraja, so DARAJA_ENABLED must be true too.')
    if not _CALLBACK_TOKEN_RE.fullmatch(USSD_CALLBACK_TOKEN):
        raise ValueError('CRITICAL: USSD_CALLBACK_TOKEN must be at least 32 characters of A-Z a-z 0-9 _ - in production.')

# A value copied from an example file would be known to everyone.
if not DEBUG:
    for _name, _value in (
        ('SECRET_KEY', SECRET_KEY), ('PAYSTACK_SECRET_KEY', PAYSTACK_SECRET_KEY),
        ('AT_API_KEY', AT_API_KEY), ('ADMIN_SIGNUP_CODE', ADMIN_SIGNUP_CODE),
        ('CRON_SECRET', CRON_SECRET), ('DARAJA_CONSUMER_SECRET', DARAJA_CONSUMER_SECRET),
        ('DARAJA_PASSKEY', DARAJA_PASSKEY), ('DARAJA_CALLBACK_TOKEN', DARAJA_CALLBACK_TOKEN),
        ('USSD_CALLBACK_TOKEN', USSD_CALLBACK_TOKEN),
    ):
        if _value and ('replace' in _value.lower() or 'changeme' in _value.lower()):
            raise ValueError(f'CRITICAL: {_name} still holds a placeholder value; set a real one.')

# A '*' host would accept any Host header, and ws_origin.py also trusts ALLOWED_HOSTS as origins.
if not DEBUG and '*' in ALLOWED_HOSTS:
    raise ValueError("CRITICAL: ALLOWED_HOSTS must not contain '*' in production; list the real host names.")
