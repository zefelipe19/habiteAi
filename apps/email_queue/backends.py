from base64 import b64encode
from email import policy
from functools import partial

from django.core.mail.backends.base import BaseEmailBackend
from django.db import transaction
from kombu.exceptions import OperationalError

from .tasks import deliver_email


class QueuedEmailBackend(BaseEmailBackend):
    def __init__(self, *, fail_silently=False, **kwargs):
        super().__init__(**kwargs)
        self.fail_silently = fail_silently

    def send_messages(self, email_messages):
        queued = 0
        for message in email_messages or ():
            recipients = message.recipients()
            if not recipients:
                continue

            content = message.message(policy=policy.SMTP).as_bytes()
            publish = partial(self._publish, {
                'content': b64encode(content).decode('ascii'),
                'sender': str(message.from_email),
                'recipients': [str(address) for address in recipients],
            })
            if transaction.get_connection().in_atomic_block:
                transaction.on_commit(publish)
            elif not publish():
                continue
            queued += 1
        return queued

    def _publish(self, payload):
        try:
            deliver_email.apply_async(kwargs=payload, kwargsrepr='<email content and envelope>')
        except OperationalError:
            if not self.fail_silently:
                raise
            return False
        return True
