import ipaddress
import logging

from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMessage
from django.db import transaction

from .models import ContactNotificationAttempt, ContactSubmission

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


def log_contact_event(*, submission_id, stage, outcome, exception_class=''):
    level = (
        logging.INFO
        if outcome in (
            ContactNotificationAttempt.Outcome.SENT,
            ContactNotificationAttempt.Outcome.DISABLED,
        )
        else logging.ERROR
    )
    logger.log(
        level,
        'contact_notification submission_id=%s stage=%s outcome=%s exception_class=%s',
        submission_id,
        stage,
        outcome,
        exception_class or 'none',
    )


def _validate_email_configuration():
    from_email = (getattr(settings, 'DEFAULT_FROM_EMAIL', '') or '').strip()
    recipient = (getattr(settings, 'CONTACT_RECIPIENT_EMAIL', '') or '').strip()
    if not from_email or not recipient:
        return None

    backend = (getattr(settings, 'EMAIL_BACKEND', '') or '').strip()
    if backend == 'django.core.mail.backends.smtp.EmailBackend':
        host = (getattr(settings, 'EMAIL_HOST', '') or '').strip()
        user = (getattr(settings, 'EMAIL_HOST_USER', '') or '').strip()
        password = getattr(settings, 'EMAIL_HOST_PASSWORD', '') or ''
        if not host:
            return None
        if host.lower() == 'smtp.gmail.com' and (not user or not password):
            return None
        if bool(user) != bool(password):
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


def _record_outcome(submission, status, outcome, stage, exception_class=''):
    try:
        with transaction.atomic():
            submission.status = status
            submission.save(update_fields=['status', 'updated_at'])
            ContactNotificationAttempt.objects.create(
                submission=submission,
                outcome=outcome,
                stage=stage,
                exception_class=exception_class,
            )
    except Exception as exc:
        log_contact_event(
            submission_id=submission.pk,
            stage=ContactNotificationAttempt.Stage.STATUS_UPDATE,
            outcome=ContactNotificationAttempt.Outcome.FAILED,
            exception_class=type(exc).__name__,
        )
        return False
    return True


def notify_contact_submission(submission):
    Status = ContactSubmission.Status
    Outcome = ContactNotificationAttempt.Outcome
    Stage = ContactNotificationAttempt.Stage

    if settings.DISABLE_CONTACT_EMAIL:
        _record_outcome(
            submission,
            status=Status.DISABLED,
            outcome=Outcome.DISABLED,
            stage=Stage.CONFIGURATION,
        )
        log_contact_event(
            submission_id=submission.pk,
            stage=Stage.CONFIGURATION,
            outcome=Outcome.DISABLED,
        )
        return Outcome.DISABLED

    config = _validate_email_configuration()
    if config is None:
        _record_outcome(
            submission,
            status=Status.FAILED,
            outcome=Outcome.FAILED,
            stage=Stage.CONFIGURATION,
        )
        log_contact_event(
            submission_id=submission.pk,
            stage=Stage.CONFIGURATION,
            outcome=Outcome.FAILED,
        )
        return Outcome.FAILED

    from_email, recipient = config

    try:
        email_message = _build_contact_email(submission, from_email, recipient)
    except Exception as exc:
        exc_class = type(exc).__name__
        _record_outcome(
            submission,
            status=Status.FAILED,
            outcome=Outcome.FAILED,
            stage=Stage.CONSTRUCTION,
            exception_class=exc_class,
        )
        log_contact_event(
            submission_id=submission.pk,
            stage=Stage.CONSTRUCTION,
            outcome=Outcome.FAILED,
            exception_class=exc_class,
        )
        return Outcome.FAILED

    try:
        sent_count = email_message.send(fail_silently=False)
    except Exception as exc:
        exc_class = type(exc).__name__
        _record_outcome(
            submission,
            status=Status.FAILED,
            outcome=Outcome.FAILED,
            stage=Stage.DELIVERY,
            exception_class=exc_class,
        )
        log_contact_event(
            submission_id=submission.pk,
            stage=Stage.DELIVERY,
            outcome=Outcome.FAILED,
            exception_class=exc_class,
        )
        return Outcome.FAILED

    if sent_count < 1:
        _record_outcome(
            submission,
            status=Status.FAILED,
            outcome=Outcome.FAILED,
            stage=Stage.DELIVERY,
        )
        log_contact_event(
            submission_id=submission.pk,
            stage=Stage.DELIVERY,
            outcome=Outcome.FAILED,
        )
        return Outcome.FAILED

    _record_outcome(
        submission,
        status=Status.SENT,
        outcome=Outcome.SENT,
        stage=Stage.DELIVERY,
    )
    log_contact_event(
        submission_id=submission.pk,
        stage=Stage.DELIVERY,
        outcome=Outcome.SENT,
    )
    return Outcome.SENT


def retry_contact_submission(submission):
    if settings.DISABLE_CONTACT_EMAIL:
        return None

    claimed = ContactSubmission.objects.filter(
        pk=submission.pk,
        status=ContactSubmission.Status.FAILED,
    ).update(status=ContactSubmission.Status.PENDING)
    if not claimed:
        return None

    submission.refresh_from_db()
    return notify_contact_submission(submission)
