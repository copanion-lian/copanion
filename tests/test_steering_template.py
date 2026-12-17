"""Exercise the skill-loaded shell through the real widget host, without a model."""
import json
import base64
import re
import subprocess
import sys
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from copanion.tools.steering_shell import compose_steering_shell
from copanion.tools.iai_widget import RenderHtmlWidgetTool
from tests.test_iai_widget import widget_request
from tests.test_progress_card_frontend import _configure, _serve

ROOT = Path(__file__).resolve().parents[1]
LOADER = ROOT / "skills/iai-l4-auto-research-steering-renderer/scripts/load_steering_template.py"


def test_steering_reuses_report_css_and_brand_asset():
    report = ROOT / "skills/iai-l4-research-progress-renderer/scripts"
    template = json.loads(subprocess.check_output([sys.executable, str(LOADER)], text=True))
    assert template["css"].startswith((report / "report-shell.css").read_text())
    logo = re.search(r'src="data:image/png;base64,([^"]+)"', (report / "report-shell.html").read_text()).group(1)
    assert (ROOT / "frontend/assets/report-brand.png").read_bytes() == base64.b64decode(logo)


def template_request(kind, assembled=True):
    fixtures = ROOT / "tests/fixtures/steering"
    request = widget_request("structured_form" if kind == "scope" else "review_list")
    request.update(
        height=720,
        html=(fixtures / f"{kind}.example.html").read_text(),
        css="",
        js=(fixtures / f"{kind}.example.js").read_text(),
        expected_return=(
            {"decision": "", "revision_request": "", "freeform_note": ""}
            if kind == "scope" else
            {"decision": "", "keep_paper_ids": [], "drop_paper_ids": [], "notes": ""}
        ),
        display={
            "summary": "Review the proposed scope." if kind == "scope" else "Review the candidate evidence.",
            "warnings": ["This is a synthetic UI fixture, not a research result."],
            "papers": [
                {"id": "P1", "title": "Synthetic paper one", "relevance": "Baseline mechanism", "reading_status": "Abstract only"},
                {"id": "P2", "title": "Synthetic paper two", "relevance": "Alternative mechanism", "reading_status": "Abstract only"},
            ],
        },
    )
    if kind == "evidence":
        request["display"]["evidence"] = [
            {"label": "P1", "reference": "papers/P1.json", "note": "<b>Abstract only</b>"}
        ]
    return compose_steering_shell(request) if assembled else request


