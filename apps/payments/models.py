from uuid import uuid4

from django.conf import settings
from django.db import models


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

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'test_mode'], name='payments_one_split_consent_per_environment'),
        ]

    @property
    def can_invite(self):
        return self.status not in (self.Status.PENDING, self.Status.ACTIVE)
