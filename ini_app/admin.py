from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied

from .contact import retry_contact_submission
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
    fields = ('attempted_at', 'outcome', 'stage', 'exception_class')
    readonly_fields = ('attempted_at', 'outcome', 'stage', 'exception_class')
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
    actions = ('retry_failed_notifications',)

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
        return actions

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
            f'Retried {sent + failed} failed submission(s): {sent} sent, {failed} failed, {skipped} skipped.',
            level=level,
        )


admin.site.register(Testimonial, TestimonialAdmin)
admin.site.register(Image, ImageAdmin)
admin.site.register(ContactSubmission, ContactSubmissionAdmin)
