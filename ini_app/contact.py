import ipaddress
import logging

from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMessage

logger = logging.getLogger('ini_app.contact')


def get_client_ip(request):
    remote_addr = (request.META.get('REMOTE_ADDR') or '').strip()
    if not remote_addr:
        return 'unknown'

    try:
        remote_ip = ipaddress.ip_address(remote_addr)
    except ValueError:
        return remote_addr

    trusted_networks = []
    for entry in settings.CONTACT_TRUSTED_PROXIES:
        try:
            trusted_networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue

    if not any(remote_ip in net for net in trusted_networks):
        return str(remote_ip)

    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
    for raw_hop in reversed(forwarded_for.split(',')):
        hop = raw_hop.strip()
        if not hop:
            continue
        try:
            hop_ip = ipaddress.ip_address(hop)
        except ValueError:
            break
        if not any(hop_ip in net for net in trusted_networks):
            return str(hop_ip)

    return str(remote_ip)


def is_contact_rate_limited(request):
    cache_key = f'contact:rate_limit:{get_client_ip(request)}'
    window = settings.CONTACT_RATE_LIMIT_WINDOW

    if cache.add(cache_key, 1, timeout=window):
        return False

    try:
        count = cache.incr(cache_key)
    except ValueError:
        if cache.add(cache_key, 1, timeout=window):
            return False
        count = cache.incr(cache_key)

    return count > settings.CONTACT_RATE_LIMIT_MAX


def log_contact_error(*, submission_id, stage, exception_class=''):
    logger.error(
        'contact_notification_error submission_id=%s stage=%s exception_class=%s',
        submission_id,
        stage,
        exception_class or 'none',
    )


def notify_contact_submission(submission):
    if settings.DISABLE_CONTACT_EMAIL:
        return

    from_email = settings.DEFAULT_FROM_EMAIL.strip()
    recipient = settings.CONTACT_RECIPIENT_EMAIL.strip()
    if (
        not from_email
        or not recipient
        or (
            settings.EMAIL_BACKEND == 'anymail.backends.resend.EmailBackend'
            and not settings.ANYMAIL.get('RESEND_API_KEY')
        )
    ):
        log_contact_error(submission_id=submission.pk, stage='configuration')
        return

    try:
        sent_count = EmailMessage(
            subject='INI SERVICES CONTACT FORM',
            body=(
                f'Name: {submission.name}\n'
                f'Email: {submission.email}\n'
                f'Message: {submission.message}'
            ),
            from_email=from_email,
            to=[recipient],
            reply_to=[submission.email],
        ).send(fail_silently=False)
    except Exception as exc:
        log_contact_error(
            submission_id=submission.pk,
            stage='delivery',
            exception_class=type(exc).__name__,
        )
        return

    if sent_count < 1:
        log_contact_error(submission_id=submission.pk, stage='delivery')
