from django.urls import path

from . import cash_views, platform_views, views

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
    path('routes/<int:route_id>/fares/', cash_views.route_fares, name='route-fares'),
    path('shift/', cash_views.my_cash, name='my-cash'),
    path('shift/count/', cash_views.shift_count, name='shift-count'),
    path('shift/close/', cash_views.shift_close, name='shift-close'),
    path('remit/', cash_views.remit, name='remit'),
    path('remittances/', cash_views.remittances, name='remittances'),
    path('remittance/mark-received/', cash_views.mark_received, name='remit-mark-received'),
    path('remittance/<int:remittance_id>/confirm/', cash_views.remittance_confirm, name='remit-confirm'),
    path('remittance/<int:remittance_id>/reject/', cash_views.remittance_reject, name='remit-reject'),
    path('spot-check/', cash_views.spot_check, name='spot-check'),
    path('desk/', cash_views.fleet_desk, name='desk'),
    path('platform/c2b/', platform_views.c2b_list, name='c2b-list'),
    path('platform/c2b/buses/', platform_views.c2b_buses, name='c2b-buses'),
    path('platform/c2b/<int:receipt_id>/assign/', platform_views.c2b_assign, name='c2b-assign'),
    path('platform/ussd-refunds/', platform_views.ussd_refunds, name='ussd-refunds'),
    path('platform/ussd-refunds/<int:payment_id>/refunded/', platform_views.ussd_refunded, name='ussd-refunded'),
    path('platform/c2b/<int:receipt_id>/resolve/', platform_views.c2b_resolve, name='c2b-resolve'),
]
