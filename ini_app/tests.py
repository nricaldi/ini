from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
from unittest.mock import patch
from urllib.robotparser import RobotFileParser
import xml.etree.ElementTree as ET

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.core import mail
from django.core.cache import cache
from django.db import DatabaseError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from requests import Response, Timeout

from .gallery import GALLERY_IMAGES
from .models import ContactSubmission, Image, Testimonial


class CanonicalLinkParser(HTMLParser):
    """Collect <link rel="canonical" href="..."> values from HTML <head>."""

    def __init__(self):
        super().__init__()
        self.in_head = False
        self.head_canonicals = []
        self.all_canonicals = []

    def handle_starttag(self, tag, attrs):
        tag_lower = tag.lower()
        if tag_lower == 'head':
            self.in_head = True
            return
        if tag_lower != 'link':
            return
        attr_map = {k.lower(): v for k, v in attrs}
        rel_tokens = (attr_map.get('rel') or '').lower().split()
        if 'canonical' in rel_tokens:
            href = attr_map.get('href')
            self.all_canonicals.append(href)
            if self.in_head:
                self.head_canonicals.append(href)

    def handle_endtag(self, tag):
        if tag.lower() == 'head':
            self.in_head = False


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
        cls.legacy_image = Image.objects.create(
            name='Legacy DB image',
            img='gallery/legacy.jpg',
            description='Should not appear in the static gallery',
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

    def test_home_renders_existing_testimonials_contact_links_and_footer(self):
        reviews = [
            Testimonial.objects.create(name=f'Customer {i}', rating=i, message=f'Review {i}')
            for i in range(1, 5)
        ]
        response = self.client.get('/')
        self.assertContains(response, '<title>INI Services</title>')
        self.assertEqual(list(response.context['last_three']), [reviews[3], reviews[2], reviews[1]])
        self.assertContains(response, 'Review 4')
        self.assertNotContains(response, 'Review 1')

        # Public testimonial form is hidden while existing testimonials stay visible
        self.assertNotContains(response, 'id="review-form"')
        self.assertNotContains(response, 'action="/create_review"')
        self.assertNotContains(response, 'Leave a review')

        # Three click-to-call links including the second business number
        html = response.content.decode()
        self.assertEqual(html.count('href="tel:+1-703-582-9734"'), 2)
        self.assertEqual(html.count('href="tel:+1-571-778-9227"'), 1)
        self.assertContains(response, '(703)-582-9734')
        self.assertContains(response, '(571)-778-9227')

        # Footer copyright and navigation links
        self.assertContains(response, '&copy; 2020 INI Services All rights reserved')
        self.assertContains(
            response,
            '<p><a href="#">Home</a> | <a href="#about">About</a> | '
            '<a href="#services">Services</a> | <a href="/gallery">Gallery</a> | '
            '<a href="#contact">Contact</a></p>',
        )

    def test_public_testimonial_submission_endpoint_is_disabled(self):
        get_response = self.client.get('/create_review')
        self.assertEqual(get_response.status_code, 403)
        self.assertIn('error', get_response.json())

        post_response = self.post_form(
            '/create_review',
            {'name': 'Spammer', 'rating': '5', 'message': 'Unsolicited review.'},
        )
        self.assertEqual(post_response.status_code, 403)
        self.assertIn('error', post_response.json())
        self.assertEqual(Testimonial.objects.count(), 0)

    def test_gallery_renders_all_nine_static_images_in_order_without_db_queries(self):
        self.assertEqual(len(GALLERY_IMAGES), 9)
        self.assertEqual(len({item.static_path for item in GALLERY_IMAGES}), 9)

        for item in GALLERY_IMAGES:
            resolved = finders.find(item.static_path)
            self.assertIsNotNone(resolved, f'Missing static gallery asset: {item.static_path}')
            header = Path(resolved).read_bytes()[:12]
            self.assertEqual(header[:4], b'RIFF', f'Expected WebP RIFF header for {item.static_path}')
            self.assertEqual(header[8:12], b'WEBP', f'Expected WebP signature for {item.static_path}')
            self.assertTrue(item.title)
            self.assertTrue(item.alt)
            self.assertTrue(item.description)
            self.assertGreater(item.width, 0)
            self.assertGreater(item.height, 0)

        with self.assertNumQueries(0):
            response = self.client.get('/gallery')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<title>INI Gallery</title>')
        self.assertContains(response, '/static/style/gallery.css')
        self.assertEqual(list(response.context['all_images']), list(GALLERY_IMAGES))

        html = response.content.decode()
        self.assertEqual(html.count('<div class="wrapper">'), 9)
        self.assertNotIn('/media/', html)
        self.assertNotIn('amazonaws', html)
        self.assertNotIn(self.legacy_image.name, html)
        self.assertNotIn(self.legacy_image.description, html)

        previous_pos = -1
        for index, item in enumerate(GALLERY_IMAGES, start=1):
            expected_src = f'src="/static/{item.static_path}"'
            pos = html.find(expected_src)
            self.assertGreater(
                pos,
                previous_pos,
                f'Expected gallery item {index} ({item.static_path}) to render in order',
            )
            previous_pos = pos
            self.assertIn(f'alt="{item.alt}"', html)
            self.assertIn(f'width="{item.width}" height="{item.height}"', html)
            self.assertIn(f'<h2>{item.title}</h2>', html)
            self.assertIn(f'<p>{item.description}</p>', html)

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
        self.assertFalse(admin.site.is_registered(Image))
        self.assertRedirects(self.client.get('/admin/'), '/admin/login/?next=/admin/', fetch_redirect_response=False)
        self._login_admin('local-admin', 'local-admin-password')
        admin_index = self.client.get('/admin/')
        self.assertNotContains(admin_index, '/admin/ini_app/image/')
        self.assertEqual(self.client.get('/admin/ini_app/image/').status_code, 404)
        self.assertContains(self.client.get('/admin/ini_app/testimonial/'), review.name)

        add_response = self.post_form(
            '/admin/ini_app/testimonial/add/',
            {'name': 'Verified Client', 'rating': '5', 'message': 'Added via Django admin.'},
            form_page='/admin/ini_app/testimonial/add/',
        )
        self.assertRedirects(add_response, '/admin/ini_app/testimonial/', fetch_redirect_response=False)
        self.assertTrue(Testimonial.objects.filter(name='Verified Client').exists())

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
    def test_contact_delivery_exception_and_zero_send_failures(self):
        # 1. Delivery exception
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

        # 2. Zero sends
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
        CONTACT_TRUSTED_PROXIES=['172.30.250.2'],
    )
    def test_contact_rate_limit_prevents_spoofing_and_proxy_lockout(self):
        valid = {
            'name': 'Visitor',
            'email': 'visitor@example.test',
            'message': 'Requesting an estimate please.',
        }

        # Untrusted peer (even in the same /28 subnet) cannot spoof X-Forwarded-For.
        for i in range(5):
            response = self.post_form(
                '/send_mail',
                valid,
                REMOTE_ADDR='172.30.250.9',
                HTTP_X_FORWARDED_FOR=f'203.0.113.{i}',
            )
            self.assertEqual(response.status_code, 200)
        blocked = self.post_form(
            '/send_mail',
            valid,
            REMOTE_ADDR='172.30.250.9',
            HTTP_X_FORWARDED_FOR='203.0.113.99',
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertIn('Retry-After', blocked)
        self.assertIn('error', blocked.json())

        # Behind the configured trusted proxy, spoofed left-side XFF hops do not
        # bypass the real client's limit, and another visitor is not locked out.
        for i in range(5):
            response = self.post_form(
                '/send_mail',
                valid,
                REMOTE_ADDR='172.30.250.2',
                HTTP_X_FORWARDED_FOR=f'198.51.100.{i}, 203.0.113.10',
            )
            self.assertEqual(response.status_code, 200)
        blocked_behind_proxy = self.post_form(
            '/send_mail',
            valid,
            REMOTE_ADDR='172.30.250.2',
            HTTP_X_FORWARDED_FOR='198.51.100.99, 203.0.113.10',
        )
        self.assertEqual(blocked_behind_proxy.status_code, 429)

        other_visitor = self.post_form(
            '/send_mail',
            valid,
            REMOTE_ADDR='172.30.250.2',
            HTTP_X_FORWARDED_FOR='203.0.113.11',
        )
        self.assertEqual(other_visitor.status_code, 200)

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


@override_settings(
    ALLOWED_HOSTS=['testserver', 'staging.iniservices.com', 'iniservices.com', 'localhost'],
    SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
    CSRF_COOKIE_SECURE=True,
    SESSION_COOKIE_SECURE=True,
)
class TechnicalSeoTests(TestCase):
    def setUp(self):
        self.client = Client(
            enforce_csrf_checks=True,
            HTTP_HOST='testserver',
            HTTP_X_FORWARDED_PROTO='https',
        )

    def _extract_canonicals(self, response):
        parser = CanonicalLinkParser()
        parser.feed(response.content.decode('utf-8'))
        parser.close()
        return parser.head_canonicals, parser.all_canonicals

    def test_named_routes_preserve_paths(self):
        self.assertEqual(reverse('home'), '/')
        self.assertEqual(reverse('gallery'), '/gallery')
        self.assertEqual(reverse('gallery_redirect'), '/gallery/')
        self.assertEqual(reverse('robots_txt'), '/robots.txt')
        self.assertEqual(reverse('sitemap'), '/sitemap.xml')

    def test_seo_defaults_are_safe_when_env_not_enabled(self):
        self.assertEqual(settings.CANONICAL_ORIGIN, 'https://www.iniservices.com')
        if os.environ.get('DJANGO_ALLOW_INDEXING') != '1':
            self.assertFalse(settings.ALLOW_INDEXING)

    def test_canonical_urls_use_fixed_origin_and_ignore_host_scheme_and_query(self):
        cases = [
            ('/', 'https://www.iniservices.com/'),
            ('/?utm_source=google&ref=ad&tag=1&tag=2', 'https://www.iniservices.com/'),
            ('/gallery', 'https://www.iniservices.com/gallery'),
            ('/gallery?utm_source=google&page=2&q=tile%20work', 'https://www.iniservices.com/gallery'),
        ]
        hosts_and_protos = [
            ('testserver', 'https'),
            ('staging.iniservices.com', 'https'),
            ('iniservices.com', 'http'),
            ('localhost', 'http'),
        ]
        for host, proto in hosts_and_protos:
            for path, expected_canonical in cases:
                with self.subTest(host=host, proto=proto, path=path):
                    response = self.client.get(
                        path,
                        HTTP_HOST=host,
                        HTTP_X_FORWARDED_PROTO=proto,
                    )
                    self.assertEqual(response.status_code, 200)
                    head_canonicals, all_canonicals = self._extract_canonicals(response)
                    self.assertEqual(head_canonicals, [expected_canonical])
                    self.assertEqual(all_canonicals, [expected_canonical])

    def test_gallery_trailing_slash_redirects_permanently_preserving_query(self):
        no_query = self.client.get('/gallery/')
        self.assertEqual(no_query.status_code, 301)
        self.assertEqual(no_query['Location'], '/gallery')

        head_resp = self.client.head('/gallery/')
        self.assertEqual(head_resp.status_code, 301)
        self.assertEqual(head_resp['Location'], '/gallery')

        with_query = self.client.get('/gallery/?utm_source=google&tag=a&tag=b&q=hello%20world')
        self.assertEqual(with_query.status_code, 301)
        self.assertEqual(
            with_query['Location'],
            '/gallery?utm_source=google&tag=a&tag=b&q=hello%20world',
        )

        empty_query = self.client.get('/gallery/?')
        self.assertEqual(empty_query.status_code, 301)
        self.assertEqual(empty_query['Location'], '/gallery')

        # Non-safe method rejected after CSRF check
        self.client.get('/')
        csrf_token = self.client.cookies[settings.CSRF_COOKIE_NAME].value
        post_resp = self.client.post(
            '/gallery/',
            {'csrfmiddlewaretoken': csrf_token},
            HTTP_ORIGIN='https://testserver',
        )
        self.assertEqual(post_resp.status_code, 405)

    @override_settings(ALLOW_INDEXING=False)
    def test_robots_and_sitemap_are_safe_when_indexing_disabled(self):
        with self.assertNumQueries(0):
            robots = self.client.get('/robots.txt', HTTP_HOST='staging.iniservices.com')
        self.assertEqual(robots.status_code, 200)
        self.assertEqual(robots['Content-Type'], 'text/plain; charset=utf-8')
        body = robots.content.decode('utf-8')
        self.assertEqual(body, 'User-agent: *\nDisallow: /\n')
        self.assertNotIn('Allow:', body)
        self.assertNotIn('Sitemap:', body)

        rp = RobotFileParser()
        rp.parse(body.splitlines())
        self.assertFalse(rp.can_fetch('*', 'https://staging.iniservices.com/'))
        self.assertFalse(rp.can_fetch('*', 'https://staging.iniservices.com/gallery'))
        self.assertIsNone(rp.site_maps())

        head_robots = self.client.head('/robots.txt')
        self.assertEqual(head_robots.status_code, 200)
        self.assertEqual(head_robots['Content-Type'], 'text/plain; charset=utf-8')

        with self.assertNumQueries(0):
            sitemap = self.client.get('/sitemap.xml', HTTP_HOST='staging.iniservices.com')
        self.assertEqual(sitemap.status_code, 404)
        self.assertNotIn(b'<urlset', sitemap.content)
        self.assertNotIn(b'iniservices.com', sitemap.content)

        head_sitemap = self.client.head('/sitemap.xml')
        self.assertEqual(head_sitemap.status_code, 404)

    @override_settings(ALLOW_INDEXING=True)
    def test_robots_txt_allows_public_pages_and_assets_and_excludes_admin_in_prod(self):
        with self.assertNumQueries(0):
            response = self.client.get('/robots.txt', HTTP_HOST='iniservices.com')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/plain; charset=utf-8')
        body = response.content.decode('utf-8')
        self.assertEqual(
            body,
            (
                'User-agent: *\n'
                'Disallow: /admin/\n'
                'Allow: /\n'
                'Sitemap: https://www.iniservices.com/sitemap.xml\n'
            ),
        )

        rp = RobotFileParser()
        rp.parse(body.splitlines())
        self.assertTrue(rp.can_fetch('*', 'https://www.iniservices.com/'))
        self.assertTrue(rp.can_fetch('*', 'https://www.iniservices.com/gallery'))
        self.assertTrue(rp.can_fetch('*', 'https://www.iniservices.com/static/style/index.css'))
        self.assertTrue(
            rp.can_fetch('*', 'https://www.iniservices.com/static/img/gallery/01-powerwash-exterior.webp')
        )
        self.assertFalse(rp.can_fetch('*', 'https://www.iniservices.com/admin/'))
        self.assertFalse(rp.can_fetch('*', 'https://www.iniservices.com/admin/login/'))
        self.assertEqual(rp.site_maps(), ['https://www.iniservices.com/sitemap.xml'])

        head_resp = self.client.head('/robots.txt')
        self.assertEqual(head_resp.status_code, 200)
        self.assertEqual(head_resp['Content-Type'], 'text/plain; charset=utf-8')

        self.client.get('/')
        csrf_token = self.client.cookies[settings.CSRF_COOKIE_NAME].value
        post_resp = self.client.post(
            '/robots.txt',
            {'csrfmiddlewaretoken': csrf_token},
            HTTP_ORIGIN='https://testserver',
        )
        self.assertEqual(post_resp.status_code, 405)

    @override_settings(ALLOW_INDEXING=True)
    def test_sitemap_xml_returns_valid_xml_with_only_canonical_urls_in_prod(self):
        with self.assertNumQueries(0):
            response = self.client.get(
                '/sitemap.xml?utm_source=ignored',
                HTTP_HOST='staging.iniservices.com',
                HTTP_X_FORWARDED_PROTO='http',
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/xml; charset=utf-8')

        root = ET.fromstring(response.content)
        ns = '{http://www.sitemaps.org/schemas/sitemap/0.9}'
        self.assertEqual(root.tag, f'{ns}urlset')
        url_elements = list(root)
        self.assertEqual(len(url_elements), 2)
        locs = []
        for elem in url_elements:
            self.assertEqual(elem.tag, f'{ns}url')
            children = list(elem)
            self.assertEqual([child.tag for child in children], [f'{ns}loc'])
            locs.append(children[0].text)
        self.assertEqual(
            locs,
            [
                'https://www.iniservices.com/',
                'https://www.iniservices.com/gallery',
            ],
        )

        head_resp = self.client.head('/sitemap.xml')
        self.assertEqual(head_resp.status_code, 200)
        self.assertEqual(head_resp['Content-Type'], 'application/xml; charset=utf-8')

        self.client.get('/')
        csrf_token = self.client.cookies[settings.CSRF_COOKIE_NAME].value
        post_resp = self.client.post(
            '/sitemap.xml',
            {'csrfmiddlewaretoken': csrf_token},
            HTTP_ORIGIN='https://testserver',
        )
        self.assertEqual(post_resp.status_code, 405)
