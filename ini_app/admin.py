from django.contrib import admin

from .models import ContactSubmission, Image, Testimonial

admin.site.site_header = 'INI Services'


class TestimonialAdmin(admin.ModelAdmin):
    list_display = ('name', 'rating')
    list_filter = ('created_at',)


class ImageAdmin(admin.ModelAdmin):
    list_display = ('name', 'img')
    list_filter = ('created_at',)


class ContactSubmissionAdmin(admin.ModelAdmin):
    list_display = ('id', 'name', 'email', 'created_at')
    list_filter = ('created_at',)
    search_fields = ('name', 'email', 'message')
    readonly_fields = ('id', 'name', 'email', 'message', 'created_at')
    fields = ('id', 'name', 'email', 'message', 'created_at')
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.register(Testimonial, TestimonialAdmin)
admin.site.register(Image, ImageAdmin)
admin.site.register(ContactSubmission, ContactSubmissionAdmin)
