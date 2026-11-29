from django.urls import path

from . import pay_views

app_name = 'pay'

# No word Safaricom rejects in a callback URL (mpesa, safaricom, exec, cmd, sql, query...).
urlpatterns = [
    path('dj/<str:token>/stk/', pay_views.stk_callback, name='stk-callback'),
    path('dj/<str:token>/c2b/validate/', pay_views.c2b_validation, name='c2b-validate'),
    path('dj/<str:token>/c2b/confirm/', pay_views.c2b_confirmation, name='c2b-confirm'),
    path('ussd/<str:token>/', pay_views.ussd_menu, name='ussd'),
]
