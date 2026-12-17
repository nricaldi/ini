from django.conf import settings
from django.shortcuts import render
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST
from .contact import (
    is_contact_rate_limited,
    log_contact_event,
    notify_contact_submission,
)
from .forms import ContactForm
from .models import ContactNotificationAttempt, ContactSubmission, Image, Testimonial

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
    }

    return render(request, "index.html", context)

def create_review(request):
    if request.method == 'POST':
        name = request.POST.get('name')
        rating = request.POST.get('rating')
        message = request.POST.get('message')
        
        review = Testimonial(name=name, rating=rating, message=message)
        review.save()

        return HttpResponse()
    else: 
        return HttpResponse()

@require_POST
@csrf_protect
def send_mail(request):
    if is_contact_rate_limited(request):
        window = getattr(settings, 'CONTACT_RATE_LIMIT_WINDOW', 600)
        return JsonResponse(
            {'error': 'Too many messages sent. Please wait a few minutes and try again.'},
            status=429,
            headers={'Retry-After': str(window)},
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
        submission = ContactSubmission.objects.create(
            name=form.cleaned_data['name'],
            email=form.cleaned_data['email'],
            message=form.cleaned_data['message'],
            status=ContactSubmission.Status.PENDING,
        )
    except Exception as exc:
        log_contact_event(
            submission_id='none',
            stage=ContactNotificationAttempt.Stage.STATUS_UPDATE,
            outcome=ContactNotificationAttempt.Outcome.FAILED,
            exception_class=type(exc).__name__,
        )
        return JsonResponse(
            {'error': 'We could not save your message right now. Please try again later.'},
            status=500,
        )

    notify_contact_submission(submission)
    return HttpResponse()


def gallery(request):
    all_images = Image.objects.all().order_by("-created_at")

    context = {
        "all_images": all_images
    }

    return render(request, "gallery.html", context)
