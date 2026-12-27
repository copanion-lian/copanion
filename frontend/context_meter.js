// How full the model's context window is: a ring beside the send button, and
// a panel that says what fills it.
//
// The server measures it at every model call (core/context_usage.py) and
// sends a `context_usage` event. The last one is saved with the conversation,
// so it is there again when the conversation is reopened. The ring stays away
// until the first model call.
//
// Two things can be set there: where Copanion summarizes older messages, and,
// for a model whose window size nobody knows, that size. They are remembered in
// this browser and go with the next message.
(function () {
    'use strict';

    // Every part in the order of the bar; the colours are in styles.css.
    const PARTS = {
        system_prompt: 'System prompt',
        tools: 'Built-in tools',
        mcp_tools: 'MCP tools',
        skills: 'Skills',
        memory: 'Memory',
        messages: 'Messages',
    };
    const STORE_COMPACT = 'copanion.compactAt';
    const STORE_WINDOWS = 'copanion.contextWindows';    // {model: tokens}
    const COMPACT_CHOICES = [80e3, 100e3, 150e3, 200e3, 300e3, 400e3, 600e3, 800e3];
    const ASSUMED_WINDOW = 128e3;                       // the server's default
    const WINDOW_CHOICES = [200e3, 272e3, 400e3, 1e6];
    const NEAR = 0.9;       // of the way to auto-compact: the ring turns amber
    const GAP = 12;         // px between the ring and the panel
    const MARGIN = 12;      // px kept free at the window's edges
    const WIDTH = 340;      // px, as in styles.css

    let usage = null;

    const button = () => document.getElementById('contextBtn');
    const panel = () => document.getElementById('contextPanel');
    const isOpen = () => !!panel()?.matches(':popover-open');

    const escapeText = value => String(value == null ? '' : value).replace(/[&<>"']/g, char => (
        {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[char]
    ));

    // 46213 -> "46.2K", 128000 -> "128K", 1048576 -> "1M"
    function tokens(count) {
        const short = (value, unit) => value.toFixed(1).replace(/\.0$/, '') + unit;
        if (count >= 999950) return short(count / 1e6, 'M');
        return count >= 1000 ? short(count / 1e3, 'K') : String(count);
    }

    // Read each time: another tab may have changed them.
    function readStore(key) {
        try { return JSON.parse(localStorage.getItem(key)) || null; } catch (_) { return null; }
    }

    function writeStore(key, value) {
        try {
            if (value) localStorage.setItem(key, JSON.stringify(value));
            else localStorage.removeItem(key);
        } catch (_) { /* private mode: nothing is remembered */ }
    }

    const pickedCompact = () => {
        const value = Number(readStore(STORE_COMPACT));
        return COMPACT_CHOICES.includes(value) ? value : null;
    };
    const pickedWindow = model => {
        const value = Number(readStore(STORE_WINDOWS)?.[model]);
        return WINDOW_CHOICES.includes(value) ? value : null;
    };

    // What goes with a message to `model`. The server leaves out what does not
    // apply to it: a size it knows better, a point its window has no room for.
    function payload(model) {
        const size = pickedWindow(model);
        const compact = pickedCompact();
        return {...(size && {context_window: size}), ...(compact && {compact_at: compact})};
    }

    const share = count => count / usage.window * 100;
    // Something small is not nothing.
    const percent = count => (count > 0 && share(count) < 0.1 ? '<0.1%' : `${share(count).toFixed(1)}%`);
    const whole = () => `${Math.round(share(usage.used))}%`;

    function valid(value) {
        return !!value && value.used > 0 && value.window > 0 && Array.isArray(value.parts);
    }

    function show(value) {
        usage = valid(value) ? value : null;
        const ring = button();
        if (!ring) return;
        ring.hidden = !usage;
        if (!usage) {
            if (isOpen()) panel().hidePopover();
            return;
        }
        const label = `Context: ${whole()} used`;
        ring.title = label;
        ring.setAttribute('aria-label', label);
        ring.classList.toggle('is-near', usage.used >= NEAR * (usage.compact_at || usage.window));
        ring.querySelector('.context-arc').setAttribute('stroke-dasharray', `${Math.min(100, share(usage.used))} 100`);
        // An open menu of the panel would close under the pointer.
        if (isOpen() && document.activeElement?.tagName !== 'SELECT') render();
    }

    function row(id, name, count) {
        return `<tr><th scope="row"><i class="context-swatch" data-part="${id}"></i>${escapeText(name)}</th><td>${tokens(count)}</td><td>${percent(count)}</td></tr>`;
    }

    // What can be set for the model of the last call, and what is set.
    function settings() {
        if (!usage.compact_max) return null;    // saved before there were settings
        const unknown = usage.window_source !== 'known';
        const size = unknown ? pickedWindow(usage.model) : null;
        const sizeNow = usage.window_source === 'chosen' ? usage.window : null;
        const nextWindow = size || (sizeNow ? ASSUMED_WINDOW : usage.window);
        const room = usage.compact_max / usage.window * nextWindow;
        const offered = usage.compact_at ? COMPACT_CHOICES.filter(value => value <= room) : [];
        const compact = offered.includes(pickedCompact()) ? pickedCompact() : null;
        return {
            unknown, size, offered, compact,
            waiting: size !== sizeNow || (!!usage.compact_at && compact !== (usage.compact_pick || null)),
            sameWindow: size === sizeNow,
        };
    }

    function menu(name, label, auto, choices, picked) {
        const options = choices.map(value => `<option value="${value}"${value === picked ? ' selected' : ''}>${tokens(value)}</option>`);
        return `<label class="context-setting"><span>${label}</span><select data-setting="${name}"><option value="">${auto}</option>${options.join('')}</select></label>`;
    }

    function renderSettings() {
        const set = settings();
        if (!set) return usage.compact_at ? `<div class="context-setting"><span>Auto-compact at</span><span>${tokens(usage.compact_at)}</span></div>` : '';
        const autoSize = `Auto (${tokens(usage.window_source === 'assumed' ? usage.window : ASSUMED_WINDOW)})`;
        const autoCompact = set.sameWindow ? `Auto (${tokens(usage.compact_auto)})` : 'Auto';
        return `
            ${set.unknown ? menu('window', 'Window size', autoSize, WINDOW_CHOICES, set.size) : ''}
            ${usage.compact_at ? menu('compact', 'Auto-compact at', autoCompact, set.offered, set.compact) : ''}
            <p>${set.waiting ? 'The change applies from your next message.'
                : 'Copanion summarizes older messages when the context gets this full.'}</p>`;
    }

    function onSetting(event) {
        const {setting} = event.target.dataset;
        const value = Number(event.target.value) || null;
        if (setting === 'compact') writeStore(STORE_COMPACT, value);
        if (setting === 'window') {
            const {[usage.model]: _, ...others} = readStore(STORE_WINDOWS) || {};
            const next = value ? {...others, [usage.model]: value} : others;
            writeStore(STORE_WINDOWS, Object.keys(next).length ? next : null);
        }
        render();
        panel().querySelector(`[data-setting="${setting}"]`)?.focus({preventScroll: true});
    }

    function render() {
        const parts = usage.parts.filter(part => part.tokens > 0);
        const segments = parts.map(part => (
            `<i data-part="${escapeText(part.id)}" style="flex-grow:${part.tokens}"></i>`
        )).join('');
        const compact = usage.compact_at
            ? `<span class="context-mark" style="left:${Math.min(100, share(usage.compact_at))}%"></span>` : '';
        panel().innerHTML = `
            <h2>Context</h2>
            <div class="context-total"><strong>${whole()} used</strong><span>${tokens(usage.used)} / ${tokens(usage.window)}</span></div>
            <div class="context-bar" aria-hidden="true"><div class="context-fill" style="width:${Math.min(100, share(usage.used))}%">${segments}</div>${compact}</div>
            ${renderSettings()}
            <table>${parts.map(part => row(escapeText(part.id), PARTS[part.id] || part.id, part.tokens)).join('')}
            ${row('free', 'Free space', Math.max(0, usage.window - usage.used))}</table>
            <p>As of the last model call. The split is an estimate.${usage.window_source === 'assumed'
                ? ` The window size of ${escapeText(usage.model || 'this model')} is not known, so ${tokens(usage.window)} is assumed.` : ''}</p>`;
    }

    // The panel hangs from the ring's right edge, on the side with more room.
    function place() {
        const box = panel().style;
        const ring = button().getBoundingClientRect();
        const {clientWidth: width, clientHeight: height} = document.documentElement;
        const own = Math.min(WIDTH, width - 2 * MARGIN);
        const above = ring.top >= height - ring.bottom;
        box.right = `${Math.max(MARGIN, Math.min(width - ring.right, width - MARGIN - own))}px`;
        box.top = above ? '' : `${ring.bottom + GAP}px`;
        box.bottom = above ? `${height - ring.top + GAP}px` : '';
        box.maxHeight = `${(above ? ring.top : height - ring.bottom) - GAP - MARGIN}px`;
    }

    function onEvent(event) {
        if (event?.type === 'context_usage') show(event);
    }

    // What is saved with the conversation: the measurement, not the event.
    function current() {
        if (!usage) return null;
        const {type, seq, session_id, stream_id, replayed, ...measured} = usage;
        return measured;
    }

    function mount() {
        const ring = button();
        const box = panel();
        if (!ring || !box || typeof box.showPopover !== 'function') return;
        // The button opens and closes it (popovertarget in index.html).
        box.addEventListener('beforetoggle', event => {
            const open = event.newState === 'open';
            ring.setAttribute('aria-expanded', String(open));
            if (!open) return;
            render();
            place();
        });
        box.addEventListener('change', onSetting);
        window.addEventListener('resize', () => { if (isOpen()) place(); });
    }

    window.ContextMeter = {show, onEvent, current, payload};
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount);
    else mount();
})();
