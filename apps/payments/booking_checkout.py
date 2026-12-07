import re
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from apps.bookings.models import Booking, BookingEmail
from apps.properties.models import Property

from .mercado_pago import MercadoPagoClient, MercadoPagoError
from .models import BookingCharge, SplitConsent


PAYMENT_WINDOW = timedelta(hours=1)
PIX_WINDOW = timedelta(minutes=30)
ESCROW_DAYS = 365
OPEN_CHARGE_STATUSES = (
    BookingCharge.Status.CREATING, BookingCharge.Status.PENDING, BookingCharge.Status.PAID, BookingCharge.Status.DISPUTED,
)


def checkout_configuration():
    try:
        fee = Decimal(settings.MERCADO_PAGO_BOOKING_FEE_PERCENT)
        valid_fee = fee.is_finite() and 0 < fee < 100
    except InvalidOperation:
        valid_fee = False
    if not (valid_fee and settings.MERCADO_PAGO_ACCESS_TOKEN.strip() and settings.MERCADO_PAGO_PUBLIC_KEY
            and re.fullmatch(r'[0-9]{1,32}', settings.MERCADO_PAGO_OWNER_USER_ID)):
        raise ValidationError('O pagamento de reservas está indisponível no momento.')
    return settings.MERCADO_PAGO_OWNER_USER_ID, fee


def check_in_cutoff(check_in):
    return datetime.combine(check_in, time.min, tzinfo=UTC)


def checkout_deadline(check_in, now):
    cutoff = check_in_cutoff(check_in)
    if cutoff <= now + PIX_WINDOW or (check_in - now.astimezone(UTC).date()).days >= ESCROW_DAYS:
        raise ValidationError({'check_in': 'Escolha uma entrada futura dentro do prazo de custódia do pagamento.'})
    return min(now + PAYMENT_WINDOW, cutoff)


def available_host_receiver(owner_id):
    receiver = SplitConsent.objects.filter(
        user_id=owner_id, test_mode=settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE, status=SplitConsent.Status.ACTIVE,
    ).values_list('receiver_id', flat=True).first()
    if receiver is None:
        raise ValidationError('Este anfitrião precisa ativar os recebimentos no Mercado Pago para aceitar pagamentos.')
    return receiver


def _lock_booking(booking_id):
    property_id = Booking.objects.values_list('property_id', flat=True).get(pk=booking_id)
    Property.objects.select_for_update().get(pk=property_id)
    return Booking.objects.select_related('property').select_for_update().get(pk=booking_id)


