// File previews in the side panel.
//
// Every file the user opens gets a tab. It shows the file
// the way its type reads best: code with line numbers and colours, Markdown
// rendered, an HTML page running in a sandboxed frame, a PDF (pdf_view.js), an
// image, audio, video, or a CSV as a table. Markdown, HTML, SVG and CSV can
// switch between the rendered view and their source. All but audio and video
// zoom inside the tab (zoom.js).
//
// When Copanion rewrites a file that is open, the tab reloads in place; a tab
// in the background gets a dot instead and reloads when it is brought forward.
//
// app.js owns the editor and the conversation; it talks to this file through
// window.Preview and the hooks passed to Preview.attach().
(function () {
    'use strict';

    const MAX_TABS = 8;
    const HIGHLIGHT_LIMIT = 256 * 1024;   // characters; longer files are shown uncoloured
    const SERVER_TEXT_LIMIT = 512000;     // /workspace/content cuts text files here
    const TABLE_ROWS = 1000;
    const TABLE_COLUMNS = 60;
    const CHIP_LIMIT = 6;
    const STORE_WIDTH = 'copanion.panelWidth';
    // Scripts may run, but the page gets an opaque origin: it cannot read the
    // app's storage, and the server refuses its API to such a page. The server
    // sends the same policy as a header, so this also holds in a tab of its own.
    const FRAME_SANDBOX = 'allow-scripts allow-popups allow-forms allow-modals allow-downloads';

    const EXT_KIND = {
        md: 'markdown', markdown: 'markdown', mdx: 'markdown',
        html: 'html', htm: 'html', xhtml: 'html',
        svg: 'svg', pdf: 'pdf',
        png: 'image', apng: 'image', jpg: 'image', jpeg: 'image', gif: 'image', webp: 'image', avif: 'image', bmp: 'image', ico: 'image',
        mp3: 'audio', wav: 'audio', ogg: 'audio', oga: 'audio', opus: 'audio', m4a: 'audio', aac: 'audio', flac: 'audio',
        mp4: 'video', m4v: 'video', webm: 'video', ogv: 'video', mov: 'video',
        csv: 'table', tsv: 'table',
    };
    // Kinds with a rendered view and a source view, rendered first.
    const MODES = {
        markdown: ['preview', 'code'],
        html: ['preview', 'code'],
        svg: ['preview', 'code'],
        table: ['preview', 'code'],
    };
    const MODE_LABEL = {
        preview: {table: 'Table', default: 'Preview'},
        code: {table: 'Text', default: 'Code'},
    };
    const EXT_LANGUAGE = {
        py: 'python', pyi: 'python', js: 'javascript', mjs: 'javascript', cjs: 'javascript', jsx: 'javascript',
        ts: 'typescript', tsx: 'typescript', json: 'json', jsonl: 'json', ipynb: 'json',
        yaml: 'yaml', yml: 'yaml', toml: 'ini', ini: 'ini', cfg: 'ini', conf: 'ini',
        sh: 'bash', bash: 'bash', zsh: 'bash', css: 'css', scss: 'scss', less: 'less',
        html: 'xml', htm: 'xml', xhtml: 'xml', xml: 'xml', svg: 'xml',
        md: 'markdown', markdown: 'markdown', mdx: 'markdown',
        c: 'c', h: 'c', cpp: 'cpp', cc: 'cpp', hpp: 'cpp', cs: 'csharp', java: 'java', kt: 'kotlin',
        go: 'go', rs: 'rust', rb: 'ruby', php: 'php', swift: 'swift', lua: 'lua', pl: 'perl', r: 'r',
        sql: 'sql', diff: 'diff', patch: 'diff', graphql: 'graphql', mk: 'makefile',
    };
    const NAME_LANGUAGE = {makefile: 'makefile', gnumakefile: 'makefile'};

    const ICON = {
        file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/>',
        text: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h4"/>',
        code: '<path d="m16 18 6-6-6-6M8 6l-6 6 6 6"/>',
        image: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m21 15-5-5L5 21"/>',
        page: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M7 6.5h.01M10 6.5h.01"/>',
        table: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M3 15h18M9 4v16"/>',
        media: '<path d="m7 4 13 8-13 8z"/>',
    };
    const KIND_ICON = {markdown: 'text', html: 'page', svg: 'image', pdf: 'text', image: 'image', audio: 'media', video: 'media', table: 'table', code: 'code', binary: 'file'};
    const CLOSE_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg>';

    // ── small helpers ────────────────────────────────────────────────
    function esc(text) {
        return String(text == null ? '' : text)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#039;');
    }
    const byId = id => document.getElementById(id);
    function nameOf(path) { return String(path || '').split('/').filter(Boolean).pop() || ''; }
    function dirOf(path) { return String(path || '').split('/').filter(Boolean).slice(0, -1).join('/'); }
    function extOf(path) {
        const name = nameOf(path);
        const dot = name.lastIndexOf('.');
        return dot > 0 ? name.slice(dot + 1).toLowerCase() : '';
    }
    function join(a, b) { return a ? `${a}/${b}` : b; }
    // "a/./b/../c" → "a/c". Empty when the path climbs out of the top.
    function normalizeRel(path) {
        const out = [];
        for (const part of String(path || '').split('/')) {
            if (!part || part === '.') continue;
            if (part === '..') {
                if (!out.length) return '';
                out.pop();
            } else out.push(part);
        }
        return out.join('/');
    }
    function rawUrl(path) {
        return '/workspace/raw/' + String(path).split('/').map(encodeURIComponent).join('/');
    }
    function downloadUrl(path) { return '/download?path=' + encodeURIComponent(path); }
    function formatSize(bytes) {
        if (typeof window.formatFileSize === 'function') return window.formatFileSize(bytes);
        const n = Number(bytes) || 0;
        if (n < 1024) return `${n} B`;
        if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
        return `${(n / 1024 / 1024).toFixed(1)} MB`;
    }
    function icon(kind) {
        return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICON[KIND_ICON[kind] || 'file']}</svg>`;
    }

    // ── state ────────────────────────────────────────────────────────
    const tabs = [];          // open files, in tab order
    let activePath = null;    // null: no file is open
    let hooks = {};
    let loadCounter = 0;
    let pdf = null;           // the PDF on screen, from PdfView.create
    const reloadTimers = new Map();
    // What the workspace held when last listed, for matching file names in the chat,
    // and every file it has listed for this conversation (`seen`).
    const tree = {
        known: false, paths: new Map(), names: new Map(), times: new Map(), seen: new Set(),
        workspace: '', root: '',
    };

    function find(path) { return tabs.find(tab => tab.path === path) || null; }
    function current() { return activePath === null ? null : find(activePath); }
    function isActive(tab) { return !!tab && tab.path === activePath; }
    function editing() { return typeof hooks.isEditing === 'function' && hooks.isEditing(); }

    function kindOf(path, data) {
        const byExt = EXT_KIND[extOf(path)] || '';
        if (!data) return byExt || 'code';
        if (data.type === 'text') {
            // A PDF written as plain characters is still a PDF.
            if (byExt === 'pdf' && String(data.content || '').startsWith('%PDF-')) return 'pdf';
            return MODES[byExt] ? byExt : 'code';
        }
        if (data.type === 'pdf') return 'pdf';
        if (data.type === 'image') return 'image';
        if (byExt === 'audio' || byExt === 'video') return byExt;
        return 'binary';
    }
    function modesOf(tab) { return tab.status === 'ready' ? (MODES[tab.kind] || []) : []; }
    // Whether the tab shows the file's text (as source, or rendered from it).
    function hasText(tab) { return !!tab.data && tab.data.type === 'text' && tab.kind !== 'pdf'; }
    function languageOf(tab) {
        return EXT_LANGUAGE[tab.ext] || NAME_LANGUAGE[tab.name.toLowerCase()] || '';
    }
    // Inside the conversation's workspace, paths are shown from its top.
    function displayPath(path) {
        return tree.workspace && path.startsWith(tree.workspace + '/') ? path.slice(tree.workspace.length + 1) : path;
    }

    function makeTab(path, mode) {
        const kind = kindOf(path, null);
        return {
            path, name: nameOf(path), ext: extOf(path), kind,
            mode: mode || 'preview',
            status: 'idle',       // idle | loading | ready | error | deleted
            // The file has been there: this tab has shown it, or the server
            // said it was deleted.
            existed: false,
            data: null, error: '', stale: false, changed: false, scroll: 0, usedAt: Date.now(), token: 0,
            zoom: 1,              // 1 is how the file opens
            pdfPlace: null,       // where the reader was in a PDF
        };
    }

    function notifyChange() {
        if (typeof hooks.onChange === 'function') hooks.onChange(snapshot());
    }

    // ── opening, closing, switching ──────────────────────────────────
    function leaveCurrent() {
        return typeof hooks.canLeave === 'function' ? hooks.canLeave() !== false : true;
    }
    function saveScroll() {
        const tab = current();
        const content = byId('viewerContent');
        if (tab && content) tab.scroll = content.scrollTop;
        if (tab && pdf) tab.pdfPlace = pdf.place();
    }

    function open(path, opts) {
        const options = opts || {};
        const clean = normalizeRel(path);
        if (!clean) return null;
        let tab = find(clean);
        const isNew = !tab;
        if (isNew) {
            tab = makeTab(clean, options.mode);
            tabs.push(tab);
        }
        if (!activate(clean, options)) {
            // The user chose to stay on a file with unsaved edits.
            if (isNew) tabs.splice(tabs.indexOf(tab), 1);
            return null;
        }
        trim();
        renderTabs();
        return tab;
    }

    function activate(path, opts) {
        const options = opts || {};
        const tab = find(path);
        if (!tab) return false;
        if (path !== activePath && !leaveCurrent()) return false;
        saveScroll();
        activePath = path;
        tab.usedAt = Date.now();
        tab.changed = false;
        if (options.reveal !== false && typeof hooks.reveal === 'function') hooks.reveal();
        showViewer(true);
        renderTabs();
        if (tab.status === 'ready' && !tab.stale) show(tab);
        else load(tab);
        notifyChange();
        return true;
    }

    function close(path) {
        const index = tabs.findIndex(tab => tab.path === path);
        if (index < 0) return;
        const wasActive = path === activePath;
        if (wasActive && !leaveCurrent()) return;
        clearTimeout(reloadTimers.get(path));
        reloadTimers.delete(path);
        tabs.splice(index, 1);
        if (wasActive) {
            activePath = null;
            const next = tabs[index] || tabs[index - 1];
            if (next) {
                activate(next.path, {reveal: false});
                return;
            }
            showViewer(false);
            if (typeof hooks.onShow === 'function') hooks.onShow(null);
            // Nothing left to look at.
            if (typeof hooks.hide === 'function') hooks.hide();
        }
        renderTabs();
        notifyChange();
    }

    // Keep the tab strip short: the tab not looked at for the longest goes.
    function trim() {
        while (tabs.length > MAX_TABS) {
            let oldest = null;
            for (const tab of tabs) {
                if (isActive(tab)) continue;
                if (!oldest || tab.usedAt < oldest.usedAt) oldest = tab;
            }
            if (!oldest) return;
            tabs.splice(tabs.indexOf(oldest), 1);
        }
    }

    function setMode(mode) {
        const tab = current();
        if (!tab || tab.mode === mode || !modesOf(tab).includes(mode)) return;
        tab.mode = mode;
        tab.scroll = 0;
        tab.zoom = 1;
        show(tab);
        notifyChange();
    }

    // ── loading ──────────────────────────────────────────────────────
    async function load(tab) {
        const token = ++loadCounter;
        tab.token = token;
        const firstLoad = !tab.data;
        if (firstLoad) {
            tab.status = 'loading';
            if (isActive(tab)) show(tab);
        }
        try {
            const response = await fetch('/workspace/content?path=' + encodeURIComponent(tab.path));
            if (tab.token !== token) return;
            if (response.status === 404) {
                // Gone, or never there: buildView words it by what is known.
                tab.status = 'deleted';
                tab.data = null;
            } else if (!response.ok) {
                throw new Error(`The server answered ${response.status}.`);
            } else {
                const data = await response.json();
                if (tab.token !== token) return;
                tab.data = data;
                tab.status = 'ready';
                tab.existed = true;
                tab.kind = kindOf(tab.path, data);
                const modes = modesOf(tab);
                if (!modes.includes(tab.mode)) tab.mode = modes[0] || 'preview';
            }
            tab.stale = false;
            tab.error = '';
        } catch (error) {
            if (tab.token !== token) return;
            tab.status = 'error';
            tab.error = String((error && error.message) || error || '');
        }
        if (!find(tab.path)) return;
        if (isActive(tab)) show(tab, {keepScroll: !firstLoad});
        renderTabs();
    }

    // A file Copanion is writing can change several times a second.
    function scheduleReload(tab) {
        clearTimeout(reloadTimers.get(tab.path));
        reloadTimers.set(tab.path, setTimeout(() => {
            reloadTimers.delete(tab.path);
            if (find(tab.path) === tab) load(tab);
        }, 160));
    }

    function fileChanged(event) {
        const path = String((event && event.path) || '');
        const tab = find(path);
        if (!tab) return;
        if (event.deleted) {
            tab.status = 'deleted';
            tab.existed = true;
            tab.data = null;
            tab.stale = false;
            tab.token = ++loadCounter;   // drop a load that is still on its way
            if (isActive(tab)) show(tab);
            else tab.changed = true;
            renderTabs();
            return;
        }
        if (isActive(tab) && !editing()) {
            scheduleReload(tab);
        } else {
            tab.stale = true;
            if (!isActive(tab)) tab.changed = true;
            renderTabs();
        }
    }

    // ── the tab strip ────────────────────────────────────────────────
    function tabLabel(tab) {
        const twins = tabs.filter(other => other.name === tab.name).length > 1;
        const folder = nameOf(dirOf(tab.path));
        return twins && folder ? `${folder}/${tab.name}` : tab.name;
    }

    function renderTabs() {
        const strip = byId('canvasTabs');
        if (!strip) return;
        strip.querySelectorAll('.file-tab').forEach(node => node.remove());
        for (const tab of tabs) {
            const active = isActive(tab);
            const node = document.createElement('div');
            node.className = 'canvas-tab file-tab' + (active ? ' active' : '');
            node.dataset.path = tab.path;
            node.title = displayPath(tab.path);
            node.innerHTML =
                `<button type="button" class="file-tab-open" role="tab" aria-selected="${active}">`
                + `<span class="file-tab-name">${esc(tabLabel(tab))}</span>`
                + (tab.changed ? '<span class="file-tab-dot" title="Changed since you last looked"></span>' : '')
                + '</button>'
                + `<button type="button" class="file-tab-close" title="Close tab" aria-label="Close ${esc(tab.name)}">${CLOSE_ICON}</button>`;
            strip.appendChild(node);
        }
        const front = strip.querySelector('.file-tab.active');
        if (front && typeof front.scrollIntoView === 'function') front.scrollIntoView({block: 'nearest', inline: 'nearest'});
        markTabEdges();
    }

    // The strip scrolls sideways once the tabs no longer fit. Say which edge
    // hides tabs, so the stylesheet can fade it.
    function markTabEdges() {
        const strip = byId('canvasTabs');
        if (!strip) return;
        const before = strip.scrollLeft > 1;
        const after = strip.scrollLeft + strip.clientWidth < strip.scrollWidth - 1;
        const more = before && after ? 'both' : before ? 'before' : after ? 'after' : '';
        if (more) strip.dataset.more = more;
        else delete strip.dataset.more;
    }

    function attachTabStrip() {
        const strip = byId('canvasTabs');
        if (!strip || strip.dataset.wired) return;
        strip.dataset.wired = 'true';
        strip.addEventListener('scroll', markTabEdges, {passive: true});
        // A mouse wheel only scrolls up and down; over the strip, let it move the tabs.
        strip.addEventListener('wheel', event => {
            if (event.deltaX || !event.deltaY || event.ctrlKey || strip.scrollWidth <= strip.clientWidth) return;
            strip.scrollLeft += event.deltaMode === 1 ? event.deltaY * 32 : event.deltaY;
            event.preventDefault();
        }, {passive: false});
        if (typeof ResizeObserver === 'function') new ResizeObserver(markTabEdges).observe(strip);
        else window.addEventListener('resize', markTabEdges);
    }

    function showViewer(on) {
        const none = byId('canvasNoFile');
        const viewer = byId('canvasViewerTab');
        if (none) none.classList.toggle('active', !on);
        if (viewer) viewer.classList.toggle('active', on);
        const panel = byId('rightPanel');
        if (panel) panel.classList.toggle('has-file', on);
    }

    // ── what a tab shows ─────────────────────────────────────────────
    function message(title, hint, extra) {
        const box = document.createElement('div');
        box.className = 'canvas-empty';
        box.innerHTML = `<p>${esc(title)}</p>` + (hint ? `<p class="canvas-empty-hint">${esc(hint)}</p>` : '') + (extra || '');
        return box;
    }

    function codeView(text, language) {
        const source = String(text == null ? '' : text);
        const lineCount = Math.max(1, source.split('\n').length - (source.endsWith('\n') ? 1 : 0));
        const view = document.createElement('div');
        view.className = 'code-view';
        const gutter = document.createElement('pre');
        gutter.className = 'code-gutter';
        gutter.setAttribute('aria-hidden', 'true');
        let numbers = '';
        for (let line = 1; line <= lineCount; line++) numbers += line + '\n';
        gutter.textContent = numbers;
        const pre = document.createElement('pre');
        pre.className = 'code-lines';
        const code = document.createElement('code');
        if (language && source.length <= HIGHLIGHT_LIMIT && typeof window.highlightCode === 'function') {
            code.className = 'hljs';
            code.innerHTML = window.highlightCode(source, language);
        } else {
            code.textContent = source;
        }
        pre.appendChild(code);
        view.append(gutter, pre);
        return view;
    }

    function parseDelimited(text, delimiter, maxRows) {
        const rows = [];
        let row = [];
        let field = '';
        let quoted = false;
        const length = text.length;
        for (let i = 0; i < length; i++) {
            const ch = text[i];
            if (quoted) {
                if (ch !== '"') field += ch;
                else if (text[i + 1] === '"') { field += '"'; i++; }
                else quoted = false;
            } else if (ch === '"' && field === '') {
                quoted = true;
            } else if (ch === delimiter) {
                row.push(field);
                field = '';
            } else if (ch === '\n' || ch === '\r') {
                if (ch === '\r' && text[i + 1] === '\n') i++;
                row.push(field);
                field = '';
                rows.push(row);
                row = [];
                if (rows.length > maxRows) return {rows: rows.slice(0, maxRows), more: true};
            } else {
                field += ch;
            }
        }
        if (field !== '' || row.length) { row.push(field); rows.push(row); }
        return {rows, more: false};
    }

    function tableView(tab) {
        const parsed = parseDelimited(String(tab.data.content || ''), tab.ext === 'tsv' ? '\t' : ',', TABLE_ROWS + 1);
        const rows = parsed.rows;
        if (!rows.length) return message('This file is empty.');
        const width = Math.min(TABLE_COLUMNS, rows.reduce((most, row) => Math.max(most, row.length), 0));
        const wrap = document.createElement('div');
        wrap.className = 'viewer-table';
        const table = document.createElement('table');
        const head = table.createTHead().insertRow();
        for (let c = 0; c < width; c++) {
            const th = document.createElement('th');
            th.textContent = rows[0][c] == null ? '' : rows[0][c];
            head.appendChild(th);
        }
        const body = table.createTBody();
        for (let r = 1; r < rows.length; r++) {
            const tr = body.insertRow();
            for (let c = 0; c < width; c++) tr.insertCell().textContent = rows[r][c] == null ? '' : rows[r][c];
        }
        wrap.appendChild(table);
        if (parsed.more) wrap.appendChild(notice(`Showing the first ${TABLE_ROWS.toLocaleString('en-US')} rows.`));
        return wrap;
    }

    function notice(text) {
        const bar = document.createElement('div');
        bar.className = 'viewer-notice';
        bar.textContent = text;
        return bar;
    }

    function versionedUrl(tab) {
        // The raw route ignores the query; it only makes the browser fetch again
        // after the file has changed.
        return rawUrl(tab.path) + '?v=' + encodeURIComponent((tab.data && tab.data.modified) || '');
    }

    function buildView(tab) {
        if (tab.status === 'idle' || tab.status === 'loading') return message('Loading…');
        if (tab.status === 'deleted') {
            // The server only says the file is not there. That it was deleted
            // is known when it has been seen: in this tab or in a listing of
            // the folder. A path in a reply may also name a file never written.
            return tab.existed || tree.seen.has(tab.path)
                ? message('This file was deleted.', 'The tab stays so you can see when Copanion writes it again.')
                : message('File not found.',
                    'It may have been moved or deleted, or not written yet. The tab stays so you can see when Copanion writes it.');
        }
        if (tab.status === 'error') {
            return message('Could not load this file.', tab.error,
                '<button type="button" class="viewer-button viewer-retry">Try again</button>');
        }
        const data = tab.data;
        const textual = hasText(tab);
        const text = textual ? String(data.content || '') : '';
        const source = tab.mode === 'code' || tab.kind === 'code';
        const holder = document.createDocumentFragment();
        if (textual && (data.size || 0) > SERVER_TEXT_LIMIT) {
            holder.appendChild(notice(`Showing the first 500 KB of ${formatSize(data.size)}. Download the file to see all of it.`));
        }

        if (textual && source) {
            holder.appendChild(codeView(text, languageOf(tab)));
        } else if (tab.kind === 'markdown') {
            const page = document.createElement('div');
            page.className = 'rendered-md message-content';
            page.innerHTML = typeof window.renderMarkdown === 'function'
                ? window.renderMarkdown(text, {fileDir: dirOf(tab.path)})
                : esc(text);
            holder.appendChild(page);
        } else if (tab.kind === 'html') {
            const frame = document.createElement('iframe');
            frame.className = 'viewer-frame';
            frame.setAttribute('sandbox', FRAME_SANDBOX);
            frame.setAttribute('referrerpolicy', 'no-referrer');
            frame.title = tab.name;
            // Asks the server for the few lines that pass zooming on.
            frame.src = versionedUrl(tab) + '&panel=1';
            holder.appendChild(frame);
        } else if (tab.kind === 'table') {
            holder.appendChild(tableView(tab));
        } else if (tab.kind === 'svg' || tab.kind === 'image') {
            const box = document.createElement('div');
            box.className = 'viewer-image-container';
            const image = document.createElement('img');
            image.className = 'viewer-image';
            image.alt = tab.name;
            image.src = versionedUrl(tab);
            box.appendChild(image);
            holder.appendChild(box);
        } else if (tab.kind === 'pdf') {
            pdf = window.PdfView.create({
                url: versionedUrl(tab),
                zoom: tab.zoom,
                place: tab.pdfPlace,
                onPage: showPage,
                onFail: () => { if (isActive(tab) && tab.status === 'ready') showPlainPdf(tab); },
            });
            holder.appendChild(pdf.element);
        } else if (tab.kind === 'audio' || tab.kind === 'video') {
            const box = document.createElement('div');
            box.className = 'viewer-media';
            const player = document.createElement(tab.kind);
            player.controls = true;
            player.preload = 'metadata';
            player.src = versionedUrl(tab);
            box.appendChild(player);
            holder.appendChild(box);
        } else {
            holder.appendChild(message(`${tab.name} cannot be shown here.`, formatSize(data.size || 0),
                `<a class="viewer-button" href="${esc(downloadUrl(tab.path))}" download="${esc(tab.name)}">Download</a>`));
        }
        return holder;
    }

    // A PDF that cannot be drawn here: one with a password, a damaged file, a
    // browser too old for the library, or no way to fetch it. The browser's own viewer may do better.
    function showPlainPdf(tab) {
        const content = byId('viewerContent');
        if (!content) return;
        endPdf();
        if (navigator.pdfViewerEnabled === false) {
            content.replaceChildren(message('This PDF cannot be shown here.', `${tab.name}, ${formatSize(tab.data.size || 0)}`,
                `<div class="viewer-offer">`
                + `<a class="viewer-button" href="${esc(rawUrl(tab.path))}" target="_blank" rel="noopener">Open in a new tab</a>`
                + `<a class="viewer-button" href="${esc(downloadUrl(tab.path))}" download="${esc(tab.name)}">Download</a>`
                + `</div>`));
        } else {
            // No sandbox attribute: browsers do not show PDFs in sandboxed frames.
            const frame = document.createElement('iframe');
            frame.className = 'viewer-frame';
            frame.title = tab.name;
            // The panel is narrow: fit the page to its width, without the thumbnail strip.
            frame.src = versionedUrl(tab) + '#navpanes=0&view=FitH';
            content.replaceChildren(frame);
        }
        renderZoom();
    }

    function endPdf() {
        if (pdf) pdf.destroy();
        pdf = null;
    }

    // ── zoom ─────────────────────────────────────────────────────────
    // What the zoom applies to, in the pane as it is now.
    function zoomTarget() {
        const content = byId('viewerContent');
        const tab = current();
        if (!content || !tab || tab.status !== 'ready' || editing()) return null;
        if (pdf) return pdf.element;
        if (tab.kind === 'pdf') return null;   // the browser's own viewer
        return content.querySelector('.code-view, .rendered-md, .viewer-table, .viewer-image, .viewer-frame');
    }

    function setZoom(value, point) {
        const tab = current();
        if (!tab || !zoomTarget()) return;
        const next = Math.abs(value - 1) < 0.015 ? 1 : value;
        if (next !== tab.zoom) {
            tab.zoom = next;
            applyZoom(tab, point);
        }
        renderZoom(true);
    }

    function applyZoom(tab, point) {
        const target = zoomTarget();
        const content = byId('viewerContent');
        if (!target) return;
        if (pdf) {
            pdf.setZoom(tab.zoom, point);
            return;
        }
        if (target.classList.contains('viewer-frame')) {
            // As the browser's own zoom does it: the page is laid out in a
            // smaller window and drawn larger.
            const share = `${100 / tab.zoom}%`;
            Object.assign(target.style, tab.zoom === 1
                ? {width: '', height: '', flex: '', transform: ''}
                : {width: share, height: share, flex: 'none', transform: `scale(${tab.zoom})`});
            return;
        }
        // Keep what is under the pointer there; without one, the top line.
        const pane = content.getBoundingClientRect();
        const at = point || {x: pane.left, y: pane.top};
        const before = target.getBoundingClientRect();
        if (target.classList.contains('viewer-image')) sizeImage(target, tab.zoom);
        else target.style.zoom = tab.zoom === 1 ? '' : String(tab.zoom);
        const after = target.getBoundingClientRect();
        if (!before.width || !before.height) return;
        content.scrollLeft += after.left + (at.x - before.left) / before.width * after.width - at.x;
        content.scrollTop += after.top + (at.y - before.top) / before.height * after.height - at.y;
    }

    // An image opens at its own size, or as large as fits. Zoomed, it takes
    // that size times the zoom, and its box grows so the pane can scroll.
    function sizeImage(image, zoom) {
        const box = image.parentElement;
        for (const node of [image, box]) node.removeAttribute('style');
        if (zoom === 1) return;
        if (!image.complete) {
            image.addEventListener('load', () => sizeImage(image, zoom), {once: true});
            return;
        }
        const width = image.offsetWidth * zoom;
        const height = image.offsetHeight * zoom;
        Object.assign(image.style, {width: `${width}px`, height: `${height}px`, maxWidth: 'none', maxHeight: 'none', flex: 'none'});
        Object.assign(box.style, {minWidth: `${width}px`, minHeight: `${height}px`});
    }

    // The zoom control in the corner of the pane. It shows while the pointer
    // is over the file, and for a moment after the zoom changed.
    let zoomTimer = 0;
    function renderZoom(changed) {
        const control = byId('viewerZoom');
        const tab = current();
        if (!control) return;
        control.hidden = !zoomTarget();
        if (!control.hidden) {
            byId('viewerZoomLevel').textContent = `${Math.round(tab.zoom * 100)}%`;
            byId('viewerPage').hidden = !pdf;
        }
        if (!changed) return;
        control.classList.add('is-on');
        clearTimeout(zoomTimer);
        zoomTimer = setTimeout(() => control.classList.remove('is-on'), 1200);
    }
    function showPage(page, pages) {
        const label = byId('viewerPage');
        if (label) label.textContent = `Page ${page} of ${pages}`;
    }

    function attachZoom() {
        const content = byId('viewerContent');
        if (!content || !window.Zoom) return;
        window.Zoom.attach({
            area: () => byId('canvasViewerTab'),
            frame: () => content.querySelector('.viewer-frame[sandbox]'),
            can: () => activePath !== null && !!zoomTarget(),
            get: () => (current() ? current().zoom : 1),
            set: setZoom,
        });
        // An image that was fitted to the pane is fitted to its new size.
        new ResizeObserver(() => {
            const tab = current();
            const image = content.querySelector('.viewer-image');
            if (tab && image && tab.zoom !== 1 && content.clientWidth) sizeImage(image, tab.zoom);
        }).observe(content);
    }

    function renderName(tab) {
        const nameEl = byId('viewerFilename');
        if (!nameEl) return;
        const shown = displayPath(tab.path);
        const folder = dirOf(shown);
        nameEl.innerHTML = (folder ? `<span class="viewer-dir">${esc(folder)}/</span>` : '') + esc(nameOf(shown));
        nameEl.title = tab.path;
    }

    function renderHeader(tab) {
        const header = byId('viewerHeader');
        if (header) header.style.display = 'flex';
        renderName(tab);
        const modesEl = byId('viewerModes');
        if (modesEl) {
            const modes = modesOf(tab);
            modesEl.hidden = modes.length < 2;
            modesEl.innerHTML = modes.map(mode => {
                const label = MODE_LABEL[mode][tab.kind] || MODE_LABEL[mode].default;
                return `<button type="button" data-mode="${mode}" aria-pressed="${mode === tab.mode}">${label}</button>`;
            }).join('');
        }
        const ready = tab.status === 'ready';
        ['viewerCopyBtn', 'viewerOpenBtn', 'viewerDownloadBtn'].forEach(id => {
            const button = byId(id);
            if (button) button.hidden = !ready || (id === 'viewerCopyBtn' && !hasText(tab));
        });
    }

    function infoFor(tab) {
        if (!tab || tab.status !== 'ready' || !tab.data) return null;
        const text = hasText(tab);
        return {
            path: tab.data.path || tab.path,
            name: tab.name,
            ext: tab.ext,
            kind: tab.kind,
            content: text ? String(tab.data.content || '') : '',
            modified: tab.data.modified || null,
            size: tab.data.size || 0,
            editable: text && (tab.data.size || 0) < SERVER_TEXT_LIMIT,
        };
    }

    function show(tab, opts) {
        const options = opts || {};
        const content = byId('viewerContent');
        if (!content) return;
        // While the user edits this file the editor owns the pane; app.js
        // calls renderActive() when the editor closes.
        if (!options.force && editing()) return;
        // The same PDF, written again: open it where the reader was.
        if (pdf && options.keepScroll) tab.pdfPlace = pdf.place();
        endPdf();
        const top = options.keepScroll ? content.scrollTop : (tab.scroll || 0);
        const left = options.keepScroll ? content.scrollLeft : 0;
        renderHeader(tab);
        const view = tab.status !== 'ready' ? 'state'
            : (tab.mode === 'code' || tab.kind === 'code') && hasText(tab) ? 'code' : tab.kind;
        content.dataset.view = view;
        content.style.display = '';
        byId('viewerPage')?.replaceChildren();
        content.replaceChildren(buildView(tab));
        if (tab.zoom !== 1 && !pdf) applyZoom(tab, null);
        content.scrollTop = top;
        content.scrollLeft = left;
        renderZoom();
        if (typeof hooks.onShow === 'function') hooks.onShow(infoFor(tab));
    }

    // The editor closed: the pane is this file's again.
    function renderActive() {
        const tab = current();
        if (!tab) return;
        show(tab, {force: true});
        if (tab.stale) load(tab);
    }

    // The editor saved, or took the server's version: keep the tab in step
    // without another round trip.
    function updateContent(path, content, modified) {
        const tab = find(path) || tabs.find(other => other.data && other.data.path === path);
        if (!tab || !tab.data) return;
        tab.data.content = content;
        if (modified) tab.data.modified = modified;
        tab.data.size = new Blob([content]).size;
        tab.stale = false;
    }

    // ── saved with the conversation ──────────────────────────────────
    function snapshot() {
        return {
            open: tabs.map(tab => ({path: tab.path, mode: tab.mode})),
            active: activePath,
        };
    }

    function clear() {
        reloadTimers.forEach(timer => clearTimeout(timer));
        reloadTimers.clear();
        tabs.length = 0;
        activePath = null;
        loadCounter++;
        showViewer(false);
        renderTabs();
        const content = byId('viewerContent');
        endPdf();
        if (content) content.replaceChildren();
        renderZoom();
        const header = byId('viewerHeader');
        if (header) header.style.display = 'none';
        if (typeof hooks.onShow === 'function') hooks.onShow(null);
    }

    // A new or different conversation: nothing is open and nothing is known
    // about its files yet.
    function reset() {
        clear();
        tree.known = false;
        tree.paths = new Map();
        tree.names = new Map();
        tree.times = new Map();
        tree.seen = new Set();
        tree.workspace = '';
        tree.root = '';
    }

    function restore(saved) {
        clear();
        const open = saved && Array.isArray(saved.open) ? saved.open : [];
        for (const item of open.slice(0, MAX_TABS)) {
            const path = normalizeRel(item && item.path);
            if (path && !find(path)) tabs.push(makeTab(path, item.mode));
        }
        const active = (saved && typeof saved.active === 'string' && find(saved.active)) || tabs[tabs.length - 1];
        if (active) activate(active.path, {reveal: false});
        else renderTabs();
    }

    // ── file names in the conversation ───────────────────────────────
    // Takes in a listing of the workspace. Returns the open files that are not
    // as their tabs show them: a command changed them, which no file event says.
    function noteTree(files, workspace, root) {
        const workspaceBefore = tree.workspace;
        const before = tree.paths;
        tree.known = true;
        tree.paths = new Map();
        tree.names = new Map();
        tree.times = new Map();
        tree.workspace = normalizeRel(workspace);
        tree.root = String(root || '').replace(/\/+$/, '');
        (function walk(items) {
            for (const item of items || []) {
                if (item.type === 'dir') { walk(item.children); continue; }
                tree.paths.set(item.path, `${item.modified || ''}|${item.size || 0}`);
                tree.times.set(item.path, Number(item.mtime) || 0);
                tree.seen.add(item.path);
                const owners = tree.names.get(item.name);
                if (owners) owners.push(item.path);
                else tree.names.set(item.name, [item.path]);
            }
        })(files);
        if (tree.workspace !== workspaceBefore) {
            // Paths are shown from the top of the workspace, which a tab
            // restored with its conversation did not know yet.
            const tab = current();
            if (tab) renderName(tab);
            renderTabs();
            return [];
        }
        return tabs.filter(tab => {
            const stamp = tree.paths.get(tab.path);
            // The same as in the last listing: nothing new to compare with.
            if (tab.status === 'loading' || stamp === before.get(tab.path)) return false;
            return stamp === undefined || !tab.data || stamp.split('|')[0] !== tab.data.modified;
        }).map(tab => tab.path);
    }

    // The workspace folder as absolute paths (macOS knows /tmp under two names).
    function absoluteRoots() {
        if (!tree.root.startsWith('/')) return [];
        const roots = [tree.root];
        if (tree.root.startsWith('/private/')) roots.push(tree.root.slice('/private'.length));
        return roots;
    }

    // Which listed file a piece of text names, if any.
    function resolveKnown(text) {
        let value = String(text || '').trim();
        if (!value || value.length > 300 || /[\n\r]/.test(value)) return '';
        value = value.replace(/^file:\/\//, '').replace(/[:#]L?\d+(?:[-:]L?\d+)?$/, '');   // "app.py:42"
        if (value.startsWith('/')) {
            for (const root of absoluteRoots()) {
                if (!value.startsWith(root + '/')) continue;
                const inside = join(tree.workspace, normalizeRel(value.slice(root.length + 1)));
                if (tree.paths.has(inside)) return inside;
            }
            return '';
        }
        const clean = normalizeRel(value);
        if (!clean) return '';
        const inWorkspace = join(tree.workspace, clean);
        if (tree.paths.has(inWorkspace)) return inWorkspace;
        if (tree.paths.has(clean)) return clean;
        // A bare name, or a path written from some folder inside the workspace.
        const owners = clean.includes('/')
            ? [...tree.paths.keys()].filter(path => path.endsWith('/' + clean))
            : (tree.names.get(clean) || []);
        if (owners.length === 1) return owners[0];
        // A file and its copies in the deliverables folder: the copy.
        const twins = new Set(owners.map(twinKey));
        return twins.size === 1 ? (owners.find(isDelivered) || '') : '';
    }

    // Make the file names Copanion mentions open the file.
    function linkify(root) {
        if (!root || !tree.paths.size) return;
        root.querySelectorAll('.message-content code, .message-content a[href]').forEach(node => {
            if (node.dataset.openFile || node.closest('pre')) return;
            let path = '';
            if (node.tagName === 'CODE') {
                // Inside a link, the link decides where the name leads.
                if (node.closest('a')) return;
                path = resolveKnown(node.textContent);
            } else if (!node.hasAttribute('download')) {
                // Copanion links files as /download?path=… or, more often,
                // by their path on disk, which is not an address the
                // browser can open.
                const href = node.getAttribute('href') || '';
                const match = /^\/download\?(?:[^#]*&)?path=([^&#]+)/.exec(href);
                const named = match ? match[1]
                    : /^(?:[a-z][a-z0-9+.-]*:|\/\/|#)/i.test(href) ? '' : href.replace(/[?#].*$/, '');
                if (named) {
                    try { path = resolveKnown(decodeURIComponent(named)); } catch (_) { path = ''; }
                }
            }
            if (!path) return;
            node.dataset.openFile = path;
            node.classList.add('file-ref');
            if (node.tagName === 'CODE') {
                node.setAttribute('role', 'link');
                node.tabIndex = 0;
            }
            node.title = `Open ${displayPath(path)}`;
        });
    }

    // Open a path as a tool call wrote it: absolute, or relative to the
    // workspace the agent was working in.
    async function openToolPath(rawPath) {
        const value = String(rawPath || '').trim().replace(/^file:\/\//, '');
        if (!value) return;
        const candidates = [];
        const known = resolveKnown(value);
        if (known) candidates.push(known);
        if (!value.startsWith('/')) {
            const clean = normalizeRel(value);
            if (clean && tree.workspace) candidates.push(join(tree.workspace, clean));
            if (clean) candidates.push(clean);
        }
        for (const candidate of new Set(candidates)) {
            if (await exists(candidate)) { open(candidate); return; }
        }
        // The server knows where its files live; it answers with the folder.
        try {
            const response = await fetch('/workspace/resolve?path=' + encodeURIComponent(value));
            const info = response.ok ? await response.json() : null;
            if (info && info.accessible && info.exists) {
                const folder = info.relative && info.relative !== '.' ? info.relative : '';
                const candidate = join(folder, nameOf(value));
                if (await exists(candidate)) { open(candidate); return; }
            }
        } catch (_) { /* fall through to the notice */ }
        if (typeof hooks.notify === 'function') hooks.notify(`${nameOf(value)} is not in the workspace any more.`, 'info');
    }

    async function exists(path) {
        try {
            const response = await fetch(rawUrl(path), {method: 'HEAD'});
            return response.ok;
        } catch (_) {
            return false;
        }
    }

    // ── files a turn produced ────────────────────────────────────────
    // The listed files and what tells one version of each from another. With
    // `since` (the server's clock, in seconds) the files changed from then on
    // are left out: what is left was there before that moment. A second is
    // allowed for file systems that keep times to the second.
    function treeSnapshot(since) {
        if (!tree.known) return null;
        if (!since) return new Map(tree.paths);
        const earlier = new Map();
        for (const [path, stamp] of tree.paths) {
            if (!(tree.times.get(path) >= since - 1)) earlier.set(path, stamp);
        }
        return earlier;
    }

    const NOISE = /(^|\/)(\.[^/]+|__pycache__|node_modules)(\/|$)|\.(pyc|pyo|tmp|lock)$/i;
    // Copanion's own records, which change on every turn: a session's state
    // and command logs, the plan and history at the top of a task's or a
    // subagent's folder, and the receipts of subagent reports.
    const RECORDS = new RegExp(
        '(^|/)sessions/[^/]+/(?:(?:context|execution|status)(?:\\.previous)?\\.json$|(?:cmd_output|tool_results)/)'
        + '|(^|/)workspaces/(?:[^/]+/subagents/)*[^/]+/(?:plan\\.json|task\\.json|turns\\.jsonl)$'
        + '|/subagent_reports/[^/]+\\.receipt\\.json$');
    const CHIP_RANK = {html: 0, markdown: 0, pdf: 0, image: 1, svg: 1, table: 1, video: 1, audio: 1, code: 2, binary: 3};

    // Not the task's own work: tool state (dot names, caches) and Copanion's
    // records. They never count as files a turn made.
    function isQuiet(path) {
        const value = String(path || '');
        return NOISE.test(value) || RECORDS.test(value);
    }

    // Files that are new or different since `before` (a treeSnapshot), plus
    // the ones a write was reported for. Most worth opening first.
    function changedSince(before, reported) {
        const found = new Set();
        for (const path of reported || []) {
            if (path) found.add(path);
        }
        if (before && tree.known) {
            for (const [path, stamp] of tree.paths) {
                if (before.get(path) !== stamp && !isQuiet(path)) found.add(path);
            }
        }
        const rank = path => {
            const kind = EXT_KIND[extOf(path)] || 'code';
            return CHIP_RANK[kind] === undefined ? 2 : CHIP_RANK[kind];
        };
        // Copanion copies what it hands over into the task's deliverables
        // folder. Offer such a file once, as the copy there, and before the
        // working files around it.
        const handedOver = new Set([...found].filter(isDelivered).map(twinKey));
        return [...found]
            .filter(path => isDelivered(path) || !handedOver.has(twinKey(path)))
            .sort((a, b) =>
                Number(isDelivered(b)) - Number(isDelivered(a))
                || rank(a) - rank(b)
                || String(tree.paths.get(b) || '').localeCompare(String(tree.paths.get(a) || '')));
    }

    function isDelivered(path) {
        return /(^|\/)deliverables\//.test(path);
    }

    // Two listed files with one name and one size: a file and its copy.
    function twinKey(path) {
        return `${nameOf(path)}|${String(tree.paths.get(path) || '').split('|').pop()}`;
    }

    function chips(paths) {
        const list = (paths || []).filter(Boolean);
        const row = document.createElement('div');
        row.className = 'message-files';
        row.innerHTML = list.map((path, index) =>
            `<button type="button" class="file-chip" ${index < CHIP_LIMIT ? '' : 'hidden '}data-open-file="${esc(path)}" title="${esc(displayPath(path))}">`
            + icon(EXT_KIND[extOf(path)] || 'code')
            + `<span class="file-chip-name">${esc(nameOf(path))}</span></button>`).join('')
            + (list.length > CHIP_LIMIT
                ? `<button type="button" class="file-chip file-chip-more" data-more-files>${list.length - CHIP_LIMIT} more</button>`
                : '');
        return row;
    }

    // ── clicks ───────────────────────────────────────────────────────
    document.addEventListener('click', event => {
        const target = event.target instanceof Element ? event.target : null;
        if (!target) return;
        const closeButton = target.closest('.file-tab-close');
        if (closeButton) { close(closeButton.parentElement.dataset.path); return; }
        const tabButton = target.closest('.file-tab-open');
        if (tabButton) { activate(tabButton.parentElement.dataset.path); return; }
        const modeButton = target.closest('#viewerModes [data-mode]');
        if (modeButton) { setMode(modeButton.dataset.mode); return; }
        if (target.closest('.viewer-retry')) {
            const tab = current();
            if (tab) load(tab);
            return;
        }
        const zoomButton = target.closest('#viewerZoom [data-zoom]');
        if (zoomButton) {
            const tab = current();
            const way = Number(zoomButton.dataset.zoom);
            if (tab) setZoom(way ? window.Zoom.step(tab.zoom, way) : 1, null);
            return;
        }
        if (target.closest('#viewerOpenBtn')) {
            const tab = current();
            if (tab) window.open(rawUrl(tab.path), '_blank', 'noopener');
            return;
        }
        // A link inside a rendered Markdown file to another workspace file.
        const fileLink = target.closest('[data-open-file]');
        if (fileLink) {
            if (event.metaKey || event.ctrlKey || event.shiftKey) return;
            event.preventDefault();
            open(fileLink.dataset.openFile);
            return;
        }
        const toolLink = target.closest('[data-tool-path]');
        if (toolLink) {
            event.preventDefault();
            openToolPath(toolLink.dataset.toolPath);
            return;
        }
        const more = target.closest('[data-more-files]');
        if (more) {
            const rest = [...more.parentElement.querySelectorAll('[hidden]')];
            rest.forEach(chip => { chip.hidden = false; });
            more.remove();
            if (rest[0]) rest[0].focus({preventScroll: true});
        }
    });

    document.addEventListener('auxclick', event => {
        if (event.button !== 1 || !(event.target instanceof Element)) return;
        const node = event.target.closest('.file-tab');
        if (node) { event.preventDefault(); close(node.dataset.path); }
    });

    document.addEventListener('keydown', event => {
        if (event.key !== 'Enter' && event.key !== ' ') return;
        const target = event.target instanceof Element ? event.target : null;
        if (target && target.matches('code.file-ref[data-open-file]')) {
            event.preventDefault();
            open(target.dataset.openFile);
        }
    });

    // ── panel width ──────────────────────────────────────────────────
    // The panel shares a row with the chat column. The chat column keeps
    // 400 px of it and the panel is never narrower than 360 px; the page's
    // tokens say so where it has them.
    function lengthToken(name, fallback) {
        const value = parseFloat(getComputedStyle(document.documentElement).getPropertyValue(name));
        return Number.isFinite(value) ? value : fallback;
    }
    function clampWidth(panel, width) {
        const row = panel.parentElement;
        const shared = row ? row.getBoundingClientRect().width : window.innerWidth;
        const most = Math.floor(shared - lengthToken('--chat-min-width', 400));
        return Math.max(lengthToken('--panel-min-width', 360), Math.min(most, Math.round(width)));
    }
    function applyWidth(panel, width) {
        if (width) panel.style.setProperty('--panel-width', `${clampWidth(panel, width)}px`);
        else panel.style.removeProperty('--panel-width');
        // The styles use a chosen width only where the panel has a column of its own.
        panel.classList.toggle('is-sized', !!width);
    }
    function storedWidth() {
        try { return Number(localStorage.getItem(STORE_WIDTH)) || 0; } catch (_) { return 0; }
    }
    function storeWidth(width) {
        try {
            if (width) localStorage.setItem(STORE_WIDTH, String(width));
            else localStorage.removeItem(STORE_WIDTH);
        } catch (_) { /* private mode: the width lasts for this page only */ }
    }

    function attachResizer() {
        const panel = byId('rightPanel');
        if (!panel || panel.querySelector('.right-panel-resizer')) return;
        const handle = document.createElement('div');
        handle.className = 'right-panel-resizer';
        handle.setAttribute('role', 'separator');
        handle.setAttribute('aria-orientation', 'vertical');
        handle.setAttribute('aria-label', 'Resize the panel');
        handle.tabIndex = 0;
        panel.prepend(handle);
        applyWidth(panel, storedWidth());

        let dragging = false;
        let moved = false;
        // From the panel's edge to the point where the handle was taken, so
        // the edge does not jump to the pointer when the drag starts.
        let grip = 0;
        let startX = 0;
        const widthAt = event => panel.getBoundingClientRect().right - event.clientX + grip;
        handle.addEventListener('pointerdown', event => {
            if (event.button !== 0) return;
            dragging = true;
            moved = false;
            startX = event.clientX;
            grip = startX - panel.getBoundingClientRect().left;
            handle.setPointerCapture(event.pointerId);
            document.body.classList.add('is-resizing-panel');
            event.preventDefault();
        });
        handle.addEventListener('pointermove', event => {
            if (!dragging) return;
            // A click with an unsteady hand is still a click.
            if (!moved && Math.abs(event.clientX - startX) < 3) return;
            moved = true;
            applyWidth(panel, widthAt(event));
        });
        const finish = () => {
            if (!dragging) return;
            dragging = false;
            // A click without a drag leaves the width as it was.
            if (moved) storeWidth(Math.round(panel.getBoundingClientRect().width));
            document.body.classList.remove('is-resizing-panel');
        };
        handle.addEventListener('pointerup', finish);
        handle.addEventListener('pointercancel', finish);
        // The handle goes away under the pointer when the window gets too
        // narrow for two columns.
        handle.addEventListener('lostpointercapture', finish);
        handle.addEventListener('dblclick', () => { applyWidth(panel, 0); storeWidth(0); });
        handle.addEventListener('keydown', event => {
            if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
            event.preventDefault();
            const next = clampWidth(panel, panel.getBoundingClientRect().width + (event.key === 'ArrowLeft' ? 24 : -24));
            applyWidth(panel, next);
            storeWidth(next);
        });
        // The stored width is what the user asked for; a narrower window
        // gives less of it, and a wider one gives it back.
        window.addEventListener('resize', () => {
            const width = storedWidth();
            if (width) applyWidth(panel, width);
        });
    }

    function attach(given) {
        hooks = given || {};
        attachResizer();
        attachTabStrip();
        attachZoom();
        renderTabs();
    }

    window.Preview = {
        attach, open, openToolPath, close, setMode, fileChanged,
        renderActive, updateContent, snapshot, restore, reset,
        noteTree, linkify, treeSnapshot, changedSince, chips,
        isQuiet,
        activePath: () => activePath,
    };
})();
