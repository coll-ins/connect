"""Endpoints Safaricom and Africa's Talking call. None of those calls is signed, so each URL carries
a secret token and may be limited to the provider's addresses. With the flag off, or a wrong token or
method, every one of them is a plain 404, so outsiders learn nothing."""
import hmac
import json
import logging

from django.conf import settings
from django.http import Http404, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from . import pay, ussd

log = logging.getLogger(__name__)
MAX_BODY = 1_000_000   # a real callback is tiny; a big one is still read so no payment is lost
ACCEPTED = {'ResultCode': 0, 'ResultDesc': 'Accepted'}


def _client_ip(request):
    """Who called, for the provider allowlists. With CALLBACK_PROXY_HOPS = 0 only the socket address counts.
    With N hops, the entry the platform's own proxy appended, N from the end: a client's own header
    entries sit before it. A chain shorter than N is not trusted at all (an address nobody vouched for)."""
    hops = settings.CALLBACK_PROXY_HOPS
    if hops < 1:
        return request.META.get('REMOTE_ADDR', '')
    chain = [a.strip() for a in request.META.get('HTTP_X_FORWARDED_FOR', '').split(',') if a.strip()]
    return chain[-hops] if len(chain) >= hops else ''


def _gate(request, enabled, token, secret, networks=(), strict_ip=True):
    """404 unless this is a POST to the right token with the feature on. Returns (client ip, in allowlist)."""
    if request.method != 'POST' or not enabled or not secret or not hmac.compare_digest(token.encode(), secret.encode()):
        raise Http404
    ip = _client_ip(request)
    listed = bool(networks) and pay.ip_in(ip, networks)
    if strict_ip and networks and not listed:
        raise Http404
    return ip, listed


def _json_body(request):
    if len(request.body) > MAX_BODY:
        return {}
    try:
        body = json.loads(request.body or b'{}')
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


@csrf_exempt
def stk_callback(request, token):
    _gate(request, settings.DARAJA_ENABLED, token, settings.DARAJA_CALLBACK_TOKEN, settings.DARAJA_CALLBACK_IPS)
    try:
        pay.on_stk_callback(_json_body(request))
    except Exception:
        # Still 200: a failure answer makes Safaricom retry and, in the end, block the URL.
        # The cron backstop asks about every payment that is still pending.
        log.exception('STK callback failed')
    return JsonResponse(ACCEPTED)


@csrf_exempt
def c2b_validation(request, token):
    _gate(request, settings.DARAJA_ENABLED, token, settings.DARAJA_CALLBACK_TOKEN, settings.DARAJA_CALLBACK_IPS,
          strict_ip=False)
    try:
        ok = pay.validate_c2b(_json_body(request))
    except Exception:
        log.exception('C2B validation failed')
        ok = True   # never turn a customer's money away because of our own error
    if ok:
        return JsonResponse({'ResultCode': '0', 'ResultDesc': 'Accepted'})
    return JsonResponse({'ResultCode': 'C2B00012', 'ResultDesc': 'Invalid Account Number'})


@csrf_exempt
def c2b_confirmation(request, token):
    # An address outside the list still gets stored (a real payment must not be lost when Safaricom
    # changes address); it just is not confirmed automatically.
    # With the flag off the payment is still stored (Safaricom does not retry), but nothing is booked.
    ip, listed = _gate(request, True, token, settings.DARAJA_CALLBACK_TOKEN,
                       settings.DARAJA_CALLBACK_IPS, strict_ip=False)
    try:
        if settings.DARAJA_ENABLED:
            pay.on_c2b_confirmation(_json_body(request), trusted_ip=listed)
        else:
            pay.store_c2b(_json_body(request))
    except Exception:
        log.exception('C2B confirmation failed')
    return JsonResponse(ACCEPTED)


@csrf_exempt
def ussd_menu(request, token):
    _gate(request, pay.ussd_on(), token, settings.USSD_CALLBACK_TOKEN, settings.AT_CALLBACK_IPS)
    post = request.POST
    reply = ussd.handle(post.get('text', ''), post.get('phoneNumber', ''), post.get('sessionId', ''))
    return HttpResponse(reply, content_type='text/plain')
