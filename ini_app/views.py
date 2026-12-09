from django.conf import settings
from django.shortcuts import render, redirect
from django.http import HttpResponse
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

def send_mail(request, method="POST"):
    if settings.DISABLE_CONTACT_EMAIL:
        return HttpResponse()

    with smtplib.SMTP('smtp.gmail.com', 587) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()

        smtp.login(EMAIL_ADDRESS, EMAIL_PASSWORD)

        name = request.POST['name']
        email = request.POST['email']
        message = request.POST['message']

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
