from django.urls import path

from .views import checkout, my_bookings


app_name = 'bookings'

urlpatterns = [
    path('', my_bookings, name='my_bookings'),
    path('<int:booking_id>/pagamento/', checkout, name='checkout'),
]
