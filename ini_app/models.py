from django.db import models

# Create your models here.
class Testimonial(models.Model):
    name = models.CharField(max_length=255)
    message = models.TextField()
    rating = models.PositiveSmallIntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

class Image(models.Model):
    name = models.CharField(max_length=255, default='img')
    img = models.FileField()
    description = models.CharField(max_length=255, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class ContactSubmission(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        SENT = 'sent', 'Accepted by provider'
        FAILED = 'failed', 'Failed'
        DISABLED = 'disabled', 'Disabled'

    name = models.CharField(max_length=120)
    email = models.EmailField(max_length=254)
    message = models.TextField(max_length=5000)
    status = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ('-created_at',)
        permissions = [
            ('retry_contact_notification', 'Can retry contact notification'),
        ]

    def __str__(self):
        return f'Submission #{self.pk} ({self.get_status_display()})'


class ContactNotificationAttempt(models.Model):
    class Outcome(models.TextChoices):
        SENT = 'sent', 'Accepted by provider'
        FAILED = 'failed', 'Failed'
        DISABLED = 'disabled', 'Disabled'

    class Stage(models.TextChoices):
        CONFIGURATION = 'configuration', 'Configuration'
        CONSTRUCTION = 'construction', 'Construction'
        DELIVERY = 'delivery', 'Delivery'
        STATUS_UPDATE = 'status_update', 'Status update'

    submission = models.ForeignKey(
        ContactSubmission,
        on_delete=models.CASCADE,
        related_name='notification_attempts',
    )
    attempted_at = models.DateTimeField(auto_now_add=True, db_index=True)
    outcome = models.CharField(max_length=16, choices=Outcome.choices)
    stage = models.CharField(max_length=32, choices=Stage.choices)
    provider_message_id = models.CharField(max_length=255, blank=True)
    exception_class = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ('-attempted_at', '-id')

    def __str__(self):
        return (
            f'Attempt #{self.pk} for submission #{self.submission_id}: '
            f'{self.outcome} ({self.stage})'
        )
