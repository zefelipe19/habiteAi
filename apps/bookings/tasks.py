from datetime import time, timedelta

from celery import shared_task
from django.core.mail import EmailMessage
from django.db.models import F
from django.utils import timezone
from django.utils.formats import date_format

from .models import Booking, BookingEmail


BOOKING_EMAIL_CONTENT = {
    BookingEmail.Kind.REQUESTED: (
        Booking.Status.PENDING, 'Novo pedido de reserva', 'Você recebeu um pedido de reserva para {property}.',
    ),
    BookingEmail.Kind.PAID_REQUEST: (
        Booking.Status.PENDING,
        'Pedido de reserva com pagamento aprovado',
        'O pagamento do pedido para {property} foi aprovado. Confirme ou recuse o pedido em Meus imóveis.',
    ),
    BookingEmail.Kind.CONFIRMED: (
        Booking.Status.CONFIRMED, 'Reserva confirmada', 'Sua reserva para {property} foi confirmada.',
    ),
    BookingEmail.Kind.DECLINED: (
        Booking.Status.DECLINED, 'Pedido de reserva recusado', 'Seu pedido de reserva para {property} foi recusado.',
    ),
    BookingEmail.Kind.CHECK_IN: (
        Booking.Status.CONFIRMED, 'Lembrete de check-in', 'Seu check-in em {property} está previsto para {check_in}.',
    ),
}
MAX_DELIVERY_ATTEMPTS = 4


@shared_task(ignore_result=True)
def dispatch_booking_emails():
    now = timezone.now()
    local_now = timezone.localtime(now)
    if local_now.time() >= time(9):
        tomorrow = local_now.date() + timedelta(days=1)
        booking_ids = (
            Booking.objects.filter(status=Booking.Status.CONFIRMED, check_in=tomorrow)
            .exclude(guest__email='')
            .exclude(email_jobs__kind=BookingEmail.Kind.CHECK_IN)
            .order_by('pk').values_list('pk', flat=True)[:100]
        )
        BookingEmail.objects.bulk_create(
            [BookingEmail(booking_id=pk, kind=BookingEmail.Kind.CHECK_IN, available_at=now) for pk in booking_ids],
            ignore_conflicts=True,
        )

    ids = BookingEmail.objects.filter(
        processed_at__isnull=True, available_at__lte=now, attempts__lt=MAX_DELIVERY_ATTEMPTS,
    ).order_by(
        'available_at', 'pk',
    ).values_list('pk', flat=True)[:100]
    for job_id in ids:
        deliver_booking_email.delay(job_id)


@shared_task(ignore_result=True, acks_late=True)
def deliver_booking_email(job_id):
    now = timezone.now()
    claimed_until = now + timedelta(minutes=5)
    job_queryset = BookingEmail.objects.filter(pk=job_id, processed_at__isnull=True)
    if not job_queryset.filter(available_at__lte=now, attempts__lt=MAX_DELIVERY_ATTEMPTS).update(
        available_at=claimed_until, attempts=F('attempts') + 1,
    ):
        return

    job = BookingEmail.objects.select_related('booking__guest', 'booking__property__owner').filter(pk=job_id).first()
    if job is None:
        return
    booking = job.booking
    expected_status, subject, body = BOOKING_EMAIL_CONTENT[job.kind]
    host_notice = job.kind in (BookingEmail.Kind.REQUESTED, BookingEmail.Kind.PAID_REQUEST)
    recipient = booking.property.owner if host_notice else booking.guest
    valid = booking.status == expected_status and bool(recipient.email)
    if host_notice:
        valid = valid and booking.expires_at > now
    if job.kind == BookingEmail.Kind.CHECK_IN:
        valid = valid and booking.check_in == timezone.localdate(now) + timedelta(days=1)

    if valid:
        sent = EmailMessage(
            subject=subject,
            body=body.format(property=booking.property.title, check_in=date_format(booking.check_in, 'SHORT_DATE_FORMAT')),
            to=[recipient.email],
        ).send(using='email_delivery')
        if sent != 1:
            return

    job_queryset.filter(available_at=claimed_until).update(processed_at=timezone.now())
