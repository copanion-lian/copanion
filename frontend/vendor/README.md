# Bundled third-party files

The web UI has no build step, so the small libraries and fonts every page
needs are checked in here and served from `/chat-static/vendor/`.

Two larger ones are used only at times and come from a CDN when they are
needed, each at an exact version: pdf.js when a PDF is opened (`pdf_view.js`),
CodeMirror when a file is edited (`app.js`). Without them a PDF opens in the
browser's own viewer and the editor is a plain text box.

| File | What it is | Version | Licence |
| --- | --- | --- | --- |
| `marked.min.js` | Markdown parser ([markedjs/marked](https://github.com/markedjs/marked)) | 15.0.12 | MIT, `marked-LICENSE.md` |
| `purify.min.js` | HTML sanitiser ([cure53/DOMPurify](https://github.com/cure53/DOMPurify)) | 3.5.2 | Apache-2.0 or MPL-2.0, `purify-LICENSE.txt` |
| `highlight.min.js` | Syntax highlighter, "common" language build ([highlightjs/highlight.js](https://github.com/highlightjs/highlight.js)) | 11.13.0 | BSD-3-Clause, `highlight-LICENSE.txt` |
| `fonts/InstrumentSans-latin-wght-normal.woff2`, `fonts/InstrumentSans-latin-wght-italic.woff2` | Instrument Sans, variable weight, Latin subset ([Instrument/instrument-sans](https://github.com/Instrument/instrument-sans)) | Fontsource build | SIL OFL 1.1, `fonts/InstrumentSans-LICENSE.txt` |
| `fonts/Newsreader-latin-wght-normal.woff2` | Newsreader, variable weight, Latin subset ([productiontype/Newsreader](https://github.com/productiontype/Newsreader)) | Fontsource build | SIL OFL 1.1, `fonts/Newsreader-LICENSE.txt` |

## Where the files came from

Downloaded on 2026-12-21 from jsDelivr, unmodified:

- `https://cdn.jsdelivr.net/npm/marked/marked.min.js`
- `https://cdn.jsdelivr.net/npm/dompurify/dist/purify.min.js`
- `https://cdn.jsdelivr.net/gh/highlightjs/cdn-release/build/highlight.min.js`
- `https://cdn.jsdelivr.net/fontsource/fonts/instrument-sans:vf@latest/latin-wght-normal.woff2`
- `https://cdn.jsdelivr.net/fontsource/fonts/instrument-sans:vf@latest/latin-wght-italic.woff2`
- `https://cdn.jsdelivr.net/fontsource/fonts/newsreader:vf@latest/latin-wght-normal.woff2`

The version of each script is the one printed in the comment at the top of the
file.

## Updating

Replace the file, keep its licence file next to it, update the table above,
and bump the `?v=` value on the matching `<script>` tag in `index.html`.

`markdown.js` is the only code that calls these libraries. It renders model
output with marked, shows raw HTML in that output as text, and passes the
result through DOMPurify before it reaches the page.
