import hmac
import json
from datetime import timedelta
from unittest.mock import Mock, patch
from uuid import UUID

import requests
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from .mercado_pago import MercadoPagoClient, MercadoPagoError
from .models import SplitConsent, SplitConsentEvent
from .tasks import process_split_consent_events, reconcile_split_consents


@override_settings(
    MERCADO_PAGO_WEBHOOK_SECRET='test-secret', MERCADO_PAGO_ACCESS_TOKEN='fake-token',
    MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE=True,
)
class SplitConsentWebhookTests(TestCase):
    receiver_id = UUID('550e8400-e29b-41d4-a716-446655440000')

    @classmethod
    def setUpTestData(cls):
        host = get_user_model().objects.create_user(username='webhook-host')
        cls.consent = SplitConsent.objects.create(
            user=host, test_mode=True, seller_email='host@example.test',
            receiver_id=cls.receiver_id, status=SplitConsent.Status.PENDING,
        )

    def signed_delivery(self, *, signed_id=None, signature=None):
        ts = '1760000000'
        request_id = 'test-request'
        manifest = f'request-id:{request_id};ts:{ts};'
        url = reverse('mercado_pago_split_webhook')
        if signed_id:
            manifest = f'id:{signed_id};' + manifest
            url += f'?data.id={signed_id}'
        signature = signature or hmac.digest(b'test-secret', manifest.encode(), 'sha256').hex()
        return Client(enforce_csrf_checks=True).post(
            url, {'receiver_id': str(self.receiver_id), 'action': 'consent.accepted'},
            content_type='application/json', HTTP_X_REQUEST_ID=request_id, HTTP_X_SIGNATURE=f'ts={ts},v1={signature}',
        )

    @patch('apps.payments.mercado_pago.MercadoPagoClient.list_split_consents')
    def test_signed_delivery_is_recorded_once_and_retried_when_provider_is_unavailable(self, lookup):
        self.assertEqual(self.signed_delivery().status_code, 200)
        self.assertEqual(self.signed_delivery().status_code, 200)
        lookup.assert_not_called()
        event = SplitConsentEvent.objects.get()

        lookup.side_effect = MercadoPagoError('Temporariamente indisponível', status_code=503)
        process_split_consent_events()
        event.refresh_from_db()
        self.assertIsNone(event.processed_at)

        SplitConsentEvent.objects.filter(pk=event.pk).update(available_at=event.available_at - timedelta(minutes=6))
        lookup.side_effect = None
        lookup.return_value = {'results': [{'receiver_id': str(self.receiver_id), 'status': 'ACTIVE'}]}
        process_split_consent_events()
        process_split_consent_events()

        event.refresh_from_db()
        self.consent.refresh_from_db()
        self.assertEqual(lookup.call_count, 2)
        self.assertIsNotNone(event.processed_at)
        self.assertEqual(self.consent.status, SplitConsent.Status.ACTIVE)

    def test_rejects_invalid_signature_and_mismatched_resource(self):
        self.assertEqual(self.signed_delivery(signature='0' * 64).status_code, 401)
        self.assertEqual(self.signed_delivery(signed_id=UUID(int=1)).status_code, 400)
        self.assertFalse(SplitConsentEvent.objects.exists())

    @patch('apps.payments.mercado_pago.MercadoPagoClient.list_split_consents')
    def test_reconciliation_reads_provider_status_without_a_webhook(self, lookup):
        lookup.return_value = {'results': [{'receiver_id': str(self.receiver_id), 'status': 'ACTIVE'}]}
        reconcile_split_consents()
        reconcile_split_consents()

        lookup.assert_called_once_with(receiver_id=self.receiver_id)
        self.consent.refresh_from_db()
        self.assertEqual(self.consent.status, SplitConsent.Status.ACTIVE)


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


