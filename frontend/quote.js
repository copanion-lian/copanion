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

    // Spaces and Markdown signs do not count when a passage is looked for: a
    // message may be drawn again with or without them.
    const strip = text => text.replace(/[\s*`]/g, '');

    // What is quoted: `text`, standing at `range` inside `area`. `from` tells
    // it from the same words earlier on.
    function passage(area, range, text) {
        const before = document.createRange();
        before.selectNodeContents(area);
        before.setEnd(range.startContainer, range.startOffset);
        return {area, text, letters: strip(range.toString()), from: strip(before.toString()).length};
    }

    function locate({area, letters, from}) {
        const text = strip(area.textContent);
        const start = text.startsWith(letters, from) ? from : text.indexOf(letters);
        if (start < 0) return null;
        const range = document.createRange();
        const walker = document.createTreeWalker(area, NodeFilter.SHOW_TEXT);
        for (let seen = 0, node = walker.nextNode(); node; node = walker.nextNode()) {
            for (let i = 0; i < node.length; i++) {
                if (!strip(node.data[i])) continue;
                if (seen++ === start) range.setStart(node, i);
                if (seen === start + letters.length) {
                    range.setEnd(node, i + 1);
                    return range;
                }
            }
        }
        return null;
    }

    function mark(quote, remove) {
        if (quote.badge?.isConnected) return;
        unmark(quote);
        quote.range = locate(quote);
        if (!quote.range) return;
        const label = `Remove quote ${quote.n}`;
        quote.badge = Object.assign(document.createElement('button'), {
            type: 'button', className: 'quote-mark', title: label, ariaLabel: label,
            onclick: event => {
                event.preventDefault();     // it may stand in a link
                event.stopPropagation();
                remove();
            },
        });
        quote.badge.dataset.n = quote.n;   // drawn by the style sheet: it is not text of the message
        const end = quote.range.cloneRange();
        end.collapse(false);
        end.insertNode(quote.badge);
        highlight?.add(quote.range);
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

    // ── the menu beside a selection ──────────────────────────────────
    const areas = [];      // {element, actions: [{label, run(passage)}]}
    const menu = Object.assign(document.createElement('div'), {className: 'quote-menu', popover: 'manual'});
    // Pressing a button must not let go of the selection first.
    menu.addEventListener('mousedown', event => event.preventDefault());
    document.body.append(menu);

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
        if (menu.matches(':popover-open')) menu.hidePopover();
    }

    function show() {
        const selection = getSelection();
        const text = selection.isCollapsed ? '' : selection.toString().replace(/\r/g, '').trim();
        if (!text || document.activeElement?.closest('textarea, input')) return hide();
        const range = selection.getRangeAt(0).cloneRange();
        // Three clicks select up to the start of whatever comes next.
        const area = areas.find(({element}) => element.contains(range.startContainer)
            && (element.contains(range.endContainer) || !range.endOffset));
        const lines = [...range.getClientRects()].filter(rect => rect.width);
        if (!area || !lines.length) return hide();
        if (!area.element.contains(range.endContainer)) range.setEnd(area.element, area.element.childNodes.length);
        const chosen = passage(area.element, range, text);
        menu.replaceChildren(...area.actions.map(({label, run}) => Object.assign(document.createElement('button'), {
            type: 'button', textContent: label,
            onclick: () => {
                hide();
                getSelection().removeAllRanges();
                run(chosen);
            },
        })));
        menu.showPopover();
        // Above the first line, or below the last one where there is no room.
        const box = area.element.getBoundingClientRect();
        const above = lines[0].top - menu.offsetHeight - 6;
        const top = above >= box.top ? above : Math.min(lines.at(-1).bottom + 6, box.bottom - menu.offsetHeight - 6);
        menu.style.top = `${top}px`;
        menu.style.left = `${Math.max(8, Math.min(lines[0].left, innerWidth - menu.offsetWidth - 8))}px`;
    }

    // Once the selection is finished, not while it is being dragged.
    document.addEventListener('pointerup', event => {
        if (!menu.contains(event.target)) setTimeout(show);
    });
    document.addEventListener('keyup', event => { if (event.shiftKey || event.key === 'Shift') show(); });
    document.addEventListener('selectionchange', () => { if (getSelection().isCollapsed) hide(); });
    document.addEventListener('keydown', event => { if (event.key === 'Escape') hide(); });
    document.addEventListener('scroll', hide, true);
    window.addEventListener('resize', hide);

    window.Quote = {split, join, html, blocks, tray, offer, passage};
})();
