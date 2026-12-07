from unittest.mock import patch

from django.core import mail
from django.db import transaction
from django.test import TestCase, override_settings

from .tasks import deliver_email


@override_settings(MAILERS={
    'default': {'BACKEND': 'apps.email_queue.backends.QueuedEmailBackend'},
    'email_delivery': {'BACKEND': 'django.core.mail.backends.locmem.EmailBackend'},
})
class EmailQueueTests(TestCase):
    @patch('apps.email_queue.backends.deliver_email.apply_async')
    def test_queues_on_commit_and_delivers_multipart_email_with_bcc(self, publish):
        message = mail.EmailMultiAlternatives(
            'Confirmação', 'Confirme sua conta.', 'remetente@example.test', ['destino@example.test'],
            bcc=['copia@example.test'], headers={'X-Purpose': 'confirmation'},
        )
        message.attach_alternative('<p>Confirme sua conta.</p>', 'text/html')
        message.attach('dados.bin', b'\x00\xff', 'application/octet-stream')

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(message.send(), 1)
            publish.assert_not_called()

        publish.assert_called_once()
        payload = publish.call_args.kwargs['kwargs']
        deliver_email.run(**payload)

        delivered, = mail.outbox
        self.assertEqual(delivered.from_email, 'remetente@example.test')
        self.assertEqual(delivered.recipients(), ['destino@example.test', 'copia@example.test'])
        mime = delivered.message()
        self.assertEqual(mime['Subject'], 'Confirmação')
        self.assertEqual(mime['To'], 'destino@example.test')
        self.assertNotIn('Bcc', mime)
        self.assertEqual(mime['X-Purpose'], 'confirmation')
        self.assertEqual(mime.get_body(preferencelist=('html',)).get_content().strip(), '<p>Confirme sua conta.</p>')
        attachment, = mime.iter_attachments()
        self.assertEqual(attachment.get_filename(), 'dados.bin')
        self.assertEqual(attachment.get_payload(decode=True), b'\x00\xff')

    @patch('apps.email_queue.backends.deliver_email.apply_async')
    def test_rollbacks_discard_pending_email(self, publish):
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                mail.send_mail('Confirmação', 'Mensagem', 'remetente@example.test', ['destino@example.test'])
                transaction.set_rollback(True)

        publish.assert_not_called()
