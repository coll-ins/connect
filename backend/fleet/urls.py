from django.urls import path

from . import views

app_name = 'fleet'

urlpatterns = [
    path('qr/bus/<int:bus_id>.svg', views.bus_qr, name='bus-qr'),
    path('qr/stage/<int:stage_id>.svg', views.stage_qr, name='stage-qr'),
    path('qr/sheet/', views.qr_sheet, name='qr-sheet'),
    path('b/<int:company_id>/<str:fleet>/', views.public_bus, name='public-bus'),
    path('s/<int:company_id>/<int:stage_id>/', views.public_stage, name='public-stage'),
    path('stages/', views.queue_stages, name='queue-stages'),
    path('stages/<int:stage_id>/board/', views.stage_board, name='stage-board'),
    path('stages/<int:stage_id>/override/', views.stage_override, name='stage-override'),
    path('queue/', views.my_queue, name='my-queue'),
    path('queue/reserve/', views.my_queue_action, {'action': 'reserve'}, name='queue-reserve'),
    path('queue/leave/', views.my_queue_action, {'action': 'leave'}, name='queue-leave'),
    path('queue/ack/', views.my_queue_action, {'action': 'ack'}, name='queue-ack'),
    path('settings/', views.fleet_settings, name='settings'),
    path('routes/<int:route_id>/time-bands/', views.route_time_bands, name='time-bands'),
]
