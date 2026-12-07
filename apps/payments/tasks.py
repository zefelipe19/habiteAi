import logging
from datetime import timedelta
from uuid import UUID

from celery import shared_task
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from apps.bookings.models import Booking

from .booking_checkout import OPEN_CHARGE_STATUSES, reconcile_booking_charge
from .mercado_pago import MercadoPagoClient, MercadoPagoError
from .models import BookingCharge, SplitConsent, SplitConsentEvent
from .services import refresh_split_consent


logger = logging.getLogger(__name__)


@shared_task(ignore_result=True, acks_late=True, autoretry_for=(MercadoPagoError,), retry_backoff=True, max_retries=10)
def reconcile_unmatched_booking_order(order_id, test_mode):
    if test_mode != settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE:
        return
    provider = MercadoPagoClient()
    order = provider.get_order(order_id)
    try:
        reference = UUID(str(order.get('external_reference')))
    except ValueError:
        return
    charge = BookingCharge.objects.filter(reference=reference, test_mode=test_mode, order_id__isnull=True).first()
    if charge is not None:
        reconcile_booking_charge(charge, provider=provider, order=order)


@shared_task(ignore_result=True, acks_late=True)
def process_split_consent_events():
    if not settings.MERCADO_PAGO_ACCESS_TOKEN.strip():
        return

    now = timezone.now()
    test_mode = settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE
    consents = SplitConsent.objects.filter(test_mode=test_mode, receiver_id__isnull=False)
    pending = SplitConsentEvent.objects.filter(
        test_mode=test_mode, processed_at__isnull=True, available_at__lte=now,
        receiver_id__in=consents.values('receiver_id'),
    )

    for event in list(pending.order_by('available_at', 'pk')[:20]):
        lease = timezone.now() + timedelta(minutes=5)
        if not pending.filter(pk=event.pk).update(available_at=lease):
            continue

        consent = consents.filter(receiver_id=event.receiver_id).first()
        if consent is None:
            continue
        try:
            refresh_split_consent(consent)
        except MercadoPagoError as error:
            logger.warning('Split consent event %s could not be reconciled (HTTP %s).', event.pk, error.status_code)
            continue

        SplitConsentEvent.objects.filter(pk=event.pk, available_at=lease).update(processed_at=timezone.now())


@shared_task(ignore_result=True, acks_late=True)
def reconcile_split_consents():
    if not settings.MERCADO_PAGO_ACCESS_TOKEN.strip():
        return

    now = timezone.now()
    due = SplitConsent.objects.filter(
        test_mode=settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE,
        status__in=(SplitConsent.Status.PENDING, SplitConsent.Status.ACTIVE),
        receiver_id__isnull=False, reconcile_after__lte=now,
    )
    for consent in list(due.order_by('reconcile_after', 'pk')[:20]):
        if not due.filter(pk=consent.pk, receiver_id=consent.receiver_id).update(
            reconcile_after=timezone.now() + timedelta(minutes=15),
        ):
            continue
        try:
            refresh_split_consent(consent)
        except MercadoPagoError as error:
            logger.warning('Split consent %s could not be reconciled (HTTP %s).', consent.pk, error.status_code)


@shared_task(ignore_result=True, acks_late=True)
def reconcile_booking_charges():
    now = timezone.now()
    expired = Booking.objects.filter(expires_at__lte=now).filter(
        Q(status=Booking.Status.AWAITING_PAYMENT)
        | Q(status=Booking.Status.PENDING, charges__status=BookingCharge.Status.PAID),
    )
    expired.update(status=Booking.Status.EXPIRED)
    if not settings.MERCADO_PAGO_ACCESS_TOKEN.strip():
        return

    due = BookingCharge.objects.filter(
        test_mode=settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE,
        status__in=OPEN_CHARGE_STATUSES, reconcile_after__lte=now,
    )
    for charge in list(due.order_by('reconcile_after', 'pk')[:20]):
        if not due.filter(pk=charge.pk).update(reconcile_after=now + timedelta(minutes=2)):
            continue
        try:
            reconcile_booking_charge(charge)
        except MercadoPagoError as error:
            logger.warning('Booking charge %s could not be reconciled (HTTP %s).', charge.pk, error.status_code)
