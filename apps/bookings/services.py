from contextlib import contextmanager
from datetime import datetime, time, timedelta
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED

from django.core.exceptions import ValidationError
from django.db import OperationalError, transaction
from django.db.models import Case, Count, Q, TextChoices, Value, When
from django.utils import timezone

from apps.properties.models import Property

from .models import Booking


class GuestBookingFilter(TextChoices):
    ACCEPTED = 'aceitas', 'Aceitas'
    OPEN = 'em-aberto', 'Em aberto'
    FINISHED = 'finalizadas', 'Finalizadas'


def _pending_booking_filter(*, now):
    return Q(status=Booking.Status.PENDING, expires_at__gt=now, check_in__gte=timezone.localdate(now))


def pending_requests_by_property(*, owner):
    return (
        Booking.objects.filter(_pending_booking_filter(now=timezone.now()), property__owner=owner)
        .values('property_id', 'property__title')
        .annotate(pending_count=Count('pk'))
        .order_by('property__title', 'property_id')
    )


def list_property_booking_requests(*, property_instance):
    return (
        Booking.objects.filter(property=property_instance)
        .select_related('guest')
        .annotate(awaiting_response=Case(
            When(_pending_booking_filter(now=timezone.now()), then=Value(True)),
            default=Value(False),
        ))
        .order_by('-awaiting_response', '-created_at', '-pk')
    )


def list_guest_bookings(*, guest, status):
    now = timezone.now()
    bookings = (
        Booking.objects.filter(guest=guest)
        .select_related('property', 'property__address')
        .annotate(guest_status=Case(
            When(_pending_booking_filter(now=now), then=Value(GuestBookingFilter.OPEN)),
            When(
                status=Booking.Status.CONFIRMED,
                check_out__gt=timezone.localdate(now),
                then=Value(GuestBookingFilter.ACCEPTED),
            ),
            default=Value(GuestBookingFilter.FINISHED),
        ))
        .order_by('-created_at', '-pk')
    )
    return bookings.filter(guest_status=status) if status else bookings


def _overlapping_bookings(*, property_id, check_in, check_out, now):
    return Booking.objects.filter(
        property_id=property_id, check_in__lt=check_out, check_out__gt=check_in,
    ).filter(Q(status=Booking.Status.CONFIRMED) | _pending_booking_filter(now=now))


@contextmanager
def _booking_transaction():
    try:
        with transaction.atomic():
            yield
    except OperationalError as error:
        sqlite_code = getattr(error.__cause__, 'sqlite_errorcode', 0)
        if (sqlite_code & 0xFF) in (SQLITE_BUSY, SQLITE_LOCKED):
            raise ValidationError('O calendário está sendo atualizado. Tente novamente.', code='busy') from error
        raise


def request_booking(*, property_id, guest, check_in, check_out, guests):
    try:
        with _booking_transaction():
            # Serialize requests for the same property on databases with row locks.
            # SQLite rejects a concurrent write when its snapshot cannot be upgraded.
            property_instance = Property.objects.select_for_update().get(pk=property_id)
            if property_instance.owner_id == guest.pk or not property_instance.accepts_booking_requests:
                raise ValidationError('Este imóvel não está disponível para receber seu pedido.', code='unavailable')

            booking_settings = property_instance.booking_settings
            now = timezone.now()
            nights = (check_out - check_in).days
            if check_in < timezone.localdate(now):
                raise ValidationError({'check_in': 'Escolha uma data de entrada a partir de hoje.'})
            if nights <= 0:
                raise ValidationError({'check_out': 'A saída deve ser posterior à entrada.'})
            if nights < booking_settings.min_nights:
                raise ValidationError({'check_out': f'A estadia mínima é de {booking_settings.min_nights} noite(s).'})
            if booking_settings.max_nights is not None and nights > booking_settings.max_nights:
                raise ValidationError({'check_out': f'A estadia máxima é de {booking_settings.max_nights} noite(s).'})
            if not 1 <= guests <= property_instance.max_guests:
                raise ValidationError({'guests': f'O imóvel acomoda até {property_instance.max_guests} hóspede(s).'})

            overlaps = _overlapping_bookings(
                property_id=property_id, check_in=check_in, check_out=check_out, now=now,
            ).exists()
            if overlaps:
                raise ValidationError('O imóvel já está reservado ou solicitado para essas datas.', code='overlap')

            end_of_check_in = timezone.make_aware(datetime.combine(check_in, time.max))
            return Booking.objects.create(
                property=property_instance,
                guest=guest,
                check_in=check_in,
                check_out=check_out,
                guests=guests,
                nightly_rate=booking_settings.nightly_rate,
                currency=booking_settings.currency,
                expires_at=min(now + timedelta(hours=24), end_of_check_in),
            )
    except Property.DoesNotExist as error:
        raise ValidationError('Este imóvel não está disponível para receber pedidos.', code='unavailable') from error


def respond_to_booking_request(*, owner, property_id, booking_id, status):
    with _booking_transaction():
        property_instance = Property.objects.select_for_update().get(pk=property_id, owner=owner)
        booking = Booking.objects.get(pk=booking_id, property=property_instance)
        if status not in (Booking.Status.CONFIRMED, Booking.Status.DECLINED):
            raise ValidationError('Escolha se deseja aceitar ou recusar o pedido.', code='invalid_response')

        now = timezone.now()
        updated = Booking.objects.filter(pk=booking.pk).filter(_pending_booking_filter(now=now)).update(status=status)
        if not updated:
            if booking.status != Booking.Status.PENDING:
                raise ValidationError('Este pedido já foi respondido.', code='already_answered')
            raise ValidationError('O prazo para responder a este pedido terminou.', code='expired')

        if status == Booking.Status.CONFIRMED and _overlapping_bookings(
            property_id=property_id, check_in=booking.check_in, check_out=booking.check_out, now=now,
        ).exclude(pk=booking.pk).exists():
            raise ValidationError('Existe outro pedido ou reserva para essas datas.', code='overlap')
