// Editing a message that was already sent.
//
// Edit turns the bubble into a text box. Sending it takes the conversation back
// to before that message: the server drops it and what followed from the
// context and starts a task with the new text. The thread is cut when the
// server says the task has started, not before, so a request that is refused or
// lost changes nothing. Every page that shows the conversation gets that event
// and cuts its thread in the same place.
//
// The server names each message when its task starts, and a message is found by
// that name. Those sent before messages had names are found by their text, and
// by their order when the same text was sent more than once.
(() => {
    'use strict';

    const ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 20h4L19 9a2.1 2.1 0 0 0-3-3L5 17z"/><path d="M14 8l3 3"/></svg>';
    const GONE = 'This message is no longer in Copanion\u2019s context, so the conversation cannot go back to it.';

    let open = null;    // {element, message, turnId, box, sending}

    const threadUsers = () => state.messages.filter(message => message?.role === 'user');
    const bubbles = () => [...messagesContainer.querySelectorAll(':scope > .message.user')];

    // What the server calls a message, among the ones it can go back to.
    function turnOf(message, turns) {
        const users = threadUsers();
        if (message.turnId) return turns.find(turn => turn.id === message.turnId);
        const named = new Set(users.map(user => user.turnId));
        const alike = users.filter(user => !user.turnId && !user.steer && !user.steeringId
            && !user.answersQuestion && user.content === message.content);
        const found = turns.filter(turn => !named.has(turn.id) && turn.text === message.content);
        // With one missing on either side there is no telling which is which.
        return found.length === alike.length ? found[alike.indexOf(message)] : undefined;
    }

    // An Edit button under a message that started a task.
    function offer(element) {
        const meta = element.querySelector(':scope > .message-meta');
        if (!meta || meta.querySelector('.msg-edit-btn')) return;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'msg-copy-btn msg-edit-btn';
        button.title = 'Edit and send again from here';
        button.innerHTML = `${ICON}<span>Edit</span>`;
        button.addEventListener('click', () => start(element));
        meta.prepend(button);
    }

    async function start(element) {
        if (state.isStreaming || state.waitingForHumanInput) {
            showNotification('Stop the running task before editing a message', 'info');
            return;
        }
        const message = threadUsers()[bubbles().indexOf(element)];
        const sessionId = state.sessionId;
        if (!message) return;
        let turn = null;
        try {
            const response = await fetch(`/sessions/${encodeURIComponent(sessionId)}/turns`);
            if (!response.ok) throw new Error(response.status);
            const {turns} = await response.json();
            turn = turnOf(message, turns);
        } catch (_) {
            showNotification('Could not reach Copanion. Try again once it is connected.', 'error');
            return;
        }
        if (!element.isConnected || state.isStreaming) return;
        if (!turn) {
            showNotification(GONE, 'info');
            return;
        }
        close();
        const box = document.createElement('form');
        box.className = 'message-editor';
        box.innerHTML = `
            <div></div>
            <textarea rows="1" aria-label="Edit message"></textarea>
            <div class="message-editor-bar">
                <span>Later messages are removed. Files stay as they are.</span>
                <button type="button" data-action="cancel">Cancel</button>
                <button type="submit">Send</button>
            </div>`;
        const input = box.querySelector('textarea');
        const sent = window.Quote.split(message.content);
        box.querySelector('div').innerHTML = window.Quote.blocks(sent.quotes);
        input.value = sent.text;
        const fit = () => {
            input.style.height = 'auto';
            input.style.height = `${input.scrollHeight}px`;
        };
        input.addEventListener('input', fit);
        // What was said about a quote can be changed too.
        box.querySelectorAll('.quote-comment').forEach(comment => { comment.contentEditable = 'plaintext-only'; });
        box.addEventListener('keydown', event => {
            if (event.isComposing || event.keyCode === 229) return;
            if (event.key === 'Escape') {
                event.stopPropagation();
                close();
            } else if (event.key === 'Enter' && !event.shiftKey && event.target.tagName !== 'BUTTON') {
                event.preventDefault();
                box.requestSubmit();
            }
        });
        box.querySelector('[data-action="cancel"]').addEventListener('click', close);
        box.addEventListener('submit', event => {
            event.preventDefault();
            send();
        });
        element.classList.add('editing');
        element.prepend(box);
        open = {element, message, turnId: turn.id, box, quotes: sent.quotes, sending: false};
        fit();
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
    }

    function close() {
        if (!open) return;
        open.element.classList.remove('editing');
        open.box.remove();
        open = null;
    }

    function setSending(sending) {
        if (!open) return;
        open.sending = sending;
        open.box.querySelectorAll('textarea, button').forEach(control => { control.disabled = sending; });
    }

    function send() {
        const typed = open?.box.querySelector('textarea').value.trim();
        if (!open || open.sending) return;
        const comments = [...open.box.querySelectorAll('.quote-comment')];
        const text = window.Quote.join(typed, open.quotes.map(quote =>
            ({...quote, comment: quote.comment && comments.shift().innerText.trim()})));
        if (!text) return;
        if (state.isStreaming) {
            showNotification('Stop the running task before editing a message', 'info');
            return;
        }
        if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
            showNotification('Reconnect before sending the edited message', 'error');
            return;
        }
        setSending(true);
        state.ws.send(JSON.stringify({
            task: text, session_id: state.sessionId, rewind_to: open.turnId,
            message_at: open.message.timestamp, ...modelSelection(),
        }));
    }

    // The server went back to a message: cut the thread there.
    function cut({id, text, sent_at, message_at}) {
        const own = open?.sending ? open.message : null;
        close();
        const users = threadUsers();
        const away = user => Math.abs(Date.parse(user.timestamp) / 1000 - sent_at);
        const message = (users.includes(own) && own)
            || users.find(user => id && user.turnId === id)
            || users.find(user => user.timestamp === message_at && user.content === text)
            || users.filter(user => !user.turnId && user.content === text)
                .sort((a, b) => away(a) - away(b))[0];
        if (!message) return;
        const element = bubbles()[users.indexOf(message)];
        while (element?.nextSibling) element.nextSibling.remove();
        element?.remove();
        state.messages.splice(state.messages.indexOf(message));
    }

    // The request was refused or its answer will not come: the text stays.
    function release(reason) {
        if (reason) showNotification(reason, 'error');
        setSending(false);
    }

    window.MessageEdit = {offer, cut, release};
})();
