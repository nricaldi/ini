function validationErrors(data) {
    const name = data.get('name');
    const message = data.get('message');
    const email = data.get('email');
    if (!name && !message && !email) return ['Form cannot be empty'];

    const errors = [];
    if (name.length < 2) errors.push('Name must be at least 2 characters');
    if (email !== null && email.length < 10) errors.push('Invalid Email');
    if (message.length < 10) errors.push('Message must be at least 10 characters');
    return errors;
}

function showFeedback(results, messages, isError = false) {
    results.replaceChildren(...messages.map(message => {
        const paragraph = document.createElement('p');
        if (isError) {
            const icon = document.createElement('i');
            icon.className = 'fas fa-exclamation-circle';
            icon.setAttribute('aria-hidden', 'true');
            paragraph.append(icon, ' ');
        }
        paragraph.append(message);
        return paragraph;
    }));
}

function handleForm(formId, resultsId, onSuccess) {
    const form = document.getElementById(formId);
    const results = document.getElementById(resultsId);
    const submitButton = form.querySelector('[type="submit"]');

    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (submitButton.disabled) return;

        const data = new FormData(form);
        const errors = validationErrors(data);
        showFeedback(results, errors, true);
        if (errors.length) return;

        submitButton.disabled = true;
        try {
            const response = await fetch(form.action, {
                method: form.method,
                body: new URLSearchParams(data),
            });
            if (!response.ok) throw new Error(`HTTP ${response.status}`);

            form.reset();
            onSuccess(results, form);
        } catch {
            showFeedback(results, ['Oops! We have encountered an error.'], true);
        } finally {
            submitButton.disabled = false;
        }
    });
}

handleForm('review-form', 'review_results', () => window.location.reload());
handleForm('contact-form', 'contact_results', (results, form) => {
    showFeedback(results, [form.dataset.successMessage]);
});
