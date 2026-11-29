from rest_framework.throttling import SimpleRateThrottle


class FleetPublicThrottle(SimpleRateThrottle):
    """The QR landing pages are public: one per-IP bucket for everyone. Keyed
    on the client IP even when signed in, or any passenger account could list
    every company's buses and stages without limit."""
    scope = 'fleet_public'

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': self.get_ident(request)}


class PlatformReviewThrottle(SimpleRateThrottle):
    """The platform admin's Paybill review: one bucket per signed-in user."""
    scope = 'platform_review'

    def get_cache_key(self, request, view):
        return self.cache_format % {'scope': self.scope, 'ident': request.user.pk}
