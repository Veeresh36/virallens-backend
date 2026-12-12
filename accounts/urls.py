from django.urls import path
from . import views

urlpatterns = [
    path('csrf/', views.csrf_view, name='auth-csrf'),
    path('me/', views.me_view, name='auth-me'),
    path('register/', views.register_view, name='auth-register'),
    path('login/', views.login_view, name='auth-login'),
    path('logout/', views.logout_view, name='auth-logout'),
    path('google/login/', views.google_login_view, name='google-login'),
    path('google/callback/', views.google_callback_view, name='google-callback'),
]
