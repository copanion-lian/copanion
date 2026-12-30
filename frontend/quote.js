// Quoting a passage of the conversation in the next message.
//
// Selecting text in the thread offers to quote it. The passage is marked where
// it stands, with a number, and goes out as text at the end of the message:
//
//     the user's own words
//
//     Quote 1:
//     > the passage
//
// The message stays plain text, so the model can be asked about "quote 1" and
// saving, editing and other pages need nothing new. A number does not change
// while the message is being written, because the text may already mention it.
(() => {
    'use strict';

    const CLOSE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg>';
    const TAIL = /(?:^|\n\n)(Quote \d+:\n(?:>.*(?:\n|$))+(?:\nQuote \d+:\n(?:>.*(?:\n|$))+)*)$/;
    const ONE = /Quote (\d+):\n((?:>.*(?:\n|$))+)/g;

    function join(text, quotes) {
        const parts = quotes.map(quote =>
            `Quote ${quote.n}:\n${quote.text.split('\n').map(line => `> ${line}`.trimEnd()).join('\n')}`);
        return [text, ...parts].filter(Boolean).join('\n\n');
    }

    function split(content) {
        const found = TAIL.exec(content || '');
        if (!found) return {text: content || '', quotes: []};
        return {
            text: content.slice(0, found.index),
            quotes: [...found[1].matchAll(ONE)].map(([, n, lines]) => ({
                n: Number(n), text: lines.trimEnd().split('\n').map(line => line.replace(/^> ?/, '')).join('\n'),
            })),
        };
    }

    const blocks = quotes => quotes.map(quote =>
        `<div class="sent-quote"><span class="quote-number">Quote ${quote.n}</span>${escapeHtml(quote.text)}</div>`).join('');

    // A sent message: its quotes, then the user's words.
    function html(content) {
        const {text, quotes} = split(content);
        return blocks(quotes) + escapeHtml(text);
    }

    // ── marks in the thread ──────────────────────────────────────────
    const trays = [];
    const highlight = window.Highlight && CSS.highlights ? new Highlight() : null;
    if (highlight) CSS.highlights.set('quote', highlight);

    // The characters of `root` and where each one is. Spaces and Markdown signs
    // are left out: a message may be drawn again with or without them.
    function letters(root, within = null) {
        const found = {text: '', at: []};
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
            if (within && !within.intersectsNode(node)) continue;
            const from = within?.startContainer === node ? within.startOffset : 0;
            const to = within?.endContainer === node ? within.endOffset : node.length;
            for (let i = from; i < to; i++) {
                if (/[\s*`]/.test(node.data[i])) continue;
                found.text += node.data[i];
                found.at.push([node, i]);
            }
        }
        return found;
    }

    function rangeOf(at, from, length) {
        if (from < 0 || !length) return null;
        const range = document.createRange();
        range.setStart(...at[from]);
        range.setEnd(at[from + length - 1][0], at[from + length - 1][1] + 1);
        return range;
    }

    function mark(quote, remove) {
        if (quote.badge?.isConnected) return;
        unmark(quote);
        let range = quote.range;
        if (!range?.startContainer.isConnected || range.collapsed) {
            // The message was drawn again: find the passage in it.
            const {text, at} = letters(quote.area);
            range = rangeOf(at, text.indexOf(quote.letters), quote.letters.length);
        }
        if (!range) return;
        quote.range = range;
        quote.badge = document.createElement('button');
        quote.badge.type = 'button';
        quote.badge.className = 'quote-mark';
        quote.badge.dataset.n = quote.n;   // drawn by the style sheet: it is not text of the message
        quote.badge.title = `Remove quote ${quote.n}`;
        quote.badge.setAttribute('aria-label', quote.badge.title);
        quote.badge.addEventListener('click', event => {
            event.preventDefault();
            event.stopPropagation();
            remove();
        });
        const end = range.cloneRange();
        end.collapse(false);
        end.insertNode(quote.badge);
        highlight?.add(range);
    }

    function unmark(quote) {
        if (quote.range) highlight?.delete(quote.range);
        const parent = quote.badge?.parentNode;
        quote.badge?.remove();
        parent?.normalize();
        quote.badge = null;
    }

    // The quotes waiting to go out with one message box. `pill` names them
    // there: the passages may be out of sight.
    function tray(pill) {
        let quotes = [];
        let next = 0;
        pill.classList.add('quote-pill');
        pill.innerHTML = `<button type="button" title="Show the quoted text"></button>
            <button type="button" title="Remove all quotes" aria-label="Remove all quotes">${CLOSE}</button>`;
        const [names, clear] = pill.children;
        names.addEventListener('click', () => {
            const marks = quotes.map(quote => quote.badge).filter(badge => badge?.isConnected);
            marks[next++ % marks.length]?.scrollIntoView({block: 'center', behavior: 'smooth'});
        });
        clear.addEventListener('click', () => set([]));
        const repair = () => quotes.forEach(quote => mark(quote, () => set(quotes.filter(other => other !== quote))));
        const set = list => {
            quotes.filter(quote => !list.includes(quote)).forEach(unmark);
            quotes = list;
            repair();
            pill.hidden = !quotes.length;
            names.textContent = `${quotes.length > 1 ? 'Quotes' : 'Quote'} ${quotes.map(quote => quote.n).join(', ')}`;
        };
        set([]);
        const own = {
            set, repair,
            // Numbers are shared by the boxes: marks of both can be in one thread.
            add: passage => set([...quotes, {...passage, n: Math.max(0, ...trays.flatMap(one => one.list().map(quote => quote.n))) + 1}]),
            clear: () => set([]),
            list: () => quotes,
            // The whole message: what was typed and the quotes.
            compose: text => join(text, quotes),
        };
        trays.push(own);
        return own;
    }

    // What is quoted: `text`, standing at `range` inside `area`.
    function passage(area, range, text) {
        const {text: found, at} = letters(area, range);
        return {area, text, letters: found, range: rangeOf(at, 0, at.length)};
    }

    // ── the menu beside a selection ──────────────────────────────────
    const areas = [];      // {element, actions: [{label, run(passage)}]}
    let menu = null;

    // Offer `actions` for text selected inside `element`.
    function offer(element, actions) {
        areas.push({element, actions});
        // Marks go when a message is drawn again: put them back.
        let timer = 0;
        new MutationObserver(() => {
            clearTimeout(timer);
            timer = setTimeout(() => trays.forEach(one => one.repair()), 60);
        }).observe(element, {childList: true, subtree: true});
    }

    function hide() {
        if (menu?.matches(':popover-open')) menu.hidePopover();
    }

    function show() {
        const selection = getSelection();
        const text = selection.isCollapsed ? '' : selection.toString().replace(/\r/g, '').trim();
        if (!text || document.activeElement?.closest('textarea, input')) return hide();
        const range = selection.getRangeAt(0).cloneRange();
        // Three clicks select up to the start of whatever comes next.
        const area = areas.find(({element}) => element.contains(range.startContainer)
            && (element.contains(range.endContainer) || !range.endOffset));
        if (!area) return hide();
        const chosen = passage(area.element, range, text);
        if (!menu) {
            menu = document.createElement('div');
            menu.className = 'quote-menu';
            menu.popover = 'manual';
            // Pressing a button must not let go of the selection first.
            menu.addEventListener('pointerdown', event => event.preventDefault());
            menu.addEventListener('mousedown', event => event.preventDefault());
            document.body.append(menu);
        }
        menu.replaceChildren(...area.actions.map(({label, run}) => {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = label;
            button.addEventListener('click', () => {
                hide();
                getSelection().removeAllRanges();
                run(chosen);
            });
            return button;
        }));
        menu.showPopover();
        const lines = [...range.getClientRects()].filter(rect => rect.width);
        const first = lines[0] || range.getBoundingClientRect();
        const last = lines.at(-1) || first;
        const box = area.element.getBoundingClientRect();
        const above = first.top - menu.offsetHeight - 6;
        const top = above >= box.top ? above : Math.min(last.bottom + 6, box.bottom - menu.offsetHeight - 6);
        menu.style.top = `${top}px`;
        menu.style.left = `${Math.max(8, Math.min(first.left, innerWidth - menu.offsetWidth - 8))}px`;
    }

    // Once the selection is finished, not while it is being dragged.
    document.addEventListener('pointerup', event => {
        if (!menu?.contains(event.target)) setTimeout(show);
    });
    document.addEventListener('keyup', event => { if (event.shiftKey || event.key === 'Shift') show(); });
    document.addEventListener('selectionchange', () => { if (getSelection().isCollapsed) hide(); });
    document.addEventListener('keydown', event => { if (event.key === 'Escape') hide(); });
    document.addEventListener('scroll', hide, true);
    window.addEventListener('resize', hide);

    window.Quote = {split, join, html, blocks, tray, offer, passage};
})();
