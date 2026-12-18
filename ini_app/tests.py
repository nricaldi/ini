import json
import logging
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.db import DatabaseError
from django.test import Client, TestCase, override_settings
from requests import Response, Timeout

from .models import ContactSubmission, Image, Testimonial


@override_settings(
    ALLOWED_HOSTS=['testserver'],
    SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
    CSRF_COOKIE_SECURE=True,
    SESSION_COOKIE_SECURE=True,
)
class SiteFlowsTests(TestCase):
    def test_contact_logger_emits_errors_only_without_overrides(self):
        logger = logging.getLogger('ini_app.contact')
        self.assertTrue(logger.isEnabledFor(logging.ERROR))
        self.assertFalse(logger.isEnabledFor(logging.INFO))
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
    def test_contact_submission_saves_without_email_or_logs_when_disabled(self):
        self.assertContains(self.client.get('/'), 'Preview submission received. Email delivery is disabled.')
        with self.assertNoLogs('ini_app.contact', level='INFO'):
            response = self.post_form(
                '/send_mail',
                {'name': 'Preview visitor', 'email': 'preview@example.test', 'message': 'Preview only.'},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        self.assertEqual(len(mail.outbox), 0)
        submission = ContactSubmission.objects.get()
        self.assertEqual(submission.name, 'Preview visitor')
        self.assertEqual(submission.email, 'preview@example.test')
        self.assertEqual(submission.message, 'Preview only.')
        self.assertIsNotNone(submission.created_at)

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
            observed_before_send.append(saved.pk)
            return original_send(email_msg, fail_silently=fail_silently)

        with patch.object(mail.EmailMessage, 'send', autospec=True, side_effect=send_with_db_check):
            with self.assertNoLogs('ini_app.contact', level='INFO'):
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
        self.assertEqual(observed_before_send, [submission.pk])
        self.assertEqual(submission.name, 'Test customer')
        self.assertEqual(submission.email, 'customer@example.test')
        self.assertEqual(submission.message, 'Please call me back soon.')
        self.assertIsNotNone(submission.created_at)

        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(sent.from_email, 'noreply@example.test')
        self.assertEqual(sent.to, ['leads@example.test'])
        self.assertEqual(sent.reply_to, ['customer@example.test'])
        self.assertEqual(sent.subject, 'INI SERVICES CONTACT FORM')
        self.assertIn('Name: Test customer', sent.body)
        self.assertIn('Email: customer@example.test', sent.body)
        self.assertIn('Message: Please call me back soon.', sent.body)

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
        self.assertIn('submission_id=none', joined_logs)
        self.assertIn('stage=save', joined_logs)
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
        self.assertEqual(submission.email, 'config@example.test')
        joined_logs = '\n'.join(logs.output)
        self.assertIn(f'submission_id={submission.pk}', joined_logs)
        self.assertIn('stage=configuration', joined_logs)
        self.assertIn('exception_class=none', joined_logs)
        self.assertNotIn('config@example.test', joined_logs)

    @override_settings(
        DISABLE_CONTACT_EMAIL=False,
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        DEFAULT_FROM_EMAIL='noreply@example.test',
        CONTACT_RECIPIENT_EMAIL='leads@example.test',
    )
    def test_contact_construction_delivery_and_zero_send_failures(self):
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
        joined_logs = '\n'.join(logs.output)
        self.assertIn(f'submission_id={sub1.pk}', joined_logs)
        self.assertIn('stage=construction', joined_logs)
        self.assertIn('exception_class=ValueError', joined_logs)
        self.assertNotIn('raw header leak', joined_logs)
        self.assertNotIn('user1@example.test', joined_logs)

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
        joined_logs = '\n'.join(logs.output)
        self.assertIn(f'submission_id={sub2.pk}', joined_logs)
        self.assertIn('stage=delivery', joined_logs)
        self.assertIn('exception_class=Timeout', joined_logs)
        self.assertNotIn('private provider error', joined_logs)
        self.assertNotIn('user2@example.test', joined_logs)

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
        joined_logs = '\n'.join(logs.output)
        self.assertIn(f'submission_id={sub3.pk}', joined_logs)
        self.assertIn('stage=delivery', joined_logs)
        self.assertIn('exception_class=none', joined_logs)
        self.assertNotIn('user3@example.test', joined_logs)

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

    def test_contact_admin_is_readonly_searchable_and_without_actions(self):
        sub_kitchen = ContactSubmission.objects.create(
            name='Alice Kitchen',
            email='alice@example.test',
            message='Kitchen sink repair needed.',
        )
        ContactSubmission.objects.create(
            name='Bob Tile',
            email='bob@example.test',
            message='Bathroom tile quote.',
        )

        self._login_admin('local-admin', 'local-admin-password')

        changelist = self.client.get('/admin/ini_app/contactsubmission/')
        self.assertContains(changelist, 'Alice Kitchen')
        self.assertContains(changelist, 'Bob Tile')
        self.assertNotContains(changelist, 'name="action"')

        searched = self.client.get('/admin/ini_app/contactsubmission/?q=Kitchen')
        self.assertContains(searched, 'Alice Kitchen')
        self.assertNotContains(searched, 'Bob Tile')

        detail = self.client.get(f'/admin/ini_app/contactsubmission/{sub_kitchen.pk}/change/')
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, 'Kitchen sink repair needed.')

        # Read-only enforcement: add, delete, and edit POST are all forbidden
        self.assertEqual(self.client.get('/admin/ini_app/contactsubmission/add/').status_code, 403)
        self.assertEqual(
            self.client.get(f'/admin/ini_app/contactsubmission/{sub_kitchen.pk}/delete/').status_code,
            403,
        )
        edit_post = self.post_form(
            f'/admin/ini_app/contactsubmission/{sub_kitchen.pk}/change/',
            {'name': 'Modified'},
            form_page=f'/admin/ini_app/contactsubmission/{sub_kitchen.pk}/change/',
        )
        self.assertEqual(edit_post.status_code, 403)
        sub_kitchen.refresh_from_db()
        self.assertEqual(sub_kitchen.name, 'Alice Kitchen')

    @override_settings(
        DISABLE_CONTACT_EMAIL=False,
        EMAIL_BACKEND='anymail.backends.resend.EmailBackend',
        ANYMAIL={'RESEND_API_KEY': 'test-only-key', 'REQUESTS_TIMEOUT': 10},
        DEFAULT_FROM_EMAIL='contact@notifications.iniservices.com',
        CONTACT_RECIPIENT_EMAIL='office@example.test',
    )
    @patch('requests.Session.send')
    def test_resend_https_delivery_and_rejection(self, send):
        def provider(request, **kwargs):
            response = Response()
            response.request = request
            response.status_code = 200 if send.call_count == 1 else 429
            response._content = (
                b'{"id":"resend-test-id"}'
                if response.status_code == 200
                else b'{"message":"private provider response"}'
            )
            return response

        send.side_effect = provider

        # 1. Accepted Resend HTTPS delivery sends once with no logs emitted
        with self.assertNoLogs('ini_app.contact', level='INFO'):
            response = self.post_form('/send_mail', {
                'name': 'Customer One',
                'email': 'visitor1@example.test',
                'message': 'Request an estimate.',
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        self.assertEqual(send.call_count, 1)
        self.assertEqual(ContactSubmission.objects.filter(email='visitor1@example.test').count(), 1)
        request = send.call_args.args[0]
        self.assertEqual(request.method, 'POST')
        self.assertEqual(request.url, 'https://api.resend.com/emails')
        self.assertEqual(request.headers['Authorization'], 'Bearer test-only-key')
        self.assertEqual(send.call_args.kwargs['timeout'], 10)
        payload = json.loads(request.body)
        self.assertEqual(payload['from'], 'contact@notifications.iniservices.com')
        self.assertEqual(payload['to'], ['office@example.test'])
        self.assertEqual(payload['reply_to'], ['visitor1@example.test'])

        # 2. Rejected Resend HTTPS response still saves lead, returns 200, and logs sanitized error
        with self.assertLogs('ini_app.contact', level='ERROR') as logs:
            response = self.post_form('/send_mail', {
                'name': 'Customer Two',
                'email': 'visitor2@example.test',
                'message': 'Another estimate request.',
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        self.assertEqual(send.call_count, 2)
        lead = ContactSubmission.objects.get(email='visitor2@example.test')
        joined_logs = '\n'.join(logs.output)
        self.assertIn(f'submission_id={lead.pk}', joined_logs)
        self.assertIn('stage=delivery', joined_logs)
        for private in ('test-only-key', 'private provider response', 'visitor2@example.test', 'Customer Two'):
            self.assertNotIn(private, joined_logs)
