import ipaddress
import logging

from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMessage

logger = logging.getLogger('ini_app.contact')


def _trusted_proxy_networks():
    networks = []
    for entry in getattr(settings, 'CONTACT_TRUSTED_PROXIES', ()):
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    return networks


def _is_trusted_proxy(ip_obj, trusted_networks):
    return any(ip_obj in network for network in trusted_networks)


def get_client_ip(request):
    remote_addr = (request.META.get('REMOTE_ADDR') or '').strip()
    if not remote_addr:
        return 'unknown'

    try:
        remote_ip = ipaddress.ip_address(remote_addr)
    except ValueError:
        return remote_addr

    trusted_networks = _trusted_proxy_networks()
    if not _is_trusted_proxy(remote_ip, trusted_networks):
        return str(remote_ip)

    forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if not forwarded_for:
        return str(remote_ip)

    for raw_hop in reversed(forwarded_for.split(',')):
        hop = raw_hop.strip()
        if not hop:
            continue
        try:
            hop_ip = ipaddress.ip_address(hop)
        except ValueError:
            break
        if not _is_trusted_proxy(hop_ip, trusted_networks):
            return str(hop_ip)

    return str(remote_ip)


def is_contact_rate_limited(request):
    client_ip = get_client_ip(request)
    cache_key = f'contact:rate_limit:{client_ip}'
    limit = getattr(settings, 'CONTACT_RATE_LIMIT_MAX', 5)
    window = getattr(settings, 'CONTACT_RATE_LIMIT_WINDOW', 600)

    if cache.add(cache_key, 1, timeout=window):
        return False

    try:
        count = cache.incr(cache_key)
    except ValueError:
        if cache.add(cache_key, 1, timeout=window):
            return False
        count = cache.incr(cache_key)

    return count > limit


def log_contact_error(*, submission_id, stage, exception_class=''):
    logger.error(
        'contact_notification_error submission_id=%s stage=%s exception_class=%s',
        submission_id,
        stage,
        exception_class or 'none',
    )


def _validate_email_configuration():
    from_email = (getattr(settings, 'DEFAULT_FROM_EMAIL', '') or '').strip()
    recipient = (getattr(settings, 'CONTACT_RECIPIENT_EMAIL', '') or '').strip()
    if not from_email or not recipient:
        return None

    if settings.EMAIL_BACKEND == 'anymail.backends.resend.EmailBackend':
        if not settings.ANYMAIL.get('RESEND_API_KEY'):
            return None

    return from_email, recipient


def _build_contact_email(submission, from_email, recipient):
    body = (
        f'Name: {submission.name}\n'
        f'Email: {submission.email}\n'
        f'Message: {submission.message}'
    )
    return EmailMessage(
        subject='INI SERVICES CONTACT FORM',
        body=body,
        from_email=from_email,
        to=[recipient],
        reply_to=[submission.email],
    )


def notify_contact_submission(submission):
    if settings.DISABLE_CONTACT_EMAIL:
        return False

    config = _validate_email_configuration()
    if config is None:
        log_contact_error(submission_id=submission.pk, stage='configuration')
        return False

    from_email, recipient = config

    try:
        email_message = _build_contact_email(submission, from_email, recipient)
    except Exception as exc:
        log_contact_error(
            submission_id=submission.pk,
            stage='construction',
            exception_class=type(exc).__name__,
        )
        return False

    try:
        sent_count = email_message.send(fail_silently=False)
    except Exception as exc:
        log_contact_error(
            submission_id=submission.pk,
            stage='delivery',
            exception_class=type(exc).__name__,
        )
        return False

    if sent_count < 1:
        log_contact_error(submission_id=submission.pk, stage='delivery')
        return False

    return True
