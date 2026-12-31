// Quoting a passage of the conversation in the next message.
//
// Selecting text in the thread offers to quote it, with a comment if the user
// has one. The passage is marked where it stands, with a number, and goes out as
// text at the end of the message:
//
//     the user's own words
//
//     Quote 1:
//     > the passage
//     Comment: what the user says about it
//
// The message stays plain text, so the model can be asked about "quote 1" and
// saving, editing and other pages need nothing new. A number does not change
// while the message is being written, because the text may already mention it.
(() => {
    'use strict';

    const CLOSE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg>';
    const BUBBLE = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round" aria-hidden="true"><path d="M6 3h12a3 3 0 0 1 3 3v9a3 3 0 0 1-3 3h-3l-3 3-3-3H6a3 3 0 0 1-3-3V6a3 3 0 0 1 3-3z"/></svg>';
    const QUOTE = String.raw`Quote (\d+):\n((?:>.*(?:\n|$))+)(?:Comment: (.+(?:\n.+)*)(?:\n|$))?`;
    const ONE = new RegExp(QUOTE, 'g');
    const TAIL = new RegExp(String.raw`(?:^|\n\n)(${QUOTE}(?:\n${QUOTE})*)$`);

    // Empty when the user has said nothing: neither a text nor a comment.
    function join(text, quotes) {
        if (!text && !quotes.some(quote => quote.comment)) return '';
        const parts = quotes.map(({n, text: passage, comment}) => [
            `Quote ${n}:`, ...passage.split('\n').map(line => `> ${line}`.trimEnd()),
            ...(comment ? [`Comment: ${comment.replace(/\n\s*\n/g, '\n')}`] : []),
        ].join('\n'));
        return [text, ...parts].filter(Boolean).join('\n\n');
    }

    function split(content) {
        const found = TAIL.exec(content || '');
        if (!found) return {text: content || '', quotes: []};
        return {
            text: content.slice(0, found.index),
            quotes: [...found[1].matchAll(ONE)].map(([, n, lines, comment]) => ({
                n: Number(n), text: lines.trimEnd().split('\n').map(line => line.replace(/^> ?/, '')).join('\n'), comment,
            })),
        };
    }

    const blocks = quotes => quotes.map(quote =>
        `<div class="sent-quote"><span class="quote-number">Quote ${quote.n}</span>${escapeHtml(quote.text)}</div>${
            quote.comment ? `<div class="quote-comment">${escapeHtml(quote.comment)}</div>` : ''}`).join('');

    // A sent message: its quotes and the comments on them, then the user's words.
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
    // it from the same words earlier on. The range may go on after it, as three
    // clicks select up to the start of whatever comes next.
    function passage(area, range, text) {
        const before = document.createRange();
        before.selectNodeContents(area);
        before.setEnd(range.startContainer, range.startOffset);
        const [all, wanted] = [range.toString(), text].map(strip);
        return {area, range, text, letters: all.startsWith(wanted) ? wanted : all, from: strip(before.toString()).length};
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

    function mark(quote, edit) {
        if (quote.badge?.isConnected) return;
        unmark(quote);
        quote.range = locate(quote);
        if (!quote.range) return;
        const label = `Edit quote ${quote.n}`;
        quote.badge = Object.assign(document.createElement('button'), {
            type: 'button', className: 'quote-mark', title: quote.comment || label, ariaLabel: label,
            onclick: event => {
                event.preventDefault();     // it may stand in a link
                event.stopPropagation();
                edit();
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

    // The quotes waiting to go out with one message box, each a card in `box`.
    // `changed` is called when they change.
    function tray(box, changed = () => {}) {
        let quotes = [];
        box.classList.add('quote-cards');
        const remove = quote => set(quotes.filter(other => other !== quote));
        const repair = () => quotes.forEach(quote => mark(quote, () => write(quote, comment => {
            if (comment === null) return remove(quote);
            quote.comment = comment;
            unmark(quote);
            set(quotes);
        })));
        const card = quote => {
            const element = Object.assign(document.createElement('div'), {className: 'quote-card'});
            element.innerHTML = `<button type="button" title="Show the quoted text">${BUBBLE}<i>${quote.n}</i>
                    <b>${escapeHtml(quote.comment || `Quote ${quote.n}`)}</b><q><span>${escapeHtml(quote.text)}</span></q></button>
                <button type="button" title="Remove" aria-label="Remove quote ${quote.n}">${CLOSE}</button>`;
            element.firstChild.onclick = () => quote.badge?.scrollIntoView({block: 'center', behavior: 'smooth'});
            element.lastChild.onclick = () => remove(quote);
            return element;
        };
        const set = list => {
            quotes.filter(quote => !list.includes(quote)).forEach(unmark);
            quotes = list;
            repair();
            box.replaceChildren(...quotes.map(card));
            box.classList.toggle('commented', Boolean(join('', quotes)));
            changed();
        };
        const own = {
            set, repair,
            // Numbers are shared by the boxes: marks of both can be in one thread.
            add: passage => set([...quotes, {...passage, n: Math.max(0, ...trays.flatMap(one => one.list().map(quote => quote.n))) + 1}]),
            clear: () => set([]),
            list: () => quotes,
            // The whole message: what was typed and the quotes. Empty if there is nothing to say.
            compose: text => join(text, quotes),
        };
        trays.push(own);
        return own;
    }

    // ── the menu beside a selection, and the comment box it turns into ──
    const areas = [];      // {element, actions: [{label, comment, run(passage)}]}
    const menu = Object.assign(document.createElement('div'), {className: 'quote-menu', popover: 'manual'});
    menu.innerHTML = `<div></div>
        <form hidden>
            <textarea rows="1" placeholder="Add an optional comment…" aria-label="Comment on the quote"></textarea>
            <button type="button">Remove</button>
            <button class="action-btn" data-state="send" title="Add" aria-label="Add">${document.querySelector('#actionBtn .icon-send').outerHTML}</button>
        </form>`;
    const [buttons, form] = menu.children;
    const [field, drop] = form.children;
    let current = null;    // the passage the menu is for
    let done = null;       // takes the comment, or null to remove the quote
    let held = null;       // marked while a comment is written: the selection is gone then
    const finish = comment => {
        hide();
        done(comment);
    };
    // Pressing a button must not let go of the selection first.
    menu.addEventListener('mousedown', event => { if (event.target !== field) event.preventDefault(); });
    drop.addEventListener('click', () => finish(null));
    form.addEventListener('submit', event => {
        event.preventDefault();
        finish(field.value.trim());
    });
    field.addEventListener('keydown', event => {
        if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return;
        event.preventDefault();
        form.requestSubmit();
    });
    field.addEventListener('input', place);
    // A click elsewhere closes the box, unless a new comment would be lost.
    field.addEventListener('blur', event => {
        if (form.hidden || form.contains(event.relatedTarget) || !document.hasFocus()) return;
        if (current.n || !field.value.trim()) hide();
        else setTimeout(() => field.focus());
    });
    document.body.append(menu);

    // Offer `actions` for text selected inside `element`. With `comment` the user
    // may write one first, and the passage comes with it.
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
        if (held) highlight.delete(held);
        held = null;
        form.hidden = true;
        if (menu.matches(':popover-open')) menu.hidePopover();
    }

    function open(passage, writing) {
        hide();
        current = passage;
        buttons.hidden = writing;
        form.hidden = !writing;
        menu.showPopover();
        place();
    }

    function write(passage, then) {
        done = then;
        field.value = passage.comment || '';
        drop.hidden = !passage.n;
        open(passage, true);
        if (!passage.n) highlight?.add(held = locate(passage) || passage.range);
        field.focus();
    }

    // Above the first line, or below the last one where there is no room.
    function place() {
        const lines = [...current.range.getClientRects()].filter(rect => rect.width);
        if (!lines.length) return;      // drawn again meanwhile: stay
        const box = current.area.getBoundingClientRect();
        const above = lines[0].top - menu.offsetHeight - 6;
        const top = above >= box.top ? above : lines.at(-1).bottom + 6;
        menu.style.top = `${Math.max(box.top + 6, Math.min(top, box.bottom - menu.offsetHeight - 6))}px`;
        menu.style.left = `${Math.max(8, Math.min(lines[0].left, innerWidth - menu.offsetWidth - 8))}px`;
    }

    function show() {
        if (!form.hidden) return;
        const selection = getSelection();
        const text = selection.isCollapsed ? '' : selection.toString().replace(/\r/g, '').trim();
        if (!text || document.activeElement?.closest('textarea, input')) return hide();
        const range = selection.getRangeAt(0).cloneRange();
        const area = areas.find(({element}) => element.contains(range.startContainer));
        if (!area || ![...range.getClientRects()].some(rect => rect.width)) return hide();
        if (!area.element.contains(range.endContainer)) {
            range.setEnd(area.element, area.element.childNodes.length);
            if (!strip(range.toString()).startsWith(strip(text))) return hide();
        }
        const chosen = passage(area.element, range, text);
        buttons.replaceChildren(...area.actions.map(({label, comment, run}) => Object.assign(document.createElement('button'), {
            type: 'button', textContent: label,
            onclick: () => {
                hide();
                getSelection().removeAllRanges();
                if (comment) write(chosen, comment => run({...chosen, comment}));
                else run(chosen);
            },
        })));
        open(chosen, false);
    }

    // Once the selection is finished, not while it is being dragged.
    document.addEventListener('pointerup', event => {
        if (!menu.contains(event.target)) setTimeout(show);
    });
    document.addEventListener('keyup', event => { if (event.shiftKey || event.key === 'Shift') show(); });
    document.addEventListener('selectionchange', () => { if (getSelection().isCollapsed && form.hidden) hide(); });
    document.addEventListener('keydown', event => { if (event.key === 'Escape') hide(); });
    const moved = () => { if (form.hidden) hide(); else place(); };
    document.addEventListener('scroll', moved, true);
    window.addEventListener('resize', moved);

    window.Quote = {split, join, html, blocks, tray, offer, passage};
})();
