from rest_framework.throttling import AnonRateThrottle


class FleetPublicThrottle(AnonRateThrottle):
    """The QR landing pages are public: their own per-IP bucket."""
    scope = 'fleet_public'
