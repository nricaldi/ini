import logging
from datetime import timedelta
import json
from requests import Response, Timeout
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail
from django.core.cache import cache
from django.db import DatabaseError
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .contact import recover_stale_pending_submission, retry_contact_submission
from .models import ContactNotificationAttempt, ContactSubmission, Image, Testimonial


@override_settings(
    ALLOWED_HOSTS=['testserver'],
    SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
    CSRF_COOKIE_SECURE=True,
    SESSION_COOKIE_SECURE=True,
)
class SiteFlowsTests(TestCase):
    def test_contact_outcomes_are_visible_without_assertlogs_overrides(self):
        logger = logging.getLogger("ini_app.contact")
        self.assertTrue(logger.isEnabledFor(logging.INFO))
        self.assertTrue(logger.hasHandlers())

    @classmethod
    def setUpTestData(cls):
        cls.image = Image.objects.create(
            name='Kitchen renovation',
            img='gallery/kitchen.jpg',
            description='New cabinets and flooring',
        )
        get_user_model().objects.create_superuser(
            'local-admin', 'admin@example.test', 'local-admin-password',
        )

    def setUp(self):
        cache.clear()
        self.client = Client(
            enforce_csrf_checks=True, HTTP_HOST='testserver', HTTP_X_FORWARDED_PROTO='https',
        )

    def post_form(self, url, data, form_page='/', **extra):
        self.assertEqual(self.client.get(form_page).status_code, 200)
        csrf_token = self.client.cookies[settings.CSRF_COOKIE_NAME].value
        return self.client.post(
            url,
            {**data, 'csrfmiddlewaretoken': csrf_token},
            HTTP_ORIGIN='https://testserver',
            **extra,
        )

    def test_home_shows_three_latest_reviews_after_submission(self):
        reviews = [
            Testimonial.objects.create(name=f'Customer {i}', rating=i, message=f'Review {i}')
            for i in range(1, 4)
        ]
        response = self.post_form(
            '/create_review', {'name': 'New customer', 'rating': '5', 'message': 'Excellent work.'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        new_review = Testimonial.objects.get(name='New customer')
        self.assertEqual(new_review.rating, 5)
        response = self.client.get('/')
        self.assertContains(response, '<title>INI Services</title>')
        self.assertContains(response, 'Excellent work.')
        self.assertEqual(list(response.context['last_three']), [new_review, reviews[2], reviews[1]])

    def test_gallery_renders_stored_media_path(self):
        response = self.client.get('/gallery')
        self.assertContains(response, '<title>INI Gallery</title>')
        self.assertContains(response, 'src="/media/gallery/kitchen.jpg"')
        self.assertContains(response, self.image.name)
        self.assertContains(response, self.image.description)

    @override_settings(
        DISABLE_CONTACT_EMAIL=True,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    )
    def test_contact_submission_saves_disabled_without_email_when_disabled(self):
        self.assertContains(self.client.get('/'), 'Preview submission received. Email delivery is disabled.')
        with self.assertLogs('ini_app.contact', level='INFO') as logs:
            response = self.post_form(
                '/send_mail',
                {'name': 'Preview visitor', 'email': 'preview@example.test', 'message': 'Preview only.'},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        self.assertEqual(len(mail.outbox), 0)
        submission = ContactSubmission.objects.get()
        self.assertEqual(submission.status, ContactSubmission.Status.DISABLED)
        attempt = submission.notification_attempts.get()
        self.assertEqual(attempt.outcome, ContactNotificationAttempt.Outcome.DISABLED)
        self.assertEqual(attempt.stage, ContactNotificationAttempt.Stage.CONFIGURATION)
        self.assertEqual(attempt.exception_class, '')
        joined_logs = '\n'.join(logs.output)
        self.assertIn(f'submission_id={submission.pk}', joined_logs)
        self.assertIn('stage=configuration', joined_logs)
        self.assertIn('outcome=disabled', joined_logs)
        self.assertNotIn('Preview visitor', joined_logs)
        self.assertNotIn('preview@example.test', joined_logs)

    @override_settings(
        DISABLE_CONTACT_EMAIL=False,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@example.test',
        CONTACT_RECIPIENT_EMAIL='leads@example.test',
    )
    def test_contact_persists_before_send_and_delivers_via_django_email(self):
        self.assertContains(self.client.get('/'), 'Your message has been received.')
        observed_before_send = []
        original_send = mail.EmailMessage.send

        def send_with_db_check(email_msg, fail_silently=False):
            saved = ContactSubmission.objects.get()
            observed_before_send.append((saved.pk, saved.status))
            return original_send(email_msg, fail_silently=fail_silently)

        with patch.object(mail.EmailMessage, 'send', autospec=True, side_effect=send_with_db_check):
            with self.assertLogs('ini_app.contact', level='INFO') as logs:
                response = self.post_form(
                    '/send_mail',
                    {
                        'name': '  Test customer  ',
                        'email': '  customer@example.test  ',
                        'message': '  Please call me back soon.  ',
                    },
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        submission = ContactSubmission.objects.get()
        self.assertEqual(observed_before_send, [(submission.pk, ContactSubmission.Status.PENDING)])
        self.assertEqual(submission.name, 'Test customer')
        self.assertEqual(submission.email, 'customer@example.test')
        self.assertEqual(submission.message, 'Please call me back soon.')
        self.assertEqual(submission.status, ContactSubmission.Status.SENT)

        attempt = submission.notification_attempts.get()
        self.assertEqual(attempt.outcome, ContactNotificationAttempt.Outcome.SENT)
        self.assertEqual(attempt.stage, ContactNotificationAttempt.Stage.DELIVERY)
        self.assertEqual(attempt.exception_class, '')

        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.from_email, 'noreply@example.test')
        self.assertEqual(sent.to, ['leads@example.test'])
        self.assertEqual(sent.reply_to, ['customer@example.test'])
        self.assertEqual(sent.subject, 'INI SERVICES CONTACT FORM')
        self.assertIn('Name: Test customer', sent.body)
        self.assertIn('Email: customer@example.test', sent.body)
        self.assertIn('Message: Please call me back soon.', sent.body)

        joined_logs = '\n'.join(logs.output)
        self.assertIn(f'submission_id={submission.pk}', joined_logs)
        self.assertIn('stage=delivery', joined_logs)
        self.assertIn('outcome=sent', joined_logs)
        self.assertNotIn('Test customer', joined_logs)
        self.assertNotIn('customer@example.test', joined_logs)
        self.assertNotIn('Please call me back soon.', joined_logs)

    def test_admin_login_and_changelists(self):
        review = Testimonial.objects.create(name='Admin review', rating=5, message='Great job')
        login_url = '/admin/login/?next=/admin/'
        self.assertRedirects(self.client.get('/admin/'), login_url, fetch_redirect_response=False)
        response = self.post_form(
            login_url,
            {'username': 'local-admin', 'password': 'local-admin-password', 'next': '/admin/'},
            form_page=login_url,
        )
        self.assertRedirects(response, '/admin/', fetch_redirect_response=False)
        self.assertContains(self.client.get('/admin/ini_app/testimonial/'), review.name)
        self.assertContains(self.client.get('/admin/ini_app/image/'), self.image.name)

    def test_contact_endpoint_requires_post_and_csrf(self):
        self.assertEqual(self.client.get('/send_mail').status_code, 405)
        response = self.client.post(
            '/send_mail',
            {'name': 'No CSRF', 'email': 'nocsrf@example.test', 'message': 'Missing CSRF token.'},
            HTTP_ORIGIN='https://testserver',
        )
        self.assertEqual(response.status_code, 403)

    @override_settings(
        DISABLE_CONTACT_EMAIL=True,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    )
    def test_contact_validation_rejects_invalid_and_unbounded_inputs(self):
        response = self.post_form(
            '/send_mail',
            {'name': ' A ', 'email': 'not-an-email', 'message': '   short   '},
        )
        self.assertEqual(response.status_code, 400)
        payload = response.json()
        self.assertIn('errors', payload)
        self.assertEqual(len(payload['errors']), 3)
        self.assertEqual(ContactSubmission.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

        response = self.post_form(
            '/send_mail',
            {'name': 'x' * 121, 'email': 'valid@example.test', 'message': 'm' * 5001},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(len(response.json()['errors']), 2)
        self.assertEqual(ContactSubmission.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(
        DISABLE_CONTACT_EMAIL=False,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@example.test',
        CONTACT_RECIPIENT_EMAIL='leads@example.test',
    )
    def test_contact_honeypot_returns_silent_empty_200(self):
        self.assertContains(self.client.get('/'), 'name="website"')
        response = self.post_form(
            '/send_mail',
            {
                'name': 'Bot',
                'email': 'bot@example.test',
                'message': 'Spam message content.',
                'website': 'https://spam.example.test',
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        self.assertEqual(ContactSubmission.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(
        DISABLE_CONTACT_EMAIL=False,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@example.test',
        CONTACT_RECIPIENT_EMAIL='leads@example.test',
    )
    def test_contact_db_save_failure_returns_500_without_sending_email(self):
        with patch.object(
            ContactSubmission.objects,
            'create',
            side_effect=DatabaseError('sensitive sqlite error for secret@example.test'),
        ):
            with self.assertLogs('ini_app.contact', level='ERROR') as logs:
                response = self.post_form(
                    '/send_mail',
                    {
                        'name': 'Private Lead',
                        'email': 'secret@example.test',
                        'message': 'Do not leak this text.',
                    },
                )
        self.assertEqual(response.status_code, 500)
        self.assertIn('error', response.json())
        self.assertEqual(len(mail.outbox), 0)
        joined_logs = '\n'.join(logs.output)
        self.assertIn('exception_class=DatabaseError', joined_logs)
        self.assertNotIn('Private Lead', joined_logs)
        self.assertNotIn('secret@example.test', joined_logs)
        self.assertNotIn('sensitive sqlite error', joined_logs)

    @override_settings(
        DISABLE_CONTACT_EMAIL=False,
        EMAIL_BACKEND='anymail.backends.resend.EmailBackend',
        ANYMAIL={'RESEND_API_KEY': ''},
        DEFAULT_FROM_EMAIL='contact@notifications.iniservices.com',
        CONTACT_RECIPIENT_EMAIL='inbox@example.test',
    )
    def test_contact_missing_config_retains_lead_and_returns_empty_200(self):
        with self.assertLogs('ini_app.contact', level='ERROR') as logs:
            response = self.post_form(
                '/send_mail',
                {
                    'name': 'Config Test',
                    'email': 'config@example.test',
                    'message': 'Lead must still be saved.',
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        submission = ContactSubmission.objects.get()
        self.assertEqual(submission.status, ContactSubmission.Status.FAILED)
        attempt = submission.notification_attempts.get()
        self.assertEqual(attempt.outcome, ContactNotificationAttempt.Outcome.FAILED)
        self.assertEqual(attempt.stage, ContactNotificationAttempt.Stage.CONFIGURATION)
        self.assertEqual(attempt.exception_class, '')
        joined_logs = '\n'.join(logs.output)
        self.assertIn(f'submission_id={submission.pk}', joined_logs)
        self.assertIn('stage=configuration', joined_logs)
        self.assertIn('outcome=failed', joined_logs)
        self.assertNotIn('config@example.test', joined_logs)

    @override_settings(
        DISABLE_CONTACT_EMAIL=False,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@example.test',
        CONTACT_RECIPIENT_EMAIL='leads@example.test',
    )
    def test_contact_construction_delivery_zero_send_and_status_update_failures(self):
        # 1. Construction error
        with patch(
            'ini_app.contact._build_contact_email',
            side_effect=ValueError('raw header leak user1@example.test'),
        ):
            with self.assertLogs('ini_app.contact', level='ERROR') as logs:
                response = self.post_form(
                    '/send_mail',
                    {'name': 'User One', 'email': 'user1@example.test', 'message': 'Construction test message.'},
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        sub1 = ContactSubmission.objects.get(email='user1@example.test')
        self.assertEqual(sub1.status, ContactSubmission.Status.FAILED)
        att1 = sub1.notification_attempts.get()
        self.assertEqual(att1.stage, ContactNotificationAttempt.Stage.CONSTRUCTION)
        self.assertEqual(att1.exception_class, 'ValueError')
        self.assertNotIn('raw header leak', '\n'.join(logs.output))
        self.assertNotIn('user1@example.test', '\n'.join(logs.output))

        # 2. Delivery exception
        with patch.object(
            mail.EmailMessage,
            'send',
            side_effect=Timeout('private provider error'),
        ):
            with self.assertLogs('ini_app.contact', level='ERROR') as logs:
                response = self.post_form(
                    '/send_mail',
                    {'name': 'User Two', 'email': 'user2@example.test', 'message': 'Delivery exception message.'},
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        sub2 = ContactSubmission.objects.get(email='user2@example.test')
        self.assertEqual(sub2.status, ContactSubmission.Status.FAILED)
        att2 = sub2.notification_attempts.get()
        self.assertEqual(att2.stage, ContactNotificationAttempt.Stage.DELIVERY)
        self.assertEqual(att2.exception_class, 'Timeout')
        self.assertNotIn('private provider error', '\n'.join(logs.output))
        self.assertNotIn('user2@example.test', '\n'.join(logs.output))

        # 3. Zero sends
        with patch.object(mail.EmailMessage, 'send', return_value=0):
            with self.assertLogs('ini_app.contact', level='ERROR') as logs:
                response = self.post_form(
                    '/send_mail',
                    {'name': 'User Three', 'email': 'user3@example.test', 'message': 'Zero send test message.'},
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        sub3 = ContactSubmission.objects.get(email='user3@example.test')
        self.assertEqual(sub3.status, ContactSubmission.Status.FAILED)
        att3 = sub3.notification_attempts.get()
        self.assertEqual(att3.stage, ContactNotificationAttempt.Stage.DELIVERY)
        self.assertEqual(att3.exception_class, '')
        self.assertIn('stage=delivery', '\n'.join(logs.output))

        # 4. Status update failure after delivery still returns empty 200 and logs
        # both the actual delivery outcome and the status update failure safely.
        with patch.object(
            ContactNotificationAttempt.objects,
            'create',
            side_effect=DatabaseError('status db leak user4@example.test'),
        ):
            with self.assertLogs('ini_app.contact', level='INFO') as logs:
                response = self.post_form(
                    '/send_mail',
                    {'name': 'User Four', 'email': 'user4@example.test', 'message': 'Status update failure test.'},
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        sub4 = ContactSubmission.objects.get(email='user4@example.test')
        self.assertEqual(sub4.status, ContactSubmission.Status.PENDING)
        joined_logs = '\n'.join(logs.output)
        self.assertIn(f'submission_id={sub4.pk} stage=delivery outcome=sent', joined_logs)
        self.assertIn('stage=status_update', joined_logs)
        self.assertIn('exception_class=DatabaseError', joined_logs)
        self.assertNotIn('status db leak', joined_logs)
        self.assertNotIn('user4@example.test', joined_logs)

    @override_settings(
        DISABLE_CONTACT_EMAIL=True,
        CONTACT_TRUSTED_PROXIES=['127.0.0.1', '::1'],
    )
    def test_contact_rate_limit_prevents_spoofing_and_proxy_lockout(self):
        valid = {
            'name': 'Visitor',
            'email': 'visitor@example.test',
            'message': 'Requesting an estimate please.',
        }

        # Direct untrusted client cannot spoof X-Forwarded-For to bypass limit.
        for i in range(5):
            response = self.post_form(
                '/send_mail',
                valid,
                REMOTE_ADDR='198.51.100.50',
                HTTP_X_FORWARDED_FOR=f'203.0.113.{i}',
            )
            self.assertEqual(response.status_code, 200)
        blocked = self.post_form(
            '/send_mail',
            valid,
            REMOTE_ADDR='198.51.100.50',
            HTTP_X_FORWARDED_FOR='203.0.113.99',
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertIn('Retry-After', blocked)
        self.assertIn('error', blocked.json())

        # Behind a trusted proxy, one visitor's limit does not lock out another visitor,
        # and prepending spoofed XFF hops does not bypass the real client IP's limit.
        for i in range(5):
            response = self.post_form(
                '/send_mail',
                valid,
                REMOTE_ADDR='127.0.0.1',
                HTTP_X_FORWARDED_FOR=f'198.51.100.{i}, 203.0.113.10',
            )
            self.assertEqual(response.status_code, 200)
        blocked_behind_proxy = self.post_form(
            '/send_mail',
            valid,
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_FORWARDED_FOR='198.51.100.99, 203.0.113.10',
        )
        self.assertEqual(blocked_behind_proxy.status_code, 429)

        other_visitor = self.post_form(
            '/send_mail',
            valid,
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_FORWARDED_FOR='203.0.113.11',
        )
        self.assertEqual(other_visitor.status_code, 200)

    @override_settings(
        DISABLE_CONTACT_EMAIL=True,
        CONTACT_TRUSTED_PROXIES=['172.30.250.2'],
    )
    def test_contact_rate_limit_explicit_proxy_ip_isolates_visitors_and_rejects_other_peers(self):
        valid = {
            'name': 'Preview Visitor',
            'email': 'visitor@example.test',
            'message': 'Checking explicit proxy rate limit.',
        }

        # Requests through the configured Caddy-only IP use distinct visitor buckets
        # and resist spoofed left-side X-Forwarded-For hops.
        for i in range(5):
            response = self.post_form(
                '/send_mail',
                valid,
                REMOTE_ADDR='172.30.250.2',
                HTTP_X_FORWARDED_FOR=f'198.51.100.{i}, 203.0.113.20',
            )
            self.assertEqual(response.status_code, 200)
        blocked = self.post_form(
            '/send_mail',
            valid,
            REMOTE_ADDR='172.30.250.2',
            HTTP_X_FORWARDED_FOR='198.51.100.99, 203.0.113.20',
        )
        self.assertEqual(blocked.status_code, 429)

        second_visitor = self.post_form(
            '/send_mail',
            valid,
            REMOTE_ADDR='172.30.250.2',
            HTTP_X_FORWARDED_FOR='203.0.113.21',
        )
        self.assertEqual(second_visitor.status_code, 200)

        # Another peer even in the same /28 subnet is untrusted and cannot spoof XFF.
        for i in range(5):
            response = self.post_form(
                '/send_mail',
                valid,
                REMOTE_ADDR='172.30.250.9',
                HTTP_X_FORWARDED_FOR=f'203.0.113.{30 + i}',
            )
            self.assertEqual(response.status_code, 200)
        blocked_same_subnet = self.post_form(
            '/send_mail',
            valid,
            REMOTE_ADDR='172.30.250.9',
            HTTP_X_FORWARDED_FOR='203.0.113.99',
        )
        self.assertEqual(blocked_same_subnet.status_code, 429)

    def _login_admin(self, username, password):
        login_url = '/admin/login/?next=/admin/'
        response = self.post_form(
            login_url,
            {'username': username, 'password': password, 'next': '/admin/'},
            form_page=login_url,
        )
        self.assertRedirects(response, '/admin/', fetch_redirect_response=False)

    def test_contact_admin_is_readonly_with_search_filter_and_attempt_history(self):
        sub_failed = ContactSubmission.objects.create(
            name='Alice Failed',
            email='alice@example.test',
            message='Kitchen sink repair needed.',
            status=ContactSubmission.Status.FAILED,
        )
        ContactNotificationAttempt.objects.create(
            submission=sub_failed,
            outcome=ContactNotificationAttempt.Outcome.FAILED,
            stage=ContactNotificationAttempt.Stage.DELIVERY,
            exception_class='Timeout',
        )
        sub_sent = ContactSubmission.objects.create(
            name='Bob Sent',
            email='bob@example.test',
            message='Bathroom tile quote.',
            status=ContactSubmission.Status.SENT,
        )

        self._login_admin('local-admin', 'local-admin-password')

        changelist = self.client.get('/admin/ini_app/contactsubmission/')
        self.assertContains(changelist, 'Alice Failed')
        self.assertContains(changelist, 'Bob Sent')

        filtered = self.client.get('/admin/ini_app/contactsubmission/?status__exact=failed')
        self.assertContains(filtered, 'Alice Failed')
        self.assertNotContains(filtered, 'Bob Sent')

        searched = self.client.get('/admin/ini_app/contactsubmission/?q=Kitchen')
        self.assertContains(searched, 'Alice Failed')
        self.assertNotContains(searched, 'Bob Sent')

        detail = self.client.get(f'/admin/ini_app/contactsubmission/{sub_failed.pk}/change/')
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'Timeout')
        self.assertContains(detail, 'Kitchen sink repair needed.')

        # Read-only enforcement: add, delete, and edit POST are all forbidden
        self.assertEqual(self.client.get('/admin/ini_app/contactsubmission/add/').status_code, 403)
        self.assertEqual(
            self.client.get(f'/admin/ini_app/contactsubmission/{sub_failed.pk}/delete/').status_code,
            403,
        )
        edit_post = self.post_form(
            f'/admin/ini_app/contactsubmission/{sub_failed.pk}/change/',
            {'name': 'Modified'},
            form_page=f'/admin/ini_app/contactsubmission/{sub_failed.pk}/change/',
        )
        self.assertEqual(edit_post.status_code, 403)
        sub_failed.refresh_from_db()
        self.assertEqual(sub_failed.name, 'Alice Failed')

    @override_settings(
        DISABLE_CONTACT_EMAIL=False,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@example.test',
        CONTACT_RECIPIENT_EMAIL='leads@example.test',
    )
    def test_contact_admin_retry_requires_permission_and_only_retries_failed(self):
        viewer = get_user_model().objects.create_user(
            username='staff-viewer',
            email='viewer@example.test',
            password='viewer-password',
            is_staff=True,
        )
        view_perms = Permission.objects.filter(
            codename__in=['view_contactsubmission', 'view_contactnotificationattempt'],
        )
        viewer.user_permissions.add(*view_perms)

        sub_failed = ContactSubmission.objects.create(
            name='Retry Lead',
            email='retry@example.test',
            message='Please retry my failed notification.',
            status=ContactSubmission.Status.FAILED,
        )
        sub_sent = ContactSubmission.objects.create(
            name='Already Sent',
            email='sent@example.test',
            message='Already delivered message.',
            status=ContactSubmission.Status.SENT,
        )
        sub_pending = ContactSubmission.objects.create(
            name='In Flight',
            email='pending@example.test',
            message='Currently pending delivery.',
            status=ContactSubmission.Status.PENDING,
        )
        sub_disabled = ContactSubmission.objects.create(
            name='Preview Lead',
            email='disabled@example.test',
            message='Preview disabled submission.',
            status=ContactSubmission.Status.DISABLED,
        )

        # Staff without retry permission cannot see or execute retry action
        self._login_admin('staff-viewer', 'viewer-password')
        changelist = self.client.get('/admin/ini_app/contactsubmission/')
        self.assertEqual(changelist.status_code, 200)
        self.assertNotContains(changelist, 'retry_failed_notifications')

        unauthorized_retry = self.post_form(
            '/admin/ini_app/contactsubmission/',
            {
                'action': 'retry_failed_notifications',
                '_selected_action': [str(sub_failed.pk)],
            },
            form_page='/admin/ini_app/contactsubmission/',
        )
        self.assertIn(unauthorized_retry.status_code, (200, 302, 403))
        self.assertEqual(len(mail.outbox), 0)
        sub_failed.refresh_from_db()
        self.assertEqual(sub_failed.status, ContactSubmission.Status.FAILED)

        # Grant retry permission and verify failed-only retry works
        retry_perm = Permission.objects.get(codename='retry_contact_notification')
        viewer.user_permissions.add(retry_perm)

        changelist = self.client.get('/admin/ini_app/contactsubmission/')
        self.assertContains(changelist, 'retry_failed_notifications')

        with self.assertLogs('ini_app.contact', level='INFO'):
            retry_response = self.post_form(
                '/admin/ini_app/contactsubmission/',
                {
                    'action': 'retry_failed_notifications',
                    '_selected_action': [
                        str(sub_failed.pk),
                        str(sub_sent.pk),
                        str(sub_pending.pk),
                        str(sub_disabled.pk),
                    ],
                },
                form_page='/admin/ini_app/contactsubmission/',
            )
        self.assertEqual(retry_response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].reply_to, ['retry@example.test'])

        sub_failed.refresh_from_db()
        sub_sent.refresh_from_db()
        sub_pending.refresh_from_db()
        sub_disabled.refresh_from_db()
        self.assertEqual(sub_failed.status, ContactSubmission.Status.SENT)
        self.assertEqual(sub_failed.notification_attempts.count(), 1)
        self.assertEqual(sub_sent.status, ContactSubmission.Status.SENT)
        self.assertEqual(sub_pending.status, ContactSubmission.Status.PENDING)
        self.assertEqual(sub_disabled.status, ContactSubmission.Status.DISABLED)

        # Re-running retry on already-sent or in-flight submission sends no duplicate
        self.assertIsNone(retry_contact_submission(sub_failed))
        self.assertIsNone(retry_contact_submission(sub_pending))
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(
        DISABLE_CONTACT_EMAIL=True,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@example.test',
        CONTACT_RECIPIENT_EMAIL='leads@example.test',
    )
    def test_contact_admin_retry_does_not_send_when_email_disabled(self):
        sub_failed = ContactSubmission.objects.create(
            name='Disabled Retry',
            email='disabled-retry@example.test',
            message='Should stay failed when email disabled.',
            status=ContactSubmission.Status.FAILED,
        )
        self._login_admin('local-admin', 'local-admin-password')
        response = self.post_form(
            '/admin/ini_app/contactsubmission/',
            {
                'action': 'retry_failed_notifications',
                '_selected_action': [str(sub_failed.pk)],
            },
            form_page='/admin/ini_app/contactsubmission/',
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)
        sub_failed.refresh_from_db()
        self.assertEqual(sub_failed.status, ContactSubmission.Status.FAILED)

    @override_settings(
        DISABLE_CONTACT_EMAIL=False,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@example.test',
        CONTACT_RECIPIENT_EMAIL='leads@example.test',
    )
    def test_delivery_failure_plus_db_write_failure_logs_both_and_recovers_after_stale_threshold(self):
        # Delivery fails AND status persistence fails -> submission remains pending,
        # but both the actual delivery failure and status_update failure are logged.
        with patch.object(
            mail.EmailMessage,
            'send',
            side_effect=Timeout('private timeout'),
        ), patch.object(
            ContactNotificationAttempt.objects,
            'create',
            side_effect=DatabaseError('db locked secret'),
        ):
            with self.assertLogs('ini_app.contact', level='INFO') as logs:
                response = self.post_form(
                    '/send_mail',
                    {
                        'name': 'Stuck Lead',
                        'email': 'stuck@example.test',
                        'message': 'Delivery and DB status write both failed.',
                    },
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

        submission = ContactSubmission.objects.get(email='stuck@example.test')
        self.assertEqual(submission.status, ContactSubmission.Status.PENDING)
        joined_logs = '\n'.join(logs.output)
        self.assertIn(
            f'submission_id={submission.pk} stage=delivery outcome=failed exception_class=Timeout',
            joined_logs,
        )
        self.assertIn(
            f'submission_id={submission.pk} stage=status_update outcome=failed exception_class=DatabaseError',
            joined_logs,
        )
        self.assertNotIn('private timeout', joined_logs)
        self.assertNotIn('db locked secret', joined_logs)
        self.assertNotIn('stuck@example.test', joined_logs)

        # Fresh pending submission (< 15 min) is protected from recovery.
        self.assertFalse(recover_stale_pending_submission(submission))
        submission.refresh_from_db()
        self.assertEqual(submission.status, ContactSubmission.Status.PENDING)

        # Age the pending submission past 15 minutes and create a fresh pending sibling.
        stale_time = timezone.now() - timedelta(minutes=16)
        ContactSubmission.objects.filter(pk=submission.pk).update(updated_at=stale_time)
        fresh_pending = ContactSubmission.objects.create(
            name='Fresh Pending',
            email='fresh@example.test',
            message='Just submitted, still in flight.',
            status=ContactSubmission.Status.PENDING,
        )
        sent_sub = ContactSubmission.objects.create(
            name='Already Sent',
            email='alreadysent@example.test',
            message='Already delivered.',
            status=ContactSubmission.Status.SENT,
        )

        # Staff without retry permission cannot see or run stale-pending recovery.
        viewer = get_user_model().objects.create_user(
            username='recovery-viewer',
            email='rviewer@example.test',
            password='viewer-password',
            is_staff=True,
        )
        view_perms = Permission.objects.filter(
            codename__in=['view_contactsubmission', 'view_contactnotificationattempt'],
        )
        viewer.user_permissions.add(*view_perms)
        self._login_admin('recovery-viewer', 'viewer-password')

        changelist = self.client.get('/admin/ini_app/contactsubmission/')
        self.assertNotContains(changelist, 'mark_stale_pending_failed')
        unauthorized = self.post_form(
            '/admin/ini_app/contactsubmission/',
            {
                'action': 'mark_stale_pending_failed',
                'confirm_recovery': 'yes',
                'verified_no_delivery': '1',
                '_selected_action': [str(submission.pk)],
            },
            form_page='/admin/ini_app/contactsubmission/',
        )
        self.assertIn(unauthorized.status_code, (200, 302, 403))
        submission.refresh_from_db()
        self.assertEqual(submission.status, ContactSubmission.Status.PENDING)

        # Grant retry permission and run manual stale-pending recovery.
        viewer.user_permissions.add(Permission.objects.get(codename='retry_contact_notification'))
        changelist = self.client.get('/admin/ini_app/contactsubmission/')
        self.assertContains(changelist, 'mark_stale_pending_failed')

        # Step 1: Initial action renders confirmation page with duplicate warning
        # and does not mutate status or send email.
        confirm_page = self.post_form(
            '/admin/ini_app/contactsubmission/',
            {
                'action': 'mark_stale_pending_failed',
                '_selected_action': [
                    str(submission.pk),
                    str(fresh_pending.pk),
                    str(sent_sub.pk),
                ],
            },
            form_page='/admin/ini_app/contactsubmission/',
        )
        self.assertEqual(confirm_page.status_code, 200)
        self.assertContains(confirm_page, 'Duplicate notification warning')
        self.assertContains(confirm_page, 'Stuck Lead')
        self.assertNotContains(confirm_page, 'Fresh Pending')
        self.assertEqual(len(mail.outbox), 0)
        submission.refresh_from_db()
        self.assertEqual(submission.status, ContactSubmission.Status.PENDING)

        # Step 2: Submitting confirmation without checking operator verification is rejected.
        unverified = self.post_form(
            '/admin/ini_app/contactsubmission/',
            {
                'action': 'mark_stale_pending_failed',
                'confirm_recovery': 'yes',
                '_selected_action': [str(submission.pk), str(fresh_pending.pk)],
            },
            form_page='/admin/ini_app/contactsubmission/',
        )
        self.assertEqual(unverified.status_code, 200)
        self.assertContains(unverified, 'errornote')
        self.assertEqual(len(mail.outbox), 0)
        submission.refresh_from_db()
        self.assertEqual(submission.status, ContactSubmission.Status.PENDING)

        # Step 3: Confirmed + verified recovery marks only stale pending as failed,
        # protects fresh pending, and sends no email automatically.
        with self.assertLogs('ini_app.contact', level='ERROR') as recovery_logs:
            confirmed = self.post_form(
                '/admin/ini_app/contactsubmission/',
                {
                    'action': 'mark_stale_pending_failed',
                    'confirm_recovery': 'yes',
                    'verified_no_delivery': '1',
                    '_selected_action': [
                        str(submission.pk),
                        str(fresh_pending.pk),
                        str(sent_sub.pk),
                    ],
                },
                form_page='/admin/ini_app/contactsubmission/',
            )
        self.assertEqual(confirmed.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)
        submission.refresh_from_db()
        fresh_pending.refresh_from_db()
        sent_sub.refresh_from_db()
        self.assertEqual(submission.status, ContactSubmission.Status.FAILED)
        self.assertEqual(fresh_pending.status, ContactSubmission.Status.PENDING)
        self.assertEqual(sent_sub.status, ContactSubmission.Status.SENT)
        self.assertIn('StalePendingRecovery', '\n'.join(recovery_logs.output))
        attempt = submission.notification_attempts.get()
        self.assertEqual(attempt.stage, ContactNotificationAttempt.Stage.STATUS_UPDATE)
        self.assertEqual(attempt.outcome, ContactNotificationAttempt.Outcome.FAILED)
        self.assertEqual(attempt.exception_class, 'StalePendingRecovery')

        # Step 4: Failed-only retry now delivers the recovered submission.
        with self.assertLogs('ini_app.contact', level='INFO'):
            retry_response = self.post_form(
                '/admin/ini_app/contactsubmission/',
                {
                    'action': 'retry_failed_notifications',
                    '_selected_action': [str(submission.pk), str(fresh_pending.pk)],
                },
                form_page='/admin/ini_app/contactsubmission/',
            )
        self.assertEqual(retry_response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].reply_to, ['stuck@example.test'])
        submission.refresh_from_db()
        fresh_pending.refresh_from_db()
        self.assertEqual(submission.status, ContactSubmission.Status.SENT)
        self.assertEqual(fresh_pending.status, ContactSubmission.Status.PENDING)

    @override_settings(
        DISABLE_CONTACT_EMAIL=False,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@example.test',
        CONTACT_RECIPIENT_EMAIL='leads@example.test',
    )
    def test_retry_claim_updates_updated_at_and_interrupted_claim_recovers_only_after_stale_threshold(self):
        old_time = timezone.now() - timedelta(hours=2)
        submission = ContactSubmission.objects.create(
            name='Interrupted Retry',
            email='interrupted@example.test',
            message='Worker will be interrupted after claiming retry.',
            status=ContactSubmission.Status.FAILED,
        )
        ContactSubmission.objects.filter(pk=submission.pk).update(updated_at=old_time)
        submission.refresh_from_db()

        before_claim = timezone.now()
        with patch(
            'ini_app.contact.notify_contact_submission',
            side_effect=RuntimeError('simulated worker interruption'),
        ):
            with self.assertRaises(RuntimeError):
                retry_contact_submission(submission)

        submission.refresh_from_db()
        self.assertEqual(submission.status, ContactSubmission.Status.PENDING)
        self.assertGreaterEqual(submission.updated_at, before_claim)
        self.assertEqual(len(mail.outbox), 0)

        # Immediately after claim interruption, updated_at is fresh so recovery is blocked
        # and failed-only retry skips it.
        self.assertFalse(recover_stale_pending_submission(submission))
        self.assertIsNone(retry_contact_submission(submission))

        # Selecting only fresh pending in admin does not open confirmation or mutate status.
        self._login_admin('local-admin', 'local-admin-password')
        fresh_only_response = self.post_form(
            '/admin/ini_app/contactsubmission/',
            {
                'action': 'mark_stale_pending_failed',
                '_selected_action': [str(submission.pk)],
            },
            form_page='/admin/ini_app/contactsubmission/',
        )
        self.assertEqual(fresh_only_response.status_code, 302)
        submission.refresh_from_db()
        self.assertEqual(submission.status, ContactSubmission.Status.PENDING)

        # After 15+ minutes pass, manual recovery transitions it to failed (no email sent),
        # and then retry succeeds.
        ContactSubmission.objects.filter(pk=submission.pk).update(
            updated_at=timezone.now() - timedelta(minutes=16),
        )
        submission.refresh_from_db()
        with self.assertLogs('ini_app.contact', level='ERROR'):
            self.assertTrue(recover_stale_pending_submission(submission))
        self.assertEqual(submission.status, ContactSubmission.Status.FAILED)
        self.assertEqual(len(mail.outbox), 0)

        with self.assertLogs('ini_app.contact', level='INFO'):
            outcome = retry_contact_submission(submission)
        self.assertEqual(outcome, ContactNotificationAttempt.Outcome.SENT)
        self.assertEqual(len(mail.outbox), 1)
        submission.refresh_from_db()
        self.assertEqual(submission.status, ContactSubmission.Status.SENT)

    @override_settings(
        DISABLE_CONTACT_EMAIL=False,
        EMAIL_BACKEND='anymail.backends.resend.EmailBackend',
        ANYMAIL={'RESEND_API_KEY': 'test-only-key', 'REQUESTS_TIMEOUT': 10},
        DEFAULT_FROM_EMAIL='contact@notifications.iniservices.com',
        CONTACT_RECIPIENT_EMAIL='office@example.test',
    )
    @patch('requests.Session.send')
    def test_resend_rejection_then_acceptance_on_manual_retry(self, send):
        def provider(request, **kwargs):
            response = Response()
            response.request = request
            response.status_code = 429 if send.call_count == 1 else 200
            response._content = (
                b'{"message":"private provider response"}'
                if response.status_code == 429 else b'{"id":"resend-test-id"}'
            )
            return response

        send.side_effect = provider
        with self.assertLogs('ini_app.contact', level='ERROR') as logs:
            response = self.post_form('/send_mail', {
                'name': 'Customer', 'email': 'visitor@example.test',
                'message': 'Request an estimate.',
            })
        self.assertEqual(response.status_code, 200)
        lead = ContactSubmission.objects.get()
        self.assertEqual(lead.status, 'failed')
        self.assertEqual(lead.notification_attempts.get().provider_message_id, '')
        for private in ('test-only-key', 'private provider response', 'visitor@example.test'):
            self.assertNotIn(private, str(logs.output))

        self.assertEqual(retry_contact_submission(lead), 'sent')
        self.assertEqual(send.call_count, 2)
        request = send.call_args.args[0]
        self.assertEqual(request.method, 'POST')
        self.assertEqual(request.url, 'https://api.resend.com/emails')
        self.assertEqual(request.headers['Authorization'], 'Bearer test-only-key')
        self.assertEqual(send.call_args.kwargs['timeout'], 10)
        payload = json.loads(request.body)
        self.assertEqual(payload['from'], 'contact@notifications.iniservices.com')
        self.assertEqual(payload['to'], ['office@example.test'])
        self.assertEqual(payload['reply_to'], ['visitor@example.test'])
        attempt = lead.notification_attempts.get(outcome='sent')
        self.assertEqual(attempt.provider_message_id, 'resend-test-id')
        self.assertEqual(attempt.get_outcome_display(), 'Accepted by provider')
