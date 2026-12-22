// Zooming belongs to the open file, not to the page.
//
// A trackpad pinch (which browsers report as a wheel event with Ctrl held)
// and Ctrl + mouse wheel would otherwise blow up the whole app, sidebar and
// composer included. Here they zoom the file under the pointer, and do
// nothing anywhere else. Ctrl/Cmd with +, - and 0 do the same while the
// pointer or the focus is on a file; elsewhere they stay the browser's, so
// people who need larger text everywhere can still have it. Touch screens
// send none of these events and keep their own pinch.
//
// preview.js decides what is zoomable and draws it; it hands this file a
// target through Zoom.attach().
(function () {
    'use strict';

    const MIN = 0.25;
    const MAX = 5;
    const STEPS = [0.25, 0.33, 0.5, 0.67, 0.8, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2, 2.5, 3, 4, 5];
    // One notch of a mouse wheel arrives as 100 or more, a pinch as many
    // small amounts. Past this a single event adds nothing.
    const LARGEST_DELTA = 18;
    const FRAME_MESSAGE = 'copanion-preview-zoom';

    const clamp = value => Math.min(MAX, Math.max(MIN, value));

    // How much one wheel event zooms by.
    function wheelFactor(deltaY, deltaMode) {
        const pixels = (Number(deltaY) || 0) * (deltaMode === 1 ? 16 : deltaMode === 2 ? 100 : 1);
        return Math.exp(-Math.max(-LARGEST_DELTA, Math.min(LARGEST_DELTA, pixels)) * 0.01);
    }

    // The next stop up or down from a zoom that may lie between two stops.
    function step(value, direction) {
        if (direction > 0) return STEPS.find(stop => stop > value + 0.005) || MAX;
        return [...STEPS].reverse().find(stop => stop < value - 0.005) || MIN;
    }

    // '+' | '-' | '0' for the browser's zoom shortcuts, or ''.
    function shortcut(event) {
        if (!(event.ctrlKey || event.metaKey) || event.altKey) return '';
        if (event.key === '+' || event.key === '=') return '+';
        if (event.key === '-' || event.key === '_') return '-';
        return event.key === '0' ? '0' : '';
    }

    // target: {
    //   area()                    the element a file is shown in
    //   frame()                   the sandboxed page in it, if that is the file
    //   can()                     whether the file can be zoomed
    //   get()                     its zoom, 1 being how it opens
    //   set(value, point)         point: {x, y} in the window, or null
    // }
    function attach(target) {
        let factor = 1;
        let point = null;
        let frame = 0;
        let inPage = null;   // the window of the previewed page the pointer is in
        // Several events can arrive for one frame on screen.
        const queue = (by, at) => {
            factor *= by;
            point = at;
            if (frame) return;
            frame = requestAnimationFrame(() => {
                const wanted = factor;
                frame = 0;
                factor = 1;
                if (target.can()) target.set(clamp(target.get() * wanted), point);
            });
        };
        const press = key => {
            if (key === '0') target.set(1, null);
            else target.set(step(target.get(), key === '+' ? 1 : -1), null);
        };
        const over = node => {
            const area = target.area();
            return !!area && node instanceof Node && area.contains(node);
        };

        window.addEventListener('wheel', event => {
            if (!event.ctrlKey) return;
            event.preventDefault();
            if (over(event.target) && target.can()) {
                queue(wheelFactor(event.deltaY, event.deltaMode), {x: event.clientX, y: event.clientY});
            }
        }, {passive: false});

        // Safari reports a trackpad pinch as gesture events of its own.
        if (window.matchMedia('(hover: hover) and (pointer: fine)').matches) {
            let started = 1;
            document.addEventListener('gesturestart', event => {
                event.preventDefault();
                started = target.get();
            }, {passive: false});
            document.addEventListener('gesturechange', event => {
                event.preventDefault();
                if (over(event.target) && target.can()) {
                    target.set(clamp(started * event.scale), {x: event.clientX, y: event.clientY});
                }
            }, {passive: false});
            document.addEventListener('gestureend', event => event.preventDefault(), {passive: false});
        }

        document.addEventListener('keydown', event => {
            const key = shortcut(event);
            const area = target.area();
            if (!key || !area || !target.can()) return;
            const onPage = !!inPage && target.frame()?.contentWindow === inPage;
            if (!onPage && !area.matches(':hover') && !over(document.activeElement)) return;
            event.preventDefault();
            press(key);
        });

        // A previewed page has its own document, so the server adds a few
        // lines to it that pass the same gestures on (see workspace_preview.py),
        // and say when the pointer is in it: ':hover' does not cover that here.
        // The page is the agent's: take numbers from it and nothing else.
        window.addEventListener('message', event => {
            const page = target.frame();
            const data = event.data;
            if (!page || event.source !== page.contentWindow || !data || data.type !== FRAME_MESSAGE) return;
            if (typeof data.over === 'boolean') inPage = data.over ? event.source : null;
            if (!target.can()) return;
            if (data.key === '+' || data.key === '-' || data.key === '0') press(data.key);
            else if (Number.isFinite(data.deltaY)) queue(wheelFactor(data.deltaY, data.deltaMode), null);
        });
        document.addEventListener('mousemove', () => { inPage = null; }, true);
    }

    window.Zoom = {attach, step};
})();