@pytest.mark.parametrize("kind", ["scope", "evidence"])
@pytest.mark.parametrize("theme,width", [("light", 1000), ("dark", 1000), ("light", 390), ("dark", 390)])
def test_steering_template_layout_and_returns(kind, theme, width):
    request = template_request(kind)
    assert RenderHtmlWidgetTool().validate_input(template_request(kind, assembled=False)) is None
    server, thread = _serve()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": width, "height": 1000})
            page.set_default_timeout(5000)
            page.add_init_script(f"if (window === window.top) localStorage.setItem('theme', {json.dumps(theme)})")
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            _configure(page)
            request["render_mode"] = "generated"
            page.evaluate("widget => handleIaiWidget({widget, stream_id:'template-test'})", request)
            frame = page.frame_locator(".iai-steering-frame")
            logo = page.locator('.iai-widget-header .shell-brand img')
            assert logo.get_attribute('alt') == 'Copanion'
            page.wait_for_function("document.querySelector('.shell-brand img').naturalWidth > 0")
            submit = frame.get_by_role("button", name="Submit", exact=True)
            assert submit.is_enabled()
            assert frame.locator(".shell-composer #iai-steering-submit").count() == 0
            assert frame.locator(".iai-steering-submit-row button").all_text_contents() == ["Dismiss", "Submit"]
            assert frame.locator(".iai-steering-footer #iai-steering-status").inner_text() == "Waiting for your input"
            assert page.locator(".iai-widget-status").is_hidden()
            assert frame.locator("#iai-steering-evidence").is_visible() == (kind == "evidence")
            expected_surface = "rgb(255, 255, 255)" if theme == "light" else "rgb(17, 17, 22)"
            assert frame.locator(".iai-steering-content").evaluate(
                "el => getComputedStyle(el).backgroundColor"
            ) == expected_surface
            # Long content must remain fully visible inside the resized iframe.
            frame.locator("#iai-steering-fields").evaluate("el => { const space=document.createElement('div'); space.style.height='1000px'; el.appendChild(space); }")
            page.wait_for_function("document.querySelector('.iai-steering-frame').getBoundingClientRect().height > 1000")
            assert frame.locator(".iai-steering-content").evaluate("el => el.scrollHeight <= el.clientHeight + 1")
            assert frame.locator(".iai-steering-footer").evaluate(
                "el => el.getBoundingClientRect().bottom <= innerHeight + 1"
            )
            assert frame.locator("body").evaluate("el => el.scrollWidth <= innerWidth")
            # Restore normal fixture length for interaction checks.
            frame.locator("#iai-steering-fields > div").last.evaluate("el => el.remove()")
            note = "  Focus on practical comparisons.\nKeep this context.  "
            frame.locator("#iai-steering-feedback").fill(note)
            if kind == "scope":
                frame.locator("input[value=revise]").check()
                submit.click()
                assert frame.get_by_role("alert").inner_text() == "Describe the requested revision."
                assert page.evaluate("window.__progressPayloads.length") == 0
                frame.locator("#revision-request").fill("Limit the study to one GPU.")
            else:
                frame.locator("#iai-steering-evidence summary").click()
                assert frame.locator("#iai-steering-evidence-list b").count() == 0
                frame.get_by_role("button", name="papers/P1.json", exact=True).click()
                assert frame.get_by_role("dialog").is_visible()
                assert frame.locator("#iai-steering-source-note").inner_text() == "<b>Abstract only</b>"
                assert frame.locator("#iai-steering-source-note b").count() == 0
                frame.get_by_role("button", name="Close", exact=True).click()
                assert frame.get_by_role("button", name="← Previous", exact=True).is_disabled()
                assert frame.locator(".iai-paper-title").inner_text() == "Synthetic paper one"
                frame.get_by_label("P1 Keep", exact=True).check()
                frame.get_by_role("button", name="Next →", exact=True).click()
                assert frame.locator(".iai-paper-title").inner_text() == "Synthetic paper two"
                assert frame.get_by_role("button", name="Next →", exact=True).is_disabled()
                frame.get_by_label("P2 Drop", exact=True).check()
                frame.get_by_role("button", name="← Previous", exact=True).click()
                assert frame.get_by_label("P1 Keep", exact=True).is_checked()
                frame.get_by_role("button", name="Next →", exact=True).click()
                assert frame.get_by_label("P2 Drop", exact=True).is_checked()
                assert frame.locator(".iai-paper-counts").inner_text() == "1 keep · 1 drop · 0 unchanged"
                assert page.evaluate("window.__progressPayloads.length") == 0
                assert frame.locator("#review-decision").count() == 0
            submit.click()
            page.wait_for_function("window.__progressPayloads.length === 1")
            response = page.evaluate("window.__progressPayloads[0]")
            assert response["freeform_note"] == note
            page.evaluate("response => updateIaiWidget(response)", response)
            frame.locator("#iai-steering-status", has_text="Submitted").wait_for()
            assert submit.is_disabled()
            assert page.evaluate("window.__progressPayloads.length") == 1
            assert set(response["values"]) == set(request["expected_return"])
            if kind == "scope":
                assert response["values"]["revision_request"] == "Limit the study to one GPU."
            else:
                assert response["values"]["decision"] == "approve"
                assert response["values"]["keep_paper_ids"] == ["P1"]
                assert response["values"]["drop_paper_ids"] == ["P2"]
            # A separate widget tests dismissal without transmitting decision fields.
            request["widget_id"] += "-dismiss"
            page.evaluate("widget => handleIaiWidget({widget, stream_id:'template-test'})", request)
            page.frame_locator(".iai-steering-frame").last.get_by_role("button", name="Dismiss").click()
            page.wait_for_function("window.__progressPayloads.length === 2")
            dismissed = page.evaluate("window.__progressPayloads[1]")
            assert dismissed["action"] == "dismiss" and dismissed["values"] == {}
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_reconnect_restores_pending_widget_status():
    request = template_request("scope")
    request["render_mode"] = "generated"
    server, thread = _serve()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            _configure(page)
            page.evaluate("widget => handleIaiWidget({widget, stream_id:'template-test'})", request)
            # Reconnect with no new task events, then restore an already-rendered widget.
            page.evaluate("""() => handleWebSocketMessage({
                type: 'subscribed', session_id: state.sessionId,
                stream_id: 'template-test', active: true, replay_count: 0,
                status_snapshot: {}
            })""")
            assert "Resuming" not in page.locator(".streaming-status").inner_text()
            page.evaluate("widget => handleIaiWidget({widget, stream_id:'template-test', pending:true})", request)
            assert page.locator(".streaming-status").inner_text() == "Waiting for your widget response"
            assert page.evaluate("stepsStatus.textContent") == "Waiting for your widget response"
            assert page.locator(".iai-widget-message").count() == 1
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("field,value", [
    ("html", "<form><p>Replacement shell</p></form>"),
    ("html", '<div id="iai-steering-fields">duplicate wrapper</div>'),
    ("html", "</div><p>Escape</p>"),
    ("html", '<p style="color:white">inline override</p>'),
    ("css", "} .iai-steering-footer {display:none} /*"),
    ("css", "@property --iai-surface {syntax:'<color>';inherits:true;initial-value:white}"),
    ("text", {"feedback_title": 7}),
])
def test_host_steering_rejects_invalid_content_payload(field, value):
    request = template_request("scope", assembled=False)
    request[field] = value
    assert RenderHtmlWidgetTool().validate_input(request)


