from uuid import uuid4

from django.conf import settings
from django.db import models
from django.utils import timezone


class SplitConsent(models.Model):
    class Status(models.TextChoices):
        REQUESTING = 'REQUESTING', 'Convite em processamento'
        FAILED = 'FAILED', 'Falha no envio do convite'
        PENDING = 'PENDING', 'Aguardando autorização'
        ACTIVE = 'ACTIVE', 'Conta conectada'
        REJECTED = 'REJECTED', 'Convite recusado'
        CANCELED = 'CANCELED', 'Conexão cancelada'
        EXPIRED = 'EXPIRED', 'Convite expirado'

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='split_consents')
    test_mode = models.BooleanField()
    seller_email = models.EmailField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.REQUESTING)
    receiver_id = models.UUIDField(null=True, blank=True, unique=True)
    invite_url = models.URLField(max_length=500, blank=True)
    idempotency_key = models.UUIDField(default=uuid4, unique=True, editable=False)
    reconcile_after = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'test_mode'], name='payments_one_split_consent_per_environment'),
        ]

    @property
    def can_invite(self):
        return self.status not in (self.Status.PENDING, self.Status.ACTIVE)


class SplitConsentEvent(models.Model):
    class Action(models.TextChoices):
        ACCEPTED = 'consent.accepted', 'Aceito'
        CANCELED = 'consent.canceled', 'Cancelado'
        EXPIRED = 'consent.expired', 'Expirado'
        REJECTED = 'consent.rejected', 'Recusado'

    receiver_id = models.UUIDField()
    test_mode = models.BooleanField()
    action = models.CharField(max_length=20, choices=Action.choices)
    available_at = models.DateTimeField(default=timezone.now, db_index=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['receiver_id', 'test_mode', 'action'], name='payments_unique_split_consent_event',
            ),
        ]


class BookingCharge(models.Model):
    class Method(models.TextChoices):
        PIX = 'pix', 'Pix'
        CREDIT = 'credit_card', 'Cartão de crédito'
        DEBIT = 'debit_card', 'Cartão de débito'

    class Status(models.TextChoices):
        CREATING = 'creating', 'Verificando a cobrança'
        PENDING = 'pending', 'Aguardando pagamento'
        PAID = 'paid', 'Pagamento aprovado'
        FAILED = 'failed', 'Pagamento recusado ou cancelado'
        REFUNDED = 'refunded', 'Pagamento reembolsado'
        DISPUTED = 'disputed', 'Pagamento em contestação'

    booking = models.ForeignKey('bookings.Booking', on_delete=models.PROTECT, related_name='charges')
    test_mode = models.BooleanField()
    method = models.CharField(max_length=12, choices=Method.choices)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.CREATING)
    total = models.DecimalField(max_digits=14, decimal_places=2)
    platform_fee = models.DecimalField(max_digits=14, decimal_places=2)
    owner_receiver_id = models.CharField(max_length=32)
    host_receiver_id = models.UUIDField()
    order_id = models.CharField(max_length=64, null=True, blank=True, unique=True)
    reference = models.UUIDField(default=uuid4, unique=True, editable=False)
    refund_key = models.UUIDField(default=uuid4, editable=False)
    cancel_key = models.UUIDField(default=uuid4, editable=False)
    release_key = models.UUIDField(default=uuid4, editable=False)
    pix_code = models.TextField(blank=True)
    pix_image = models.TextField(blank=True)
    challenge_url = models.URLField(max_length=1000, blank=True)
    release_date = models.DateField(null=True, blank=True)
    release_confirmed = models.BooleanField(default=False)
    reconcile_after = models.DateTimeField(default=timezone.now, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['booking'], condition=models.Q(status__in=['creating', 'pending', 'paid', 'disputed']),
                name='payments_one_open_charge_per_booking',
            ),
        ]
