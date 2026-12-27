// Markdown rendering for the transcript and the file viewer.
//
// Uses marked (parser), DOMPurify (sanitiser) and highlight.js
// (code colouring). Raw HTML written by the model is shown as text, never
// executed or rendered. The libraries come from a CDN: until they are here
// the text is shown as it was written, and stays so if they never come.
(function () {
    'use strict';

    function escapeText(text) {
        return String(text == null ? '' : text)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#039;');
    }

    // app.js owns the URL rules (agent file paths, /download links). It is
    // loaded after this file, so look the helpers up at call time.
    function fixImage(url) {
        return typeof window.fixImageUrl === 'function' ? window.fixImageUrl(url) : url;
    }
    function fixLink(url) {
        return typeof window.normalizeInternalUrl === 'function' ? window.normalizeInternalUrl(url) : url;
    }

    // Set while a workspace file is rendered for the side panel: the folder
    // the file is in, relative to the workspace base. Relative links and
    // images in the file then point at the files next to it.
    let fileDir = null;
    function besideFile(url) {
        const value = String(url || '');
        if (fileDir === null || !value || /^[a-z][a-z0-9+.-]*:/i.test(value) || /^[/#?]/.test(value)) return '';
        const cut = value.search(/[?#]/);
        const pathPart = cut < 0 ? value : value.slice(0, cut);
        const rest = cut < 0 ? '' : value.slice(cut);
        let decoded = pathPart;
        try { decoded = decodeURIComponent(pathPart); } catch (_) { /* keep it as written */ }
        const parts = [];
        for (const part of (fileDir ? fileDir + '/' + decoded : decoded).split('/')) {
            if (!part || part === '.') continue;
            if (part === '..') {
                if (!parts.length) return '';
                parts.pop();
            } else parts.push(part);
        }
        if (!parts.length) return '';
        return '/workspace/raw/' + parts.map(encodeURIComponent).join('/') + rest;
    }

    let configured = false;
    function configure() {
        if (configured) return true;
        if (!window.marked || !window.DOMPurify) return false;
        window.marked.use({
            gfm: true,
            breaks: true,
            // Rewrite URLs before sanitising: the sanitiser drops schemes it
            // does not know (for example "sandbox:/tmp/plot.png").
            walkTokens(token) {
                if (token.type === 'image' && token.href) token.href = besideFile(token.href) || fixImage(token.href);
                else if (token.type === 'link' && token.href) token.href = besideFile(token.href) || fixLink(token.href);
            },
            renderer: {
                html(token) {
                    const raw = typeof token === 'string' ? token : (token.text || token.raw || '');
                    return escapeText(raw);
                },
            },
        });
        configured = true;
        return true;
    }

    const SANITIZE = {
        USE_PROFILES: {html: true},
        FORBID_TAGS: ['style', 'form', 'input', 'button', 'textarea', 'select', 'option', 'iframe', 'object', 'embed', 'video', 'audio'],
        FORBID_ATTR: ['style', 'id', 'name'],
    };

    function colour(code) {
        const match = /(?:^|\s)language-([\w+#.-]+)/.exec(code.className || '');
        const lang = match ? match[1].toLowerCase() : '';
        if (!lang || !window.hljs || !window.hljs.getLanguage(lang)) return;
        try {
            code.innerHTML = window.hljs.highlight(code.textContent, {language: lang, ignoreIllegals: true}).value;
            code.classList.add('hljs');
        } catch (_) { /* keep the plain text */ }
    }

    function decorate(root, opts) {
        root.querySelectorAll('a[href]').forEach(a => {
            a.setAttribute('target', '_blank');
            a.setAttribute('rel', 'noopener noreferrer');
            // A link to another workspace file opens it in the side panel.
            const match = typeof opts.fileDir === 'string' ? /^\/workspace\/raw\/([^?#]+)/.exec(a.getAttribute('href')) : null;
            if (match) {
                try { a.dataset.openFile = decodeURIComponent(match[1]); } catch (_) { /* leave it a plain link */ }
            }
        });
        root.querySelectorAll('img').forEach(img => {
            img.classList.add(opts.imageClass || 'chat-image');
            img.setAttribute('loading', 'lazy');
            img.setAttribute('title', 'Click to enlarge');
        });
        root.querySelectorAll('table').forEach(table => {
            if (table.parentElement && table.parentElement.classList.contains('table-wrap')) return;
            const wrap = document.createElement('div');
            wrap.className = 'table-wrap';
            table.replaceWith(wrap);
            wrap.appendChild(table);
        });
        root.querySelectorAll('pre > code').forEach(code => {
            colour(code);
            if (opts.copyButtons !== false) {
                const button = document.createElement('button');
                button.type = 'button';
                button.className = 'code-copy-btn';
                button.textContent = 'Copy';
                code.parentElement.appendChild(button);
            }
        });
    }

    // Returns an HTML string that is safe to assign to innerHTML.
    function renderMarkdown(text, opts) {
        opts = opts || {};
        const source = String(text == null ? '' : text);
        if (!source) return '';
        if (!configure()) {
            return `<div class="md-plain" data-opts="${escapeText(JSON.stringify(opts))}">${escapeText(source)}</div>`;
        }
        let html;
        fileDir = typeof opts.fileDir === 'string' ? opts.fileDir : null;
        try {
            html = window.marked.parse(source);
        } catch (error) {
            console.warn('Markdown parse failed, showing plain text:', error);
            return escapeText(source).replace(/\n/g, '<br>');
        } finally {
            fileDir = null;
        }
        const holder = document.createElement('div');
        holder.appendChild(window.DOMPurify.sanitize(html, {...SANITIZE, RETURN_DOM_FRAGMENT: true}));
        decorate(holder, opts);
        return holder.innerHTML;
    }

    // A library has arrived: render what was shown without it.
    document.addEventListener('load', event => {
        if (event.target.tagName !== 'SCRIPT' || !configure()) return;
        document.querySelectorAll('.md-plain').forEach(el => {
            el.outerHTML = renderMarkdown(el.textContent, JSON.parse(el.dataset.opts));
        });
        document.querySelectorAll('.message-content pre > code[class*="language-"]:not(.hljs)').forEach(colour);
    }, true);

    // Colour a block of source code. Returns an HTML string.
    function highlightCode(text, language) {
        const source = String(text == null ? '' : text);
        const lang = String(language || '').toLowerCase();
        if (lang && window.hljs && window.hljs.getLanguage(lang)) {
            try {
                return window.hljs.highlight(source, {language: lang, ignoreIllegals: true}).value;
            } catch (_) { /* fall through */ }
        }
        return escapeText(source);
    }

    document.addEventListener('click', event => {
        const target = event.target;
        if (!(target instanceof Element)) return;
        const copy = target.closest('.code-copy-btn');
        if (copy) {
            const code = copy.parentElement && copy.parentElement.querySelector('code');
            if (!code || !navigator.clipboard) return;
            navigator.clipboard.writeText(code.textContent).then(() => {
                copy.textContent = 'Copied';
                setTimeout(() => { copy.textContent = 'Copy'; }, 1600);
            }).catch(() => {});
            return;
        }
        const image = target.closest('img.chat-image, img.step-image');
        if (image && typeof window.openImageModal === 'function') {
            window.openImageModal(image.currentSrc || image.src);
        }
    });

    window.renderMarkdown = renderMarkdown;
    window.highlightCode = highlightCode;
})();
