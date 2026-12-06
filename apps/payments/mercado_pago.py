import re
from uuid import UUID

import requests
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from mercadopago import SDK
from mercadopago.config import RequestOptions
from mercadopago.errors import MPServerError
from mercadopago.http import HttpClient


REQUEST_TIMEOUT = (3, 10)


class _OrdersHttpClient(HttpClient):
    def request(self, method, url, **kwargs):
        # Let the caller reconcile a timed-out order before deciding whether to retry it.
        kwargs.update(timeout=REQUEST_TIMEOUT, maxretries=0, retry_on=(), allow_redirects=False)
        return super().request(method, url, **kwargs)


class MercadoPagoError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class MercadoPagoClient:
    BASE_URL = 'https://api.mercadopago.com'

    def __init__(self):
        self._access_token = settings.MERCADO_PAGO_ACCESS_TOKEN.strip()
        if not self._access_token:
            raise ImproperlyConfigured('Configure MERCADO_PAGO_ACCESS_TOKEN para usar o Mercado Pago.')
        self._split_consent_test_mode = settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE
        self._orders = SDK(self._access_token, http_client=_OrdersHttpClient()).order()

    def create_split_consent(self, seller_email: str, *, idempotency_key: str) -> dict:
        """Return the API's per-invite succeeded and failed results."""
        return self._request_split_consent(
            'POST',
            payload={'invites': [{'seller_email': seller_email}]},
            idempotency_key=idempotency_key,
        )

    def list_split_consents(self, *, receiver_id: UUID) -> dict:
        return self._request_split_consent('GET', params={'receiver_id': str(receiver_id)})

    def create_order(self, payload: dict, *, idempotency_key: str) -> dict:
        """Reuse the same persisted key when retrying an order creation."""
        self._require_idempotency_key(idempotency_key)
        options = RequestOptions(custom_headers={'x-idempotency-key': idempotency_key})
        return self._request_order(self._orders.create, payload, request_options=options)

    def get_order(self, order_id: str) -> dict:
        if not re.fullmatch(r'[A-Za-z0-9_-]+', order_id):
            raise ValueError('Identificador de cobrança inválido.')
        return self._request_order(self._orders.get, order_id)

    def _request_order(self, operation, value, *, request_options=None) -> dict:
        try:
            response = operation(value, request_options=request_options)
        except requests.RequestException:
            raise MercadoPagoError('Falha na comunicação com o Mercado Pago.') from None
        except MPServerError as error:
            self._check_status(error.status_code)
            raise MercadoPagoError('O Mercado Pago retornou uma resposta inválida.') from None

        self._check_status(response.status_code)
        return self._require_object(response['response'])

    def _request_split_consent(self, method, *, payload=None, params=None, idempotency_key=None) -> dict:
        headers = {
            'Authorization': f'Bearer {self._access_token}',
            'Accept': 'application/json',
        }
        if method == 'POST':
            self._require_idempotency_key(idempotency_key)
            headers['X-Idempotency-Key'] = idempotency_key
        if self._split_consent_test_mode:
            headers['x-test-token'] = 'true'

        try:
            response = requests.request(
                method, f'{self.BASE_URL}/v1/split-consent', headers=headers, json=payload, params=params,
                timeout=REQUEST_TIMEOUT, allow_redirects=False,
            )
        except requests.RequestException:
            raise MercadoPagoError('Falha na comunicação com o Mercado Pago.') from None

        self._check_status(response.status_code)
        try:
            result = response.json()
        except ValueError:
            raise MercadoPagoError('O Mercado Pago retornou uma resposta inválida.') from None
        return self._require_object(result)

    @staticmethod
    def _require_idempotency_key(idempotency_key):
        if not idempotency_key or not idempotency_key.strip():
            raise ValueError('Informe uma chave de idempotência para a operação.')

    @staticmethod
    def _check_status(status_code):
        if not 200 <= status_code < 300:
            raise MercadoPagoError('O Mercado Pago recusou a solicitação.', status_code=status_code) from None

    @staticmethod
    def _require_object(result):
        if not isinstance(result, dict):
            raise MercadoPagoError('O Mercado Pago retornou uma resposta inválida.')
        return result
