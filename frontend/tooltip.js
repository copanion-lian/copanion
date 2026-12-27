// The name of a button, shown when the pointer rests on it.
//
// Most buttons here are a bare icon, and the browser's own title bubble comes
// late or, in some shells, not at all. This one shows the same `title` text
// soon, at once when moving from one button to the next, and for keyboard
// focus too. Nothing to set up per button: a `title` is enough.
(function () {
    'use strict';

    const FIRST = 300;     // ms before the first one shows
    const LINGER = 400;    // ms in which the next one shows at once
    const GAP = 6;
    const NAMED = 'button[title], a[title], label[title], [role="button"][title]';

    let bubble = null;
    let owner = null;      // the button whose title is held back
    let timer = 0;
    let hiddenAt = 0;

    // While ours is up the browser must not add its own: the title moves to
    // the bubble and goes back on leaving. One set meanwhile is picked up.
    const renamed = new MutationObserver(() => {
        if (owner && owner.getAttribute('title')) {
            hold();
            if (bubble && !bubble.hidden) show();
        }
    });
    let text = '';
    function hold() {
        text = owner.getAttribute('title');
        owner.removeAttribute('title');
        renamed.takeRecords();
    }

    function enter(target, now) {
        if (target === owner) return;
        leave();
        owner = target;
        hold();
        renamed.observe(owner, {attributes: true, attributeFilter: ['title']});
        if (now || performance.now() - hiddenAt < LINGER) show();
        else timer = setTimeout(show, FIRST);
    }

    function leave() {
        hide();
        if (!owner) return;
        renamed.disconnect();
        if (!owner.hasAttribute('title')) owner.setAttribute('title', text);
        owner = null;
    }

    function hide() {
        clearTimeout(timer);
        if (!bubble || bubble.hidden) return;
        bubble.hidden = true;
        hiddenAt = performance.now();
    }

    function show() {
        clearTimeout(timer);
        if (!owner || !owner.isConnected || !text) return;
        if (!bubble) {
            bubble = document.createElement('div');
            bubble.className = 'tooltip';
            bubble.setAttribute('aria-hidden', 'true');   // the button has its own name
            document.body.appendChild(bubble);
        }
        bubble.textContent = text;
        bubble.hidden = false;
        const at = owner.getBoundingClientRect();
        const own = bubble.getBoundingClientRect();
        const below = at.bottom + GAP + own.height <= innerHeight - 4;
        bubble.style.top = `${Math.round(below ? at.bottom + GAP : Math.max(4, at.top - GAP - own.height))}px`;
        bubble.style.left = `${Math.round(Math.max(6, Math.min(at.left + at.width / 2 - own.width / 2, innerWidth - own.width - 6)))}px`;
    }

    const named = target => target instanceof Element ? target.closest(NAMED) : null;

    document.addEventListener('pointerover', event => {
        if (event.pointerType === 'touch') return;
        if (owner && owner.contains(event.target)) return;
        const target = named(event.target);
        if (target) enter(target, false);
        else leave();
    });
    document.documentElement.addEventListener('pointerleave', leave);
    document.addEventListener('focusin', event => {
        const target = named(event.target);
        if (target && target === event.target && target.matches(':focus-visible')) enter(target, true);
    });
    document.addEventListener('focusout', event => { if (event.target === owner) leave(); });
    // Pressed, scrolled away or typed over: the name has done its work.
    for (const type of ['pointerdown', 'wheel', 'keydown']) {
        document.addEventListener(type, hide, {capture: true, passive: true});
    }
    // A button that is taken off the page never says goodbye.
    document.addEventListener('scroll', hide, {capture: true, passive: true});
    window.addEventListener('blur', leave);
})();
