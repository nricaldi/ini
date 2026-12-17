from django import forms


class ContactForm(forms.Form):
    name = forms.CharField(
        min_length=2,
        max_length=120,
        strip=True,
        error_messages={
            'required': 'Name is required.',
            'min_length': 'Name must be at least 2 characters.',
            'max_length': 'Name must be at most 120 characters.',
        },
    )
    email = forms.EmailField(
        max_length=254,
        error_messages={
            'required': 'Email is required.',
            'invalid': 'Please enter a valid email address.',
            'max_length': 'Email must be at most 254 characters.',
        },
    )
    message = forms.CharField(
        min_length=10,
        max_length=5000,
        strip=True,
        error_messages={
            'required': 'Message is required.',
            'min_length': 'Message must be at least 10 characters.',
            'max_length': 'Message must be at most 5000 characters.',
        },
    )
    website = forms.CharField(required=False, max_length=255, strip=True)
