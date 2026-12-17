"""Real generated steering widgets, structured returns and reconnect routing."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

import copanion.api.server as server
from copanion.tools.iai_widget import (
    RenderHtmlWidgetTool,
    validate_widget_return,
    widget_input_fn_var,
)


def widget_request(kind="structured_form"):
    literature = kind == "review_list"
    expected = (
        {"decision": "", "keep_paper_ids": [], "drop_paper_ids": [], "notes": "", "freeform_note": ""}
        if literature else {"decision": "", "revision_request": "", "freeform_note": ""}
    )
    return {
        "widget_id": f"demo-{kind}", "widget_type": kind,
        "planner_id": "research-literature-evidence" if literature else "research-topic-scope",
        "interaction_goal": "review_evidence_shortlist" if literature else "confirm_research_scope",
        "title": "Literature selection" if literature else "Research scope",
        "display": {
            "summary": "Review the proposed evidence shortlist." if literature else "Confirm or revise the proposed research scope.",
            "deliverable": "Internal report on cache tail latency",
            "resources": "Local exploratory study; no compute allocation approved",
            "warnings": ["Synthetic demonstration only. No scientific findings or readiness approval."],
            "papers": [
                {"id": "P1", "title": "Demo baseline", "evidence_role": "Baseline",
                 "relevance": "Direct comparison", "rationale": "Retain the reference measurement setup."},
                {"id": "P2", "title": "Demo comparison", "evidence_role": "Related method",
                 "relevance": "Supporting context", "rationale": "Review overlap before including in the shortlist."},
            ],
        },
        "controls": [{"id": "decision", "type": "select", "label": "Decision",
                      "options": ["approve", "revise_selection" if literature else "revise"]}],
        "expected_return": expected, "height": 520,
        "html": (
            '<form id="steering" class="iai-widget">'
            + ('<section id="paper-list" class="iai-widget" aria-label="Evidence shortlist"></section>'
               '<p id="selection-count" class="iai-summary" aria-live="polite"></p>'
               if literature else
               '<section class="iai-scope-grid" aria-label="Proposed scope">'
               '<article class="iai-card"><span class="iai-label">Deliverable</span><p id="deliverable"></p></article>'
               '<article class="iai-card"><span class="iai-label">Resources</span><p id="resources"></p></article>'
               '</section>')
            + '<aside id="warnings" class="iai-warning"></aside>'
            '<section class="iai-decision-grid">'
            '<label class="iai-field"><span class="iai-label">Decision</span>'
            '<select id="decision"><option value="approve">Approve proposal</option>'
            f'<option value="{"revise_selection" if literature else "revise"}">Request revision</option>'
            '</select></label>'
            '<label class="iai-field"><span class="iai-label">'
            + ("Selection notes" if literature else "Revision request")
            + '</span><textarea id="notes" placeholder="Explain any changes"></textarea></label></section>'
            '<p id="error" class="iai-error" role="alert" hidden></p>'
            '<div class="iai-actions"><button class="iai-btn iai-btn-ghost" type="button" id="dismiss">Dismiss</button>'
            '<button class="iai-btn iai-btn-primary" type="submit">Submit decision</button></div></form>'
        ),
        "css": """
            .iai-scope-grid,.iai-decision-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
            .iai-card p{margin:6px 0 0;line-height:1.5}
            .iai-warning{border-left:3px solid var(--iai-accent);padding:10px 12px;background:var(--iai-surface-soft);line-height:1.5}
            .iai-paper{display:grid;grid-template-columns:36px minmax(0,1fr)110px;gap:12px;align-items:start}
            .iai-paper-id{color:var(--iai-accent-strong);font-weight:700}
            .iai-paper .iai-meta{font-size:12px;color:var(--iai-muted)}
            .iai-error{margin:0;color:var(--iai-danger)}
            @media(max-width:600px){
                .iai-scope-grid,.iai-decision-grid{grid-template-columns:1fr}
                .iai-paper{grid-template-columns:36px minmax(0,1fr)}
                .iai-paper select{grid-column:2}
            }
        """,
        "js": (
            """
            const display=window.widgetDisplay;
            document.querySelector('#warnings').textContent=display.warnings.join(' ');
            document.querySelector('#dismiss').addEventListener('click',()=>window.dismissWidget(''));
            """
            + ("""
                const updateCounts=()=>{
                    const kept=display.papers.filter(p=>document.getElementById(p.id).value==='keep').length;
                    document.querySelector('#selection-count').textContent=kept+' kept / '+(display.papers.length-kept)+' excluded';
                };
                for(const paper of display.papers){
                    const row=document.createElement('article');
                    row.className='iai-card iai-paper selected';
                    const id=document.createElement('span');
                    id.className='iai-paper-id';id.textContent=paper.id;
                    const details=document.createElement('div');
                    const title=document.createElement('strong');title.textContent=paper.title;
                    const meta=document.createElement('p');meta.className='iai-meta';
                    meta.textContent=paper.evidence_role+' | '+paper.relevance;
                    const rationale=document.createElement('p');rationale.className='iai-meta';
                    rationale.textContent=paper.rationale;
                    details.append(title,meta,rationale);
                    const select=document.createElement('select');select.id=paper.id;
                    select.setAttribute('aria-label',paper.id+' selection');
                    for(const value of ['keep','drop']){
                        const option=document.createElement('option');
                        option.value=value;option.textContent=value==='keep'?'Keep':'Exclude';
                        select.append(option);
                    }
                    select.addEventListener('change',()=>{
                        row.classList.toggle('selected',select.value==='keep');updateCounts();
                    });
                    row.append(id,details,select);document.querySelector('#paper-list').append(row);
                }
                updateCounts();
            """ if literature else """
                document.querySelector('#deliverable').textContent=display.deliverable;
                document.querySelector('#resources').textContent=display.resources;
            """)
            + "document.querySelector('#steering').addEventListener('submit', event => {event.preventDefault();"
            "const decision = document.querySelector('#decision').value;"
            "const note = document.querySelector('#notes').value;"
            + (
                "const ids=display.papers.map(p=>p.id); window.submitWidget({decision,"
                "keep_paper_ids:ids.filter(id=>document.getElementById(id).value==='keep'),"
                "drop_paper_ids:ids.filter(id=>document.getElementById(id).value==='drop'),"
                "notes:note,freeform_note:''});"
                if literature else
                "if(decision==='revise'&&!note.trim()){"
                "const error=document.querySelector('#error');error.hidden=false;"
                "error.textContent='Describe the requested revision before submitting.';return;}"
                "window.submitWidget({decision,revision_request:note,freeform_note:''});"
            )
            + "});"
        ),
    }


def reply(session, request, action="submit"):
    return {
        "session_id": session.session_id, "stream_id": session.stream_id,
        "widget_id": request["widget_id"], "planner_id": request["planner_id"],
        "invocation_id": session._pending_widgets[request["widget_id"]][0].get("invocation_id"),
        "action": action,
        "values": copy.deepcopy(request["expected_return"]) if action == "submit" else {},
        "freeform_note": "",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["structured_form", "review_list"])
async def test_widget_tool_waits_for_real_session_response(kind):
    session = server._TaskSession("session")
    from tests.test_steering_template import template_request
    request = template_request("evidence" if kind == "review_list" else "scope", assembled=False)
    token = widget_input_fn_var.set(session.request_widget)
    task = asyncio.create_task(RenderHtmlWidgetTool().execute(**request))
    widget_input_fn_var.reset(token)
    await asyncio.sleep(0)
    assert not task.done()
    assert session.events[-1]["type"] == "iai_widget"
    response = reply(session, request)
    response["values"]["decision"] = "approve"
    assert session.resolve_widget(response) is None
    result = json.loads(await task)
    assert result["action"] == "submit"
    assert result["values"] == response["values"]
    assert result["planner_id"] == request["planner_id"]
    assert session.events[-1]["type"] == "iai_widget_resolved"
    assert not session._pending_widgets
    assert session.resolve_widget(response) == "Widget is no longer awaiting input."


@pytest.mark.asyncio
async def test_unavailable_widget_channel_is_error_not_text_or_approval():
    from tests.test_steering_template import template_request
    token = widget_input_fn_var.set(None)
    try:
        result = json.loads(await RenderHtmlWidgetTool().execute(**template_request("scope", assembled=False)))
    finally:
        widget_input_fn_var.reset(token)
    assert result["action"] == "error"
    assert "no widget was shown" in result["message"]


@pytest.mark.asyncio
async def test_widget_survives_subscriber_disconnect_and_rejects_mismatched_response():
    session = server._TaskSession("session")
    request = widget_request()
    task = asyncio.create_task(session.request_widget(request))
    await asyncio.sleep(0)
    for field in ("session_id", "stream_id", "planner_id", "widget_id", "invocation_id"):
        response = reply(session, request)
        response[field] = "wrong"
        assert session.resolve_widget(response)
        assert not task.done()
    response = reply(session, request)
    response["values"]["undeclared"] = True
    assert session.resolve_widget(response) is None
    assert (await task)["values"] == response["values"]


@pytest.mark.asyncio
async def test_completion_cancels_pending_widget_without_approval():
    session = server._TaskSession("session")
    task = asyncio.create_task(session.request_widget(widget_request()))
    await asyncio.sleep(0)
    session.mark_completed()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not session._pending_widgets


@pytest.mark.asyncio
async def test_repeated_widget_identity_rejects_previous_invocation_response():
    session = server._TaskSession("session")
    request = widget_request()
    first = asyncio.create_task(session.request_widget(request))
    await asyncio.sleep(0)
    previous_response = reply(session, request)
    assert session.resolve_widget(previous_response) is None
    await first

    second = asyncio.create_task(session.request_widget(request))
    await asyncio.sleep(0)
    try:
        response = reply(session, request)
        assert previous_response["invocation_id"]
        assert response["invocation_id"] != previous_response["invocation_id"]
        assert session.resolve_widget(previous_response) == "Widget invocation identity does not match."
        assert not second.done()
        missing_identity = {key: value for key, value in response.items() if key != "invocation_id"}
        assert session.resolve_widget(missing_identity) == "Widget invocation identity does not match."
        assert session.resolve_widget(response) is None
        await second
    finally:
        if not second.done():
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second


@pytest.mark.asyncio
async def test_no_progress_watchdog_does_not_abort_while_widget_waits_for_human():
    session = server._TaskSession("session")
    task = asyncio.create_task(session.request_widget(widget_request()))
    await asyncio.sleep(0)
    aborted = []
    watcher = asyncio.create_task(
        server._watch_task_progress(session, task, lambda: aborted.append(True), 0.01)
    )
    await asyncio.sleep(0.04)
    assert not task.done()
    assert not aborted
    assert session.resolve_widget(reply(session, widget_request(), "dismiss")) is None
    await task
    await watcher
    assert not aborted


@pytest.mark.parametrize(("field", "value"), [
    ("html", "<script>bad()</script>"),
    ("html", '<button onclick="bad()">Click</button>'),
    ("css", "@import url(https://example.com/style.css);"),
    ("js", "document.querySelector('button').click();"),
    ("height", True),
    ("expected_return", {}),
    ("widget_type", "unknown"),
])
def test_invalid_widget_requests_are_rejected_before_rendering(field, value):
    request = widget_request()
    request[field] = value
    assert RenderHtmlWidgetTool().validate_input(request)


@pytest.mark.parametrize("result", [
    {"action": "accept", "values": {}},
    {"action": "dismiss", "values": {"decision": "approve"}},
    {"action": "submit", "values": []},
])
def test_invalid_widget_returns_are_not_normalized_into_approval(result):
    assert validate_widget_return(widget_request(), result)


@pytest.mark.parametrize(("example", "value", "valid"), [
    (1, 0.5, True),
    (0.5, 1, True),
    (1, 1, True),
    (0.5, 0.5, True),
    (1, True, True),
    (True, 1, True),
    (0.5, "0.5", True),
    (1, float("nan"), False),
    (0.5, float("inf"), False),
])
def test_widget_accepts_json_values_without_example_type_matching(example, value, valid):
    request = widget_request()
    request["expected_return"] = {"budget_hours": example}
    result = {"action": "submit", "values": {"budget_hours": value}}
    error = validate_widget_return(request, result)
    assert (error is None) is valid


class WidgetAgent:
    def __init__(self):
        self.results = []

    async def run_stream(self, task, **kwargs):
        kind = "review_list" if task == "literature" else "structured_form"
        from tests.test_steering_template import template_request
        request = template_request("evidence" if kind == "review_list" else "scope", assembled=False)
        result = json.loads(await RenderHtmlWidgetTool().execute(**request))
        self.results.append(result)
        yield {"type": "final_result", "content": json.dumps(result), "steps": 1, "tool_calls": 1}

    def abort(self):
        pass


def widget_test_app(monkeypatch, tmp_path):
    settings = server.get_settings().model_copy(update={
        "file_base_path": str(tmp_path), "agent_no_progress_timeout": 0,
    })
    monkeypatch.setattr(server, "get_settings", lambda: settings)
    app = server.create_app()
    endpoint = next(route.endpoint for route in app.routes if getattr(route, "path", None) == "/ws")
    shared = inspect.getclosurevars(endpoint).nonlocals["shared_state"]
    shared["components"] = SimpleNamespace(agent=WidgetAgent(), scheduler=None)
    @asynccontextmanager
    async def lifespan(app):
        yield
    app.router.lifespan_context = lifespan
    return app


def receive_type(websocket, kind):
    for _ in range(30):
        event = websocket.receive_json()
        if event["type"] == kind:
            return event
    pytest.fail(f"Did not receive {kind}")


def test_real_websocket_widget_round_trip_after_reconnect(monkeypatch, tmp_path):
    app = widget_test_app(monkeypatch, tmp_path)
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({"task": "scope", "session_id": "widget-test"})
            event = receive_type(websocket, "iai_widget")
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({
                "type": "subscribe", "session_id": "widget-test",
                "stream_id": event["stream_id"], "last_seen_seq": event["seq"],
            })
            restored = receive_type(websocket, "iai_widget")
            assert restored["widget"] == event["widget"]
            assert restored["pending"] is True
            response = {
                "type": "widget_response", "session_id": "widget-test",
                "stream_id": restored["stream_id"], "widget_id": restored["widget"]["widget_id"],
                "invocation_id": restored["widget"]["invocation_id"],
                "planner_id": restored["widget"]["planner_id"], "action": "submit",
                "values": {"decision": "revise", "revision_request": "Focus on p95 latency.", "freeform_note": ""},
            }
            websocket.send_json({**response, "planner_id": "wrong"})
            assert "planner identity" in receive_type(websocket, "iai_widget_error")["message"]
            websocket.send_json(response)
            resolved = receive_type(websocket, "iai_widget_resolved")
            assert resolved["values"] == response["values"]
            final = receive_type(websocket, "final_result")
            assert json.loads(final["content"])["values"] == response["values"]


@pytest.mark.parametrize("authored_mount", [False, True])
def test_generated_steering_can_mount_submit_controls(authored_mount):
    from tests.test_progress_card_frontend import _configure, _serve

    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            _configure(page)
            request = widget_request("structured_form")
            request.update(
                render_mode="generated", expected_return={"choice": ""},
                html="<input id='choice' value='pilot'>" + (
                    "<div data-widget-controls></div>" if authored_mount else ""
                ),
                js="""
                    setTimeout(() => {
                        const root = document.querySelector('[data-widget-controls]');
                        if (!root) return;
                        const button = document.createElement('button');
                        button.textContent = 'Confirm scope';
                        button.addEventListener('click', () => window.submitWidget({
                            choice: document.querySelector('#choice').value
                        }));
                        root.appendChild(button);
                    }, 0);
                """,
            )
            page.evaluate("widget => handleIaiWidget({widget, stream_id:'widget-stream'})", request)
            frame = page.frame_locator(".iai-steering-frame")
            frame.locator("#choice").fill("paper")
            assert frame.locator("[data-widget-controls]").count() == 1
            frame.get_by_role("button", name="Confirm scope").click()
            page.wait_for_function("window.__progressPayloads.length === 1")
            assert page.evaluate("window.__progressPayloads[0].values") == {"choice": "paper"}
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("kind", ["structured_form", "review_list"])
def test_browser_renders_interactive_widget_and_preserves_structured_selection(kind):
    from tests.test_progress_card_frontend import _configure, _serve

    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            _configure(page)
            request = widget_request(kind)
            request["render_mode"] = "generated"
            event = {"type": "iai_widget", "session_id": "progress-session",
                     "stream_id": "widget-stream", "widget": request}
            page.evaluate("event => handleWebSocketMessage(event)", event)
            frame = page.frame_locator(".iai-steering-frame")
            frame.locator("#decision").select_option("revise_selection" if kind == "review_list" else "revise")
            frame.locator("#notes").fill("  Keep this exact note.\n")
            if kind == "review_list":
                frame.locator("#P2").select_option("drop")
            page.evaluate("event => handleWebSocketMessage(event)", event)
            assert page.locator(".iai-steering-frame").count() == 1
            assert frame.locator("#notes").input_value() == "  Keep this exact note.\n"
            frame.get_by_role("button", name="Submit decision").click()
            page.wait_for_function("window.__progressPayloads.length === 1")
            response = page.evaluate("window.__progressPayloads[0]")
            assert response["type"] == "widget_response"
            assert response["session_id"] == "progress-session"
            assert response["stream_id"] == "widget-stream"
            assert response["planner_id"] == request["planner_id"]
            values = response["values"]
            if kind == "review_list":
                assert values["keep_paper_ids"] == ["P1"]
                assert values["drop_paper_ids"] == ["P2"]
                assert values["notes"] == "  Keep this exact note.\n"
            else:
                assert values["revision_request"] == "  Keep this exact note.\n"
            page.evaluate("event => handleWebSocketMessage(event)", {
                "type": "iai_widget_resolved", "widget_id": request["widget_id"],
                "action": "submit", "values": values,
            })
            assert frame.get_by_role("button", name="Submit decision").is_disabled()
            conversation_id = page.evaluate("state.currentConversationId")
            page.reload()
            _configure(page)
            page.evaluate("id => loadConversation(id)", conversation_id)
            frame.get_by_role("button", name="Submit decision").wait_for()
            assert frame.get_by_role("button", name="Submit decision").is_disabled()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_browser_widget_dismissal_is_structured_and_never_approves():
    from tests.test_progress_card_frontend import _configure, _serve

    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            _configure(page)
            request = widget_request()
            request["render_mode"] = "generated"
            page.evaluate("event => handleWebSocketMessage(event)", {
                "type": "iai_widget", "session_id": "progress-session",
                "stream_id": "widget-stream", "widget": request,
            })
            page.frame_locator(".iai-steering-frame").get_by_role("button", name="Dismiss", exact=True).click()
            page.wait_for_function("window.__progressPayloads.length === 1")
            response = page.evaluate("window.__progressPayloads[0]")
            assert response["action"] == "dismiss"
            assert response["values"] == {}
            assert response["planner_id"] == "research-topic-scope"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("scenario", ["reconnect", "new_invocation"])
def test_browser_widget_submission_recovers_without_reusing_a_completed_invocation(scenario):
    from tests.test_progress_card_frontend import _configure, _serve

    http_server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{http_server.server_port}/")
            _configure(page)
            request = {
                **widget_request(), "render_mode": "generated",
                "invocation_id": "first-invocation",
            }
            event = {
                "type": "iai_widget", "session_id": "progress-session",
                "stream_id": "widget-stream", "widget": request,
            }
            page.evaluate("event => handleWebSocketMessage(event)", event)
            frame = page.frame_locator(".iai-steering-frame").last
            frame.locator("#decision").select_option("revise")
            frame.locator("#notes").fill("Preserve my revision.")
            frame.get_by_role("button", name="Submit decision").click()
            page.wait_for_function("window.__progressPayloads.length === 1")
            if scenario == "reconnect":
                page.evaluate("event => handleWebSocketMessage(event)", {**event, "pending": True})
                assert frame.locator("#notes").input_value() == "Preserve my revision."
            else:
                page.evaluate("event => handleWebSocketMessage(event)", {
                    "type": "iai_widget_resolved", "widget_id": request["widget_id"],
                    "stream_id": "widget-stream", "invocation_id": "first-invocation",
                    "action": "submit", "values": {"decision": "revise"},
                })
                revised = {**request, "title": "Revised scope", "invocation_id": "second-invocation"}
                page.evaluate("event => handleWebSocketMessage(event)", {**event, "widget": revised})
                assert page.locator(".iai-steering-frame").count() == 2
                assert page.locator(".iai-widget-header h3").last.inner_text() == "Revised scope"
                page.evaluate("event => handleWebSocketMessage(event)", {
                    "type": "iai_widget_resolved", "widget_id": request["widget_id"],
                    "stream_id": "widget-stream", "invocation_id": "first-invocation",
                    "action": "submit", "values": {"decision": "revise"},
                })
                frame.locator("#decision").select_option("revise")
                frame.locator("#notes").fill("A second explicit decision.")
            assert frame.get_by_role("button", name="Submit decision").is_enabled()
            frame.get_by_role("button", name="Submit decision").click()
            page.wait_for_function("window.__progressPayloads.length === 2")
            response = page.evaluate("window.__progressPayloads[1]")
            expected_invocation = "first-invocation" if scenario == "reconnect" else "second-invocation"
            assert response["invocation_id"] == expected_invocation
            browser.close()
    finally:
        http_server.shutdown()
        http_server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("kind", ["structured_form", "review_list"])
@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1440, 390])
def test_widget_preserves_working_branch_presentation_and_responsiveness(kind, theme, width):
    from tests.test_progress_card_frontend import _configure, _serve

    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": width, "height": 900})
            page.add_init_script(f"localStorage.setItem('theme', {json.dumps(theme)})")
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            _configure(page)
            request = {**widget_request(kind), "render_mode": "generated"}
            page.evaluate("widget => handleIaiWidget({widget, stream_id:'widget-stream'})", request)
            frame = page.frame_locator(".iai-widget-frame")
            frame.locator("#decision").wait_for()
            assert page.locator(".iai-widget-header h3").inner_text() == request["title"]
            assert page.locator(".iai-widget-header p").inner_text() == request["display"]["summary"]
            assert page.locator(".iai-widget-status").inner_text() == "Waiting for your input"
            box = page.locator(".iai-widget-shell").bounding_box()
            assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= width + 1
            assert page.locator(".iai-widget-frame").get_attribute("sandbox") == "allow-scripts allow-forms"
            assert frame.locator("body").evaluate(
                "el => getComputedStyle(el).color"
            ) == ("rgb(17, 24, 39)" if theme == "light" else "rgb(244, 244, 245)")
            assert frame.locator(".iai-label").first.evaluate(
                "el => getComputedStyle(el).color"
            ) == ("rgb(75, 85, 99)" if theme == "light" else "rgb(161, 161, 170)")
            assert frame.locator(".iai-btn-primary").evaluate(
                "el => getComputedStyle(el).backgroundColor"
            ) == ("rgb(21, 128, 61)" if theme == "light" else "rgb(34, 197, 94)")
            assert frame.locator("#decision").evaluate(
                "el => [getComputedStyle(el).padding, getComputedStyle(el).borderRadius]"
            ) == ["9px 10px", "6px"]
            assert frame.locator("body").evaluate("el => el.scrollWidth <= innerWidth")
            if kind == "review_list":
                assert frame.locator(".iai-paper").count() == 2
                frame.locator("#P2").select_option("drop")
                assert frame.locator("#selection-count").inner_text() == "1 kept / 1 excluded"
                assert frame.locator(".iai-paper:not(.selected) .iai-paper-id").inner_text() == "P2"
            else:
                cards = frame.locator(".iai-scope-grid .iai-card")
                tops = cards.evaluate_all("els => els.map(el => el.getBoundingClientRect().top)")
                wide = frame.locator("body").evaluate("innerWidth > 600")
                assert wide == (width == 1440)
                assert (tops[0] == tops[1]) == wide
                frame.locator("#decision").select_option("revise")
                frame.get_by_role("button", name="Submit decision").click()
                assert frame.get_by_role("alert").inner_text() == "Describe the requested revision before submitting."
                assert page.evaluate("window.__progressPayloads.length") == 0
                frame.locator("#notes").fill("Focus on tail latency.")
            frame.get_by_role("button", name="Submit decision").click()
            page.wait_for_function("window.__progressPayloads.length === 1")
            page.evaluate("widget_id => updateIaiWidget({widget_id,action:'submit'})", request["widget_id"])
            assert page.locator(".iai-widget-status").inner_text() == "Submitted"
            assert page.locator(".iai-widget-status").evaluate(
                "el => getComputedStyle(el).color"
            ) == ("rgb(21, 128, 61)" if theme == "light" else "rgb(34, 197, 94)")
            page.wait_for_function(
                "getComputedStyle(document.querySelector('.iai-widget-frame')).opacity === '1'"
            )
            assert frame.get_by_role("button", name="Submit decision").is_disabled()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("expected", [
    {"decision": "", "budget_hours": 0},
    {"type": "object", "required": ["decision"], "properties": {"decision": {"type": "string"}}},
])
def test_widget_returns_choices_verbatim_without_schema_matching(expected):
    request = widget_request()
    request["expected_return"] = expected
    result = {"action": "submit", "values": {"budget_hours": "4", "extra_choice": True}}
    original = copy.deepcopy(result)
    assert validate_widget_return(request, result) is None
    assert result == original
