// Model and reasoning effort for the next message.
//
// The choices come from GET /api/models, which asks the configured service
// for its models. Where the service lists the effort levels each model
// takes, the effort menu shows the selected model's own levels. A pick is
// remembered in this browser. With no pick, a message runs on the server's
// defaults, and nothing extra is sent.
(function () {
    'use strict';

    const STORE_MODEL = 'copanion.model';
    const STORE_EFFORT = 'copanion.reasoningEffort';
    // A filter box appears once the list is long enough to need one.
    const FILTER_FROM = 9;
    // The gateway answers 503 until this user's worker is up.
    const RETRY_DELAYS = [1000, 2000, 4000, 8000];

    const EFFORT_TEXT = {
        disabled: {label: 'Auto', hint: 'The model\'s own default'},
        none: {label: 'None', hint: 'No reasoning'},
        minimal: {label: 'Minimal'},
        low: {label: 'Low'},
        medium: {label: 'Medium'},
        high: {label: 'High'},
        xhigh: {label: 'Extra high'},
        max: {label: 'Max'},
        adaptive: {label: 'Adaptive', hint: 'The service sets the budget'},
    };

    const CARET = '<svg class="picker-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>';
    const CHECK = '<svg class="picker-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>';

    const picker = {
        catalog: null,                  // last /api/models answer
        model: readStore(STORE_MODEL),  // null follows the server default
        effort: readStore(STORE_EFFORT),
        open: null,                     // 'model' | 'effort' | null
        filter: '',
        placedFor: '',                  // what the open menu was last placed against
        frame: 0,                       // the animation frame that keeps it placed
        fitting: 0,                     // the animation frame that will fit the composer row
        attempt: 0,
        timer: null,
        loading: false,
        els: null,
    };

    function readStore(key) {
        try { return localStorage.getItem(key) || null; } catch (_) { return null; }
    }

    function writeStore(key, value) {
        try {
            if (value) localStorage.setItem(key, value);
            else localStorage.removeItem(key);
        } catch (_) { /* private mode: the pick lasts for this page only */ }
    }

    // Safe in text and in a quoted attribute.
    function escapeText(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, char => (
            {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[char]
        ));
    }

    // A level this page has no name for is shown as the service spells it:
    // "turbo-2" -> "Turbo 2".
    function effortLabel(id) {
        if (EFFORT_TEXT[id]) return EFFORT_TEXT[id].label;
        const words = String(id || '').replace(/[-_]+/g, ' ').trim();
        return words.charAt(0).toUpperCase() + words.slice(1);
    }

    // 128000 -> "128K", 1048576 -> "1M"
    function formatTokens(count) {
        const value = Number(count);
        if (!Number.isFinite(value) || value <= 0) return '';
        if (value >= 1e6) return String(Math.round(value / 1e5) / 10).replace(/\.0$/, '') + 'M';
        if (value >= 1e3) return Math.round(value / 1e3) + 'K';
        return String(value);
    }

    function models() {
        return (picker.catalog && Array.isArray(picker.catalog.models)) ? picker.catalog.models : [];
    }

    // The levels a model can run at: its own where the service lists them,
    // otherwise the server's general list.
    function effortsFor(modelId) {
        const info = modelInfo(modelId);
        if (info && Array.isArray(info.reasoning_efforts)) return info.reasoning_efforts;
        return (picker.catalog && Array.isArray(picker.catalog.reasoning_efforts)) ? picker.catalog.reasoning_efforts : [];
    }

    function modelInfo(id) {
        return models().find(model => model.id === id) || null;
    }

    // The remembered pick while the list offers it. A pick that is waiting
    // for a list that could not be loaded (see reconcile) is not in use.
    function currentModel() {
        const picked = picker.model && modelInfo(picker.model) ? picker.model : null;
        return picked || (picker.catalog && picker.catalog.default_model) || '';
    }

    // A pick counts only where the selected model offers that level. It is
    // kept meanwhile, so it applies again on a model that does.
    function pickedEffort() {
        return picker.effort && effortsFor(currentModel()).includes(picker.effort) ? picker.effort : null;
    }

    function currentEffort() {
        return pickedEffort() || (picker.catalog && picker.catalog.default_reasoning_effort) || '';
    }

    function supportsEffort(modelId) {
        const info = modelInfo(modelId);
        return !info || info.reasoning !== 'unsupported';
    }

    // ── Buttons in the composer ─────────────────────────────────────────

    function mount() {
        if (picker.els) return picker.els;
        const host = document.getElementById('composerControls');
        if (!host) return null;
        const build = (kind, title) => {
            const wrap = document.createElement('div');
            wrap.className = 'picker';
            wrap.dataset.picker = kind;
            wrap.hidden = true;
            wrap.innerHTML = `
                <button type="button" class="picker-btn" id="${kind}PickerBtn" aria-haspopup="listbox" aria-expanded="false" aria-controls="${kind}PickerMenu" title="${title}">
                    <span class="picker-value"></span>${CARET}
                </button>
                <div class="picker-menu" id="${kind}PickerMenu" popover="manual" hidden></div>`;
            const button = wrap.querySelector('.picker-btn');
            const menu = wrap.querySelector('.picker-menu');
            button.addEventListener('click', () => (picker.open === kind ? closeMenu() : openMenu(kind)));
            button.addEventListener('keydown', event => {
                if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                    event.preventDefault();
                    openMenu(kind);
                }
            });
            menu.addEventListener('keydown', event => onMenuKey(event, kind));
            menu.addEventListener('click', event => onMenuClick(event, kind));
            menu.addEventListener('input', event => {
                if (!event.target.classList.contains('picker-filter')) return;
                picker.filter = event.target.value;
                renderOptions(kind);
            });
            return {wrap, button, menu, value: wrap.querySelector('.picker-value')};
        };
        const model = build('model', 'Model for your next message');
        const effort = build('effort', 'Reasoning effort for your next message');
        const anchor = document.getElementById('contextBtn') || document.getElementById('actionBtn');
        host.insertBefore(model.wrap, anchor && anchor.parentNode === host ? anchor : host.firstChild);
        host.insertBefore(effort.wrap, anchor && anchor.parentNode === host ? anchor : null);
        document.addEventListener('pointerdown', event => {
            if (picker.open && !event.target.closest(`.picker[data-picker="${picker.open}"]`)) closeMenu(false);
        }, true);
        // Escape closes the open menu wherever the focus is: in the menu, on
        // its button, or on the page after a click on a part of the menu
        // that takes no focus. It is the menu's Escape and nobody else's.
        document.addEventListener('keydown', event => {
            if (event.key !== 'Escape' || !picker.open || event.isComposing) return;
            event.preventDefault();
            event.stopPropagation();
            const focused = document.activeElement;
            closeMenu(!focused || focused === document.body || picker.els[picker.open].wrap.contains(focused));
        }, true);
        // A pick made in another tab of this browser.
        window.addEventListener('storage', event => {
            if (event.key && event.key !== STORE_MODEL && event.key !== STORE_EFFORT) return;
            picker.model = readStore(STORE_MODEL);
            picker.effort = readStore(STORE_EFFORT);
            if (picker.catalog) render();
        });
        picker.els = {model, effort};
        watchRow(host);
        return picker.els;
    }

    function render() {
        const els = mount();
        if (!els) return;
        const ready = models().length > 0;
        const modelId = currentModel();
        els.model.wrap.hidden = !ready;
        els.model.value.textContent = modelId;
        els.model.button.setAttribute('aria-label', `Model: ${modelId}`);
        // Nothing to choose when the model only has the "send nothing" entry.
        const showEffort = ready && effortsFor(modelId).length > 1 && supportsEffort(modelId);
        els.effort.wrap.hidden = !showEffort;
        els.effort.value.textContent = effortLabel(currentEffort());
        els.effort.button.setAttribute('aria-label', `Reasoning effort: ${effortLabel(currentEffort())}`);
        fit();
        if (picker.open && (!ready || (picker.open === 'effort' && !showEffort))) closeMenu(false);
        else if (picker.open) renderMenu(picker.open);
    }

    // ── Sharing the composer's bottom row ───────────────────────────────

    // The row also holds the attach button, the attached-files chip and the
    // send button. Where it is too short for all of it, in this order: the
    // files chip folds to its icon and a count (.is-tight); the model name
    // is cut short; and once less than MODEL_NAME_LEAST of the name would be
    // left, the pickers and the send button move to a line of their own
    // (--row-least is the room they need to stay beside the rest). It is
    // decided here and not by window width because it depends on what the
    // row holds: how many files, which model, which effort.
    const MODEL_NAME_LEAST = 56;        // px of the model name, about nine characters

    function fit() {
        const right = picker.els && picker.els.model.wrap.parentElement;
        const bar = right && right.closest('.composer-bar');
        const left = bar && bar.querySelector('.composer-left');
        if (!left || !bar.clientWidth) return;
        const chip = left.querySelector('.summary-btn');
        const count = chip && /\d+/.exec((chip.querySelector('.summary-count') || chip).textContent);
        if (count) chip.dataset.count = count[0];
        else if (chip) delete chip.dataset.count;

        const gap = box => parseFloat(getComputedStyle(box).columnGap) || 0;
        const controls = [...right.children].filter(control => !control.hidden);
        let whole = gap(right) * (controls.length - 1);     // every name in full
        let least = whole;                                  // the model name cut to the least
        for (const control of controls) {
            const [full, enough] = roomFor(control);
            whole += full;
            least += enough;
        }
        right.style.setProperty('--row-least', `${Math.ceil(least)}px`);

        // A pixel is kept spare so that rounding cannot cut a name by a hair.
        const room = bar.clientWidth - gap(bar) - 1;
        const taken = () => left.getBoundingClientRect().width;
        bar.classList.remove('is-tight');
        const unfolded = taken();
        if (unfolded + whole <= room) return;
        bar.classList.add('is-tight');
        // Folding is for sharing a line. Where the pickers take their own
        // line even so, the chip stays whole if its line has room for it.
        if (taken() + least > room && unfolded <= bar.clientWidth) bar.classList.remove('is-tight');
    }

    // The room a control of the row takes with its name in full, and the
    // least it can do with on a line it shares.
    function roomFor(control) {
        const button = control.querySelector('.picker-btn');
        if (!button) {
            const style = getComputedStyle(control);
            const width = control.getBoundingClientRect().width + parseFloat(style.marginLeft) + parseFloat(style.marginRight);
            return [width, width];
        }
        const value = button.querySelector('.picker-value');
        const around = button.getBoundingClientRect().width - value.clientWidth;    // padding and arrow
        const full = Math.min(around + value.scrollWidth, parseFloat(getComputedStyle(button).maxWidth) || Infinity);
        return [full, control.dataset.picker === 'model' ? Math.min(full, around + MODEL_NAME_LEAST) : full];
    }

    function fitSoon() {
        if (picker.fitting) return;
        picker.fitting = requestAnimationFrame(() => {
            picker.fitting = 0;
            fit();
        });
    }

    // Fit the row again when its width changes, when the other controls
    // change (files attached or removed, an upload in progress), and once
    // the fonts have loaded.
    function watchRow(host) {
        const bar = host.closest('.composer-bar');
        const left = bar && bar.querySelector('.composer-left');
        if (!left) return;
        if (typeof ResizeObserver === 'function') {
            const resized = new ResizeObserver(fitSoon);
            resized.observe(bar);
            resized.observe(left);
        } else {
            window.addEventListener('resize', fitSoon);
        }
        // A new count can be as wide as the old one, so the text is watched too.
        if (typeof MutationObserver === 'function') {
            new MutationObserver(fitSoon).observe(left, {subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['hidden']});
        }
        if (document.fonts && document.fonts.ready) document.fonts.ready.then(fitSoon);
    }

    // ── Menus ──────────────────────────────────────────────────────────

    function openMenu(kind) {
        if (picker.open && picker.open !== kind) closeMenu(false);
        const part = picker.els && picker.els[kind];
        if (!part) return;
        picker.open = kind;
        picker.filter = '';
        show(part.menu);
        part.button.setAttribute('aria-expanded', 'true');
        renderMenu(kind);   // also sizes and places the menu
        const filter = part.menu.querySelector('.picker-filter');
        const selected = part.menu.querySelector('.picker-option[aria-selected="true"]');
        focusOn(filter || selected || part.menu.querySelector('.picker-option') || part.button);
        reveal(selected);
        if (!picker.frame) picker.frame = requestAnimationFrame(follow);
    }

    // An open menu is drawn in the top layer, over the whole page, so no box
    // around the composer can cut it off or be given something to scroll by
    // it, however narrow the chat column is. A browser without the top layer
    // shows it with fixed positioning alone, which comes to the same unless
    // some box around the composer is transformed.
    function show(menu) {
        menu.hidden = false;
        if (typeof menu.showPopover !== 'function') return;
        try { menu.showPopover(); } catch (_) { /* shown already */ }
    }

    function hide(menu) {
        if (typeof menu.hidePopover === 'function') {
            try { menu.hidePopover(); } catch (_) { /* not shown */ }
        }
        menu.hidden = true;
    }

    // The picker scrolls one thing, its own list. focus() and scrollIntoView()
    // would scroll every box around the target that can move, and a box with
    // overflow: hidden can: that is how an open menu used to shift the page.
    function focusOn(target) {
        if (!target) return;
        target.focus({preventScroll: true});
        reveal(target);
    }

    // Bring a row into view by scrolling the list it is in, and nothing else.
    function reveal(row) {
        const list = row && row.closest('.picker-list');
        if (!list) return;
        const box = list.getBoundingClientRect();
        const at = row.getBoundingClientRect();
        if (at.top < box.top) list.scrollTop -= box.top - at.top;
        else if (at.bottom > box.bottom) list.scrollTop += at.bottom - box.bottom;
    }

    // Above the composer when it sits at the bottom of a conversation, below
    // it on the start screen. The menu is placed in window coordinates and
    // sized to stay inside the window, so every row can always be reached.
    const MENU_GAP = 12;        // between the button and the menu
    const MENU_MARGIN = 12;     // kept free at the window and column edges
    const MENU_WIDTH = 232;     // the menu's min-width in the CSS
    const MENU_NARROWEST = 180; // a menu narrower than this is of no use
    const LIST_MIN = 96;
    const MENU_COMFORTABLE = 280;   // px of menu that is still pleasant to use

    function place(part) {
        const menu = part.menu;
        const list = menu.querySelector('.picker-list');
        if (list) {
            list.style.maxHeight = '';
            list.style.height = '';
        }
        menu.style.minWidth = '';
        const around = surroundings(part);
        const {button, column, view} = around;
        picker.placedFor = signature(around);

        // Sideways the menu hangs from the button's right edge and keeps to
        // the chat column, where the eye is: it gives up its margins first
        // and then its width, and long names wrap. Only a column too narrow
        // for any menu gives way to the window.
        let from = MENU_MARGIN;
        let to = view.width - MENU_MARGIN;
        if (column && column.width >= MENU_NARROWEST) {
            const margin = Math.max(0, Math.min(MENU_MARGIN, (column.width - MENU_WIDTH) / 2));
            from = Math.max(from, column.left + margin);
            to = Math.min(to, column.right - margin);
        }
        menu.style.setProperty('--picker-room', `${Math.max(0, to - from)}px`);
        // The width the full list asks for is kept while typing narrows it.
        const width = menu.offsetWidth;
        menu.style.minWidth = `${width}px`;

        const natural = menu.offsetHeight;
        const room = {
            above: button.top - MENU_GAP - MENU_MARGIN,
            below: view.height - button.bottom - MENU_GAP - MENU_MARGIN,
        };
        const preferred = around.onStart ? 'below' : 'above';
        const other = preferred === 'below' ? 'above' : 'below';
        // The preferred side wins when the whole menu fits there, and also when
        // enough of it does (the filter box and half a dozen rows) to be used
        // with its list scrolling. Only a cramped preferred side sends the menu
        // to the roomier one, where it would cover the greeting or the thread.
        const enough = Math.min(natural, MENU_COMFORTABLE);
        const side = room[preferred] >= enough || room[preferred] >= room[other] ? preferred : other;
        menu.dataset.side = side;
        if (list && natural > room[side]) {
            const chrome = natural - list.offsetHeight;   // filter box, padding, footer
            // A few rows are shown even where they do not fit beside the
            // button (the menu then lies over it), but never more than the
            // window holds.
            const most = Math.max(room[side], Math.min(chrome + LIST_MIN, view.height - 2 * MENU_MARGIN));
            list.style.maxHeight = `${Math.max(0, Math.floor(most - chrome))}px`;
        }
        // A menu that opens upwards grows from its bottom edge. Hold the
        // list's height there, or the filter box would move under the cursor
        // as typing narrows the list.
        if (list && side === 'above' && menu.querySelector('.picker-filter')) {
            list.style.height = `${list.offsetHeight}px`;
        }
        const height = menu.offsetHeight;
        const left = Math.max(from, Math.min(button.right - width, to - width));
        const top = side === 'above' ? button.top - MENU_GAP - height : button.bottom + MENU_GAP;
        menu.style.left = `${Math.round(left)}px`;
        menu.style.top = `${Math.round(Math.max(MENU_MARGIN, Math.min(top, view.height - MENU_MARGIN - height)))}px`;
    }

    // What a placement depends on: where the button and the chat column are,
    // the window's size, and whether this is the start screen.
    function surroundings(part) {
        const column = part.menu.closest('.chat-main');
        const page = document.documentElement;
        return {
            button: part.button.getBoundingClientRect(),
            column: column ? column.getBoundingClientRect() : null,
            view: {width: page.clientWidth, height: page.clientHeight},
            onStart: !!document.querySelector('.chat-main .welcome-message'),
        };
    }

    function signature({button, column, view, onStart}) {
        return [button.left, button.top, button.right, button.bottom, column ? column.left : 0, column ? column.right : 0, view.width, view.height]
            .map(Math.round).concat(onStart).join(' ');
    }

    // The menu does not move with the page by itself, so while it is open it
    // is placed again whenever its surroundings are no longer the ones it was
    // placed against: the window is resized, the side panel opens, the start
    // screen turns into a conversation.
    function follow() {
        picker.frame = 0;
        if (!picker.open) return;
        if (signature(surroundings(picker.els[picker.open])) !== picker.placedFor) renderMenu(picker.open);
        picker.frame = requestAnimationFrame(follow);
    }

    function closeMenu(returnFocus = true) {
        const kind = picker.open;
        if (!kind) return;
        picker.open = null;
        cancelAnimationFrame(picker.frame);
        picker.frame = 0;
        const part = picker.els[kind];
        hide(part.menu);
        part.menu.replaceChildren();
        part.button.setAttribute('aria-expanded', 'false');
        if (returnFocus) focusOn(part.button);
    }

    function renderMenu(kind) {
        const menu = picker.els[kind].menu;
        // Where the keyboard and the list were, to put them back afterwards.
        const focused = menu.contains(document.activeElement) ? document.activeElement : null;
        const was = {
            option: focused && focused.classList.contains('picker-option') ? focused.dataset.value : null,
            caret: focused && focused.classList.contains('picker-filter') ? [focused.selectionStart, focused.selectionEnd] : null,
            scrolled: (menu.querySelector('.picker-list') || {scrollTop: 0}).scrollTop,
        };
        const withFilter = kind === 'model' && models().length >= FILTER_FROM;
        const label = kind === 'model' ? 'Model' : 'Reasoning effort';
        let html = '';
        if (withFilter) {
            html += `<input type="text" class="picker-filter" placeholder="Find a model" aria-label="Find a model" autocomplete="off" spellcheck="false" value="${escapeText(picker.filter)}">`;
        }
        html += `<div class="picker-list" role="listbox" aria-label="${label}"></div>`;
        if (kind === 'model' && picker.catalog && picker.catalog.error) {
            const shown = picker.catalog.source === 'configured' ? 'Showing the models set on the server.' : 'Showing the configured model.';
            html += `<div class="picker-foot"><span>${escapeText(picker.catalog.error)}. ${shown}</span><button type="button" class="picker-retry"${picker.loading ? ' disabled' : ''}>${picker.loading ? 'Loading…' : 'Try again'}</button></div>`;
        }
        menu.innerHTML = html;
        // Fit the menu to the full list, then narrow it to what was typed.
        const typed = picker.filter;
        picker.filter = '';
        renderOptions(kind);
        if (picker.open === kind) place(picker.els[kind]);
        if (typed) {
            picker.filter = typed;
            renderOptions(kind);
        }
        menu.querySelector('.picker-list').scrollTop = was.scrolled;
        if (!focused) return;
        const again = was.option === null ? null : [...menu.querySelectorAll('.picker-option')].find(option => option.dataset.value === was.option);
        const filter = menu.querySelector('.picker-filter');
        focusOn(again || filter || menu.querySelector('.picker-option[aria-selected="true"]') || menu.querySelector('.picker-option'));
        if (was.caret && document.activeElement === filter) filter.setSelectionRange(was.caret[0], was.caret[1]);
    }

    function renderOptions(kind) {
        const list = picker.els[kind].menu.querySelector('.picker-list');
        if (!list) return;
        if (kind === 'effort') {
            const chosen = currentEffort();
            const fallback = picker.catalog.default_reasoning_effort;
            list.innerHTML = effortsFor(currentModel()).map(id => {
                const text = EFFORT_TEXT[id] || {};
                return optionHtml(id, effortLabel(id), {
                    selected: id === chosen,
                    tag: id === fallback ? 'Default' : '',
                    hint: text.hint || '',
                });
            }).join('');
            return;
        }
        const chosen = currentModel();
        const needle = picker.filter.trim().toLowerCase();
        const shown = models().filter(model => !needle || model.id.toLowerCase().includes(needle));
        if (!shown.length) {
            list.innerHTML = '<div class="picker-empty">No model matches</div>';
            return;
        }
        // Context sizes help compare models only when every row has one; a
        // list where some rows carry a size and others stay blank reads as
        // broken, so it is all of them or none.
        const withSizes = models().every(model => formatTokens(model.context_window));
        list.innerHTML = shown.map(model => optionHtml(model.id, model.id, {
            selected: model.id === chosen,
            tag: model.id === picker.catalog.default_model ? 'Default' : '',
            note: withSizes ? `${formatTokens(model.context_window)} context` : '',
        })).join('');
    }

    function optionHtml(value, label, {selected = false, tag = '', hint = '', note = ''} = {}) {
        return `<button type="button" class="picker-option" role="option" aria-selected="${selected}" data-value="${escapeText(value)}">`
            + '<span class="picker-option-text">'
            + `<span class="picker-option-label">${escapeText(label)}${tag ? `<span class="picker-option-tag">${escapeText(tag)}</span>` : ''}</span>`
            + (hint ? `<span class="picker-option-hint">${escapeText(hint)}</span>` : '')
            + '</span>'
            + (note ? `<span class="picker-option-note">${escapeText(note)}</span>` : '')
            + (selected ? CHECK : '')
            + '</button>';
    }

    function onMenuClick(event, kind) {
        if (event.target.closest('.picker-retry')) {
            refresh({force: true});
            return;
        }
        const option = event.target.closest('.picker-option');
        if (option) choose(kind, option.dataset.value);
    }

    function onMenuKey(event, kind) {
        const menu = picker.els[kind].menu;
        const options = [...menu.querySelectorAll('.picker-option')];
        const filter = menu.querySelector('.picker-filter');
        const index = options.indexOf(document.activeElement);
        const focusAt = position => focusOn(options[Math.max(0, Math.min(options.length - 1, position))]);
        switch (event.key) {
            case 'ArrowDown':
                event.preventDefault();
                focusAt(index + 1);
                break;
            case 'ArrowUp':
                event.preventDefault();
                if (index <= 0 && filter) focusOn(filter);
                else focusAt(index - 1);
                break;
            case 'Home':
                if (document.activeElement === filter) break;
                event.preventDefault();
                focusAt(0);
                break;
            case 'End':
                if (document.activeElement === filter) break;
                event.preventDefault();
                focusAt(options.length - 1);
                break;
            case 'Enter':
                // In the filter box, Enter takes the first match.
                if (document.activeElement === filter && options[0]) {
                    event.preventDefault();
                    choose(kind, options[0].dataset.value);
                }
                break;
            case 'Tab':
                closeMenu(false);
                break;
            default:
                // Typing while a row has the focus goes on in the filter box.
                if (filter && document.activeElement !== filter && !event.ctrlKey && !event.metaKey && !event.altKey
                    && (event.key === 'Backspace' || (event.key.length === 1 && event.key !== ' '))) {
                    focusOn(filter);
                    filter.setSelectionRange(filter.value.length, filter.value.length);
                }
        }
    }

    function choose(kind, value) {
        if (kind === 'model') {
            // Picking the server default again goes back to following it.
            picker.model = value === picker.catalog.default_model ? null : value;
            writeStore(STORE_MODEL, picker.model);
        } else {
            picker.effort = value === picker.catalog.default_reasoning_effort ? null : value;
            writeStore(STORE_EFFORT, picker.effort);
        }
        closeMenu();
        render();
    }

    // ── Loading the list ───────────────────────────────────────────────

    // Drop a remembered pick the server no longer offers. A list that could
    // not be loaded (the server then names only what it is configured with)
    // says nothing about that: the picks are kept for the next list that loads.
    function reconcile() {
        if (picker.catalog.error) return;
        const dropped = [];
        if (picker.model && !modelInfo(picker.model)) {
            dropped.push(picker.model);
            picker.model = null;
            writeStore(STORE_MODEL, null);
        }
        // An effort stays remembered while any model still offers it.
        if (picker.effort && !models().some(model => effortsFor(model.id).includes(picker.effort))) {
            picker.effort = null;
            writeStore(STORE_EFFORT, null);
        }
        if (dropped.length && typeof window.showNotification === 'function') {
            window.showNotification(`${dropped[0]} is no longer offered. Using ${picker.catalog.default_model}.`, 'info');
        }
    }

    async function refresh({force = false} = {}) {
        if (picker.loading) return;
        if (picker.timer) {
            clearTimeout(picker.timer);
            picker.timer = null;
        }
        picker.loading = true;
        if (picker.open) renderMenu(picker.open);
        let retry = false;
        try {
            const response = await fetch(`/api/models${force ? '?refresh=1' : ''}`, {cache: 'no-store'});
            if (!response.ok) {
                // 500 and 503 mean the agent is still starting. Anything else
                // (an older server without this route, say) will not change.
                retry = response.status === 500 || response.status === 503;
            } else {
                const data = await response.json();
                if (data && Array.isArray(data.models) && data.models.length) {
                    picker.catalog = data;
                    picker.attempt = 0;
                    reconcile();
                }
            }
        } catch (_) {
            retry = true;
        }
        picker.loading = false;
        if (retry && picker.attempt < RETRY_DELAYS.length) {
            picker.timer = setTimeout(() => refresh({force}), RETRY_DELAYS[picker.attempt]);
            picker.attempt += 1;
        }
        render();
    }

    // ── For app.js ─────────────────────────────────────────────────────

    // Fields to add to a task request. Empty when following the defaults.
    function payload() {
        const fields = {};
        if (!picker.catalog) return fields;
        if (picker.model && modelInfo(picker.model)) fields.model = picker.model;
        if (pickedEffort() && supportsEffort(currentModel())) fields.reasoning_effort = pickedEffort();
        return fields;
    }

    // What to show under a finished reply: the model, and the effort when the
    // model takes one.
    function describe(modelId, effortId) {
        const model = String(modelId || '');
        if (!model) return null;
        const info = modelInfo(model);
        // "disabled" means no effort was sent, so there is none to name.
        const named = effortId && effortId !== 'disabled' && (!info || info.reasoning !== 'unsupported');
        return {model, effort: named ? effortLabel(effortId) : ''};
    }

    window.ModelPicker = {refresh, payload, describe, current: currentModel};

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mount);
    else mount();
})();
