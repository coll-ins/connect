"""SMS one-time codes that prove a signup phone belongs to the person signing up."""
import hashlib
import hmac
import re
import secrets

from django.conf import settings
from django.core.cache import cache

CODE_TTL = 10 * 60
MAX_ATTEMPTS = 5


def _ident(phone):
    return ''.join(ch for ch in str(phone) if ch.isdigit())[-9:]


def _digest(ident, code):
    # Only the keyed hash is cached, so a cache dump does not reveal live codes.
    return hmac.new(settings.SECRET_KEY.encode(), f'{ident}:{code}'.encode(), hashlib.sha256).hexdigest()


def issue_code(phone):
    """A fresh 6-digit code for this phone; any earlier one stops working."""
    ident = _ident(phone)
    code = f'{secrets.randbelow(10 ** 6):06d}'
    cache.set(f'signup_otp_tries:{ident}', 0, CODE_TTL)
    cache.set(f'signup_otp:{ident}', _digest(ident, code), CODE_TTL)
    return code


def check_code(phone, code):
    """True once for the right code. Every try counts first, so parallel guesses cannot outrun the limit."""
    if not isinstance(code, str) or not re.fullmatch(r'\d{6}', code.strip()):
        return False
    ident = _ident(phone)
    try:
        tries = cache.incr(f'signup_otp_tries:{ident}')
    except ValueError:
        return False                      # no live code for this phone
    stored = cache.get(f'signup_otp:{ident}')
    if tries > MAX_ATTEMPTS or stored is None:
        cache.delete_many([f'signup_otp:{ident}', f'signup_otp_tries:{ident}'])
        return False
    if not hmac.compare_digest(stored, _digest(ident, code.strip())):
        return False
    cache.delete_many([f'signup_otp:{ident}', f'signup_otp_tries:{ident}'])
    return True
