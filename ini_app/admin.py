from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin import helpers
from django.core.exceptions import PermissionDenied
from django.template.response import TemplateResponse

from .contact import (
    get_stale_pending_cutoff,
    recover_stale_pending_submission,
    retry_contact_submission,
)
from .models import ContactNotificationAttempt, ContactSubmission, Image, Testimonial

admin.site.site_header = 'INI Services'


class TestimonialAdmin(admin.ModelAdmin):
    list_display = ('name', 'rating')
    list_filter = ('created_at',)


class ImageAdmin(admin.ModelAdmin):
    list_display = ('name', 'img')
    list_filter = ('created_at',)


class ContactNotificationAttemptInline(admin.TabularInline):
    model = ContactNotificationAttempt
    fields = ('attempted_at', 'outcome', 'stage', 'exception_class', 'provider_message_id')
    readonly_fields = ('attempted_at', 'outcome', 'stage', 'exception_class', 'provider_message_id')
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ContactSubmissionAdmin(admin.ModelAdmin):
    list_display = ('id', 'name', 'email', 'status', 'created_at', 'updated_at')
    list_filter = ('status', 'created_at')
    search_fields = ('name', 'email', 'message')
    readonly_fields = ('id', 'name', 'email', 'message', 'status', 'created_at', 'updated_at')
    fields = ('id', 'status', 'name', 'email', 'message', 'created_at', 'updated_at')
    inlines = (ContactNotificationAttemptInline,)
    actions = ('retry_failed_notifications', 'mark_stale_pending_failed')

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_retry_permission(self, request):
        return request.user.has_perm('ini_app.retry_contact_notification')

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        if not self.has_retry_permission(request):
            actions.pop('retry_failed_notifications', None)
            actions.pop('mark_stale_pending_failed', None)
        return actions

    @admin.action(description='Mark stale pending submissions as failed (15+ min)', permissions=['retry'])
    def mark_stale_pending_failed(self, request, queryset):
        if not self.has_retry_permission(request):
            raise PermissionDenied

        stale_minutes = getattr(settings, 'CONTACT_STALE_PENDING_MINUTES', 15)
        cutoff = get_stale_pending_cutoff()
        selected = list(queryset.order_by('pk'))
        eligible = [
            submission
            for submission in selected
            if submission.status == ContactSubmission.Status.PENDING
            and submission.updated_at <= cutoff
        ]
        skipped_count = len(selected) - len(eligible)

        if request.POST.get('confirm_recovery') == 'yes':
            if request.POST.get('verified_no_delivery') != '1':
                context = {
                    **self.admin_site.each_context(request),
                    'title': 'Confirm stale pending recovery',
                    'opts': self.model._meta,
                    'eligible_submissions': eligible,
                    'skipped_count': skipped_count,
                    'stale_minutes': stale_minutes,
                    'action_checkbox_name': helpers.ACTION_CHECKBOX_NAME,
                    'verification_error': (
                        'Please confirm that you checked Resend, the recipient inbox and '
                        'ini_app.contact logs to verify these submissions were not '
                        'already delivered.'
                    ),
                }
                return TemplateResponse(
                    request,
                    'admin/ini_app/contactsubmission/confirm_stale_pending_recovery.html',
                    context,
                )

            recovered = 0
            skipped = 0
            for submission in selected:
                if recover_stale_pending_submission(submission):
                    recovered += 1
                else:
                    skipped += 1

            level = messages.SUCCESS if recovered > 0 else messages.INFO
            self.message_user(
                request,
                f'Marked {recovered} stale pending submission(s) as failed ({skipped} skipped). '
                'No emails were sent automatically; run "Retry failed notifications" to retry.',
                level=level,
            )
            return None

        if not eligible:
            self.message_user(
                request,
                f'No selected submissions are stale pending (older than {stale_minutes} minutes); '
                f'{skipped_count} skipped.',
                level=messages.INFO,
            )
            return None

        context = {
            **self.admin_site.each_context(request),
            'title': 'Confirm stale pending recovery',
            'opts': self.model._meta,
            'eligible_submissions': eligible,
            'skipped_count': skipped_count,
            'stale_minutes': stale_minutes,
            'action_checkbox_name': helpers.ACTION_CHECKBOX_NAME,
            'verification_error': None,
        }
        return TemplateResponse(
            request,
            'admin/ini_app/contactsubmission/confirm_stale_pending_recovery.html',
            context,
        )

    @admin.action(description='Retry failed notifications', permissions=['retry'])
    def retry_failed_notifications(self, request, queryset):
        if not self.has_retry_permission(request):
            raise PermissionDenied

        if settings.DISABLE_CONTACT_EMAIL:
            self.message_user(
                request,
                'Contact email delivery is disabled; no notifications were retried.',
                level=messages.WARNING,
            )
            return

        sent = 0
        failed = 0
        skipped = 0
        for submission in queryset.order_by('pk'):
            outcome = retry_contact_submission(submission)
            if outcome is None:
                skipped += 1
            elif outcome == ContactNotificationAttempt.Outcome.SENT:
                sent += 1
            else:
                failed += 1

        level = messages.SUCCESS if failed == 0 and sent > 0 else messages.INFO
        if failed > 0:
            level = messages.WARNING
        self.message_user(
            request,
            f'Retried {sent + failed} failed submission(s): {sent} accepted by provider, {failed} failed, {skipped} skipped.',
            level=level,
        )


admin.site.register(Testimonial, TestimonialAdmin)
admin.site.register(Image, ImageAdmin)
admin.site.register(ContactSubmission, ContactSubmissionAdmin)
