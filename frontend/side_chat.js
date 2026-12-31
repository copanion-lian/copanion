// The side chat: questions about the conversation on screen, asked beside it.
//
// The server answers each one from the conversation as it is at that moment,
// without tools, also while a task runs. Nothing said here reaches the main
// conversation unless the user adds it there as a quote.
//
// Every conversation has one side chat, saved in the browser with it. A
// question that failed or was stopped goes back into the box. The panel takes
// the place of the side panel and Activity: one of them is open.
(() => {
    'use strict';

    const KEPT = 40;               // messages sent along with a question
    const byId = id => document.getElementById(id);
    const asking = new Map();      // session id -> {question, controller}

    let quotes = null;
    let open = false;
    let drawn = '';                // the messages on screen

    const session = () => state.sessionId;
    const input = () => byId('sideChatInput');
    const load = id => state.conversationHistory.find(c => c.sessionId === id)?.sideChat || [];

    function save(id, messages) {
        const history = readConversationHistory();
        const conversation = history.find(c => c.sessionId === id);
        if (!conversation) return;
        conversation.sideChat = messages;
        state.conversationHistory = history;
        writeConversationHistory(history, conversation.id);
    }

    const entry = ({role, content}) => role === 'user'
        ? `<div class="message user"><div class="message-content">${window.Quote.html(content)}</div></div>`
        : `<div class="message side-answer" data-raw-content="${escapeHtml(content)}">
            <div class="message-content">${formatContent(content)}</div>
            <div class="message-meta">${COPY_BUTTON_HTML}
                <button type="button" class="msg-copy-btn side-chat-add" title="Quote this answer in the main message box">Add to main chat</button></div></div>`;

    function render() {
        const panel = byId('sideChatPanel');
        const button = byId('toggleSideChatBtn');
        panel.hidden = !open;
        button.title = open ? 'Hide side chat' : 'Show side chat';
        button.setAttribute('aria-pressed', String(open));
        if (!open) return;
        const thread = byId('sideChatThread');
        const messages = load(session());
        drawn = JSON.stringify(messages);
        const waiting = asking.get(session());
        thread.innerHTML = messages.map(entry).join('');
        if (waiting) {
            thread.innerHTML += entry({role: 'user', content: waiting.question})
                + '<div class="streaming-indicator" role="status"><span class="streaming-dots" aria-hidden="true"><span></span><span></span><span></span><span></span></span><span>Thinking…</span></div>';
        } else if (!messages.length) {
            thread.innerHTML = '<p class="side-chat-empty">Ask about this conversation without adding to it. A running task is not interrupted. Answers come from what is in the conversation: files and commands are for the main chat.</p>';
        }
        byId('clearSideChatBtn').hidden = !messages.length || !!waiting;
        const send = byId('sideChatSend');
        send.dataset.state = waiting ? 'stop' : 'send';
        send.title = waiting ? 'Stop' : 'Send';
        send.setAttribute('aria-label', send.title);
        thread.scrollTop = thread.scrollHeight;
    }

    function fit() {
        const box = input();
        box.style.height = '';
        if (box.value) box.style.height = `${Math.min(box.scrollHeight, 160)}px`;
    }

    async function ask() {
        const typed = input().value.trim();
        const sessionId = session();
        const question = quotes.compose(typed);
        if (!question || asking.has(sessionId)) return;
        if (!state.messages.length) {
            return showNotification('Send a message in the main chat first', 'info');
        }
        const held = quotes.list();
        const controller = new AbortController();
        asking.set(sessionId, {question, controller});
        input().value = '';
        quotes.clear();
        fit();
        render();
        try {
            const response = await fetch(`/sessions/${encodeURIComponent(sessionId)}/side-chat`, {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({question, earlier: load(sessionId).slice(-KEPT), ...modelSelection()}),
                signal: controller.signal,
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `error ${response.status}`);
            save(sessionId, [...load(sessionId), {role: 'user', content: question}, {role: 'assistant', content: data.answer}]);
        } catch (error) {
            if (error.name !== 'AbortError') showNotification(`The side chat got no answer: ${error.message}`, 'error');
            if (session() === sessionId && !input().value) {
                input().value = typed;
                quotes.set(held);
                fit();
            }
        }
        asking.delete(sessionId);
        if (session() === sessionId) render();
    }

    function setOpen(value) {
        open = value;
        if (open) {
            if (state.stepsPanelVisible) setRightPanelVisible(false);
            window.Activity?.giveWay();
        }
        render();
        if (open) input().focus();
    }

    // Open with a passage of the conversation to ask about.
    function askAbout(passage) {
        setOpen(true);
        quotes.add(passage);
    }

    // Another conversation is on screen, or this one was saved by another tab.
    let shown = null;
    function refresh() {
        if (!quotes) return;
        if (shown !== session()) {
            shown = session();
            quotes.clear();
            input().value = '';
            fit();
        } else if (drawn === JSON.stringify(load(shown))) return;
        render();
    }

    function attach() {
        quotes = window.Quote.tray(byId('sideChatQuotes'));
        shown = session();
        byId('toggleSideChatBtn').addEventListener('click', () => setOpen(!open));
        byId('closeSideChatBtn').addEventListener('click', () => setOpen(false));
        byId('clearSideChatBtn').addEventListener('click', () => { save(session(), []); render(); });
        byId('sideChatSend').addEventListener('click', () => {
            const waiting = asking.get(session());
            if (waiting) waiting.controller.abort();
            else ask();
        });
        byId('sideChatThread').addEventListener('click', event => {
            const add = event.target.closest('.side-chat-add');
            if (!add) return;
            const answer = add.closest('.message');
            const range = document.createRange();
            range.selectNodeContents(answer.querySelector('.message-content'));
            quoteInMain(window.Quote.passage(byId('sideChatThread'), range, answer.dataset.rawContent));
        });
        input().addEventListener('input', fit);
        input().addEventListener('keydown', event => {
            if (event.key !== 'Enter' || event.shiftKey || event.altKey || event.isComposing || event.keyCode === 229) return;
            event.preventDefault();
            ask();
        });
        document.addEventListener('keydown', event => {
            if ((event.metaKey || event.ctrlKey) && event.key === ';') {
                event.preventDefault();
                setOpen(!open);
            }
        });
        window.Quote.offer(byId('sideChatThread'), [
            {label: 'Quote', comment: true, run: passage => { quotes.add(passage); input().focus(); }},
            {label: 'Add to main chat', run: quoteInMain},
        ]);
        render();
    }

    window.SideChat = {attach, askAbout, refresh, giveWay: () => { if (open) setOpen(false); }};
})();
