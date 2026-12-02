const track = document.querySelector('.carousel__track');
const slides = [...track.children];
const previous = document.querySelector('.carousel__button--left');
const next = document.querySelector('.carousel__button--right');
const dots = [...document.querySelectorAll('.carousel__indicator')];
let slideIndex = 0;

function showSlide(index) {
    slideIndex = index;
    track.style.setProperty('--slide-offset', `${-100 * index}%`);
    slides.forEach((slide, i) => slide.classList.toggle('current-slide', i === index));
    dots.forEach((dot, i) => {
        dot.classList.toggle('current-slide', i === index);
        dot.setAttribute('aria-current', String(i === index));
    });
    previous.classList.toggle('hidden', index === 0);
    next.classList.toggle('hidden', index === slides.length - 1);
}

previous.addEventListener('click', () => showSlide(Math.max(0, slideIndex - 1)));
next.addEventListener('click', () => showSlide(Math.min(slides.length - 1, slideIndex + 1)));
dots.forEach((dot, index) => dot.addEventListener('click', () => showSlide(index)));
showSlide(0);
