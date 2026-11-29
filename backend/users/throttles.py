from rest_framework.throttling import AnonRateThrottle, SimpleRateThrottle


class _PhoneThrottle(SimpleRateThrottle):
    """Per-phone bucket for the signup code. Signup itself has no per-phone bucket:
    junk posts for someone's number must not lock the real owner out."""

    def get_cache_key(self, request, view):
        try:
            raw = request.data.get('phone_number')
        except Exception:
            return None
        digits = ''.join(ch for ch in str(raw or '') if ch.isdigit())
        if not digits:
            return None
        return self.cache_format % {'scope': self.scope, 'ident': digits[-9:]}


class SignupCodePhoneThrottle(_PhoneThrottle):
    scope = 'signup_code'


class SignupCodeIPThrottle(AnonRateThrottle):
    scope = 'signup_code_ip'


class AdminSignupThrottle(AnonRateThrottle):
    scope = 'admin_signup'


class SignupIPThrottle(AnonRateThrottle):
    # Loose on purpose: many Safaricom phones share one carrier IP.
    scope = 'signup_ip'


class LoginIPThrottle(AnonRateThrottle):
    # Per-IP limit for login only, separate from the general anon bucket.
    scope = 'login_ip'


# Login lockout counts FAILED attempts only, so knowing someone's phone number
# is not enough to lock them out:
#   - per phone + client IP: 10 failures/hour stops guessing from one client;
#   - per phone across all IPs: 100 failures/hour slows distributed guessing
#     while an attacker would need many IPs to block the real owner.
LOGIN_FAILURE_WINDOW = 60 * 60
LOGIN_FAILURES_PER_CLIENT = 10
LOGIN_FAILURES_PER_PHONE = 100


def _phone_ident(raw):
    # 'ip:<address>' is a subject that is not a phone (admin login with a name
    # nobody owns); it is kept whole so it cannot collide with a phone's digits.
    if isinstance(raw, str) and raw.startswith('ip:'):
        return raw
    digits = ''.join(ch for ch in str(raw or '') if ch.isdigit())
    return digits[-9:] or None


def _failure_keys(phone, ip):
    from django.core.cache import cache

    ident = _phone_ident(phone)
    if not ident:
        return None, None
    generation = cache.get(f'login_gen:{ident}', 0)
    return f'login_fail:{ident}', f'login_fail:{ident}:{generation}:{ip}'


def _bump(key):
    """Add one to a counter that lives for the window; returns the new value."""
    from django.core.cache import cache

    if cache.add(key, 1, LOGIN_FAILURE_WINDOW):
        return 1
    try:
        return cache.incr(key)
    except ValueError:
        cache.set(key, 1, LOGIN_FAILURE_WINDOW)
        return 1


def reserve_login_attempt(phone, ip):
    """Count this attempt BEFORE the password is checked; True when over the limit.

    Counting after the check lets a burst of parallel guesses all pass the
    "blocked?" test before any failure is recorded. A success clears the counters.
    """
    phone_key, client_key = _failure_keys(phone, ip)
    if not phone_key:
        return False
    over_client = _bump(client_key) > LOGIN_FAILURES_PER_CLIENT
    over_phone = _bump(phone_key) > LOGIN_FAILURES_PER_PHONE
    return over_client or over_phone


def login_blocked(phone, ip):
    from django.core.cache import cache

    phone_key, client_key = _failure_keys(phone, ip)
    if not phone_key:
        return False
    return (
        cache.get(client_key, 0) >= LOGIN_FAILURES_PER_CLIENT
        or cache.get(phone_key, 0) >= LOGIN_FAILURES_PER_PHONE
    )


def record_login_failure(phone, ip):
    from django.core.cache import cache

    for key in _failure_keys(phone, ip):
        if not key:
            continue
        if cache.add(key, 1, LOGIN_FAILURE_WINDOW):
            continue
        try:
            cache.incr(key)
        except ValueError:
            cache.set(key, 1, LOGIN_FAILURE_WINDOW)


def clear_login_failures(phone, ip=None):
    """Reset lockout for a phone (all clients). Used on success and by ensure_superuser."""
    from django.core.cache import cache

    ident = _phone_ident(phone)
    if not ident:
        return
    cache.delete(f'login_fail:{ident}')
    generation_key = f'login_gen:{ident}'
    if not cache.add(generation_key, 1, None):
        try:
            cache.incr(generation_key)
        except ValueError:
            cache.set(generation_key, 1, None)
