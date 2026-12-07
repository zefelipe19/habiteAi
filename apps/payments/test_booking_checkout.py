import hmac
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.bookings.models import Booking, BookingEmail
from apps.bookings.tasks import deliver_booking_email
from apps.properties.models import Property, PropertyBookingSettings

from .mercado_pago import MercadoPagoError
from .models import BookingCharge, SplitConsent
from .tasks import reconcile_booking_charges, reconcile_unmatched_booking_order


@override_settings(
    BOOKING_PAYMENTS_ENABLED=True, MERCADO_PAGO_ACCESS_TOKEN='fake-token', MERCADO_PAGO_PUBLIC_KEY='fake-public-key',
    MERCADO_PAGO_OWNER_USER_ID='12345', MERCADO_PAGO_BOOKING_FEE_PERCENT='10', MERCADO_PAGO_WEBHOOK_SECRET='test-secret',
    MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE=True,
)
class BookingCheckoutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model()
        cls.host = user.objects.create_user(username='host-checkout', email='host@example.test')
        cls.guest = user.objects.create_user(username='guest-checkout', email='guest@example.test')
        cls.other = user.objects.create_user(username='other-checkout')
        cls.property = Property.objects.create(
            title='Casa do teste', description='Casa', property_type='house', owner=cls.host,
            max_guests=2, bedrooms=1, bathrooms=1, beds=1, area_m2=Decimal('50.00'),
        )
        PropertyBookingSettings.objects.create(property=cls.property, nightly_rate=Decimal('100.00'), is_enabled=True)
        SplitConsent.objects.create(
            user=cls.host, test_mode=True, seller_email=cls.host.email,
            receiver_id=uuid4(), status=SplitConsent.Status.ACTIVE,
        )

    def setUp(self):
        self.client.force_login(self.guest)
        self.host_client = Client()
        self.host_client.force_login(self.host)
        self.check_in = timezone.localdate() + timedelta(days=3)
        self.provider_patch = patch('apps.payments.booking_checkout.MercadoPagoClient')
        self.provider = self.enterContext(self.provider_patch).return_value
        self.provider.create_order.side_effect = self.create_order
        self.provider.get_order.side_effect = lambda order_id: deepcopy(self.order)

    def book(self):
        response = self.client.post(reverse('property_detail', args=[self.property.pk]), {
            'check_in': self.check_in.isoformat(), 'check_out': (self.check_in + timedelta(days=2)).isoformat(),
            'guests': 2,
        })
        booking = Booking.objects.get()
        self.url = reverse('bookings:checkout', args=[booking.pk])
        self.assertRedirects(response, self.url)
        return booking

    def pay(self, method='pix', **fields):
        return self.client.post(self.url, {
            'method': method, 'email': self.guest.email, 'first_name': 'Pessoa', 'last_name': 'Teste',
            'cpf': '123.456.789-00', 'total_amount': '1.00', **fields,
        }, follow=True)

    def create_order(self, payload, **options):
        order_id = 'ORDTEST2' if hasattr(self, 'order') else 'ORDTEST'
        self.order = deepcopy(payload)
        self.order.update(id=order_id, status='action_required', status_detail='waiting_payment')
        method = self.order['transactions']['payments'][0]['payment_method']
        if method['id'] == 'pix':
            method.update(qr_code='pix-copia-e-cola', qr_code_base64='YWJj')
        else:
            self.order['status_detail'] = 'pending_challenge'
            method['transaction_security'] = {'url': 'https://www.mercadopago.com/auth/card/validation/pages/remedies/test'}
        return deepcopy(self.order)

    def confirm_payment(self, *, date=None):
        self.order.update(status='processed', status_detail='accredited')
        self.order['splits'][1]['escrow'] = {'release_date': (date or (self.check_in + timedelta(days=90))).isoformat()}
        self.reconcile()

    def reconcile(self):
        BookingCharge.objects.update(reconcile_after=timezone.now())
        reconcile_booking_charges()

    def respond(self, booking, status):
        return self.host_client.post(reverse('property_booking_respond', args=[self.property.pk, booking.pk]), {'status': status})

    @override_settings(MAILERS={'email_delivery': {'BACKEND': 'django.core.mail.backends.locmem.EmailBackend'}})
    def test_pix_notifies_host_only_after_provider_approval_and_schedules_release_at_check_in(self):
        booking = self.book()
        self.assertEqual(booking.status, Booking.Status.AWAITING_PAYMENT)
        self.assertFalse(BookingEmail.objects.exists())
        response = self.pay()
        self.assertContains(response, 'pix-copia-e-cola')
        self.pay()
        self.provider.create_order.assert_called_once()
        payload = self.provider.create_order.call_args.args[0]
        self.assertEqual(payload['total_amount'], '200.00')
        self.assertEqual([split['amount'] for split in payload['splits']], ['20.00', '180.00'])
        self.assertEqual(payload['splits'][1]['escrow'], {'days': 365})

        self.respond(booking, Booking.Status.CONFIRMED)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.AWAITING_PAYMENT)

        self.confirm_payment()
        self.reconcile()
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.PENDING)
        host_notice = BookingEmail.objects.get(kind=BookingEmail.Kind.PAID_REQUEST)
        deliver_booking_email(host_notice.pk)
        deliver_booking_email(host_notice.pk)
        email, = mail.outbox
        self.assertEqual(email.to, [self.host.email])
        self.assertIn('Confirme ou recuse o pedido', email.body)
        self.provider.set_split_release.assert_not_called()

        self.respond(booking, Booking.Status.CONFIRMED)

        def release(order_id, *, date, **kwargs):
            self.order['splits'][1]['escrow']['release_date'] = date.isoformat()

        self.provider.set_split_release.side_effect = release
        self.reconcile()
        self.reconcile()
        booking.refresh_from_db()
        charge = BookingCharge.objects.get()
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertEqual(charge.release_date, self.check_in)
        self.assertTrue(charge.release_confirmed)
        self.provider.set_split_release.assert_called_once_with(
            charge.order_id, receiver_id=charge.host_receiver_id, date=self.check_in, idempotency_key=str(charge.release_key),
        )

    def test_rejected_paid_booking_is_refunded_without_scheduling_release(self):
        booking = self.book()
        self.pay()
        self.confirm_payment()
        self.respond(booking, Booking.Status.DECLINED)

        def refund(*args, **kwargs):
            self.order.update(status='refunded', status_detail='refunded')

        self.provider.refund_order.side_effect = refund
        self.reconcile()
        charge = BookingCharge.objects.get()
        self.assertEqual(charge.status, BookingCharge.Status.REFUNDED)
        self.provider.refund_order.assert_called_once_with(charge.order_id, idempotency_key=str(charge.refund_key))
        self.provider.set_split_release.assert_not_called()

    def test_paid_booking_expires_and_is_refunded_if_the_host_does_not_respond(self):
        booking = self.book()
        self.pay()
        self.confirm_payment()
        Booking.objects.filter(pk=booking.pk).update(expires_at=timezone.now() - timedelta(seconds=1))

        def refund(*args, **kwargs):
            self.order.update(status='refunded', status_detail='refunded')

        self.provider.refund_order.side_effect = refund
        self.reconcile()
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.EXPIRED)
        self.assertEqual(booking.charges.get().status, BookingCharge.Status.REFUNDED)
        self.provider.refund_order.assert_called_once()
        self.provider.set_split_release.assert_not_called()

    def test_unknown_creation_result_recovers_the_order_without_charging_again(self):
        booking = self.book()

        def timeout(payload, **options):
            self.create_order(payload, **options)
            raise MercadoPagoError('Timeout de teste')

        self.provider.create_order.side_effect = timeout
        self.assertContains(self.pay(), 'A tentativa está em verificação')
        charge = booking.charges.get()
        self.assertEqual(charge.status, BookingCharge.Status.CREATING)
        self.provider.find_orders.return_value = {'data': [self.order]}
        self.reconcile()

        charge.refresh_from_db()
        self.assertEqual(charge.order_id, self.order['id'])
        self.assertEqual(charge.status, BookingCharge.Status.PENDING)
        self.provider.find_orders.assert_called_once_with(str(charge.reference), created_at=charge.created_at)
        self.assertContains(self.pay(), 'pix-copia-e-cola')
        self.provider.create_order.assert_called_once()

    def test_confirmed_funds_without_valid_custody_do_not_notify_host(self):
        booking = self.book()
        self.pay()
        self.confirm_payment(date=self.check_in)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.EXPIRED)
        self.assertFalse(BookingEmail.objects.exists())
        self.provider.set_split_release.assert_not_called()

    def test_expired_pix_is_canceled_and_dates_are_released(self):
        booking = self.book()
        self.pay()
        Booking.objects.filter(pk=booking.pk).update(expires_at=timezone.now() - timedelta(seconds=1))

        def cancel(*args, **kwargs):
            self.order.update(status='canceled', status_detail='expired')

        self.provider.cancel_order.side_effect = cancel
        self.reconcile()
        booking.refresh_from_db()
        charge = BookingCharge.objects.get()
        self.assertEqual(booking.status, Booking.Status.EXPIRED)
        self.assertEqual(charge.status, BookingCharge.Status.FAILED)
        self.provider.cancel_order.assert_called_once_with(charge.order_id, idempotency_key=str(charge.cancel_key))

    def test_credit_and_debit_require_token_and_render_provider_challenge(self):
        self.book()
        self.assertContains(self.pay('credit_card'), 'Confira os dados do cartão')
        self.provider.create_order.assert_not_called()
        for method in ('credit_card', 'debit_card'):
            with self.subTest(method=method):
                response = self.pay(method, token='opaque-token', payment_method_id='visa', device_id='browser-device')
                self.assertContains(response, 'Autenticação do cartão no Mercado Pago')
                call = self.provider.create_order.call_args
                self.assertEqual(call.args[0]['transactions']['payments'][0]['payment_method']['type'], method)
                self.assertEqual(call.kwargs['device_id'], 'browser-device')
                self.assertNotContains(response, 'opaque-token')
                BookingCharge.objects.filter(status=BookingCharge.Status.PENDING).update(status=BookingCharge.Status.FAILED)

    def test_another_user_cannot_open_or_pay_the_booking(self):
        self.book()
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url, {'method': 'pix'}).status_code, 404)
        self.provider.create_order.assert_not_called()

    def test_signed_order_webhook_requests_reconciliation_and_ignores_status_in_body(self):
        booking = self.book()
        self.pay()
        self.assertEqual(self.notify_order().status_code, 200)
        reconcile_booking_charges()
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.AWAITING_PAYMENT)
        self.assertFalse(BookingEmail.objects.exists())

    def test_signed_order_webhook_recovers_a_charge_without_an_order_id(self):
        booking = self.book()
        self.pay()
        booking.charges.update(order_id=None, status=BookingCharge.Status.CREATING)
        self.order.update(status='processed', status_detail='accredited')
        self.order['splits'][1]['escrow'] = {'release_date': (self.check_in + timedelta(days=90)).isoformat()}

        with patch('apps.payments.webhooks.reconcile_unmatched_booking_order.delay') as enqueue:
            self.assertEqual(self.notify_order().status_code, 200)
            enqueue.assert_called_once_with('ORDTEST', True)
        with patch('apps.payments.tasks.MercadoPagoClient', return_value=self.provider):
            reconcile_unmatched_booking_order('ORDTEST', True)

        charge = booking.charges.get()
        booking.refresh_from_db()
        self.assertEqual(charge.order_id, 'ORDTEST')
        self.assertEqual(booking.status, Booking.Status.PENDING)
        self.assertEqual(BookingEmail.objects.get().kind, BookingEmail.Kind.PAID_REQUEST)

    def notify_order(self):
        ts = '1760000000'
        request_id = 'checkout-test'
        manifest = f'id:ORDTEST;request-id:{request_id};ts:{ts};'
        signature = hmac.digest(b'test-secret', manifest.encode(), 'sha256').hex()
        return self.client.post(
            reverse('mercado_pago_order_webhook') + '?data.id=ORDTEST',
            {'type': 'order', 'data': {'id': 'ORDTEST', 'status': 'processed'}}, content_type='application/json',
            HTTP_X_REQUEST_ID=request_id, HTTP_X_SIGNATURE=f'ts={ts},v1={signature}',
        )
