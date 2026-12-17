from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from .models import Image, Testimonial


@override_settings(
    ALLOWED_HOSTS=['testserver'],
    SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'),
    CSRF_COOKIE_SECURE=True,
    SESSION_COOKIE_SECURE=True,
)
class SiteFlowsTests(TestCase):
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
        self.client = Client(
            enforce_csrf_checks=True, HTTP_HOST='testserver', HTTP_X_FORWARDED_PROTO='https',
        )

    def post_form(self, url, data, form_page='/'):
        self.assertEqual(self.client.get(form_page).status_code, 200)
        csrf_token = self.client.cookies[settings.CSRF_COOKIE_NAME].value
        return self.client.post(
            url,
            {**data, 'csrfmiddlewaretoken': csrf_token},
            HTTP_ORIGIN='https://testserver',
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

    @override_settings(DISABLE_CONTACT_EMAIL=True)
    @patch('ini_app.views.smtplib.SMTP')
    def test_contact_submission_succeeds_without_smtp_when_disabled(self, smtp_class):
        self.assertContains(self.client.get('/'), 'Preview submission received. Email delivery is disabled.')
        response = self.post_form(
            '/send_mail',
            {'name': 'Preview visitor', 'email': 'preview@example.test', 'message': 'Preview only.'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        smtp_class.assert_not_called()

    @override_settings(DISABLE_CONTACT_EMAIL=False)
    @patch('ini_app.views.EMAIL_ADDRESS', 'site@example.test')
    @patch('ini_app.views.EMAIL_PASSWORD', 'local-smtp-password')
    @patch('ini_app.views.smtplib.SMTP')
    def test_contact_sends_message_through_smtp(self, smtp_class):
        response = self.post_form(
            '/send_mail',
            {'name': 'Test customer', 'email': 'customer@example.test', 'message': 'Please call me.'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'')
        smtp_class.assert_called_once_with('smtp.gmail.com', 587)
        smtp = smtp_class.return_value.__enter__.return_value
        smtp.starttls.assert_called_once_with()
        smtp.login.assert_called_once_with('site@example.test', 'local-smtp-password')
        sender, _, message = smtp.sendmail.call_args.args
        self.assertEqual(sender, 'site@example.test')
        self.assertIn('Subject: INI SERVICES CONTACT FORM', message)
        self.assertIn('Name: Test customer', message)
        self.assertIn('Email: customer@example.test', message)
        self.assertIn('Message: Please call me.', message)
        smtp.sendmail.assert_called_once()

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
