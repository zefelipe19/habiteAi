import re
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from .mercado_pago import MercadoPagoClient, MercadoPagoError
from .models import SplitConsent


CONSENT_PREVIOUS_STATUSES = {
    SplitConsent.Status.PENDING: (SplitConsent.Status.PENDING,),
    SplitConsent.Status.ACTIVE: (SplitConsent.Status.PENDING, SplitConsent.Status.ACTIVE),
    SplitConsent.Status.REJECTED: (SplitConsent.Status.PENDING, SplitConsent.Status.REJECTED),
    SplitConsent.Status.EXPIRED: (SplitConsent.Status.PENDING, SplitConsent.Status.EXPIRED),
    SplitConsent.Status.CANCELED: (SplitConsent.Status.PENDING, SplitConsent.Status.ACTIVE, SplitConsent.Status.CANCELED),
}
MERCADO_PAGO_INVITE_HOSTS = {'www.mercadopago.com', 'www.mercadopago.com.br'}


def get_split_consent(*, user):
    return SplitConsent.objects.filter(user=user, test_mode=settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE).first()


def _safe_invite_url(value):
    if not isinstance(value, str) or len(value) > 500:
        return ''
    try:
        url = urlsplit(value)
    except ValueError:
        return ''
    if url.scheme != 'https':
        return ''
    if url.netloc in MERCADO_PAGO_INVITE_HOSTS and url.path.startswith('/split/invite/'):
        return value
    if url.netloc == 'mpago.la' and re.fullmatch(r'/[A-Za-z0-9]+', url.path) and not (url.query or url.fragment):
        return value
    return ''


def invite_receiver(*, user, seller_email):
    client = MercadoPagoClient()
    consent, _ = SplitConsent.objects.get_or_create(
        user=user, test_mode=settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE,
        defaults={'seller_email': seller_email},
    )
    if not consent.can_invite:
        return

    if consent.status != SplitConsent.Status.REQUESTING:
        SplitConsent.objects.filter(
            pk=consent.pk, idempotency_key=consent.idempotency_key, status=consent.status,
        ).update(
            status=SplitConsent.Status.REQUESTING, seller_email=seller_email,
            receiver_id=None, invite_url='', idempotency_key=uuid4(), reconcile_after=timezone.now(),
        )
        consent.refresh_from_db()
        if consent.status != SplitConsent.Status.REQUESTING:
            return

    if consent.seller_email.casefold() != seller_email.casefold():
        raise ValidationError('Já há um convite em processamento. Tente novamente com o e-mail usado no envio anterior.')

    attempt = SplitConsent.objects.filter(
        pk=consent.pk, idempotency_key=consent.idempotency_key, status=SplitConsent.Status.REQUESTING,
    )
    try:
        response = client.create_split_consent(consent.seller_email, idempotency_key=str(consent.idempotency_key))
    except MercadoPagoError as error:
        if error.status_code in (400, 401, 403, 404, 409, 422):
            attempt.update(status=SplitConsent.Status.FAILED)
        raise

    succeeded = response.get('succeeded')
    if not succeeded and response.get('failed'):
        attempt.update(status=SplitConsent.Status.FAILED)
        raise ValidationError('O Mercado Pago recusou o convite para esse e-mail. Confira a conta e tente novamente.')
    if not isinstance(succeeded, list) or len(succeeded) != 1 or not isinstance(succeeded[0], dict):
        raise MercadoPagoError('O Mercado Pago retornou um convite inválido.')

    invite = succeeded[0]
    status = invite.get('status')
    email = invite.get('seller_email')
    try:
        receiver_id = UUID(invite.get('receiver_id', ''))
    except (ValueError, AttributeError, TypeError):
        raise MercadoPagoError('O Mercado Pago retornou um identificador de convite inválido.') from None
    if not isinstance(status, str) or status not in CONSENT_PREVIOUS_STATUSES or (
        not isinstance(email, str) or email.casefold() != consent.seller_email.casefold()
    ):
        raise MercadoPagoError('O Mercado Pago retornou um convite inválido.')

    try:
        with transaction.atomic():
            attempt.update(receiver_id=receiver_id, status=status, invite_url=_safe_invite_url(invite.get('invite_url')))
    except IntegrityError:
        attempt.update(status=SplitConsent.Status.FAILED)
        raise ValidationError('Essa conta Mercado Pago já está vinculada a outro perfil.') from None


def refresh_split_consent(consent):
    response = MercadoPagoClient().list_split_consents(receiver_id=consent.receiver_id)
    results = response.get('results')
    if isinstance(results, list):
        for result in results:
            if not isinstance(result, dict) or result.get('receiver_id') != str(consent.receiver_id):
                continue
            status = result.get('status')
            if isinstance(status, str) and status in CONSENT_PREVIOUS_STATUSES:
                interval = timedelta(minutes=30) if status == SplitConsent.Status.PENDING else timedelta(days=1)
                SplitConsent.objects.filter(
                    pk=consent.pk, receiver_id=consent.receiver_id, status__in=CONSENT_PREVIOUS_STATUSES[status],
                ).update(
                    status=status, reconcile_after=timezone.now() + interval,
                )
                return
    raise MercadoPagoError('O Mercado Pago não retornou o status da autorização.')