@sensitive_variables('details')
def start_booking_charge(booking_id, *, guest_id, details):
    owner_receiver, fee = checkout_configuration()
    with transaction.atomic():
        booking = _lock_booking(booking_id)
        now = timezone.now()
        if (booking.guest_id != guest_id or booking.status != Booking.Status.AWAITING_PAYMENT
                or booking.expires_at <= now):
            raise ValidationError('Esta reserva não está disponível para pagamento.')
        if BookingCharge.objects.filter(booking=booking, status__in=OPEN_CHARGE_STATUSES).exists():
            raise ValidationError('Já existe um pagamento em verificação para esta reserva.')
        if details['method'] == BookingCharge.Method.PIX and booking.expires_at < now + PIX_WINDOW:
            raise ValidationError('O prazo desta reserva é insuficiente para um novo Pix.')

        host_receiver = available_host_receiver(booking.property.owner_id)
        total = booking.total_amount()
        platform_fee = (total * fee / 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if booking.currency != 'BRL' or not 0 < platform_fee < total:
            raise ValidationError('O valor da reserva não é compatível com este pagamento.')
        charge = BookingCharge.objects.create(
            booking=booking, method=details['method'], test_mode=settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE,
            total=total, platform_fee=platform_fee, owner_receiver_id=owner_receiver, host_receiver_id=host_receiver,
            reconcile_after=now + timedelta(seconds=30),
        )

    try:
        provider = MercadoPagoClient()
        response = provider.create_order(
            _order_payload(charge, details), idempotency_key=str(charge.reference), device_id=details.get('device_id', ''),
        )
        # Record the order ID even if the first authoritative lookup times out.
        _record_order(charge.pk, response, accept_payment=False)
        if response.get('status') == 'processed':
            reconcile_booking_charge(BookingCharge.objects.get(pk=charge.pk), provider=provider)
    except MercadoPagoError as error:
        # Explicit client errors before an order exists permit a new attempt. Ambiguous responses are reconciled by reference.
        if error.status_code in (400, 401, 403, 422):
            BookingCharge.objects.filter(pk=charge.pk, order_id__isnull=True, status=BookingCharge.Status.CREATING).update(
                status=BookingCharge.Status.FAILED,
            )
        raise


@sensitive_variables('details', 'method', 'transaction_data')
def _order_payload(charge, details):
    order_config = {'split_rules': {'amount_type': 'fixed'}}
    if charge.method == BookingCharge.Method.PIX:
        method = {'id': 'pix', 'type': 'bank_transfer'}
        transaction_data = {'expiration_time': 'PT30M'}
    else:
        method = {
            'id': details['payment_method_id'], 'type': charge.method, 'token': details['token'], 'installments': 1,
        }
        transaction_data = {}
        order_config['online'] = {
            'transaction_security': {'validation': 'on_fraud_risk', 'liability_shift': 'required'},
        }
    transaction_data.update(amount=f'{charge.total:.2f}', payment_method=method)
    return {
        'type': 'online',
        'processing_mode': 'automatic',
        'external_reference': str(charge.reference),
        'total_amount': f'{charge.total:.2f}',
        'payer': {
            'email': details['email'], 'first_name': details['first_name'], 'last_name': details['last_name'],
            'entity_type': 'individual', 'identification': {'type': 'CPF', 'number': details['cpf']},
        },
        'transactions': {'payments': [transaction_data]},
        'config': order_config,
        'splits': [
            {'receiver_id': charge.owner_receiver_id, 'receiver_type': 'owner', 'amount': f'{charge.platform_fee:.2f}'},
            {
                'receiver_id': str(charge.host_receiver_id), 'receiver_type': 'partner',
                'amount': f'{charge.total - charge.platform_fee:.2f}', 'escrow': {'days': ESCROW_DAYS},
            },
        ],
    }


def _money(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def _settlement_date(order, charge):
    if not isinstance(order.get('splits'), list) or len(order['splits']) != 2:
        return None
    receivers = {split.get('receiver_type'): split for split in order['splits'] if isinstance(split, dict)}
    owner, host = receivers.get('owner', {}), receivers.get('partner', {})
    if (str(owner.get('receiver_id')) != charge.owner_receiver_id
            or _money(owner.get('amount')) != charge.platform_fee
            or host.get('receiver_id') != str(charge.host_receiver_id)
            or _money(host.get('amount')) != charge.total - charge.platform_fee):
        return None
    escrow = host.get('escrow') or {}
    try:
        return date.fromisoformat(escrow['release_date'][:10])
    except (TypeError, KeyError, ValueError):
        return None


def _payment_method(order):
    payments = (order.get('transactions') or {}).get('payments') or []
    if payments and isinstance(payments[0], dict) and isinstance(payments[0].get('payment_method'), dict):
        return payments[0]['payment_method']
    return {}


def _challenge_url(method):
    security = method.get('transaction_security') or {}
    value = security.get('url') if isinstance(security, dict) else None
    if not isinstance(value, str) or len(value) > 1000:
        return ''
    try:
        url = urlsplit(value)
    except ValueError:
        return ''
    if (url.scheme == 'https' and url.netloc in ('www.mercadopago.com', 'www.mercadopago.com.br')
            and url.path.startswith('/auth/card/validation/')):
        return value
    return ''


def _record_order(charge_id, order, *, accept_payment=True):
    charge_record = BookingCharge.objects.only('booking_id').get(pk=charge_id)
    with transaction.atomic():
        booking = _lock_booking(charge_record.booking_id)
        charge = BookingCharge.objects.select_for_update().get(pk=charge_id)
        order_id = order.get('id', '')
        if (not isinstance(order_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', order_id)
                or (charge.order_id and charge.order_id != order_id)
                or order.get('external_reference') != str(charge.reference)
                or _money(order.get('total_amount')) != charge.total):
            raise MercadoPagoError('A cobrança retornada não corresponde à reserva.')

        state, detail = order.get('status'), order.get('status_detail')
        if charge.status == BookingCharge.Status.REFUNDED and state != 'refunded' and detail != 'refunded':
            return charge, booking
        now = timezone.now()
        charge.order_id = order_id
        charge.reconcile_after = now + timedelta(seconds=30)
        charge.challenge_url = ''
        if state == 'processed' and detail == 'accredited' and accept_payment:
            charge.status = BookingCharge.Status.PAID
            charge.release_date = _settlement_date(order, charge)
            charge.release_confirmed = charge.release_date == booking.check_in and booking.status == Booking.Status.CONFIRMED

            if booking.status == Booking.Status.AWAITING_PAYMENT:
                if booking.expires_at > now and charge.release_date and charge.release_date > booking.check_in:
                    booking.status = Booking.Status.PENDING
                    booking.expires_at = min(now + timedelta(hours=24), check_in_cutoff(booking.check_in))
                    booking.save(update_fields=['status', 'expires_at'])
                    BookingEmail.objects.get_or_create(booking=booking, kind=BookingEmail.Kind.PAID_REQUEST)
                elif booking.expires_at <= now or (charge.release_date and charge.release_date <= booking.check_in):
                    booking.status = Booking.Status.EXPIRED
                    booking.save(update_fields=['status'])
        elif state == 'refunded' or detail == 'refunded':
            charge.status = BookingCharge.Status.REFUNDED
            if booking.status in (Booking.Status.PENDING, Booking.Status.CONFIRMED, Booking.Status.AWAITING_PAYMENT):
                booking.status = Booking.Status.EXPIRED
                booking.save(update_fields=['status'])
        elif state == 'charged_back' or detail == 'partially_refunded':
            charge.status = BookingCharge.Status.DISPUTED
            if booking.status == Booking.Status.PENDING:
                booking.status = Booking.Status.EXPIRED
                booking.save(update_fields=['status'])
        elif state in ('failed', 'canceled', 'expired') and charge.status != BookingCharge.Status.PAID:
            charge.status = BookingCharge.Status.FAILED
        elif charge.status in (BookingCharge.Status.CREATING, BookingCharge.Status.PENDING):
            charge.status = BookingCharge.Status.PENDING
            if charge.method == BookingCharge.Method.PIX:
                method = _payment_method(order)
                code, image = method.get('qr_code'), method.get('qr_code_base64')
                if isinstance(code, str) and len(code) <= 4096:
                    charge.pix_code = code
                if isinstance(image, str) and len(image) <= 300_000 and re.fullmatch(r'[A-Za-z0-9+/=]+', image):
                    charge.pix_image = image
            elif detail == 'pending_challenge':
                charge.challenge_url = _challenge_url(_payment_method(order))

        charge.save(update_fields=[
            'order_id', 'status', 'pix_code', 'pix_image', 'challenge_url', 'release_date', 'release_confirmed',
            'reconcile_after',
        ])
        return charge, booking


def reconcile_booking_charge(charge, *, provider=None, order=None):
    if charge.test_mode != settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE:
        return
    provider = provider or MercadoPagoClient()
    if order is None:
        order_id = charge.order_id
        if not order_id:
            results = provider.find_orders(str(charge.reference), created_at=charge.created_at).get('data', [])
            matches = [item['id'] for item in results if item.get('external_reference') == str(charge.reference) and item.get('id')]
            if len(matches) != 1:
                return
            order_id = matches[0]
        order = provider.get_order(order_id)

    charge, booking = _record_order(charge.pk, order)
    order_id = charge.order_id
    if booking.status in (Booking.Status.DECLINED, Booking.Status.EXPIRED):
        if charge.status == BookingCharge.Status.PAID:
            provider.refund_order(order_id, idempotency_key=str(charge.refund_key))
        elif charge.status == BookingCharge.Status.PENDING:
            provider.cancel_order(order_id, idempotency_key=str(charge.cancel_key))
        else:
            return
        _record_order(charge.pk, provider.get_order(order_id))
    elif charge.status == BookingCharge.Status.PAID and booking.status == Booking.Status.CONFIRMED:
        if charge.release_confirmed:
            BookingCharge.objects.filter(pk=charge.pk, status=BookingCharge.Status.PAID).update(
                reconcile_after=timezone.now() + timedelta(days=1),
            )
        elif charge.release_date and charge.release_date > booking.check_in:
            provider.set_split_release(
                order_id, receiver_id=charge.host_receiver_id, date=booking.check_in, idempotency_key=str(charge.release_key),
            )
            # PATCH can return multi-status. The GET confirms the configured date for this receiver.
            _record_order(charge.pk, provider.get_order(order_id))
