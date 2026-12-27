// The work log of one agent turn.
//
// The notes the model writes between tool calls stay in the conversation as
// ordinary paragraphs. The tool calls between two notes fold into one summary
// line ("Ran 2 commands, read a file") that opens to the individual calls.
// While the turn runs the log is open; when the answer arrives it folds into
// "Worked for 1m 12s" above the answer.
(function () {
    'use strict';

    // Kept in memory for the open page.
    const KEEP = {note: 12000, field: 24000, output: 6000, stdout: 8000};
    // Kept in the saved conversation (browser storage is small).
    const STORE = {note: 4000, field: 600, output: 600, stdout: 400, entries: 300};

    const CHEVRON = '<svg class="tl-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3.5 10.5 8 6 12.5"/></svg>';
    const LOG_CHEVRON = CHEVRON.replace('tl-chevron', 'turn-log-chevron');

    // ── small helpers ────────────────────────────────────────────────
    function esc(text) {
        return String(text == null ? '' : text)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#039;');
    }
    function clip(text, max) {
        const value = String(text == null ? '' : text);
        if (value.length <= max) return value;
        return value.slice(0, max) + `\n… ${value.length - max} more characters`;
    }
    function tail(text, max) {
        const value = String(text == null ? '' : text);
        return value.length <= max ? value : '… ' + value.slice(value.length - max);
    }
    function oneLine(text, max) {
        const value = String(text == null ? '' : text).replace(/\s+/g, ' ').trim();
        const limit = max || 160;
        return value.length > limit ? value.slice(0, limit - 1) + '…' : value;
    }
    // Some skills have the model write JSON between two calls, as input for
    // its own next step. That is not something to read in the conversation, so
    // it is listed with the calls. Not a real tool; no tool has this name.
    const HANDOFF = '(handoff)';
    const JSON_START = /(^|\n)[ \t]*(?:```[\w-]*[ \t]*\n\s*)?(?=\{\s*"[^"\n]+"\s*:|\[\s*[{["])/g;
    const INLINE_JSON_MAX = 160;

    // Where the JSON that starts at `from` ends: the end of the text when it
    // is cut off, as in a saved note.
    function jsonEnd(text, from) {
        let depth = 0;
        let quoted = false;
        for (let i = from; i < text.length; i++) {
            const char = text[i];
            if (quoted) {
                if (char === '\\') i += 1;
                else if (char === '"') quoted = false;
            } else if (char === '"') quoted = true;
            else if (char === '{' || char === '[') depth += 1;
            else if (char === '}' || char === ']') { depth -= 1; if (!depth) return i + 1; }
        }
        return text.length;
    }

    // A note in parts, in order: {text} to read and {data} to fold away.
    // A short JSON example stays with the words around it.
    function noteParts(text) {
        const parts = [];
        let done = 0;
        const addText = value => { if (value.trim()) parts.push({text: value.trim()}); };
        JSON_START.lastIndex = 0;
        for (let match; (match = JSON_START.exec(text));) {
            const from = match.index + match[0].length;
            let end = jsonEnd(text, from);
            const data = text.slice(from, end);
            if (match[0].includes('```')) {
                const fence = /^\s*```/.exec(text.slice(end));
                if (fence) end += fence[0].length;
            }
            JSON_START.lastIndex = Math.max(end, from + 1);
            const alone = !(text.slice(0, match.index) + text.slice(end)).trim();
            if (data.length <= INLINE_JSON_MAX && !alone) continue;
            addText(text.slice(done, match.index));
            parts.push({data});
            done = end;
        }
        addText(text.slice(done));
        return parts;
    }
    function capitalize(text) {
        return text ? text.charAt(0).toUpperCase() + text.slice(1) : text;
    }
    function asObject(input) {
        if (input && typeof input === 'object' && !Array.isArray(input)) return input;
        if (typeof input === 'string' && input.trim()) {
            try {
                const parsed = JSON.parse(input);
                if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) return parsed;
            } catch (_) { /* not JSON */ }
            return {value: input};
        }
        return {};
    }
    function first(obj, keys) {
        for (const key of keys) {
            const value = obj[key];
            if (value !== undefined && value !== null && value !== '') {
                return typeof value === 'string' ? value : JSON.stringify(value);
            }
        }
        return '';
    }
    // The conversation's workspace folder, as absolute paths (more than one
    // when the system knows it under two names). Paths inside it are shown
    // relative to it, the way a terminal prompt would.
    let roots = [];
    // Long absolute paths hide the part that matters; keep the last two parts.
    function shortPath(path) {
        const value = String(path || '');
        for (const root of roots) {
            if (value === root || value === root + '/') return root.split('/').pop() + '/';
            if (value.startsWith(root + '/')) return value.slice(root.length + 1);
        }
        const parts = value.split('/').filter(Boolean);
        if (value.length <= 44 || parts.length <= 2) return value;
        return '…/' + parts.slice(-2).join('/');
    }
    // Agents start most commands with "cd <folder> &&". In a one-line label
    // that prefix pushes the command itself out of view; the full text stays
    // in the detail.
    const CD_PREFIX = /^cd\s+(?:"[^"]+"|'[^']+'|[^\s;&|]+)\s*&&\s*(?=\S)/;
    function shortCommand(text) {
        return String(text || '').replace(CD_PREFIX, '');
    }
    // Copy an input object with long strings cut, so one big write_file call
    // cannot fill the page's memory or the saved conversation.
    function compactInput(input, max) {
        const out = {};
        for (const [key, value] of Object.entries(input || {})) {
            if (typeof value === 'string') out[key] = clip(value, max);
            else if (value && typeof value === 'object') {
                let text = '';
                try { text = JSON.stringify(value); } catch (_) { text = String(value); }
                out[key] = text.length > max ? clip(text, max) : value;
            } else out[key] = value;
        }
        return out;
    }
    function formatDuration(ms) {
        const total = Math.max(0, Math.round((Number(ms) || 0) / 1000));
        const h = Math.floor(total / 3600);
        const m = Math.floor((total % 3600) / 60);
        const s = total % 60;
        if (h > 0) return `${h}h ${m}m`;
        if (m > 0) return `${m}m ${s}s`;
        return `${s}s`;
    }

    // ── what each tool call looks like in the log ────────────────────
    const path = i => first(i, ['path', 'file_path', 'filename', 'file', 'directory', 'dir']);
    const command = i => shortCommand(first(i, ['command', 'cmd', 'script', 'script_name', 'script_path']));
    const query = i => first(i, ['query', 'q', 'question', 'keywords', 'pattern', 'name']);
    const selector = i => first(i, ['selector', 'text', 'element', 'ref', 'label', 'field']);
    const job = i => first(i, ['job_id', 'id', 'name']);
    const none = () => '';

    // name: [category, past verb, present verb, target]
    const TOOLS = {
        execute_command: ['command', 'Ran', 'Running', command],
        start_background_command: ['command', 'Started', 'Starting', command],
        run_skill_script: ['command', 'Ran script', 'Running script', command],
        check_background_command: ['background', 'Checked job', 'Checking job', job],
        wait_for_background_command: ['background', 'Waited for job', 'Waiting for job', job],
        stop_background_command: ['background', 'Stopped job', 'Stopping job', job],
        reattach_background_job: ['background', 'Reattached to job', 'Reattaching to job', job],
        list_background_jobs: ['background', 'Listed background jobs', 'Listing background jobs', none],
        read_file: ['read', 'Read', 'Reading', i => {
            const file = shortPath(path(i));
            const from = first(i, ['start_line']);
            const to = first(i, ['end_line']);
            return file && from ? `${file}:${from}${to ? '-' + to : ''}` : file;
        }],
        fetch_pdf: ['read', 'Read PDF', 'Reading PDF', i => first(i, ['url', 'path', 'file_path'])],
        get_skill_reference: ['read', 'Read skill reference', 'Reading skill reference', i => first(i, ['reference', 'reference_name', 'name', 'skill_name', 'path'])],
        read_progress_artifact: ['read', 'Read', 'Reading', i => shortPath(path(i))],
        list_directory: ['explore', 'Listed', 'Listing', i => shortPath(path(i)) || '.'],
        find_file: ['explore', 'Looked for', 'Looking for', query],
        write_file: ['write', 'Wrote', 'Writing', i => shortPath(path(i))],
        delete_file: ['delete', 'Deleted', 'Deleting', i => shortPath(path(i))],
        web_search: ['search', 'Searched the web for', 'Searching the web for', query],
        academic_search: ['search', 'Searched papers for', 'Searching papers for', query],
        experience_search: ['search', 'Searched past work for', 'Searching past work for', query],
        navigate: ['browse', 'Opened', 'Opening', i => first(i, ['url'])],
        click: ['browse', 'Clicked', 'Clicking', selector],
        fill: ['browse', 'Filled in', 'Filling in', selector],
        get_text: ['browse', 'Read text from the page', 'Reading the page', none],
        get_page_markdown: ['browse', 'Read the page', 'Reading the page', none],
        screenshot: ['browse', 'Took a screenshot', 'Taking a screenshot', none],
        scroll: ['browse', 'Scrolled', 'Scrolling', i => first(i, ['direction'])],
        hover: ['browse', 'Hovered over', 'Hovering over', selector],
        press_key: ['browse', 'Pressed', 'Pressing', i => first(i, ['key'])],
        go_back: ['browse', 'Went back', 'Going back', none],
        go_forward: ['browse', 'Went forward', 'Going forward', none],
        manage_tabs: ['browse', 'Managed tabs', 'Managing tabs', i => first(i, ['action'])],
        select_option: ['browse', 'Selected an option in', 'Selecting an option in', selector],
        set_checkbox: ['browse', 'Set a checkbox', 'Setting a checkbox', selector],
        wait_for_element: ['browse', 'Waited for', 'Waiting for', selector],
        list_interactive_elements: ['browse', 'Listed page elements', 'Listing page elements', none],
        request_human_login: ['ask', 'Asked you to sign in', 'Asking you to sign in', i => first(i, ['url', 'site'])],
        deep_think: ['think', 'Thought it through', 'Thinking it through', none],
        plan_task: ['plan', 'Made a plan', 'Making a plan', none],
        mark_stages_completed: ['plan', 'Marked plan steps done', 'Updating the plan', none],
        skip_stages: ['plan', 'Skipped plan steps', 'Updating the plan', none],
        unskip_stages: ['plan', 'Restored plan steps', 'Updating the plan', none],
        update_workflow_steps: ['plan', 'Updated the plan', 'Updating the plan', none],
        spawn_subagent: ['delegate', 'Delegated', 'Delegating', i => first(i, ['label', 'name', 'task', 'prompt'])],
        integrate_subagent_reports: ['delegate', 'Collected subagent reports', 'Collecting subagent reports', none],
        text2image: ['image', 'Generated an image', 'Generating an image', none],
        image2text: ['image', 'Looked at an image', 'Looking at an image', i => shortPath(first(i, ['image_path', 'path', 'url', 'image']))],
        activate_skill: ['skill', 'Loaded skill', 'Loading skill', i => first(i, ['skill_name', 'name'])],
        deactivate_skill: ['skill', 'Unloaded skill', 'Unloading skill', i => first(i, ['skill_name', 'name'])],
        list_skills: ['skill', 'Listed skills', 'Listing skills', none],
        ask_human: ['ask', 'Asked you a question', 'Asking you a question', none],
        response_to_human: ['message', 'Sent you an update', 'Sending you an update', none],
        publish_progress_card: ['message', 'Published a progress report', 'Publishing a progress report', none],
        report_progress: ['message', 'Reported progress', 'Reporting progress', none],
        [HANDOFF]: ['handoff', 'Prepared', 'Preparing', () => 'data for the next step'],
        render_html_widget: ['message', 'Showed a form', 'Showing a form', i => first(i, ['title'])],
        remember_about_user: ['memory', 'Saved a note about you', 'Saving a note', none],
        save_user_preference: ['memory', 'Saved a preference', 'Saving a preference', i => first(i, ['key', 'name'])],
        get_user_preference: ['memory', 'Checked your preferences', 'Checking your preferences', i => first(i, ['key', 'name'])],
        delete_user_preference: ['memory', 'Removed a preference', 'Removing a preference', i => first(i, ['key', 'name'])],
        update_soul: ['memory', 'Updated its notes', 'Updating its notes', none],
        set_current_workspace: ['workspace', 'Set the workspace to', 'Setting the workspace', i => shortPath(path(i))],
        lookup_workspaces: ['workspace', 'Looked up workspaces', 'Looking up workspaces', none],
        list_workspaces: ['workspace', 'Listed workspaces', 'Listing workspaces', none],
        grant_write_access: ['workspace', 'Asked for write access to', 'Asking for write access', i => shortPath(path(i))],
        open_canvas: ['workspace', 'Opened the workspace', 'Opening the workspace', none],
        register_artifact: ['artifact', 'Registered an artifact', 'Registering an artifact', i => shortPath(first(i, ['path', 'name']))],
        list_artifacts: ['artifact', 'Listed artifacts', 'Listing artifacts', none],
        analyze_artifact: ['artifact', 'Analyzed an artifact', 'Analyzing an artifact', i => shortPath(first(i, ['path', 'name']))],
        validate_artifacts: ['artifact', 'Validated artifacts', 'Validating artifacts', none],
    };

    // category: [one, many(n), while running]. Counted categories count
    // distinct targets, so three reads of one file are "read a file".
    const CATEGORIES = {
        command: ['ran a command', n => `ran ${n} commands`, 'running a command'],
        background: ['checked a background job', n => `checked background jobs ${n} times`, 'waiting on a background job'],
        read: ['read a file', n => `read ${n} files`, 'reading a file'],
        explore: ['looked through the files', () => 'looked through the files', 'looking through the files'],
        write: ['wrote a file', n => `wrote ${n} files`, 'writing a file'],
        delete: ['deleted a file', n => `deleted ${n} files`, 'deleting a file'],
        search: ['ran a search', n => `ran ${n} searches`, 'searching'],
        browse: ['used the browser', n => `took ${n} browser actions`, 'using the browser'],
        think: ['thought it through', () => 'thought it through', 'thinking it through'],
        plan: ['updated the plan', () => 'updated the plan', 'updating the plan'],
        delegate: ['delegated a task', n => `delegated ${n} tasks`, 'delegating work'],
        image: ['worked with an image', n => `worked with ${n} images`, 'working with an image'],
        skill: ['loaded a skill', n => `used ${n} skills`, 'loading a skill'],
        message: ['sent an update', n => `sent ${n} updates`, 'sending an update'],
        ask: ['asked you a question', n => `asked you ${n} questions`, 'asking you a question'],
        memory: ['updated its memory', () => 'updated its memory', 'updating its memory'],
        workspace: ['set up the workspace', () => 'set up the workspace', 'setting up the workspace'],
        artifact: ['checked the artifacts', () => 'checked the artifacts', 'checking the artifacts'],
        handoff: ['prepared data for the next step', () => 'prepared data for the next step', 'preparing data for the next step'],
        other: ['used a tool', n => `used ${n} tools`, 'using a tool'],
    };
    const DISTINCT_TARGETS = new Set(['read', 'write', 'delete']);
    // Calls whose target is a file worth opening from the log.
    const OPENABLE = new Set(['read_file', 'write_file']);

    function describe(name, input) {
        const spec = TOOLS[name];
        const args = asObject(input);
        if (!spec) {
            return {category: 'other', verb: 'Used', doing: 'Using', target: String(name || 'tool'), full: String(name || 'tool')};
        }
        let verb = spec[1];
        let doing = spec[2];
        if (name === 'write_file' && args.append) { verb = 'Added to'; doing = 'Adding to'; }
        let target = '';
        try { target = spec[3](args) || ''; } catch (_) { target = ''; }
        return {category: spec[0], verb, doing, target: oneLine(target, 160), full: String(target)};
    }

    // Text for the status line while a tool runs: "Running python report.py".
    function statusFor(name, input) {
        const info = describe(name, input);
        return info.target ? `${info.doing} ${oneLine(info.target, 72)}` : info.doing;
    }

    function summarize(entries) {
        const order = [];
        const done = new Map();
        let failed = 0;
        let running = null;
        for (const entry of entries) {
            const info = describe(entry.name, entry.input);
            if (entry.status === 'running') { running = info; continue; }
            if (entry.status === 'error') failed += 1;
            if (!done.has(info.category)) { done.set(info.category, []); order.push(info.category); }
            done.get(info.category).push(info.target || entry.id || String(done.get(info.category).length));
        }
        const parts = order.map(category => {
            const targets = done.get(category);
            const count = DISTINCT_TARGETS.has(category) ? new Set(targets).size : targets.length;
            const phrases = CATEGORIES[category] || CATEGORIES.other;
            return count === 1 ? phrases[0] : phrases[1](count);
        });
        if (running) parts.push((CATEGORIES[running.category] || CATEGORIES.other)[2]);
        const shown = parts.length > 3 ? parts.slice(0, 3).concat(`${parts.length - 3} more`) : parts;
        let html = esc(capitalize(shown.join(', ')));
        if (failed) html += `, <span class="tl-failed">${failed} failed</span>`;
        return html;
    }

    // ── rows and groups ──────────────────────────────────────────────
    const rowEntry = new WeakMap();   // row element → its entry
    const groupTurn = new WeakMap();  // group element → {entries}

    function stateLabel(entry) {
        if (entry.status === 'running') return 'running';
        if (entry.status === 'error') return 'failed';
        if (entry.status === 'stopped') return 'stopped';
        return '';
    }

    function buildRow(entry) {
        const info = describe(entry.name, entry.input);
        const row = document.createElement('div');
        row.className = 'tl-row';
        row.dataset.status = entry.status;
        row.dataset.open = 'false';
        row.innerHTML =
            `<button type="button" class="tl-row-head" aria-expanded="false">`
            + `<span class="tl-row-verb">${esc(info.verb)}</span>`
            + `<span class="tl-row-target" title="${esc(info.full)}">${esc(info.target)}</span>`
            + `<span class="tl-row-state">${stateLabel(entry)}</span>`
            + `</button><div class="tl-row-detail"></div>`;
        rowEntry.set(row, entry);
        return row;
    }

    function renderDetail(row) {
        const entry = rowEntry.get(row);
        const detail = row.querySelector('.tl-row-detail');
        if (!entry || !detail) return;
        const info = describe(entry.name, entry.input);
        const args = entry.input || {};
        let html = '';
        // A file that was read or written can be opened in the side panel
        // (preview.js handles the click).
        const file = OPENABLE.has(entry.name) && entry.status !== 'error' ? path(args) : '';
        if (file && window.Preview) {
            html += `<button type="button" class="tl-open-file" data-tool-path="${esc(file)}" title="${esc(file)}">Open ${esc(shortPath(file))}</button>`;
        }
        if (info.category === 'command' && first(args, ['command', 'cmd'])) {
            html += `<div class="tl-io-label">Command</div><pre class="tl-io">${esc(first(args, ['command', 'cmd']))}</pre>`;
        } else if (entry.name === 'write_file' && typeof args.content === 'string') {
            html += `<div class="tl-io-label">${esc(path(args) || 'Content')}</div><pre class="tl-io">${esc(args.content)}</pre>`;
        } else if (Object.keys(args).length) {
            let text = '';
            try { text = JSON.stringify(args, null, 2); } catch (_) { text = String(args); }
            html += `<div class="tl-io-label">Input</div><pre class="tl-io">${esc(text)}</pre>`;
        }
        const output = entry.output || entry.stdout;
        if (output) {
            const failed = entry.status === 'error';
            html += `<div class="tl-io-label">${failed ? 'Error' : 'Output'}</div>`
                + `<pre class="tl-io"${failed ? ' data-tone="error"' : ''}>${esc(output)}</pre>`;
        } else if (entry.status === 'running') {
            html += `<div class="tl-io-label">Output</div><pre class="tl-io">Still running…</pre>`;
        }
        detail.innerHTML = html || '<div class="tl-io-label">No details recorded</div>';
        const pre = detail.querySelector('pre.tl-io:last-of-type');
        if (pre && entry.status === 'running') pre.scrollTop = pre.scrollHeight;
    }

    function refreshRow(row) {
        const entry = rowEntry.get(row);
        if (!entry) return;
        const info = describe(entry.name, entry.input);
        row.dataset.status = entry.status;
        const verbEl = row.querySelector('.tl-row-verb');
        if (verbEl) verbEl.textContent = info.verb;
        const targetEl = row.querySelector('.tl-row-target');
        if (targetEl) { targetEl.textContent = info.target; targetEl.title = info.full; }
        const stateEl = row.querySelector('.tl-row-state');
        if (stateEl) stateEl.textContent = stateLabel(entry);
        if (row.dataset.open === 'true') renderDetail(row);
    }

    // Tell the log where the workspace is; rows already on the page follow.
    function setRoot(path) {
        const root = String(path || '').replace(/\/+$/, '');
        const next = [];
        if (root.startsWith('/')) {
            next.push(root);
            // macOS reports /tmp and /var under /private; agents use the short form.
            if (root.startsWith('/private/')) next.push(root.slice('/private'.length));
        }
        if (next.join('\n') === roots.join('\n')) return;
        roots = next;
        document.querySelectorAll('.tl-row').forEach(refreshRow);
        document.querySelectorAll('.tl-group').forEach(refreshGroup);
    }

    function refreshGroup(group) {
        const data = groupTurn.get(group);
        if (!data) return;
        const summary = group.querySelector('.tl-summary');
        const single = data.entries.length === 1;
        group.dataset.single = String(single);
        if (single) {
            // One call needs no count: show the call itself.
            const entry = data.entries[0];
            const info = describe(entry.name, entry.input);
            const stateText = stateLabel(entry);
            summary.innerHTML = esc(info.verb)
                + (info.target ? ` <code>${esc(info.target)}</code>` : '')
                + (stateText && stateText !== 'running'
                    ? `, <span class="${entry.status === 'error' ? 'tl-failed' : ''}">${stateText}</span>` : '');
            summary.title = info.full;
        } else {
            summary.innerHTML = summarize(data.entries);
            summary.removeAttribute('title');
        }
    }

    function setOpen(el, open) {
        el.dataset.open = String(open);
        const head = el.firstElementChild;
        if (head && head.tagName === 'BUTTON') head.setAttribute('aria-expanded', String(open));
    }

    document.addEventListener('click', event => {
        const target = event.target instanceof Element ? event.target : null;
        if (!target) return;
        const logToggle = target.closest('.turn-log-toggle');
        if (logToggle) {
            const log = logToggle.parentElement;
            if (log.dataset.live === 'true') return;
            setOpen(log, log.dataset.open !== 'true');
            return;
        }
        const groupHead = target.closest('.tl-group-head');
        if (groupHead) {
            const group = groupHead.parentElement;
            const open = group.dataset.open !== 'true';
            setOpen(group, open);
            if (open && group.dataset.single === 'true') {
                const row = group.querySelector('.tl-row');
                if (row) { setOpen(row, true); renderDetail(row); }
            }
            return;
        }
        const rowHead = target.closest('.tl-row-head');
        if (rowHead) {
            const row = rowHead.parentElement;
            const open = row.dataset.open !== 'true';
            setOpen(row, open);
            if (open) renderDetail(row);
        }
    });

    // ── one turn ─────────────────────────────────────────────────────
    const turns = new WeakMap();   // message element → Turn
    // Ids of calls that were closed with the turn that held them, before
    // their result came (a question to the user ends its turn and is answered
    // later). The result, when it comes, must not list them a second time.
    const closedEarly = new Set();

    const OUTCOME_LABEL = {worked: 'Worked for', stopped: 'Stopped after', failed: 'Stopped after'};

    // A call in progress that goes on when its turn is split to let a message
    // in. The calls named in `ending` do not: the message is theirs (a form,
    // an update), so they end with the work above it.
    function carriesOn(entry, ending) {
        return entry.t === 'tool' && entry.status === 'running'
            && !(Array.isArray(ending) && ending.includes(entry.name));
    }

    class Turn {
        constructor(el, opts) {
            const options = opts || {};
            this.el = el;
            this.entries = [];
            this.startedAt = Number(options.startedAt) || Date.now();
            this.live = options.live !== false;
            this.outcome = 'worked';
            this.workedMs = null;
            this.held = null;
            this.logEl = null;
            this.bodyEl = null;
            this.labelEl = null;
            this.timer = null;
            this.rows = new Map();   // entry → row element
            this.group = null;
        }

        hasEntries() { return this.entries.length > 0; }

        ensureLog() {
            if (this.bodyEl) return this.bodyEl;
            const log = document.createElement('div');
            log.className = 'turn-log';
            log.dataset.live = String(this.live);
            log.dataset.open = String(this.live);
            log.innerHTML =
                `<button type="button" class="turn-log-toggle" aria-expanded="${this.live}">`
                + `<span class="turn-log-label"></span>${LOG_CHEVRON}</button>`
                + `<div class="turn-log-body"></div>`;
            this.el.insertBefore(log, this.el.firstChild);
            this.logEl = log;
            this.bodyEl = log.querySelector('.turn-log-body');
            this.labelEl = log.querySelector('.turn-log-label');
            this.renderLabel();
            if (this.live) this.startTimer();
            return this.bodyEl;
        }

        renderLabel() {
            if (!this.labelEl) return;
            this.labelEl.textContent = this.live
                ? `Working for ${formatDuration(Date.now() - this.startedAt)}`
                : `${OUTCOME_LABEL[this.outcome] || OUTCOME_LABEL.worked} ${formatDuration(this.workedMs)}`;
        }

        startTimer() {
            this.stopTimer();
            this.timer = setInterval(() => {
                if (!this.live || !this.el.isConnected) { this.stopTimer(); return; }
                this.renderLabel();
            }, 1000);
        }

        stopTimer() {
            if (this.timer) { clearInterval(this.timer); this.timer = null; }
        }

        // A note the model wrote before or between tool calls.
        addNote(text) {
            const value = String(text == null ? '' : text).trim();
            if (!value) return;
            this.flushHeld();
            this.pushNote(value);
        }

        pushNote(value) {
            for (const part of noteParts(clip(value, KEEP.note))) {
                const entry = part.text ? {t: 'note', text: part.text} : {
                    t: 'tool', id: null, name: HANDOFF, input: {}, status: 'ok',
                    output: clip(part.data, KEEP.output), stdout: '',
                };
                this.entries.push(entry);
                if (part.text) this.renderNote(entry);
                else this.renderTool(entry);
            }
        }

        renderNote(entry) {
            const body = this.ensureLog();
            const note = document.createElement('div');
            note.className = 'tl-note message-content';
            note.innerHTML = window.renderMarkdown ? window.renderMarkdown(entry.text) : esc(entry.text);
            body.appendChild(note);
            this.group = null;
        }

        // Text that arrived without tool calls is usually the answer itself.
        // Hold it: if more work follows it was a note after all, and if the
        // answer arrives it would only repeat it.
        holdNote(text) {
            this.flushHeld();
            const value = String(text == null ? '' : text).trim();
            this.held = value || null;
        }

        flushHeld() {
            if (!this.held) return;
            const value = this.held;
            this.held = null;
            this.pushNote(value);
        }

        // Called with the final answer. Returns true if the held text (or the
        // last note) repeated the answer and was dropped.
        settleAgainst(finalText, isDuplicate) {
            if (this.held) {
                const held = this.held;
                this.held = null;
                if (isDuplicate(held, finalText)) return true;
                this.pushNote(held);
                return false;
            }
            const last = this.entries[this.entries.length - 1];
            if (last && last.t === 'note' && isDuplicate(last.text, finalText)) {
                this.entries.pop();
                if (this.bodyEl && this.bodyEl.lastElementChild
                        && this.bodyEl.lastElementChild.classList.contains('tl-note')) {
                    this.bodyEl.lastElementChild.remove();
                }
                return true;
            }
            return false;
        }

        addStatus(text, tone) {
            const value = String(text == null ? '' : text).trim();
            if (!value) return;
            this.flushHeld();
            const entry = {t: 'status', text: clip(value, 600), tone: tone === 'error' ? 'error' : ''};
            this.entries.push(entry);
            this.renderStatus(entry);
        }

        renderStatus(entry) {
            const body = this.ensureLog();
            const line = document.createElement('div');
            line.className = 'tl-status';
            if (entry.tone) line.dataset.tone = entry.tone;
            line.textContent = entry.text;
            body.appendChild(line);
            this.group = null;
        }

        addTool(call) {
            this.flushHeld();
            const entry = {
                t: 'tool',
                id: call.id ? String(call.id) : null,
                name: String(call.name || 'tool'),
                input: compactInput(asObject(call.input), KEEP.field),
                status: 'running',
                output: '',
                stdout: '',
            };
            this.entries.push(entry);
            this.renderTool(entry);
            return entry;
        }

        renderTool(entry) {
            const body = this.ensureLog();
            let group = this.group;
            if (!group || group !== body.lastElementChild) {
                group = document.createElement('div');
                group.className = 'tl-group';
                group.dataset.open = 'false';
                group.innerHTML = `<button type="button" class="tl-group-head" aria-expanded="false">`
                    + `<span class="tl-summary"></span>${CHEVRON}</button><div class="tl-rows"></div>`;
                groupTurn.set(group, {entries: []});
                body.appendChild(group);
                this.group = group;
            }
            groupTurn.get(group).entries.push(entry);
            const row = buildRow(entry);
            group.querySelector('.tl-rows').appendChild(row);
            this.rows.set(entry, row);
            if (group.dataset.open === 'true' && groupTurn.get(group).entries.length === 2) {
                // The group was showing its only call in detail; it now lists calls.
                group.querySelectorAll('.tl-row').forEach(el => setOpen(el, false));
            }
            refreshGroup(group);
        }

        findRunning(call) {
            const id = call.id ? String(call.id) : null;
            const name = call.name ? String(call.name) : null;
            if (id) {
                for (let i = this.entries.length - 1; i >= 0; i--) {
                    const entry = this.entries[i];
                    if (entry.t === 'tool' && entry.id === id) return entry;
                }
            }
            // Without an id, results come back in the order the calls started.
            for (const entry of this.entries) {
                if (entry.t === 'tool' && entry.status === 'running' && (!name || entry.name === name)) return entry;
            }
            return null;
        }

        // The call that started last and has not finished, if any.
        lastRunning() {
            for (let i = this.entries.length - 1; i >= 0; i--) {
                const entry = this.entries[i];
                if (entry.t === 'tool' && entry.status === 'running') return entry;
            }
            return null;
        }

        finishTool(result) {
            let entry = this.findRunning(result);
            if (!entry) {
                if (result.id && closedEarly.has(String(result.id))) return null;
                entry = this.addTool({id: result.id, name: result.name, input: {}});
            }
            entry.status = result.success === false ? 'error' : 'ok';
            entry.output = clip(result.output == null ? '' : String(result.output), KEEP.output);
            this.refreshEntry(entry);
            return entry;
        }

        appendStdout(chunk) {
            const text = String(chunk == null ? '' : chunk);
            if (!text) return;
            for (let i = this.entries.length - 1; i >= 0; i--) {
                const entry = this.entries[i];
                if (entry.t === 'tool' && entry.status === 'running') {
                    entry.stdout = tail(entry.stdout + text, KEEP.stdout);
                    const row = this.rows.get(entry);
                    if (row && row.dataset.open === 'true') renderDetail(row);
                    return;
                }
            }
        }

        refreshEntry(entry) {
            const row = this.rows.get(entry);
            if (!row) return;
            refreshRow(row);
            const group = row.closest('.tl-group');
            if (group) refreshGroup(group);
        }

        // True when the log holds something that ends with this turn: a note,
        // a status line, a call that has finished, or one named in `ending`.
        hasSettled(ending) {
            return !!this.held || this.entries.some(entry => !carriesOn(entry, ending));
        }

        // The calls still in progress leave this turn, so that it can be
        // folded away while they carry on in the turn that continues it
        // (adopt). Each comes with whether the reader had it open.
        releaseRunning(ending) {
            const carried = [];
            const kept = [];
            for (const entry of this.entries) {
                if (!carriesOn(entry, ending)) { kept.push(entry); continue; }
                const row = this.rows.get(entry);
                const group = row ? row.closest('.tl-group') : null;
                carried.push({
                    entry,
                    open: !!row && row.dataset.open === 'true' && (!group || group.dataset.open === 'true'),
                });
                this.rows.delete(entry);
                if (row) row.remove();
                const data = group ? groupTurn.get(group) : null;
                if (!data) continue;
                data.entries = data.entries.filter(other => other !== entry);
                if (data.entries.length) {
                    refreshGroup(group);
                } else {
                    if (this.group === group) this.group = null;
                    group.remove();
                }
            }
            this.entries = kept;
            return carried;
        }

        // Take over calls that were started in the turn this one continues.
        adopt(carried) {
            for (const item of Array.isArray(carried) ? carried : []) {
                this.entries.push(item.entry);
                this.renderTool(item.entry);
                if (!item.open) continue;
                const row = this.rows.get(item.entry);
                const group = row.closest('.tl-group');
                if (group) setOpen(group, true);
                setOpen(row, true);
                renderDetail(row);
            }
        }

        // The turn is over: fold the log. Returns what to save with the message.
        finish(opts) {
            const options = opts || {};
            this.flushHeld();
            this.outcome = OUTCOME_LABEL[options.outcome] ? options.outcome : 'worked';
            this.workedMs = Math.max(0, (options.endedAt || Date.now()) - (options.startedAt || this.startedAt));
            this.live = false;
            this.stopTimer();
            for (const entry of this.entries) {
                if (entry.t === 'tool' && entry.status === 'running') {
                    entry.status = this.outcome === 'worked' ? 'ok' : 'stopped';
                    entry.early = true;
                    if (entry.id) closedEarly.add(entry.id);
                    this.refreshEntry(entry);
                }
            }
            if (this.logEl) {
                if (!this.entries.length) {
                    this.logEl.remove();
                    this.logEl = this.bodyEl = this.labelEl = null;
                } else {
                    this.logEl.dataset.live = 'false';
                    setOpen(this.logEl, false);
                    this.renderLabel();
                }
            }
            return {timeline: storedEntries(this.entries), workedMs: this.workedMs, outcome: this.outcome};
        }

        // Enough to rebuild the live log after a page refresh.
        snapshot() {
            return {startedAt: this.startedAt, held: this.held ? clip(this.held, STORE.note) : null,
                entries: storedEntries(this.entries)};
        }

        discard() {
            this.live = false;
            this.stopTimer();
            if (this.logEl) this.logEl.remove();
            this.logEl = this.bodyEl = this.labelEl = null;
            turns.delete(this.el);
        }
    }

    function storedEntries(entries) {
        const dropped = Math.max(0, entries.length - STORE.entries);
        const kept = dropped ? entries.slice(dropped) : entries;
        const out = kept.map(entry => {
            if (entry.t === 'note') return {t: 'note', text: clip(entry.text, STORE.note)};
            if (entry.t === 'status') return {t: 'status', text: entry.text, tone: entry.tone || undefined};
            return {
                t: 'tool',
                id: entry.id || undefined,
                name: entry.name,
                input: compactInput(entry.input, STORE.field),
                status: entry.status,
                early: entry.early || undefined,
                output: clip(entry.output, STORE.output) || undefined,
                stdout: entry.output ? undefined : (tail(entry.stdout, STORE.stdout) || undefined),
            };
        });
        if (dropped) out.unshift({t: 'status', text: `${dropped} earlier steps were not saved.`});
        return out;
    }

    function replay(turn, entries) {
        for (const saved of Array.isArray(entries) ? entries : []) {
            if (!saved || typeof saved !== 'object') continue;
            if (saved.t === 'note' && saved.text) {
                turn.pushNote(String(saved.text));
            } else if (saved.t === 'status' && saved.text) {
                const entry = {t: 'status', text: String(saved.text), tone: saved.tone === 'error' ? 'error' : ''};
                turn.entries.push(entry);
                turn.renderStatus(entry);
            } else if (saved.t === 'tool') {
                const entry = {
                    t: 'tool',
                    id: saved.id ? String(saved.id) : null,
                    name: String(saved.name || 'tool'),
                    input: asObject(saved.input),
                    status: ['running', 'ok', 'error', 'stopped'].includes(saved.status) ? saved.status : 'ok',
                    output: String(saved.output || ''),
                    stdout: String(saved.stdout || ''),
                };
                if (saved.early) {
                    // Closed before its result; still true after a reload.
                    entry.early = true;
                    if (entry.id) closedEarly.add(entry.id);
                }
                turn.entries.push(entry);
                turn.renderTool(entry);
            }
        }
    }

    // ── public surface ───────────────────────────────────────────────
    window.Transcript = {
        // The live turn shown in a streaming assistant message.
        attach(el, opts) {
            let turn = turns.get(el);
            if (!turn) {
                turn = new Turn(el, opts);
                turns.set(el, turn);
            }
            return turn;
        },
        turnFor(el) {
            return (el && turns.get(el)) || null;
        },
        // Rebuild a live turn from a saved snapshot (page refresh mid-run).
        restore(el, snapshot) {
            const turn = new Turn(el, {startedAt: snapshot && snapshot.startedAt});
            turns.set(el, turn);
            replay(turn, snapshot && snapshot.entries);
            if (snapshot && snapshot.held) turn.held = String(snapshot.held);
            return turn;
        },
        // Draw the folded log of a finished turn loaded from history.
        renderStatic(el, saved) {
            if (!saved || !Array.isArray(saved.timeline) || !saved.timeline.length) return null;
            const turn = new Turn(el, {live: false});
            turns.set(el, turn);   // the Activity panel reads finished turns too
            turn.outcome = OUTCOME_LABEL[saved.outcome] ? saved.outcome : 'worked';
            turn.workedMs = Number(saved.workedMs) || 0;
            replay(turn, saved.timeline);
            for (const entry of turn.entries) {
                if (entry.t === 'tool' && entry.status === 'running') {
                    entry.status = 'stopped';
                    turn.refreshEntry(entry);
                }
            }
            return turn;
        },
        setRoot,
        describe,
        statusFor,
        formatDuration,
    };
})();
