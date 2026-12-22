// A PDF drawn in the side panel with pdf.js.
//
// The browser's own PDF viewer runs as a separate program inside its frame:
// the page is not told about a pinch over it, so the whole app zoomed
// instead. Drawing the PDF here lets it zoom by itself. The library is large,
// so it is not part of the app: it comes from a CDN when a PDF is opened, and
// without it the panel shows the browser's own viewer. Its stylesheet is left out: that one styles
// names such as .sidebar and .dialog for the whole page. The few rules the
// pages need are in styles.css, under .pdf-scroll.
(function () {
    'use strict';

    // One exact version, and the hash of each script: the browser refuses a
    // file that is not the one tested here. A new version needs new hashes:
    //   curl -s <address> | openssl dgst -sha384 -binary | base64
    const BASE = 'https://cdn.jsdelivr.net/npm/pdfjs-dist@6.5.438/';
    const SCRIPTS = {
        core: ['legacy/build/pdf.min.mjs', 'sha384-8Nzt4NtLKsO5Ksqwrdc+JzLh0297H8590bi0lcBPKcMRxReio/DNZsRsiBMZydqe'],
        worker: ['legacy/build/pdf.worker.min.mjs', 'sha384-h2OX4gf3I6e1sZFfB/7wpAKzqaygzUba1e7GWT5x1gZqWrNDRIrSERQHlEFPSfu+'],
        viewer: ['legacy/web/pdf_viewer.mjs', 'sha384-ERMyhDGHCfyzFAbklIRO4n+24s4k46tLmyhYN2LPwiPN8poJIsSeqOcTVPbxwlMC'],
    };
    const ANSWER_MS = 8000;      // for the CDN to answer at all: some networks swallow the request
    const DOWNLOAD_MS = 90000;   // for the scripts, about 700 KB
    let library = null;
    let loaded = false;

    async function get(path, limit, options) {
        const late = new AbortController();
        const timer = setTimeout(() => late.abort(), limit);
        try {
            const response = await fetch(BASE + path, {signal: late.signal, referrerPolicy: 'no-referrer', ...options});
            if (!response.ok) throw new Error(`HTTP ${response.status} for ${path}`);
            return await response.blob();
        } finally {
            clearTimeout(timer);
        }
    }

    // The address of a checked copy of the script.
    async function script([path, integrity]) {
        return URL.createObjectURL(await get(path, DOWNLOAD_MS, {integrity}));
    }

    function load() {
        if (!library) {
            library = (async () => {
                await get('package.json', ANSWER_MS);
                const [coreUrl, workerUrl, viewerUrl] = await Promise.all(
                    [SCRIPTS.core, SCRIPTS.worker, SCRIPTS.viewer].map(script));
                const core = await import(coreUrl);
                core.GlobalWorkerOptions.workerSrc = workerUrl;
                globalThis.pdfjsLib = core;   // pdf_viewer.mjs looks for it there
                const viewer = await import(viewerUrl);
                loaded = true;
                return {core, viewer};
            })().catch(error => {
                library = null;   // the next PDF tries again
                throw error;
            });
        }
        return library;
    }

    // options: {
    //   url, zoom                 zoom 1 fits the page to the panel's width
    //   place                     what place() returned, to open there again
    //   onPage(page, pages)       the page in view changed
    //   onFail(error)             it cannot be drawn here
    // }
    function create(options) {
        const element = document.createElement('div');
        element.className = 'pdf-view';
        const container = document.createElement('div');
        container.className = 'pdf-scroll';
        container.tabIndex = 0;
        const pages = document.createElement('div');
        pages.className = 'pdfViewer';
        container.appendChild(pages);
        const waiting = document.createElement('div');
        waiting.className = 'canvas-empty';
        waiting.innerHTML = loaded ? '<p>Loading…</p>'
            : '<p>Loading…</p><p class="canvas-empty-hint">The first PDF also downloads the viewer.</p>';
        element.append(container, waiting);

        const ended = new AbortController();
        let zoom = options.zoom || 1;
        let fit = 0;          // the scale that fits the page's width
        let width = 0;        // the panel's width `fit` was worked out for
        let task = null;
        let viewer = null;
        let ready = false;

        function measure() {
            viewer.currentScaleValue = 'page-width';
            fit = viewer.currentScale;
            width = container.clientWidth;
        }
        function apply(point, delay) {
            if (zoom === 1) {   // exactly the width, with no rounding
                viewer.currentScaleValue = 'page-width';
                return;
            }
            const factor = fit * zoom / viewer.currentScale;
            if (Math.abs(factor - 1) < 0.001) return;
            viewer.updateScale({
                scaleFactor: factor,
                drawingDelay: delay,
                origin: point ? [point.x, point.y] : undefined,
            });
        }
        // Where the reader is: the page, and how far down it.
        function place() {
            if (!ready) return options.place || null;
            const page = viewer.getPageView(viewer.currentPageNumber - 1);
            if (!page || !page.div.offsetHeight) return null;
            return {
                page: viewer.currentPageNumber,
                down: (container.scrollTop - page.div.offsetTop) / page.div.offsetHeight,
            };
        }
        function goTo(spot) {
            const page = spot && viewer.getPageView(Math.min(spot.page, viewer.pagesCount) - 1);
            if (page) container.scrollTop = page.div.offsetTop + spot.down * page.div.offsetHeight;
        }

        const watcher = new ResizeObserver(() => {
            // Hidden behind another tab, there is no width to fit.
            if (!ready || !container.clientWidth || container.clientWidth === width) return;
            const spot = place();
            measure();
            apply(null, 200);
            goTo(spot);
        });

        (async () => {
            const {core, viewer: parts} = await load();
            if (ended.signal.aborted) return;
            const eventBus = new parts.EventBus();
            const linkService = new parts.PDFLinkService({
                eventBus,
                externalLinkTarget: parts.LinkTarget.BLANK,
                externalLinkRel: 'noopener noreferrer nofollow',
            });
            viewer = new parts.PDFViewer({
                container, viewer: pages, eventBus, linkService,
                annotationMode: core.AnnotationMode.ENABLE,
                removePageBorders: true,
                enableSelectionRendering: false,
                abortSignal: ended.signal,
            });
            linkService.setViewer(viewer);
            eventBus.on('pagesinit', () => {
                if (ended.signal.aborted) return;
                waiting.remove();
                measure();
                apply(null, 0);
                ready = true;
                goTo(options.place);
                options.onPage(viewer.currentPageNumber, viewer.pagesCount);
            });
            eventBus.on('pagechanging', event => {
                if (ready) options.onPage(event.pageNumber, viewer.pagesCount);
            });
            task = core.getDocument({
                url: options.url,
                cMapUrl: `${BASE}cmaps/`,
                standardFontDataUrl: `${BASE}standard_fonts/`,
                wasmUrl: `${BASE}wasm/`,
            });
            const pdf = await task.promise;
            if (ended.signal.aborted) return;
            viewer.setDocument(pdf);
            linkService.setDocument(pdf, null);
            watcher.observe(container);
        })().catch(error => {
            if (!ended.signal.aborted) options.onFail(error);
        });

        return {
            element,
            place,
            setZoom(value, point) {
                zoom = value;
                if (ready) apply(point, 250);
            },
            destroy() {
                ended.abort();
                watcher.disconnect();
                if (viewer) viewer.setDocument(null);
                if (task) task.destroy();
            },
        };
    }

    window.PdfView = {create};
})();
