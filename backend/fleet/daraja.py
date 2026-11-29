"""Daraja (M-Pesa) client: access token, STK push, STK query, C2B URL registration.

Every call has a timeout and raises DarajaError on any failure. Credentials come from settings
(env) and are never logged: a failure logs the HTTP status and Safaricom's own error text only."""
import base64
import logging
from zoneinfo import ZoneInfo

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

log = logging.getLogger(__name__)

BASES = {'sandbox': 'https://sandbox.safaricom.co.ke', 'production': 'https://api.safaricom.co.ke'}
TIMEOUT = (5, 15)            # connect, read: a hung Safaricom must not hold a web worker
NAIROBI = ZoneInfo('Africa/Nairobi')
TOKEN_KEY = 'daraja:token'
TOKEN_TTL = 55 * 60          # tokens last 3599 s, and each new one invalidates the last: reuse it
ACCOUNT_REF_MAX, DESC_MAX = 12, 13


class DarajaError(Exception):
    pass


def timestamp(now=None):
    """yyyyMMddHHmmss in Nairobi time, which is what Safaricom checks the password against."""
    return (now or timezone.now()).astimezone(NAIROBI).strftime('%Y%m%d%H%M%S')


def password(ts):
    return base64.b64encode(f'{settings.DARAJA_SHORTCODE}{settings.DARAJA_PASSKEY}{ts}'.encode()).decode()


def _url(path):
    return BASES[settings.DARAJA_ENV] + path


def token(refresh=False):
    cached = None if refresh else cache.get(TOKEN_KEY)
    if cached:
        return cached
    try:
        r = requests.get(_url('/oauth/v1/generate'), params={'grant_type': 'client_credentials'},
                         auth=(settings.DARAJA_CONSUMER_KEY, settings.DARAJA_CONSUMER_SECRET), timeout=TIMEOUT)
        value = r.json().get('access_token') if r.status_code == 200 else None
    except (requests.RequestException, ValueError, AttributeError):
        raise DarajaError('Could not reach Daraja for a token.') from None
    if not value:
        log.error('Daraja token request refused: HTTP %s', r.status_code)
        raise DarajaError('Daraja refused the token request.')
    cache.set(TOKEN_KEY, value, TOKEN_TTL)
    return value


def _post(path, body):
    for attempt in (0, 1):
        try:
            r = requests.post(_url(path), json=body, headers={'Authorization': f'Bearer {token(refresh=attempt == 1)}'},
                              timeout=TIMEOUT)
            data = r.json()
        except requests.RequestException:
            raise DarajaError('Could not reach Daraja.') from None
        except ValueError:
            raise DarajaError('Daraja sent a reply that is not JSON.') from None
        if r.status_code == 401 and attempt == 0:
            cache.delete(TOKEN_KEY)   # expired or replaced: get a fresh one and retry once
            continue
        if not isinstance(data, dict):
            raise DarajaError('Daraja sent an unexpected reply.')
        if r.status_code != 200:
            log.warning('Daraja %s answered HTTP %s: %s', path, r.status_code,
                        str(data.get('errorMessage') or data.get('ResponseDescription') or '')[:120])
            data = {**data, '_http_error': r.status_code}
        return data
    raise DarajaError('Daraja kept refusing the token.')


def _stk_base(ts):
    return {'BusinessShortCode': settings.DARAJA_SHORTCODE, 'Password': password(ts), 'Timestamp': ts}


def stk_callback_url():
    return f'{settings.DARAJA_CALLBACK_BASE}/api/pay/dj/{settings.DARAJA_CALLBACK_TOKEN}/stk/'


def stk_push(phone, amount, account_ref, description='Bus fare', now=None):
    """Ask the phone for a PIN. Returns (merchant_request_id, checkout_request_id)."""
    if amount != int(amount) or amount < 1:
        raise DarajaError('STK amount must be a whole number of shillings.')
    ts = timestamp(now)
    body = {
        **_stk_base(ts),
        'TransactionType': settings.DARAJA_TRANSACTION_TYPE,
        'Amount': int(amount), 'PartyA': phone, 'PartyB': settings.DARAJA_PARTY_B, 'PhoneNumber': phone,
        'CallBackURL': stk_callback_url(),
        'AccountReference': account_ref[:ACCOUNT_REF_MAX], 'TransactionDesc': description[:DESC_MAX],
    }
    data = _post('/mpesa/stkpush/v1/processrequest', body)
    if data.get('_http_error') or str(data.get('ResponseCode')) != '0' or not data.get('CheckoutRequestID'):
        raise DarajaError('Daraja did not accept the payment request.')
    return data.get('MerchantRequestID') or '', data['CheckoutRequestID']


def stk_query(checkout_request_id, now=None):
    """The state of one STK push: (result_code, result_desc), or (None, '') while Safaricom is
    still processing it or cannot say. Only a returned code is an answer."""
    data = _post('/mpesa/stkpushquery/v1/query', {**_stk_base(timestamp(now)), 'CheckoutRequestID': checkout_request_id})
    if data.get('_http_error') or 'ResultCode' not in data:
        return None, ''
    try:
        return int(data['ResultCode']), str(data.get('ResultDesc') or '')[:200]
    except (TypeError, ValueError):
        return None, ''


def c2b_urls():
    base = f'{settings.DARAJA_CALLBACK_BASE}/api/pay/dj/{settings.DARAJA_CALLBACK_TOKEN}/c2b'
    return f'{base}/confirm/', f'{base}/validate/'


def register_c2b():
    confirmation, validation = c2b_urls()
    data = _post('/mpesa/c2b/v2/registerurl', {
        'ShortCode': settings.DARAJA_SHORTCODE, 'ResponseType': 'Completed',
        'ConfirmationURL': confirmation, 'ValidationURL': validation})
    if data.get('_http_error') or str(data.get('ResponseCode')) != '0':
        raise DarajaError('Daraja did not accept the C2B URLs.')
    return data
