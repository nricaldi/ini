from django.conf import settings
from django.shortcuts import render, redirect
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST
from .contact import is_contact_rate_limited
from .forms import ContactForm
from .models import Testimonial
from .models import Image
import os
import smtplib

EMAIL_ADDRESS = os.environ.get('EMAIL_USER')
EMAIL_PASSWORD = os.environ.get('EMAIL_PASS')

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

    if settings.DISABLE_CONTACT_EMAIL:
        return HttpResponse()

    with smtplib.SMTP('smtp.gmail.com', 587) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()

        smtp.login(EMAIL_ADDRESS, EMAIL_PASSWORD)

        name = form.cleaned_data['name']
        email = form.cleaned_data['email']
        message = form.cleaned_data['message']

        subject = 'INI SERVICES CONTACT FORM'
        body = f'Name: {name} \nEmail: {email} \nMessage: {message}'

        msg = f'Subject: {subject}\n\n{body}'

        receiver = 'nricaldi.nr@gmail.com'

        smtp.sendmail(EMAIL_ADDRESS, receiver, msg)

    # return redirect("/")
    return HttpResponse()


def gallery(request):
    all_images = Image.objects.all().order_by("-created_at")

    context = {
        "all_images": all_images
    }

    return render(request, "gallery.html", context)
