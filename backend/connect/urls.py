from connect import cron as cron_views

from django.conf import settings
from django.contrib import admin
from django.urls import path, include
from django.http import JsonResponse
from companies.views import get_trips, get_trip_details
from connect.system_checks import run_system_checks
from companies.simulation import (
    active_trip_simulation,
    advance_trip_simulation,
    divert_trip_simulation,
    finish_simulated_trip,
    start_trip_simulation,
    stop_trip_simulation,
)

def health_check(request):
    from connect import startup

    return JsonResponse({
        'status': 'ok',
        'service': 'CONNECT API',
        'admin_setup': startup.admin_setup,
    })

def system_diagnostics(request):
    if not request.user.is_authenticated:
        return JsonResponse(
            {'detail': 'Authentication required.'},
            status=401
        )

    if not request.user.is_superuser:
        return JsonResponse(
            {'detail': 'Platform administrator access required.'},
            status=403
        )

    return JsonResponse(
        run_system_checks(),
        status=200
    )


urlpatterns = [
    path('', health_check, name='root'),
    path('api/health/', health_check, name='health-check'),
    path(
    'api/system/diagnostics/',
    system_diagnostics,
    name='system-diagnostics'
),
    path(
        'api/system/trips/<int:trip_id>/simulate/',
        start_trip_simulation,
        name='start-trip-simulation',
    ),
    path(
        'api/system/trips/<int:trip_id>/finish/',
        finish_simulated_trip,
        name='finish-simulated-trip',
    ),
    path(
        'api/system/trip-simulations/<int:simulation_id>/divert/',
        divert_trip_simulation,
        name='divert-trip-simulation',
    ),
    path(
        'api/system/trip-simulations/active/',
        active_trip_simulation,
        name='active-trip-simulation',
    ),
    path(
        'api/system/trip-simulations/<int:simulation_id>/advance/',
        advance_trip_simulation,
        name='advance-trip-simulation',
    ),
    path(
        'api/system/trip-simulations/<int:simulation_id>/stop/',
        stop_trip_simulation,
        name='stop-trip-simulation',
    ),

    path('api/users/', include('users.urls')),
    path('api/companies/', include('companies.urls')),
    path('api/trips/', get_trips, name='get-trips'),
    path('api/trips/<int:trip_id>/', get_trip_details, name='get-trip-details'),
    path('api/bookings/', include('bookings.urls')),
    path('api/drivers/', include('drivers.urls')),
    path('api/buses/', include('buses.urls')),
    path('api/wallet/', include('wallets.urls')),
    path('api/fleet/', include('fleet.urls')),
    path('api/pay/', include('fleet.pay_urls')),
    path('api/deliveries/', include('deliveries.urls')),
    path('api/internal/cron/<slug:job>/', cron_views.run_job, name='cron-job'),
    path('api/charters/', include('charters.urls')),
]

# The Django admin is a second login door, so it is only mounted when the
# deployment asks for it (ADMIN_SITE_ENABLED); its login has the same lockout.
if settings.ADMIN_SITE_ENABLED:
    from users.admin_login import locked_admin_login

    urlpatterns += [
        path('admin/login/', locked_admin_login, name='admin-login-locked'),
        path('admin/', admin.site.urls),
    ]

admin.site.site_header = "My Custom API Admin"
admin.site.site_title = "Admin Portal"
admin.site.index_title = "Welcome to the Dashboard"