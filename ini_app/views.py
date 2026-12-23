from django.conf import settings
from django.http import (
    HttpResponse,
    HttpResponseNotFound,
    HttpResponsePermanentRedirect,
    JsonResponse,
)
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST, require_safe
from .contact import (
    is_contact_rate_limited,
    log_contact_error,
    notify_contact_submission,
)
from .forms import ContactForm
from .gallery import GALLERY_IMAGES
from .models import ContactSubmission, Testimonial
from .seo import (
    canonical_url_for,
    render_home_json_ld,
    render_robots_txt,
    render_sitemap_xml,
)

# Create your views here.
def index(request): 

    all_reviews = Testimonial.objects.all().order_by("-created_at")

    last_three = []

    if len(all_reviews) > 3:
        for i in range(3):
            last_three.append(all_reviews[i])
    else: 
        last_three = all_reviews
        

    context = {
        "last_three": last_three,
        "contact_email_disabled": settings.DISABLE_CONTACT_EMAIL,
        "canonical_url": canonical_url_for("home"),
        "home_json_ld": render_home_json_ld(),
    }

    return render(request, "index.html", context)

def create_review(request):
    return JsonResponse(
        {'error': 'Public testimonial submissions are currently disabled.'},
        status=403,
    )

@require_POST
@csrf_protect
def send_mail(request):
    if is_contact_rate_limited(request):
        return JsonResponse(
            {'error': 'Too many messages sent. Please wait a few minutes and try again.'},
            status=429,
            headers={'Retry-After': str(settings.CONTACT_RATE_LIMIT_WINDOW)},
        )

    if request.POST.get('website', '').strip():
        return HttpResponse()

    form = ContactForm(request.POST)
    if not form.is_valid():
        errors = [
            message
            for field_errors in form.errors.values()
            for message in field_errors
        ]
        return JsonResponse({'errors': errors}, status=400)

    try:
        submission = ContactSubmission.objects.create(**form.cleaned_data)
    except Exception as exc:
        log_contact_error(
            submission_id='none',
            stage='save',
            exception_class=type(exc).__name__,
        )
        return JsonResponse(
            {'error': 'We could not save your message right now. Please try again later.'},
            status=500,
        )

    notify_contact_submission(submission)
    return HttpResponse()


def gallery(request):
    context = {
        "all_images": GALLERY_IMAGES,
        "canonical_url": canonical_url_for("gallery"),
    }

    return render(request, "gallery.html", context)


@require_safe
def gallery_redirect(request):
    target = reverse("gallery")
    query_string = request.META.get("QUERY_STRING", "")
    if query_string:
        target = f"{target}?{query_string}"
    return HttpResponsePermanentRedirect(target)


@require_safe
def robots_txt(request):
    return HttpResponse(render_robots_txt(), content_type="text/plain; charset=utf-8")


@require_safe
def sitemap_xml(request):
    if not settings.ALLOW_INDEXING:
        return HttpResponseNotFound("Not Found\n", content_type="text/plain; charset=utf-8")
    return HttpResponse(render_sitemap_xml(), content_type="application/xml; charset=utf-8")
