from django.urls import path

from fleet.consumers import DriverQueueConsumer, StageBoardConsumer

from .live_consumers import BookingLiveConsumer

websocket_urlpatterns = [
    path("ws/bookings/<int:booking_id>/live/", BookingLiveConsumer.as_asgi()),
    path("ws/fleet/stages/<int:pk>/", StageBoardConsumer.as_asgi()),
    path("ws/fleet/driver/<int:pk>/", DriverQueueConsumer.as_asgi()),
]
