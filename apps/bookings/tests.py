from datetime import datetime, time, timedelta
from decimal import Decimal
from urllib.parse import quote
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import NON_FIELD_ERRORS
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.properties.models import Property, PropertyBookingSettings

from .models import Booking, BookingEmail
from .tasks import deliver_booking_email, dispatch_booking_emails


class PropertyBookingRequestTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user(username='anfitriao')
        cls.guest = User.objects.create_user(username='hospede')
        cls.property = Property.objects.create(
            title='Casa no Centro', description='Casa para locação.', property_type=Property.Type.HOUSE,
            owner=cls.owner, max_guests=3, bedrooms=1, bathrooms=1, beds=2, area_m2=Decimal('45.00'),
            status=Property.Status.PUBLISHED,
        )
        cls.booking_settings = PropertyBookingSettings.objects.create(
            property=cls.property, nightly_rate=Decimal('149.90'), min_nights=2, max_nights=7, is_enabled=True,
        )

    def setUp(self):
        self.url = reverse('property_detail', args=[self.property.pk])
        self.manage_url = reverse('property_manage', args=[self.property.pk])
        self.today = timezone.localdate()
        self.booking_data = {
            'check_in': (self.today + timedelta(days=2)).isoformat(),
            'check_out': (self.today + timedelta(days=5)).isoformat(),
            'guests': 2,
        }

    def test_modal_has_login_and_a_return_link_for_visitors(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'Reservar imóvel')
        self.assertContains(response, 'id="property-booking-dialog"')
        self.assertContains(response, 'Entrar para reservar')
        self.assertFalse(response.context['open_booking'])

        login_url = reverse('account_login')
        next_url = quote(f'{self.url}?reserva=1')
        self.assertRedirects(self.client.post(self.url, self.booking_data), f'{login_url}?next={next_url}')
        self.assertTrue(self.client.get(self.url, {'reserva': '1'}).context['open_booking'])
        self.assertFalse(Booking.objects.exists())

    def test_guest_can_submit_a_csrf_protected_request_at_the_listed_price(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.guest)
        self.assertEqual(client.post(self.url, self.booking_data).status_code, 403)
        response = client.get(self.url)
        self.assertContains(response, 'Enviar pedido de reserva')

        response = client.post(self.url, {
            **self.booking_data, 'csrfmiddlewaretoken': client.cookies['csrftoken'].value,
        }, follow=True)

        self.assertRedirects(response, self.url)
        self.assertContains(response, 'Pedido de reserva enviado.')
        self.assertContains(response, 'R$ 449,70')
        booking = Booking.objects.get()
        self.assertEqual(booking.status, Booking.Status.PENDING)
        self.assertEqual(booking.property, self.property)
        self.assertEqual(booking.guest, self.guest)
        self.assertEqual(booking.guests, 2)
        self.assertEqual(booking.nightly_rate, Decimal('149.90'))
        self.assertEqual(booking.currency, 'BRL')
        self.assertGreater(booking.expires_at, timezone.now())
        self.assertTrue(BookingEmail.objects.filter(booking=booking, kind=BookingEmail.Kind.REQUESTED).exists())

    def test_hides_booking_for_the_owner_and_when_requests_are_disabled(self):
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get(self.url), 'Reservar imóvel')
        self.assertEqual(self.client.post(self.url, self.booking_data).status_code, 404)

        self.client.force_login(self.guest)
        self.booking_settings.is_enabled = False
        self.booking_settings.save(update_fields=['is_enabled'])
        self.assertNotContains(self.client.get(self.url), 'Reservar imóvel')
        self.assertEqual(self.client.post(self.url, self.booking_data).status_code, 404)
        self.assertFalse(Booking.objects.exists())

    def test_reopens_modal_with_validation_errors(self):
        self.client.force_login(self.guest)
        invalid_inputs = [
            ('check_in', (self.today - timedelta(days=1)).isoformat()),
            ('check_out', self.booking_data['check_in']),
            ('check_out', (self.today + timedelta(days=3)).isoformat()),
            ('check_out', (self.today + timedelta(days=10)).isoformat()),
            ('guests', 4),
        ]
        for field, value in invalid_inputs:
            with self.subTest(field=field, value=value):
                response = self.client.post(self.url, {**self.booking_data, field: value})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context['open_booking'])
                self.assertTrue(response.context['booking_form'].has_error(field))
                self.assertFalse(Booking.objects.exists())

    def test_holds_overlap_but_allows_check_in_on_the_previous_check_out(self):
        self.client.force_login(self.guest)
        self.assertRedirects(self.client.post(self.url, self.booking_data), self.url)
        response = self.client.post(self.url, self.booking_data)
        self.assertTrue(response.context['booking_form'].has_error(NON_FIELD_ERRORS, 'overlap'))
        self.assertEqual(Booking.objects.count(), 1)

        response = self.client.post(self.url, {
            **self.booking_data,
            'check_in': self.booking_data['check_out'],
            'check_out': (self.today + timedelta(days=7)).isoformat(),
        })
        self.assertRedirects(response, self.url)
        self.assertEqual(Booking.objects.count(), 2)

    def test_expired_request_frees_the_period(self):
        self.client.force_login(self.guest)
        self.assertRedirects(self.client.post(self.url, self.booking_data), self.url)
        Booking.objects.update(expires_at=timezone.now() - timedelta(seconds=1))

        self.assertRedirects(self.client.post(self.url, self.booking_data), self.url)
        self.assertEqual(Booking.objects.count(), 2)

    def make_booking(self, **overrides):
        values = {
            'property': self.property,
            'guest': self.guest,
            'check_in': self.today + timedelta(days=2),
            'check_out': self.today + timedelta(days=5),
            'guests': 2,
            'nightly_rate': Decimal('149.90'),
            'currency': 'BRL',
            'expires_at': timezone.now() + timedelta(hours=24),
        }
        return Booking.objects.create(**(values | overrides))

    def response_url(self, booking):
        return reverse('property_booking_respond', args=[self.property.pk, booking.pk])

    @patch('apps.bookings.tasks.deliver_booking_email.delay')
    def test_check_in_reminder_is_sent_once_for_confirmed_booking_on_the_previous_day(self, enqueue):
        self.guest.email = 'hospede@example.test'
        self.guest.save(update_fields=['email'])
        tomorrow = self.today + timedelta(days=1)
        booking = self.make_booking(status=Booking.Status.CONFIRMED, check_in=tomorrow)
        self.make_booking(status=Booking.Status.PENDING, check_in=tomorrow)
        before_nine = timezone.make_aware(datetime.combine(self.today, time(8, 59)))
        at_nine = before_nine + timedelta(minutes=1)

        with patch('apps.bookings.tasks.timezone.now', return_value=before_nine):
            dispatch_booking_emails()
            enqueue.assert_not_called()

        with patch('apps.bookings.tasks.timezone.now', return_value=at_nine):
            dispatch_booking_emails()
            job = BookingEmail.objects.get(booking=booking, kind=BookingEmail.Kind.CHECK_IN)
            enqueue.assert_called_once_with(job.pk)
            deliver_booking_email(job.pk)
            deliver_booking_email(job.pk)
            dispatch_booking_emails()
            enqueue.assert_called_once()

        email, = mail.outbox
        self.assertEqual(email.subject, 'Lembrete de check-in')
        self.assertEqual(email.to, [self.guest.email])
        job.refresh_from_db()
        self.assertEqual(job.processed_at, at_nine)

    def test_new_request_appears_in_owner_notifications_and_management(self):
        self.client.force_login(self.guest)
        self.assertRedirects(self.client.post(self.url, self.booking_data), self.url)
        booking = Booking.objects.get()

        self.client.force_login(self.owner)
        response = self.client.get(reverse('my_properties'))
        self.assertContains(response, 'Pedidos de reserva para responder')
        self.assertContains(response, f'{self.manage_url}#pedidos-de-reserva')
        response = self.client.get(self.manage_url)
        self.assertContains(response, '1 pedido de reserva para responder.')
        self.assertContains(response, self.guest.username)
        self.assertContains(response, booking.check_in.strftime('%d/%m/%Y'))
        self.assertContains(response, 'R$ 449,70')
        self.assertContains(response, self.response_url(booking))
        self.assertContains(response, 'Aceitar reserva')
        self.assertContains(response, 'Recusar pedido')

    def test_notifications_count_only_open_requests_on_the_owners_properties(self):
        pending = self.make_booking()
        expired = self.make_booking(expires_at=timezone.now() - timedelta(seconds=1))
        confirmed = self.make_booking(status=Booking.Status.CONFIRMED)
        other_property = Property.objects.create(
            title='Imóvel de outra pessoa', owner=self.guest, description='Casa.', property_type=Property.Type.HOUSE,
            max_guests=2, bedrooms=1, bathrooms=1, beds=1, area_m2=Decimal('50.00'),
        )
        self.make_booking(property=other_property, guest=self.owner)

        self.client.force_login(self.owner)
        overview = self.client.get(reverse('my_properties'))
        self.assertEqual(list(overview.context['booking_notifications']), [{
            'property_id': self.property.pk, 'property__title': self.property.title, 'pending_count': 1,
        }])
        management = self.client.get(self.manage_url)
        self.assertEqual(management.context['pending_booking_count'], 1)
        self.assertEqual(management.context['booking_requests'][0], pending)
        self.assertContains(management, 'Expirado')
        self.assertContains(management, 'Confirmada')
        self.assertNotContains(management, self.response_url(expired))
        self.assertNotContains(management, self.response_url(confirmed))

    def test_owner_can_confirm_and_the_dates_stay_booked_after_the_original_deadline(self):
        booking = self.make_booking()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        self.assertEqual(client.get(self.response_url(booking)).status_code, 405)
        self.assertEqual(client.post(self.response_url(booking), {'status': 'confirmed'}).status_code, 403)
        client.get(self.manage_url)

        response = client.post(self.response_url(booking), {
            'status': 'confirmed', 'csrfmiddlewaretoken': client.cookies['csrftoken'].value,
        }, follow=True)
        self.assertRedirects(response, f'{self.manage_url}#pedidos-de-reserva')
        self.assertContains(response, 'Reserva confirmada.')
        self.assertNotContains(response, 'pedido de reserva para responder.')
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.CONFIRMED)
        self.assertTrue(BookingEmail.objects.filter(booking=booking, kind=BookingEmail.Kind.CONFIRMED).exists())
        booking.expires_at = timezone.now() - timedelta(seconds=1)
        booking.save(update_fields=['expires_at'])

        self.client.force_login(self.guest)
        response = self.client.post(self.url, self.booking_data)
        self.assertTrue(response.context['booking_form'].has_error(NON_FIELD_ERRORS, 'overlap'))

    def test_owner_can_decline_and_release_the_dates(self):
        booking = self.make_booking()
        self.client.force_login(self.owner)
        response = self.client.post(self.response_url(booking), {'status': 'declined'}, follow=True)
        self.assertContains(response, 'Pedido de reserva recusado.')
        self.assertNotContains(self.client.get(reverse('my_properties')), 'Pedidos de reserva para responder')
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.DECLINED)

        response = self.client.post(self.response_url(booking), {'status': 'confirmed'}, follow=True)
        self.assertContains(response, 'Este pedido já foi respondido.')
        self.client.force_login(self.guest)
        self.assertRedirects(self.client.post(self.url, self.booking_data), self.url)
        self.assertEqual(Booking.objects.count(), 2)

    def test_only_the_owner_of_the_right_property_can_respond(self):
        booking = self.make_booking()
        self.client.force_login(self.guest)
        self.assertEqual(self.client.post(self.response_url(booking), {'status': 'confirmed'}).status_code, 404)
        self.assertNotContains(self.client.get(reverse('my_properties')), 'Pedidos de reserva para responder')

        self.client.force_login(self.owner)
        other_property = Property.objects.create(
            title='Outro imóvel do anfitrião', owner=self.owner, description='Casa.', property_type=Property.Type.HOUSE,
            max_guests=2, bedrooms=1, bathrooms=1, beds=1, area_m2=Decimal('50.00'),
        )
        wrong_url = reverse('property_booking_respond', args=[other_property.pk, booking.pk])
        self.assertEqual(self.client.post(wrong_url, {'status': 'confirmed'}).status_code, 404)
        booking.refresh_from_db()
        self.assertEqual(booking.status, Booking.Status.PENDING)

    def test_owner_cannot_respond_after_the_deadline_or_after_check_in_day(self):
        self.client.force_login(self.owner)
        for booking in (
            self.make_booking(expires_at=timezone.now() - timedelta(seconds=1)),
            self.make_booking(check_in=self.today - timedelta(days=1)),
        ):
            with self.subTest(booking=booking.pk):
                response = self.client.post(self.response_url(booking), {'status': 'confirmed'}, follow=True)
                self.assertContains(response, 'O prazo para responder a este pedido terminou.')
                booking.refresh_from_db()
                self.assertEqual(booking.status, Booking.Status.PENDING)

    def test_approval_rolls_back_if_there_is_already_a_confirmed_overlap(self):
        pending = self.make_booking()
        self.make_booking(status=Booking.Status.CONFIRMED)
        self.client.force_login(self.owner)

        response = self.client.post(self.response_url(pending), {'status': 'confirmed'}, follow=True)
        self.assertContains(response, 'Existe outro pedido ou reserva para essas datas.')
        pending.refresh_from_db()
        self.assertEqual(pending.status, Booking.Status.PENDING)


class GuestBookingHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.guest = User.objects.create_user(username='hospede')
        cls.owner = User.objects.create_user(username='anfitriao')
        cls.other_guest = User.objects.create_user(username='outro-hospede')
        property_data = {
            'description': 'Casa para locação.', 'property_type': Property.Type.HOUSE,
            'max_guests': 3, 'bedrooms': 1, 'bathrooms': 1, 'beds': 2, 'area_m2': Decimal('45.00'),
        }
        cls.listing = Property.objects.create(title='Casa com varanda', owner=cls.owner, **property_data)
        cls.own_listing = Property.objects.create(title='Casa anunciada pelo hóspede', owner=cls.guest, **property_data)

    def setUp(self):
        self.client.force_login(self.guest)
        self.url = reverse('bookings:my_bookings')
        self.today = timezone.localdate()
        self.now = timezone.now()

    def make_booking(self, **overrides):
        values = {
            'property': self.listing,
            'guest': self.guest,
            'check_in': self.today + timedelta(days=2),
            'check_out': self.today + timedelta(days=5),
            'guests': 2,
            'nightly_rate': Decimal('149.90'),
            'currency': 'BRL',
            'expires_at': self.now + timedelta(hours=1),
        }
        return Booking.objects.create(**(values | overrides))

    def test_login_is_required_and_account_page_links_to_reservations(self):
        self.assertContains(self.client.get(reverse('profile:settings')), f'href="{self.url}"')
        self.client.logout()

        login_url = reverse('account_login')
        self.assertRedirects(self.client.get(self.url), f'{login_url}?next={self.url}')

    def test_history_lists_only_reservations_made_by_the_signed_in_guest(self):
        own_booking = self.make_booking()
        self.make_booking(guest=self.other_guest)
        self.make_booking(guest=self.other_guest, property=self.own_listing)

        response = self.client.get(self.url)
        self.assertEqual(list(response.context['page_obj']), [own_booking])
        self.assertContains(response, self.listing.title)
        self.assertContains(response, reverse('property_detail', args=[self.listing.pk]))
        self.assertContains(response, own_booking.check_in.strftime('%d/%m/%Y'))
        self.assertContains(response, own_booking.check_out.strftime('%d/%m/%Y'))
        self.assertContains(response, 'R$ 449,70')
        self.assertNotContains(response, self.own_listing.title)

    def test_filters_distinguish_open_accepted_and_finished_reservations(self):
        pending = self.make_booking()
        confirmed = self.make_booking(status=Booking.Status.CONFIRMED, expires_at=self.now - timedelta(days=1))
        in_progress = self.make_booking(status=Booking.Status.CONFIRMED, check_in=self.today - timedelta(days=1))
        completed = self.make_booking(
            status=Booking.Status.CONFIRMED, check_in=self.today - timedelta(days=3), check_out=self.today,
        )
        declined = self.make_booking(status=Booking.Status.DECLINED)
        expired = self.make_booking(expires_at=self.now - timedelta(seconds=1))
        expired_after_check_in = self.make_booking(check_in=self.today - timedelta(days=1))
        expected = {
            'em-aberto': [pending],
            'aceitas': [confirmed, in_progress],
            'finalizadas': [completed, declined, expired, expired_after_check_in],
        }
        for status, bookings in expected.items():
            with self.subTest(status=status):
                response = self.client.get(self.url, {'status': status})
                self.assertEqual(response.context['selected_status'], status)
                self.assertCountEqual(list(response.context['page_obj']), bookings)

        response = self.client.get(self.url, {'status': 'finalizadas'})
        self.assertContains(response, 'Estadia concluída')
        self.assertContains(response, 'Recusado')
        self.assertContains(response, 'Pedido expirado')

    def test_history_keeps_reservations_for_unpublished_properties(self):
        booking = self.make_booking(status=Booking.Status.CONFIRMED)
        self.listing.status = Property.Status.INACTIVE
        self.listing.save(update_fields=['status'])

        response = self.client.get(self.url, {'status': 'aceitas'})

        self.assertEqual(list(response.context['page_obj']), [booking])
        self.assertContains(response, self.listing.title)
        self.assertNotContains(response, reverse('property_detail', args=[self.listing.pk]))

    def test_pagination_preserves_the_filter(self):
        for index in range(13):
            check_in = self.today + timedelta(days=(index + 1) * 3)
            self.make_booking(check_in=check_in, check_out=check_in + timedelta(days=2))
        self.make_booking(status=Booking.Status.CONFIRMED)

        first_page = self.client.get(self.url, {'status': 'em-aberto'})
        self.assertEqual(len(first_page.context['page_obj']), 12)
        self.assertContains(first_page, '?status=em-aberto&amp;page=2')

        second_page = self.client.get(self.url, {'status': 'em-aberto', 'page': 2})
        self.assertEqual(len(second_page.context['page_obj']), 1)
        self.assertEqual(second_page.context['page_obj'].number, 2)
