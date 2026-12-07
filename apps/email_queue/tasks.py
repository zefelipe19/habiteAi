from base64 import b64decode
from email import policy as email_policy
from email.parser import BytesParser
from smtplib import SMTPRecipientsRefused, SMTPResponseException, SMTPServerDisconnected

from celery import shared_task
from django.core.mail import EmailMessage, mailers


class RenderedEmail(EmailMessage):
    def __init__(self, *, content, sender, recipients):
        super().__init__(from_email=sender, to=recipients)
        self.content = b64decode(content, validate=True)

    def message(self, *, policy=email_policy.default):
        return BytesParser(policy=policy).parsebytes(self.content)


@shared_task(bind=True, ignore_result=True, acks_late=True, max_retries=3)
def deliver_email(self, *, content, sender, recipients):
    message = RenderedEmail(content=content, sender=sender, recipients=recipients)
    try:
        mailers['email_delivery'].send_messages([message])
    except (SMTPResponseException, SMTPRecipientsRefused, SMTPServerDisconnected, ConnectionError, TimeoutError) as error:
        if isinstance(error, SMTPResponseException) and not 400 <= error.smtp_code < 500:
            raise
        if isinstance(error, SMTPRecipientsRefused) and not all(
            400 <= code < 500 for code, _ in error.recipients.values()
        ):
            raise
        raise self.retry(exc=error, countdown=30 * 2 ** self.request.retries)