def test_host_shell_preserves_theme_and_styles_with_generated_wording():
    request = template_request("scope", assembled=False)
    request["text"] = {
        "content_title": "Your research choices",
        "feedback_title": "<b>Additional context</b>",
        "feedback_label": "Anything to add?",
        "feedback_placeholder": "Your preferences",
        "submit_label": "Confirm choices",
    }
    request["html"] += '<button type="button" id="local-button">Local action</button>'
    request["css"] = """
        .iai-steering-footer, .shell-actions { background:white !important; margin:40px !important; }
        button { border-radius:99px !important; }
    """
    assert RenderHtmlWidgetTool().validate_input(request) is None
    assembled = compose_steering_shell(request)
    server, thread = _serve()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(color_scheme="light")
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            _configure(page)
            page.evaluate("widget => handleIaiWidget({widget, stream_id:'host-style-test'})", assembled)
            frame = page.frame_locator(".iai-steering-frame")
            assert frame.locator("#iai-steering-feedback-title").inner_text() == "<b>Additional context</b>"
            assert frame.locator("#iai-steering-feedback-title b").count() == 0
            assert frame.get_by_label("Anything to add? (optional)").count() == 1
            assert frame.get_by_role("button", name="Confirm choices").is_enabled()
            assert frame.locator("#local-button").evaluate("el => getComputedStyle(el).borderRadius") == "99px"
            assert frame.locator("#iai-steering-submit").evaluate("el => getComputedStyle(el).borderRadius") == "8px"
            assert frame.locator(".iai-steering-footer").evaluate("el => getComputedStyle(el).marginLeft") == "0px"
            for theme, color in [("dark", "rgb(17, 17, 22)"), ("light", "rgb(255, 255, 255)")]:
                page.evaluate("""theme => document.querySelector('.iai-steering-frame').contentWindow
                    .postMessage({type:'iai_widget_theme',theme}, '*')""", theme)
                frame.locator(".iai-steering-content").evaluate("""(el, color) => new Promise((resolve, reject) => {
                    const deadline=Date.now()+2000;
                    const check=() => {
                        if(getComputedStyle(el).backgroundColor===color) return resolve();
                        if(Date.now()>deadline) return reject(new Error('Theme did not reach shell'));
                        requestAnimationFrame(check);
                    }; check();
                })""", color)
                if theme == "dark":
                    assert frame.locator(".iai-steering-footer").evaluate("el => getComputedStyle(el).backgroundColor") != "rgb(255, 255, 255)"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_frontend_forwards_choices_when_expected_fields_differ():
    request = template_request("scope")
    request["expected_return"] = {"type": "object", "properties": {"budget_hours": {"type": "number"}}}
    server, thread = _serve()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            _configure(page)
            page.evaluate("widget => handleIaiWidget({widget, stream_id:'relaxed-fields'})", request)
            frame = page.frame_locator(".iai-steering-frame")
            frame.get_by_role("button", name="Submit", exact=True).wait_for()
            values = {"budget_hours": "4", "extra_choice": True}
            frame.locator("body").evaluate("(el, values) => window.submitWidget(values)", values)
            page.wait_for_function("window.__progressPayloads.length === 1")
            assert page.evaluate("window.__progressPayloads[0].values") == values
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_host_renders_metadata_only_choices_and_accepts_object_validation():
    request = template_request("scope", assembled=False)
    request.update(
        html="<p>Choose the scope and deliverables.</p>",
        controls=[
            {"type": "radio", "name": "scope_mode", "label": "Scope", "required": True,
             "options": [{"label": "Pilot", "value": "pilot"}, {"label": "Paper", "value": "paper"}]},
            {"type": "checkbox_group", "name": "deliverables", "label": "Deliverables",
             "options": [{"label": "Literature", "value": "literature"}]},
        ],
        js="""window.configureSteering({
            collectValues: () => window.collectFormValues(),
            validateValues: values => ({ok: !!values.scope_mode && values.deliverables.length > 0,
                errors: ['Choose scope and deliverables.']})
        });""",
    )
    request = compose_steering_shell(request)
    server, thread = _serve()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            _configure(page)
            page.evaluate("widget => handleIaiWidget({widget, stream_id:'metadata-fields'})", request)
            frame = page.frame_locator(".iai-steering-frame")
            assert frame.get_by_label("Pilot", exact=True).is_visible()
            frame.get_by_label("Pilot", exact=True).check()
            frame.get_by_role("button", name="Submit", exact=True).click()
            assert frame.get_by_role("alert").inner_text() == "Choose scope and deliverables."
            assert page.evaluate("window.__progressPayloads.length") == 0
            frame.get_by_label("Literature", exact=True).check()
            frame.get_by_role("button", name="Submit", exact=True).click()
            page.wait_for_function("window.__progressPayloads.length === 1")
            assert page.evaluate("window.__progressPayloads[0].values") == {
                "scope_mode": "pilot", "deliverables": ["literature"],
            }
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_generated_white_content_surfaces_follow_app_theme():
    request = template_request("scope", assembled=False)
    request.update(
        html='<section class="card"><label class="choice"><input type="radio" name="scope" value="pilot">Pilot</label>'
             '<textarea aria-label="Notes"></textarea><aside class="accent">Caution</aside>'
             '<div class="designed">Authored theme</div></section>',
        css='.card{background:rgba(248,250,252,.85)}.choice,.card textarea{background:#fff;color:#111827}'
            '.accent{background:#ffcc00}.choice{border:1px solid #d6deeb}'
            '.designed{background:#243a30;border:1px solid #84998e;color:#edf5ef}',
        js="window.configureSteering({collectValues:()=>({}),validateValues:()=>''});",
    )
    request = compose_steering_shell(request)
    server, thread = _serve()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(color_scheme="light")
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            _configure(page)
            page.evaluate("widget => handleIaiWidget({widget, stream_id:'white-surfaces'})", request)
            frame = page.frame_locator(".iai-steering-frame")
            frame.locator(".choice").wait_for()
            for theme, expected in [("dark", "rgb(25, 25, 31)"), ("light", "rgb(255, 255, 255)"),
                                    ("dark", "rgb(25, 25, 31)")]:
                page.evaluate("""theme => document.querySelector('.iai-steering-frame').contentWindow
                    .postMessage({type:'iai_widget_theme',theme}, '*')""", theme)
                frame.locator(".choice").evaluate("""(el, expected) => new Promise((resolve,reject)=>{
                    const deadline=Date.now()+2000;
                    const poll=()=>{
                        if(getComputedStyle(el).backgroundColor===expected) return resolve();
                        if(Date.now()>deadline) return reject(new Error('White surface not themed'));
                        requestAnimationFrame(poll);
                    };poll();
                })""", expected)
                assert frame.locator("#iai-steering-fields textarea").evaluate("el=>getComputedStyle(el).backgroundColor") == expected
                assert frame.locator(".accent").evaluate("el=>getComputedStyle(el).backgroundColor") == "rgb(255, 204, 0)"
                assert frame.locator(".designed").evaluate("el=>getComputedStyle(el).backgroundColor") == "rgb(36, 58, 48)"
                assert frame.locator(".designed").evaluate("el=>getComputedStyle(el).borderTopColor") == "rgb(132, 153, 142)"
                assert frame.locator(".choice").evaluate("el=>getComputedStyle(el).borderTopColor") == (
                    "rgb(53, 53, 62)" if theme == "dark" else "rgb(214, 222, 235)"
                )
                if theme == "dark":
                    assert frame.locator(".card").evaluate("el=>getComputedStyle(el).backgroundColor") == expected
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
