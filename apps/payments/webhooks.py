import json
import re
from uuid import UUID

from django.conf import settings
from django.http import HttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from kombu.exceptions import OperationalError
from mercadopago.webhook import InvalidWebhookSignatureError, WebhookSignatureValidator

from .models import BookingCharge, SplitConsentEvent
from .tasks import reconcile_unmatched_booking_order


def _signature_error(request, signed_id):
    secret = settings.MERCADO_PAGO_WEBHOOK_SECRET
    if not secret:
        return HttpResponse(status=503)

    request_id = request.headers.get('x-request-id')
    if not request_id:
        return HttpResponse(status=401)
    try:
        WebhookSignatureValidator.validate(request.headers.get('x-signature'), request_id, signed_id, secret)
    except InvalidWebhookSignatureError:
        return HttpResponse(status=401)
    return None


@csrf_exempt
@require_POST
def split_consent_webhook(request):
    signed_id = request.GET.get('data.id')
    error = _signature_error(request, signed_id)
    if error is not None:
        return error

    try:
        event = json.loads(request.body)
        receiver_id = UUID(event['receiver_id'])
        action = event['action']
        if action not in SplitConsentEvent.Action.values or (signed_id and UUID(signed_id) != receiver_id):
            return HttpResponse(status=400)
    except (ValueError, KeyError, TypeError, AttributeError):
        return HttpResponse(status=400)

    SplitConsentEvent.objects.get_or_create(
        receiver_id=receiver_id, action=action, test_mode=settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE,
    )
    return HttpResponse(status=200)


@csrf_exempt
@require_POST
def booking_order_webhook(request):
    signed_id = request.GET.get('data.id', '')
    error = _signature_error(request, signed_id)
    if error is not None:
        return error
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', signed_id):
        return HttpResponse(status=400)
    try:
        event = json.loads(request.body)
        if event['type'] != 'order' or str(event['data']['id']).lower() != signed_id.lower():
            return HttpResponse(status=400)
    except (KeyError, ValueError, TypeError):
        return HttpResponse(status=400)

    test_mode = settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE
    if not BookingCharge.objects.filter(order_id__iexact=signed_id, test_mode=test_mode).update(reconcile_after=timezone.now()):
        try:
            reconcile_unmatched_booking_order.delay(str(event['data']['id']), test_mode)
        except OperationalError:
            return HttpResponse(status=503)
    return HttpResponse(status=200)
