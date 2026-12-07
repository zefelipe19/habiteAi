from django.conf import settings
from django.db import models
from django.utils import timezone


class Booking(models.Model):
    class Status(models.TextChoices):
        AWAITING_PAYMENT = 'awaiting_payment', 'Aguardando pagamento'
        PENDING = 'pending', 'Aguardando aprovação'
        CONFIRMED = 'confirmed', 'Confirmada'
        DECLINED = 'declined', 'Recusado'
        EXPIRED = 'expired', 'Expirada'

    property = models.ForeignKey('properties.Property', on_delete=models.PROTECT, related_name='bookings')
    guest = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='bookings')
    check_in = models.DateField('entrada')
    check_out = models.DateField('saída')
    guests = models.PositiveSmallIntegerField('hóspedes')
    nightly_rate = models.DecimalField('valor da diária', max_digits=10, decimal_places=2)
    currency = models.CharField('moeda', max_length=3)
    status = models.CharField('status', max_length=16, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField('data do pedido', auto_now_add=True)
    expires_at = models.DateTimeField('prazo de aprovação')

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(check_out__gt=models.F('check_in')), name='booking_checkout_after_checkin',
            ),
            models.CheckConstraint(condition=models.Q(guests__gte=1), name='booking_guests_at_least_one'),
            models.CheckConstraint(condition=models.Q(nightly_rate__gt=0), name='booking_nightly_rate_positive'),
        ]

    def total_amount(self):
        return self.nightly_rate * (self.check_out - self.check_in).days


class BookingEmail(models.Model):
    class Kind(models.TextChoices):
        REQUESTED = 'requested', 'Pedido recebido'
        PAID_REQUEST = 'paid_request', 'Pedido pago'
        CONFIRMED = 'confirmed', 'Reserva confirmada'
        DECLINED = 'declined', 'Pedido recusado'
        CHECK_IN = 'check_in', 'Lembrete de check-in'

    booking = models.ForeignKey(Booking, on_delete=models.CASCADE, related_name='email_jobs')
    kind = models.CharField(max_length=12, choices=Kind.choices)
    available_at = models.DateTimeField(default=timezone.now, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['booking', 'kind'], name='bookings_one_email_per_kind')]
