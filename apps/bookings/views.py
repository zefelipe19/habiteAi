from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_safe

from apps.payments.booking_checkout import OPEN_CHARGE_STATUSES, PIX_WINDOW, start_booking_charge
from apps.payments.mercado_pago import MercadoPagoError
from apps.payments.models import BookingCharge

from .forms import BookingPaymentForm
from .models import Booking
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


@sensitive_post_parameters('token', 'cpf')
@login_required
@never_cache
@require_http_methods(['GET', 'HEAD', 'POST'])
def checkout(request, booking_id):
    booking = get_object_or_404(Booking.objects.select_related('property'), pk=booking_id, guest=request.user)
    charge = booking.charges.order_by('-pk').first()
    now = timezone.now()
    payment_window_open = booking.status == Booking.Status.AWAITING_PAYMENT and booking.expires_at > now
    can_pay = settings.BOOKING_PAYMENTS_ENABLED and payment_window_open and (
        not charge or charge.status not in OPEN_CHARGE_STATUSES
    )
    show_pix = payment_window_open and charge and charge.method == BookingCharge.Method.PIX and (
        now < charge.created_at + PIX_WINDOW
    )
    form = BookingPaymentForm(initial={
        'email': request.user.email, 'first_name': request.user.first_name, 'last_name': request.user.last_name,
    })
    if request.method == 'POST':
        if not can_pay:
            messages.info(request, 'Confira o status do pagamento desta reserva.')
            return redirect('bookings:checkout', booking_id=booking.pk)
        form = BookingPaymentForm(request.POST)
        if form.is_valid():
            try:
                start_booking_charge(booking.pk, guest_id=request.user.pk, details=form.cleaned_data)
            except ValidationError as error:
                form.add_error(None, error)
            except MercadoPagoError as error:
                if error.method_unavailable:
                    messages.error(request, 'Este meio de pagamento está indisponível para a reserva. Escolha outra opção.')
                elif error.status_code in (400, 422):
                    messages.error(request, 'A cobrança não foi aprovada. Confira os dados e tente novamente.')
                elif error.status_code in (401, 403):
                    messages.error(request, 'O pagamento de reservas está indisponível no momento.')
                else:
                    messages.info(request, 'A tentativa está em verificação. Acompanhe a confirmação nesta página.')
                return redirect('bookings:checkout', booking_id=booking.pk)
            else:
                return redirect('bookings:checkout', booking_id=booking.pk)

    return render(request, 'bookings/checkout.html', {
        'booking': booking, 'charge': charge, 'form': form, 'can_pay': can_pay,
        'payment_window_open': payment_window_open, 'show_pix': show_pix,
        'public_key': settings.MERCADO_PAGO_PUBLIC_KEY,
    })
