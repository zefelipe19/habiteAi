import json
from unittest.mock import Mock, patch
from uuid import UUID

import requests
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from .mercado_pago import MercadoPagoClient, MercadoPagoError


@override_settings(MERCADO_PAGO_ACCESS_TOKEN='fake-token', MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE=True)
class MercadoPagoClientTests(SimpleTestCase):
    @override_settings(MERCADO_PAGO_ACCESS_TOKEN='')
    def test_client_requires_token(self):
        with self.assertRaises(ImproperlyConfigured):
            MercadoPagoClient()

    @patch('requests.sessions.Session.request')
    def test_order_creation_reuses_the_idempotency_key_after_timeout(self, request):
        success = Mock(status_code=201, content=b'{"id":"ORD123"}')
        success.json.return_value = {'id': 'ORD123'}
        request.side_effect = [requests.Timeout(), success]
        client = MercadoPagoClient()
        payload = {
            'total_amount': '50.00',
            'splits': [
                {'receiver_type': 'owner', 'receiver_id': '12345', 'amount': '5.00'},
                {
                    'receiver_type': 'partner',
                    'receiver_id': '550e8400-e29b-41d4-a716-446655440000',
                    'amount': '45.00',
                    'escrow': {'days': 10},
                },
            ],
        }

        with self.assertRaises(MercadoPagoError):
            client.create_order(payload, idempotency_key='attempt-123')

        self.assertEqual(request.call_count, 1)
        self.assertEqual(client.create_order(payload, idempotency_key='attempt-123'), {'id': 'ORD123'})
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0], request.call_args_list[1])
        self.assertEqual(request.call_args.args, ('POST', 'https://api.mercadopago.com/v1/orders'))
        kwargs = request.call_args.kwargs
        self.assertEqual(json.loads(kwargs['data']), payload)
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer fake-token')
        self.assertEqual(kwargs['headers']['x-idempotency-key'], 'attempt-123')
        self.assertEqual(kwargs['timeout'], (3, 10))
        self.assertFalse(kwargs['allow_redirects'])

    @patch('requests.sessions.Session.request')
    def test_order_creation_requires_an_idempotency_key(self, request):
        with self.assertRaises(ValueError):
            MercadoPagoClient().create_order({}, idempotency_key=' ')

        request.assert_not_called()

    @patch('apps.payments.mercado_pago.requests.request')
    def test_split_consent_requests_send_test_header_only_in_test_mode(self, request):
        request.return_value = Mock(status_code=200)
        request.return_value.json.return_value = {}
        receiver_id = UUID('550e8400-e29b-41d4-a716-446655440000')
        client = MercadoPagoClient()
        client.create_split_consent('host@example.test', idempotency_key='invite-123')
        self.assertEqual(request.call_args.kwargs['json'], {'invites': [{'seller_email': 'host@example.test'}]})
        self.assertEqual(request.call_args.kwargs['headers']['x-test-token'], 'true')

        client.list_split_consents(receiver_id=receiver_id)
        self.assertEqual(request.call_args.kwargs['params'], {'receiver_id': str(receiver_id)})
        self.assertEqual(request.call_args.kwargs['headers']['x-test-token'], 'true')

        with self.settings(MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE=False):
            MercadoPagoClient().create_split_consent('host@example.test', idempotency_key='invite-456')
        self.assertNotIn('x-test-token', request.call_args.kwargs['headers'])

    @patch('requests.sessions.Session.request', autospec=True)
    def test_order_lookup_preserves_error_status_without_exposing_the_response(self, request):
        request.return_value = Mock(status_code=503, content=b'{"message":"provider details"}')
        request.return_value.json.return_value = {'message': 'provider details'}

        with self.assertRaises(MercadoPagoError) as error:
            MercadoPagoClient().get_order('ORD123')

        self.assertEqual(error.exception.status_code, 503)
        self.assertNotIn('provider details', str(error.exception))
        session, method, url = request.call_args.args
        self.assertEqual((method, url), ('GET', 'https://api.mercadopago.com/v1/orders/ORD123'))
        self.assertFalse(session.get_adapter(url).max_retries.is_retry(method, 503))

    @patch('requests.sessions.Session.request')
    def test_order_lookup_handles_invalid_json_from_the_sdk(self, request):
        request.return_value = Mock(status_code=200, content=b'<html>provider details</html>')
        request.return_value.json.side_effect = ValueError('provider details')

        with self.assertRaisesMessage(MercadoPagoError, 'O Mercado Pago retornou uma resposta inválida.'):
            MercadoPagoClient().get_order('ORD123')
