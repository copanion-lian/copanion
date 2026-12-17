"""Local steering design preview. Run: python scripts/preview_steering.py --port 8001.

Uses the real frontend host and skill templates, with synthetic test content.
No model or research session is contacted; Submit only echoes its payload.
"""
import argparse
import hashlib
import json
import re
import runpy
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
TEMPLATES = ROOT / "skills/iai-l4-auto-research-steering-renderer/templates"
FIXTURES = ROOT / "tests/fixtures/steering"


def preview_data():
    sources = list(TEMPLATES.glob("*")) + list(FIXTURES.glob("*")) + [
        FRONTEND / "app.js", FRONTEND / "styles.css", FRONTEND / "steering-preview.html", Path(__file__),
        ROOT / "skills/iai-l4-research-progress-renderer/scripts/report-shell.css",
        TEMPLATES.parent / "scripts/load_steering_template.py", ROOT / "src/copanion/tools/steering_shell.py",
    ]
    revision = hashlib.sha256(b"".join(p.read_bytes() for p in sorted(sources))).hexdigest()
    compose = runpy.run_path(str(ROOT / "src/copanion/tools/steering_shell.py"))["compose_steering_shell"]
    widgets = {}
    for kind in ("scope", "evidence"):
        widgets[kind] = {
            "widget_id": f"preview-{kind}", "invocation_id": revision,
            "render_mode": "generated", "height": 720,
            "widget_type": "structured_form" if kind == "scope" else "review_list",
            "planner_id": "research-topic-scope" if kind == "scope" else "research-literature-evidence",
            "title": "Confirm the research scope" if kind == "scope" else "Select papers for review",
            "interaction_goal": "Preview the shared steering template",
            "display": {
                "summary": "Confirm the proposed scope or request changes before research continues." if kind == "scope" else "Review each candidate, choose an action, then submit your selection.",
                "warnings": [],
                "papers": [
                    {"id": "P1", "title": "Baseline approach", "relevance": "Reference method for comparison.", "reading_status": "Illustrative preview content"},
                    {"id": "P2", "title": "Alternative approach", "relevance": "A candidate mechanism worth comparing.", "reading_status": "Illustrative preview content"},
                ],
                "evidence": [{"label": "Source reference", "reference": "papers/P1.json", "note": "Preview only — no document is fetched."}],
            },
            "controls": [],
            "expected_return": {"decision": "", "revision_request": "", "freeform_note": ""} if kind == "scope" else {"decision": "", "keep_paper_ids": [], "drop_paper_ids": [], "notes": ""},
            "html": (FIXTURES / f"{kind}.example.html").read_text(),
            "css": "",
            "js": (FIXTURES / f"{kind}.example.js").read_text(),
        }
    # Deliberately minimal placeholder content; the production template is empty.
    widgets["scope"]["html"] = (
        '<fieldset class="iai-steering-group"><legend>Proposed direction</legend>'
        '<div class="iai-steering-grid">'
        '<label class="iai-steering-choice"><input type="radio" name="decision" value="approve" required>'
        '<span><strong>Keep the proposal</strong><p class="iai-steering-help">Continue with this direction.</p></span></label>'
        '<label class="iai-steering-choice"><input type="radio" name="decision" value="revise">'
        '<span><strong>Adjust the proposal</strong><p class="iai-steering-help">Choose a different direction.</p></span></label>'
        '</div></fieldset>'
    )
    widgets["scope"]["expected_return"] = {"decision": ""}
    widgets["scope"]["js"] = """
        window.configureSteering({
            collectValues: () => ({decision: document.querySelector('input[name="decision"]:checked')?.value || ''}),
            validateValues: values => values.decision ? '' : 'Choose a direction.'
        });
    """
    widgets["scope"]["display"]["evidence"] = []
    return {"revision": revision, "widgets": {kind: compose(widget) for kind, widget in widgets.items()}}


HOST_SCRIPT = """
<script>
window.renderPreview = (widget, theme) => {
    clearProgressWidgetHosts();
    state.messages = []; state.sessionId = 'design-preview'; state.theme = theme;
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.background = 'transparent';
    messagesContainer.innerHTML = '';
    document.body.replaceChildren(messagesContainer);
    messagesContainer.style.cssText = 'padding:0;overflow:visible;background:transparent';
    document.body.style.cssText = 'display:block;overflow:hidden;background:transparent;height:auto';
    state.ws = {readyState:WebSocket.OPEN, send: raw => {
        const result = JSON.parse(raw);
        parent.postMessage({type:'preview-return', result}, location.origin);
        // Match the asynchronous acknowledgement from a real WebSocket.
        setTimeout(() => updateIaiWidget({...result, type:'iai_widget_resolved'}), 0);
    }};
    handleIaiWidget({widget, stream_id:'preview-stream'});
    const message = document.querySelector('.iai-widget-message');
    message.style.cssText = 'margin:0;padding:0;max-width:none;animation:none';
    const resize = () => parent.postMessage({type:'preview-height', height:document.body.scrollHeight}, location.origin);
    new ResizeObserver(resize).observe(message);
    resize();
};
</script>
"""


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FRONTEND), **kwargs)

    def send_data(self, content, mime):
        body = content.encode()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/preview-data":
            self.send_data(json.dumps(preview_data()), "application/json")
        elif path == "/host":
            html = (FRONTEND / "index.html").read_text()
            # Do not initialize the chat app or connect a WebSocket in this preview.
            guard = "<script>const originalAdd=document.addEventListener.bind(document);document.addEventListener=(type,...args)=>{if(type!=='DOMContentLoaded') originalAdd(type,...args);};</script>"
            html = html.replace("<head>", "<head>" + guard)
            html = re.sub(r'<link[^>]*fonts\.google[^>]*>', '', html)
            html = html.replace("</body>", HOST_SCRIPT + "</body>")
            self.send_data(html, "text/html; charset=utf-8")
        elif path in {"/", "/scope", "/evidence"}:
            self.send_data((FRONTEND / "steering-preview.html").read_text(), "text/html; charset=utf-8")
        else:
            self.path = path.removeprefix("/chat-static")
            super().do_GET()

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()
    print(f"Steering preview: http://{args.host}:{args.port}/", flush=True)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()
