"""The USSD menu, stateless: Africa's Talking sends the whole path as `text` ("1*KBE465S*3*2*1"),
so every screen is rebuilt from it. The passenger never types an amount: it is worked out here.

Screens are at most 160 characters. A list that does not fit one screen continues after "0. More"
(each 0 in the path moves one page on). Every error ends the session."""
import logging
import re

from django.conf import settings
from django.core.cache import cache

from buses.models import Bus, fleet_key
from companies.models import Company, PickupStage

from . import pay

log = logging.getLogger(__name__)

MAX_SCREEN = 160
MAX_PARTS = 14
PHONE_RE = pay.PHONE
MORE = '\n0. More'
FLEET_INPUT = re.compile(r'[A-Za-z0-9 -]{1,20}')


class _Reply(Exception):
    """Stop here and answer with this screen."""


def _end(text):
    raise _Reply(f'END {text}'[:MAX_SCREEN])


def _con(text):
    raise _Reply(f'CON {text}'[:MAX_SCREEN])


def _pages(title, labels):
    """[(screen text, choices on it, index of its first choice)]. Choices are 1-9; 0 is More."""
    pages, i = [], 0
    while i < len(labels):
        rest = labels[i:]
        whole = '\n'.join([title] + [f'{n}. {label}' for n, label in enumerate(rest, 1)])
        if len(rest) <= 9 and len(f'CON {whole}') <= MAX_SCREEN:
            pages.append((whole, len(rest), i))
            break
        text, n = title, 0
        while n < min(9, len(rest)) and len(f'CON {text}\n{n + 1}. {rest[n]}{MORE}') <= MAX_SCREEN:
            text, n = f'{text}\n{n + 1}. {rest[n]}', n + 1
        pages.append((text + MORE, n, i))
        i += n
    return pages


def _choose(title, labels, parts):
    """Take the page and choice tokens off `parts` and return the chosen index; with no choice yet, show the list."""
    pages = _pages(title, labels)
    page = 0
    while parts and parts[0] == '0' and page < len(pages) - 1:
        parts.pop(0)
        page += 1
    if not parts:
        _con(pages[page][0])
    token = parts.pop(0)
    if not (token.isdigit() and token.isascii() and 1 <= int(token) <= pages[page][1]):
        _end('Invalid choice.')
    return pages[page][2] + int(token) - 1


def _short(text, n):
    return text if len(text) <= n else text[:n - 1] + '.'


def _next(parts, screen):
    """The next answer, or the screen that asks for it."""
    if not parts:
        _con(screen)
    return parts.pop(0).strip()


def _pinned_stops(session_id, bus, trip, origin):
    """[(stop, fare per seat, fee per seat)] for the destination list. The first time a session asks, the list
    and its prices are kept for 15 minutes, so a number chosen from one screen means the same stop and the same
    price on the next, whatever changes meanwhile. Without a session id nothing is kept."""
    key = f'ussd:{session_id}:{bus.pk}:{trip.pk}:{origin.pk}' if session_id else None
    pinned = cache.get(key) if key else None
    if pinned:
        by_id = PickupStage.objects.in_bulk([i for i, _, _ in pinned])
        if all(i in by_id for i, _, _ in pinned):
            return [(by_id[i], fare, fee) for i, fare, fee in pinned]
    fee = int(pay._whole(settings.USSD_FEE_PER_SEAT))
    stops = [(stage, fare, fee) for stage, fare in pay.fares_from(trip, origin)]
    if key and stops:
        cache.set(key, [(stage.pk, int(fare), fee) for stage, fare, fee in stops], 900)
    return stops


def _flow(parts, phone, session_id):
    companies = list(Company.objects.filter(buses__is_active=True, buses__fleet_key__isnull=False)
                     .distinct().order_by('name', 'id')[:90])
    if not companies:
        _end('Payment by fleet number is not available yet.')
    company = companies[_choose('Pay your fare\nChoose company:', [_short(c.name, 24) for c in companies], parts)]

    typed = _next(parts, 'Fleet number of the bus\n(e.g. KBE465S):')
    key = fleet_key(typed) if FLEET_INPUT.fullmatch(typed) else None
    bus = Bus.objects.filter(company=company, fleet_key=key, is_active=True).first() if key else None
    if bus is None:
        _end(f'No bus {_short(typed, 20)} at {_short(company.name, 40)}.')

    found = pay.current_trip(bus)
    if found is None:
        _end(f'Bus {bus.bus_number} has no trip running now.')
    trip, origin = found
    stops = _pinned_stops(session_id, bus, trip, origin)
    if not stops:
        _end(f'Bus {bus.bus_number} has no stops to pay for.')
    dest, fare, fee_each = stops[_choose(f'{bus.bus_number} from {_short(origin.name, 20)}\nTo:',
                               [f'{_short(s.name, 16)} KES {f}' for s, f, _ in stops], parts)]

    seats = _next(parts, 'How many seats? (1-9)')
    if not (seats.isdigit() and seats.isascii() and 1 <= int(seats) <= pay.MAX_SEATS):
        _end('Seats must be 1 to 9.')
    seats = int(seats)
    if seats > pay.seats_left(trip):
        _end(f'Only {pay.seats_left(trip)} seats are left on {bus.bus_number}.')

    q = pay.quote(fare, seats, fee_each)
    answer = _next(parts, (
        f'{bus.bus_number} to {_short(dest.name, 16)}\n{seats} seat{"s" if seats > 1 else ""} KES {q["fare"]}\n'
        f'Connect fee KES {q["fee"]}\nTotal KES {q["amount"]}\n1. Pay  2. Cancel'))
    if parts or answer not in ('1', '2'):
        _end('Invalid choice.')
    if answer == '2':
        _end('Cancelled.')
    try:
        row = pay.start_payment(bus, trip, origin, dest, fare, seats, phone, session_id, fee_each)
    except pay.PayError as exc:
        _end(str(exc))
    if row.status != 'pending':
        _end('That payment did not go through. Dial again to try again.')
    _end(f'Check your phone and enter your M-Pesa PIN to pay KES {int(row.amount)}.')


def handle(text, phone_number, session_id=''):
    """The reply for one AT request: 'CON ...' or 'END ...'."""
    match = PHONE_RE.fullmatch((phone_number or '').strip())
    parts = text.split('*') if text else []
    try:
        if not match:
            _end('Pay by M-Pesa works on Safaricom numbers only.')
        if len(text) > 200 or len(parts) > MAX_PARTS:
            _end('Invalid choice.')
        _flow(parts, match.group(1), (session_id or '')[:64])
    except _Reply as reply:
        return str(reply)
    except Exception:
        log.exception('USSD menu failed')
        return 'END Something went wrong. Try again later.'
    return 'END Something went wrong. Try again later.'


