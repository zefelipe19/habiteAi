from django.urls import path

from .views import receiving_settings


app_name = 'payments'

urlpatterns = [
    path('', receiving_settings, name='receiving_settings'),
]