@override_settings(MERCADO_PAGO_ACCESS_TOKEN='fake-token', MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE=True)
class ReceivingSettingsTests(TestCase):
    receiver_id = UUID('550e8400-e29b-41d4-a716-446655440000')
    seller_email = 'anfitriao@example.test'
    invite_url = f'https://www.mercadopago.com/split/invite/{receiver_id}'

    @classmethod
    def setUpTestData(cls):
        cls.host = get_user_model().objects.create_user(username='host', email='perfil@example.test')
        cls.other_host = get_user_model().objects.create_user(username='other_host')

    def setUp(self):
        self.url = reverse('payments:receiving_settings')
        self.client.force_login(self.host)

    def invite_response(self, *, invite_url=None):
        response = Mock(status_code=201)
        response.json.return_value = {
            'succeeded': [{
                'receiver_id': str(self.receiver_id), 'seller_email': self.seller_email,
                'status': 'PENDING', 'invite_url': self.invite_url if invite_url is None else invite_url,
            }],
            'failed': [],
        }
        return response

    def test_receiving_settings_requires_login(self):
        self.client.logout()
        self.assertRedirects(self.client.get(self.url), f'{reverse("account_login")}?next={self.url}')
        self.assertRedirects(self.client.post(self.url, {'action': 'invite'}), f'{reverse("account_login")}?next={self.url}')

    @patch('apps.payments.mercado_pago.requests.request')
    def test_invite_is_bound_to_host_and_activated_by_provider_status(self, request):
        self.assertContains(self.client.get(reverse('profile:settings')), f'href="{self.url}">Recebimentos')
        request.return_value = self.invite_response()

        response = self.client.post(self.url, {
            'action': 'invite', 'seller_email': self.seller_email,
            'user': self.other_host.pk, 'receiver_id': str(UUID(int=1)),
        }, follow=True)

        self.assertRedirects(response, self.url)
        self.assertContains(response, 'Aguardando autorização')
        self.assertContains(response, self.invite_url)
        consent = SplitConsent.objects.get(user=self.host, test_mode=True)
        self.assertEqual(consent.receiver_id, self.receiver_id)
        self.assertEqual(consent.status, SplitConsent.Status.PENDING)
        self.assertEqual(consent.idempotency_key.version, 4)
        self.assertEqual(request.call_args.kwargs['headers']['X-Idempotency-Key'], str(consent.idempotency_key))
        self.assertEqual(request.call_args.kwargs['json'], {'invites': [{'seller_email': self.seller_email}]})

        self.assertRedirects(self.client.post(self.url, {'action': 'invite', 'seller_email': self.seller_email}), self.url)
        request.assert_called_once()

        request.return_value = Mock(status_code=200)
        request.return_value.json.return_value = {'results': [
            {'receiver_id': str(UUID(int=1)), 'status': 'REJECTED'},
            {'receiver_id': str(self.receiver_id), 'status': 'ACTIVE'},
        ]}
        response = self.client.post(self.url, {'action': 'refresh', 'receiver_id': str(UUID(int=1))}, follow=True)

        self.assertContains(response, 'Conta conectada')
        self.assertEqual(request.call_args.kwargs['params'], {'receiver_id': str(self.receiver_id)})
        consent.refresh_from_db()
        self.assertEqual(consent.status, SplitConsent.Status.ACTIVE)

    @patch('apps.payments.mercado_pago.requests.request')
    def test_retry_after_timeout_reuses_the_saved_invitation_key(self, request):
        request.side_effect = [requests.Timeout(), self.invite_response()]
        form_data = {'action': 'invite', 'seller_email': self.seller_email}

        response = self.client.post(self.url, form_data)
        self.assertContains(response, 'Não foi possível criar o convite agora.')
        consent = SplitConsent.objects.get(user=self.host)
        self.assertEqual(consent.status, SplitConsent.Status.REQUESTING)

        response = self.client.post(self.url, form_data)
        self.assertRedirects(response, self.url)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args_list[0], request.call_args_list[1])
        consent.refresh_from_db()
        self.assertEqual(consent.status, SplitConsent.Status.PENDING)

    @patch('apps.payments.mercado_pago.requests.request')
    def test_shows_short_invite_link_returned_by_mercado_pago(self, request):
        invite_url = 'https://mpago.la/2TestInvite'
        request.return_value = self.invite_response(invite_url=invite_url)

        response = self.client.post(self.url, {'action': 'invite', 'seller_email': self.seller_email}, follow=True)

        self.assertContains(response, f'href="{invite_url}"')
        self.assertEqual(SplitConsent.objects.get(user=self.host).invite_url, invite_url)

    @patch('apps.payments.mercado_pago.requests.request')
    def test_invite_link_must_be_from_mercado_pago(self, request):
        request.return_value = self.invite_response(invite_url='https://www.mercadopago.com.example.test/split/invite/123')

        response = self.client.post(self.url, {'action': 'invite', 'seller_email': self.seller_email}, follow=True)

        self.assertNotContains(response, 'www.mercadopago.com.example.test')
        self.assertContains(response, 'Abra o convite enviado ao e-mail')
        self.assertEqual(SplitConsent.objects.get(user=self.host).invite_url, '')

    @patch('apps.payments.mercado_pago.requests.request')
    def test_receiver_cannot_be_linked_to_another_profile(self, request):
        SplitConsent.objects.create(
            user=self.other_host, test_mode=True, seller_email=self.seller_email,
            receiver_id=self.receiver_id, status=SplitConsent.Status.ACTIVE,
        )
        request.return_value = self.invite_response()

        response = self.client.post(self.url, {'action': 'invite', 'seller_email': self.seller_email})

        self.assertContains(response, 'Essa conta Mercado Pago já está vinculada a outro perfil.')
        self.assertIsNone(SplitConsent.objects.get(user=self.host).receiver_id)

    @override_settings(MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE=False)
    def test_test_consent_is_not_used_in_production(self):
        SplitConsent.objects.create(
            user=self.host, test_mode=True, seller_email=self.seller_email,
            receiver_id=self.receiver_id, status=SplitConsent.Status.ACTIVE,
        )

        response = self.client.get(self.url)

        self.assertContains(response, 'Conectar com Mercado Pago')
        self.assertNotContains(response, 'Conta conectada')
