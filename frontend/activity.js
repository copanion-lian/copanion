// The Activity panel: what Copanion is doing, apart from the files it makes
// (those are in the side panel).
//
// From top to bottom: the plan of the run, the background tasks, the files
// that were made and the pages that were read. A part with nothing in it is
// left out.
//
// Background tasks are commands left running (a server, a training run) and
// the subagents sent off. Each can be opened to see what it was asked and what
// it says, and stopped by itself. What still runs from other conversations is
// listed too, because it uses the machine. The rest is read from the thread.
//
// The server holds the list of tasks; this file asks for it when something
// happened that may have changed it, and every few seconds while one runs.
//
// It takes the place of the side panel: only one of the two is open.
(function () {
    'use strict';

    const STORE_OPEN = 'copanion.activityOpen';
    const OPEN_EVERY = 2000;      // ms, with the panel in view and something running
    const CLOSED_EVERY = 8000;    // ms, for the number on the button
    const IDLE_EVERY = 30000;     // ms, nothing known to run
    // Events after which the list may be different.
    const EVENTS = new Set(['subscribed', 'subagent_progress', 'final_result', 'aborted', 'error']);
    const TOOLS = /background|^spawn_subagent$|^analyze_artifact$/;

    const STATUS = {running: 'Running', completed: 'Finished', failed: 'Failed', stopped: 'Stopped', ended: 'Ended'};
    const icon = body => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;
    const KIND = {
        command: {label: 'Command', icon: icon('<path d="m5 8 4 4-4 4M12 16h7"/>')},
        subagent: {label: 'Subagent', icon: icon('<circle cx="6" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M6 8.5V13a5 5 0 0 0 5 5h4.5"/>')},
    };
    const STOP = '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="2"/></svg>';

    let hooks = {};
    let tasks = [];
    let elsewhere = [];
    let ahead = 0;               // the server's clock minus this one, in seconds
    let failed = false;
    let session = null;          // the conversation `tasks` belongs to
    let asked = 0;
    let timer = 0;
    let soon = 0;
    let expanded = null;         // id of the task whose details are open
    let detail = null;           // what the server said about it
    const stopping = new Set();
    let plan = null;             // {goal, steps} of the last run in this conversation
    let open = false;            // whether the user wants the panel
    const LIST_LIMIT = 5;        // files and pages before "Show all"
    const unfolded = new Set();  // the lists shown whole
    let threadTimer = 0;

    const byId = id => document.getElementById(id);
    const esc = text => String(text == null ? '' : text)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#039;');
    const running = () => tasks.filter(task => task.status === 'running').length + elsewhere.length;
    const inView = () => open && !document.hidden;
    const find = id => tasks.find(task => task.id === id) || elsewhere.find(task => task.id === id);

    function duration(task) {
        const end = task.ended_at || Date.now() / 1000 + ahead;
        const s = Math.max(0, Math.floor(end - task.started_at));
        if (s < 60) return `${s}s`;
        if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
        if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m`;
        return `${Math.floor(s / 86400)}d ${Math.floor(s % 86400 / 3600)}h`;
    }

    // ── asking the server ────────────────────────────────────────────
    async function refresh() {
        const ticket = ++asked;
        const wanted = String(hooks.sessionId() || '');
        if (wanted !== session) {
            session = wanted;
            tasks = [];
            plan = null;
            expanded = detail = null;
            unfolded.clear();
            render();
        }
        try {
            const response = await fetch('/background-tasks?session_id=' + encodeURIComponent(wanted));
            if (!response.ok) throw new Error(String(response.status));
            const data = await response.json();
            if (ticket !== asked) return;
            tasks = data.tasks || [];
            elsewhere = data.elsewhere || [];
            ahead = data.now ? data.now - Date.now() / 1000 : 0;
            failed = false;
        } catch (_) {
            if (ticket !== asked) return;
            failed = true;
        }
        for (const id of stopping) {
            const task = find(id);
            if (!task || task.status !== 'running') stopping.delete(id);
        }
        if (expanded) await loadDetail(expanded);
        render();
        schedule();
    }

    function schedule() {
        clearTimeout(timer);
        const wait = running() ? (inView() ? OPEN_EVERY : CLOSED_EVERY) : IDLE_EVERY;
        timer = setTimeout(() => { document.hidden ? schedule() : refresh(); }, wait);
    }

    // Several events can report one change.
    function refreshSoon() {
        if (soon) return;
        soon = setTimeout(() => { soon = 0; refresh(); }, 250);
    }

    function onEvent(event) {
        const type = event && event.type;
        if (EVENTS.has(type)
            || ((type === 'tool_start' || type === 'tool_result' || type === 'tool_error') && TOOLS.test(event.tool_name || ''))) {
            refreshSoon();
        }
    }

    async function loadDetail(id) {
        try {
            const response = await fetch('/background-tasks/' + encodeURIComponent(id));
            if (!response.ok) throw new Error(String(response.status));
            const data = await response.json();
            if (expanded === id) detail = data;
        } catch (_) {
            if (expanded === id && (!detail || detail.id !== id)) detail = {id, missing: true};
        }
    }

    async function toggleDetail(id) {
        expanded = expanded === id ? null : id;
        detail = null;
        render();
        if (!expanded) return;
        await loadDetail(id);
        render();
    }

    async function stop(id) {
        if (stopping.has(id)) return;
        stopping.add(id);
        render();
        try {
            const response = await fetch(`/background-tasks/${encodeURIComponent(id)}/stop`, {method: 'POST'});
            if (!response.ok && response.status !== 404) throw new Error(String(response.status));
        } catch (_) {
            hooks.notify('Could not stop this task. Try again.', 'error');
        }
        stopping.delete(id);
        await refresh();
    }

    // ── drawing ──────────────────────────────────────────────────────
    // A subagent reports "running <tool name>".
    function activity(text) {
        const tool = /^running (\w+)$/.exec(text);
        if (!tool) return text;
        return tool[1] === 'execute_command' ? 'running a command' : `using ${tool[1].replace(/_/g, ' ')}`;
    }

    // The running times change every second. They are filled in afterwards, so
    // that the rows need not be drawn again for them.
    const time = task => `<span class="task-time" data-of="${esc(task.id)}"></span>`;
    function fillTimes() {
        for (const node of byId('activityList').querySelectorAll('.task-time')) {
            const task = find(node.dataset.of);
            const now = task ? duration(task) : '';
            if (node.textContent !== now) node.textContent = now;
        }
    }

    function meta(task) {
        const parts = [];
        if (task.status === 'running') {
            parts.push(stopping.has(task.id) ? 'Stopping…' : time(task));
            if (task.total) parts.push(`${esc(task.done || 0)} of ${esc(task.total)}`);
            if (task.kind === 'subagent' && task.detail) parts.push(esc(activity(task.detail)));
            if (task.keeps_running) parts.push('keeps running after the reply');
        } else {
            parts.push(`${STATUS[task.status] || STATUS.ended} after ${time(task)}`);
            if (task.status === 'failed' && task.exit_code !== null) parts.push(`exit code ${esc(task.exit_code)}`);
        }
        return parts.join(', ');
    }

    const MARKS = {todo: '○', doing: '●', done: '✓', skipped: '–'};
    function planBlock() {
        const steps = plan && Array.isArray(plan.steps) ? plan.steps : [];
        if (!steps.length) return '';
        const done = steps.filter(step => step.status === 'done' || step.status === 'skipped').length;
        return `<h3>Progress <span class="activity-count">${done} of ${steps.length}</span></h3><div class="activity-plan">`
            + steps.map(step => {
                const status = MARKS[step.status] ? step.status : 'todo';
                return `<div class="plan-step plan-${status}"><span class="plan-icon">${MARKS[status]}</span>`
                    + `<span class="plan-desc">${esc(step.description)}</span></div>`;
            }).join('') + '</div>';
    }

    // ── what the thread says ─────────────────────────────────────────
    const FILE = icon('<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/><path d="M14 3v5h5"/>');
    const PAGE = icon('<circle cx="12" cy="12" r="8.5"/><path d="M3.5 12h17M12 3.5c2.6 2.7 2.6 14.3 0 17M12 3.5c-2.6 2.7-2.6 14.3 0 17"/>');
    const nameOf = path => String(path).replace(/\/+$/, '').split('/').pop();

    // Files of one request, in the order to list them: what the page found
    // to be new or changed, else what the file tool wrote.
    function filesOf(run) {
        if (run.files.length) return run.files.map(path => ({path, listed: true}));
        const written = new Map();
        for (const entry of run.entries) {
            if (entry.t !== 'tool' || entry.status !== 'ok') continue;
            const input = entry.input || {};
            const path = String(input.path || input.file_path || '');
            if (!path) continue;
            if (entry.name === 'write_file' || entry.name === 'delete_file') written.delete(path);
            if (entry.name === 'write_file') written.set(path, {path, listed: false});
        }
        return [...written.values()].reverse();
    }

    function pagesOf(run) {
        const pages = [];
        for (const entry of run.entries) {
            if (entry.t !== 'tool' || entry.status !== 'ok') continue;
            if (entry.name !== 'navigate' && entry.name !== 'fetch_pdf') continue;
            try {
                const url = new URL(String((entry.input || {}).url || ''));
                if (url.protocol === 'https:' || url.protocol === 'http:') pages.push(url);
            } catch (_) { /* a file, not a page */ }
        }
        return pages.reverse();
    }

    // Newest first; one that comes up again counts as new.
    function newestOnce(runs, of, same) {
        const kept = [];
        const items = [...runs].reverse().flatMap(of);
        for (const item of items) if (!kept.some(other => same(item, other))) kept.push(item);
        return kept;
    }

    // The page lists files from the workspace, the file tool may name them in full.
    const sameFile = (a, b) => a.path === b.path
        || (a.listed !== b.listed && (a.path.endsWith('/' + b.path) || b.path.endsWith('/' + a.path)));

    function fold(name, heading, rows) {
        if (!rows.length) return '';
        const all = unfolded.has(name) || rows.length <= LIST_LIMIT + 1;
        return `<h3>${heading} <span class="activity-count">${rows.length}</span></h3><ul>`
            + (all ? rows : rows.slice(0, LIST_LIMIT)).join('') + '</ul>'
            + (all ? '' : `<button type="button" class="activity-more" data-unfold="${name}">Show all ${rows.length}</button>`);
    }

    // What a row stands for. Not its title: the tooltip takes that away while
    // the row has the focus.
    const rowKey = row => row.dataset.file || row.getAttribute('href') || '';

    function threadBlocks() {
        const runs = hooks.thread();
        const files = newestOnce(runs, filesOf, sameFile);
        const pages = newestOnce(runs, pagesOf, (a, b) => a.href === b.href);
        const line = (icon, title, meta, attrs, tag = 'button type="button"') => `<li><${tag} class="activity-row" ${attrs}>`
            + `<span class="task-icon">${icon}</span>`
            + `<span class="task-text"><span class="task-title">${title}</span>`
            + (meta ? `<span class="task-meta">${meta}</span>` : '')
            + `</span></${tag.split(' ')[0]}></li>`;
        return {
            files: fold('files', 'Files', files.map(file => line(FILE, esc(nameOf(file.path)), '',
                `data-file="${esc(file.path)}" data-listed="${file.listed}" title="${esc(file.path)}"`))),
            pages: fold('pages', 'Pages read', pages.map(url => line(PAGE, esc(url.hostname.replace(/^www\./, '')),
                url.pathname.length > 1 ? esc(url.pathname) : '',
                `href="${esc(url.href)}" target="_blank" rel="noopener noreferrer" title="${esc(url.href)}"`, 'a'))),
        };
    }

    // The thread is redrawn in many places; whatever did it shows up here.
    function threadChanged() {
        if (!open || threadTimer) return;
        threadTimer = setTimeout(() => { threadTimer = 0; render(); }, 300);
    }

    function row(task, other) {
        const kind = KIND[task.kind] || KIND.command;
        const isOpen = expanded === task.id;
        const title = other ? hooks.conversationTitle(task.session_id) : '';
        return `<li class="task" data-task="${esc(task.id)}" data-status="${esc(task.status)}">`
            + `<div class="task-row">`
            + `<button type="button" class="task-open" aria-expanded="${isOpen}">`
            + `<span class="task-icon" title="${kind.label}">${kind.icon}</span>`
            + `<span class="task-text"><span class="task-title is-${esc(task.kind)}">${esc(task.title)}</span>`
            + `<span class="task-meta">${meta(task)}</span>`
            + (title ? `<span class="task-meta">In “${esc(title)}”</span>` : '')
            + `</span></button>`
            + (task.status === 'running'
                ? `<button type="button" class="task-stop" title="Stop" aria-label="Stop ${esc(task.title)}"${stopping.has(task.id) ? ' disabled' : ''}>${STOP}</button>`
                : '')
            + `</div>${isOpen ? details(task) : ''}</li>`;
    }

    function details(task) {
        if (!detail || detail.id !== task.id) return '<div class="task-detail"><p>Loading…</p></div>';
        if (detail.missing) return '<div class="task-detail"><p>There is nothing more to show for this task.</p></div>';
        const agent = task.kind === 'subagent';
        const none = agent
            ? (task.status === 'running' ? 'The answer shows here when it is done.' : 'It gave no answer.')
            : (task.status === 'running' ? 'No output yet.' : 'It printed nothing.');
        return `<div class="task-detail">`
            + `<h4>${agent ? 'Instructions' : 'Command'}</h4><pre class="task-input">${esc(detail.input)}</pre>`
            + `<h4>${agent ? 'Answer' : 'Output'}</h4>`
            + (detail.output ? `<pre class="task-output" tabindex="0">${esc(detail.output)}</pre>` : `<p>${none}</p>`)
            + `</div>`;
    }

    function render() {
        const count = running();
        const button = byId('toggleActivityBtn');
        const visible = open;
        if (button) {
            const badge = button.querySelector('.header-count');
            badge.textContent = count || '';
            badge.hidden = !count;
            const name = (visible ? 'Hide activity' : 'Show activity') + (count ? ` (${count} running)` : '');
            if (button.dataset.name !== name) button.title = button.dataset.name = name;
            button.setAttribute('aria-pressed', String(visible));
            button.setAttribute('aria-label', count ? `Activity, ${count} running` : 'Activity');
        }
        const panel = byId('activityPanel');
        if (!panel) return;
        panel.hidden = !visible;
        if (!visible) return;
        const list = byId('activityList');
        const now = tasks.filter(task => task.status === 'running');
        const ended = tasks.filter(task => task.status !== 'running');
        const group = (heading, items, other) => items.length
            ? `<h3>${heading}</h3><ul>${items.map(task => row(task, other)).join('')}</ul>` : '';
        const thread = threadBlocks();
        let html = planBlock() + group('Background tasks', now, false)
            + group('Running from other conversations', elsewhere, true) + group('Ended tasks', ended, false)
            + thread.files + thread.pages;
        if (failed) html = '<p class="activity-empty">Could not load the background tasks. Trying again shortly.</p>' + html;
        else if (!html) html = '<p class="activity-empty">Nothing yet. Once Copanion starts working, this shows its plan, its background tasks, the files it makes and the pages it reads.</p>';
        if (list.dataset.html === html) { fillTimes(); return; }
        // Nor text being selected to copy: that waits until it is let go.
        const selection = getSelection();
        if (selection && !selection.isCollapsed && list.contains(selection.anchorNode)) return;
        // Replacing the rows must not lose the reader's place, or the focus.
        const top = list.scrollTop;
        const output = list.querySelector('.task-output');
        const atEnd = !output || output.scrollTop + output.clientHeight >= output.scrollHeight - 4;
        const outputTop = output ? output.scrollTop : 0;
        const focused = list.contains(document.activeElement) ? document.activeElement : null;
        const focusTask = focused && focused.closest('.task') ? focused.closest('.task').dataset.task : '';
        const focusRow = focused && focused.matches('.activity-row') ? rowKey(focused) : '';
        const focusClass = focused ? focused.classList[0] : '';
        list.innerHTML = html;
        list.dataset.html = html;
        fillTimes();
        list.scrollTop = top;
        const next = list.querySelector('.task-output');
        if (next) next.scrollTop = atEnd ? next.scrollHeight : outputTop;
        if (focusTask && focusClass) {
            const holder = [...list.querySelectorAll('.task')].find(node => node.dataset.task === focusTask);
            const target = holder && (holder.querySelector('.' + focusClass) || holder.querySelector('.task-open'));
            if (target) target.focus({preventScroll: true});
        } else if (focusRow) {
            [...list.querySelectorAll('.activity-row')].find(node => rowKey(node) === focusRow)
                ?.focus({preventScroll: true});
        }
    }

    // ── showing and hiding ───────────────────────────────────────────
    function setOpen(value) {
        open = value;
        try { localStorage.setItem(STORE_OPEN, value ? 'yes' : 'no'); } catch (_) { /* lasts for this page */ }
        if (open) hooks.hidePanel();
        render();
        if (open) refresh();
        else schedule();
    }

    // The side panel was asked for: it takes this one's place.
    function giveWay() {
        if (open) setOpen(false);
    }

    function setPlan(next) {
        plan = next;
        render();
    }

    // given: {sessionId(), hidePanel(), openFile(path, listed),
    //         conversationTitle(sessionId), notify(text, type), threadEl,
    //         thread(): [{entries, files}], oldest first}
    function attach(given) {
        hooks = given;
        // In a small window it covers the chat: not something to start with.
        try { open = innerWidth > 1012 && localStorage.getItem(STORE_OPEN) === 'yes'; } catch (_) { /* stays closed */ }
        byId('toggleActivityBtn')?.addEventListener('click', () => setOpen(!open));
        byId('closeActivityBtn')?.addEventListener('click', () => setOpen(false));
        byId('activityList')?.addEventListener('click', event => {
            const target = event.target instanceof Element ? event.target : null;
            const more = target && target.closest('[data-unfold]');
            if (more) { unfolded.add(more.dataset.unfold); render(); return; }
            const file = target && target.closest('[data-file]');
            if (file) { hooks.openFile(file.dataset.file, file.dataset.listed === 'true'); return; }
            const task = target && target.closest('.task');
            if (!task) return;
            // Pressing a button lets go of a selection, which would hold the list still.
            if (event.target.closest('.task-row')) getSelection()?.removeAllRanges();
            if (event.target.closest('.task-stop')) stop(task.dataset.task);
            else if (event.target.closest('.task-open')) toggleDetail(task.dataset.task);
        });
        document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
        new MutationObserver(threadChanged).observe(hooks.threadEl, {childList: true, subtree: true});
        if (open) hooks.hidePanel();
        setInterval(() => { if (inView()) fillTimes(); }, 1000);
        render();
        refresh();
    }

    window.Activity = {attach, onEvent, refresh, threadChanged, giveWay, setPlan, isOpen: () => open};
})();
