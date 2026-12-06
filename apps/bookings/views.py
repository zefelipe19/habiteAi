from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import render
from django.views.decorators.http import require_safe

from .services import GuestBookingFilter, list_guest_bookings


@login_required
@require_safe
def my_bookings(request):
    status = request.GET.get('status', '')
    if status not in GuestBookingFilter.values:
        status = ''

    bookings = list_guest_bookings(guest=request.user, status=status)
    return render(request, 'bookings/my_bookings.html', {
        'booking_filters': [('', 'Todas'), *GuestBookingFilter.choices],
        'selected_status': status,
        'page_obj': Paginator(bookings, 12).get_page(request.GET.get('page')),
    })
