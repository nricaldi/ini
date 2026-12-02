if (window.gsap) {
    if (document.querySelector('.img-grid')) {
        gsap.from('.wrapper', {opacity: 0, duration: 1, stagger: .5});
    } else {
        gsap.from('.anim1', {opacity: 0, stagger: .5, y: 50});
        gsap.to('#bg', {
            duration: 150,
            repeat: -1,
            backgroundPosition: '-3840px bottom',
            ease: 'none',
        });

        if (window.ScrollMagic && ScrollMagic.Scene.prototype) {
            const controller = new ScrollMagic.Controller();
            const services = gsap.from('.service', {opacity: 0, duration: 1, stagger: .2, y: -200});
            const steps = gsap.from('.step', {opacity: 0, stagger: .6, duration: .5, y: 80});

            new ScrollMagic.Scene({triggerElement: '#services'})
                .setTween(services)
                .addTo(controller);
            new ScrollMagic.Scene({triggerElement: '.testimonials form'})
                .setTween(steps)
                .addTo(controller);
        }
    }
}
