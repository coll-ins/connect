"""QR codes for buses and stages. The payload is always built from FRONTEND_URL
and an id or fleet key we store, never from request input."""
import io

import segno
from django.conf import settings


def bus_url(bus):
    return f'{settings.FRONTEND_URL.rstrip("/")}/b/{bus.company_id}/{bus.fleet_key}'


def stage_url(stage):
    return f'{settings.FRONTEND_URL.rstrip("/")}/s/{stage.route.company_id}/{stage.id}'


def svg(payload):
    """Same payload, same bytes: fixed error level, scale and border."""
    out = io.BytesIO()
    segno.make(payload, error='m', micro=False).save(out, kind='svg', scale=6, border=2, xmldecl=False, nl=False)
    return out.getvalue().decode()
