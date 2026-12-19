const nav = document.getElementById('nav');
const menuButton = nav.querySelector('.hamburger');
const navLinks = document.getElementById('nav-links');
const desktopNav = window.matchMedia('(min-width: 768px)');

function setMenuOpen(open) {
    menuButton.setAttribute('aria-expanded', String(open));
    navLinks.classList.toggle('open', open);
    navLinks.inert = !desktopNav.matches && !open;
}

menuButton.addEventListener('click', () => {
    setMenuOpen(menuButton.getAttribute('aria-expanded') === 'false');
});

nav.addEventListener('keydown', event => {
    if (event.key === 'Escape' && menuButton.getAttribute('aria-expanded') === 'true') {
        menuButton.focus();
        setMenuOpen(false);
    }
});

desktopNav.addEventListener('change', () => setMenuOpen(false));
setMenuOpen(false);

document.addEventListener('click', event => {
    const link = event.target.closest('a');
    if (!link || event.defaultPrevented || event.button !== 0 ||
        event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;

    if (!desktopNav.matches && navLinks.contains(link)) {
        menuButton.focus();
        setMenuOpen(false);
    }

    const href = link.getAttribute('href');
    if (!href?.startsWith('#')) return;

    const target = href === '#' ? null : document.getElementById(href.slice(1));
    if (href !== '#' && !target) return;

    event.preventDefault();
    target?.focus({preventScroll: true});
    window.scrollTo({
        top: target ? target.getBoundingClientRect().top + window.scrollY - nav.offsetHeight : 0,
        behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth',
    });
});
