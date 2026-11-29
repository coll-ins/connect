from django.urls import path
from . import views

app_name = 'users'

urlpatterns = [
    path('', views.user_api_root, name='user-api-root'),
    path('csrf/', views.csrf_token, name='csrf-token'),
    path('signup/', views.signup, name='signup'),
    path('signup/code/', views.signup_code, name='signup-code'),
    path('register/', views.signup, name='register'),
    path('admin-signup/', views.admin_signup, name='admin-signup'),
    path('login/', views.user_login, name='login'),
    path('logout/', views.user_logout, name='logout'),
    path('profile/', views.user_profile, name='profile'),
    path('push/', views.push_subscription, name='push-subscription'),
    path('delete-account/', views.delete_account, name='delete-account'),
    path('company-staff/', views.company_staff, name='company-staff'),
    path(
        'company-staff/<int:staff_id>/',
        views.company_staff_detail,
        name='company-staff-detail'
    ),
    path('user-profile/', views.user_profile, name='user_profile'),  # Added alias for test lookup
]