from allauth.account import app_settings
from allauth.account.adapter import DefaultAccountAdapter

from .tasks import send_email_task


class AccountAdapter(DefaultAccountAdapter):
    """Allauth adapter that dispatches email sending to a Celery worker."""

    def send_mail(self, template_prefix, email, context):
        message = self.render_mail(template_prefix, email, context)
        html_body = None
        for content, mimetype in getattr(message, 'alternatives', []):
            if mimetype == 'text/html':
                html_body = content
                break

        payload = dict(
            subject=message.subject,
            body=message.body,
            from_email=message.from_email,
            recipients=list(message.to),
            html_body=html_body,
            headers=dict(message.extra_headers) if message.extra_headers else None,
        )
        if context.get('code') and template_prefix in (
            'account/email/email_confirmation_signup',
            'account/email/email_confirmation',
        ):
            # A delayed worker must not deliver codes long after they expire.
            send_email_task.apply_async(
                kwargs=payload,
                expires=app_settings.EMAIL_VERIFICATION_BY_CODE_TIMEOUT,
            )
        else:
            send_email_task.delay(**payload)
