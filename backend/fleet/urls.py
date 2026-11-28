from django.urls import path

from . import views

app_name = 'fleet'

urlpatterns = [
    path('qr/bus/<int:bus_id>.svg', views.bus_qr, name='bus-qr'),
    path('qr/stage/<int:stage_id>.svg', views.stage_qr, name='stage-qr'),
    path('qr/sheet/', views.qr_sheet, name='qr-sheet'),
    path('b/<int:company_id>/<str:fleet>/', views.public_bus, name='public-bus'),
    path('s/<int:company_id>/<int:stage_id>/', views.public_stage, name='public-stage'),
]
