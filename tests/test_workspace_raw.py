"""Backend for the WebUI file preview panel.

Covers the inline ``/workspace/raw/...`` route, the ``raw_url`` /
``download_url`` fields of ``/workspace/content``, the ``/workspace/files``
listing, and the pairing of ``tool_start`` inputs with results that drives
agent ``file_changed`` events. No model, network or browser is involved.
"""

from __future__ import annotations

import inspect
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from copanion.api import server
from copanion.api.workspace_preview import PREVIEW_SANDBOX_CSP, AgentFileChangeTracker, workspace_raw_url
PDF_BYTES = b"%PDF-1.7\n" + bytes(range(256)) * 4


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch) -> Path:
    base = tmp_path / "base"
    base.mkdir()
    monkeypatch.setenv("FILE_BASE_PATH", str(base))
    return base


@pytest.fixture
def client(workspace: Path) -> TestClient:
    return TestClient(server.create_app())


def _write(base: Path, rel: str, data: "bytes | str") -> Path:
    target = base / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        target.write_text(data, encoding="utf-8")
    else:
        target.write_bytes(data)
    return target


# ── /workspace/raw: media types and headers ─────────────────────────────


def test_html_is_served_inline_inside_an_opaque_origin_sandbox(workspace, client):
    _write(workspace, "site/report.html", "<h1>Report</h1><script>1</script>")

    response = client.get(workspace_raw_url("site/report.html"))

    assert response.status_code == 200
    assert response.text == "<h1>Report</h1><script>1</script>"
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    csp = response.headers["content-security-policy"]
    assert csp == PREVIEW_SANDBOX_CSP
    assert csp.startswith("sandbox ") and "allow-scripts" in csp
    assert "allow-same-origin" not in csp
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["content-disposition"] == 'inline; filename="report.html"'


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("figure.svg", "image/svg+xml"),
        ("page.xhtml", "application/xhtml+xml"),
    ],
)
def test_other_script_capable_documents_are_sandboxed(workspace, client, name, content_type):
    _write(workspace, name, '<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>')

    response = client.get(workspace_raw_url(name))

    assert response.status_code == 200
    assert response.headers["content-type"] == content_type
    assert response.headers["content-security-policy"] == PREVIEW_SANDBOX_CSP
    assert response.headers["content-disposition"].startswith("inline")


def test_pdf_is_inline_and_not_sandboxed(workspace, client):
    _write(workspace, "paper.pdf", PDF_BYTES)

    response = client.get(workspace_raw_url("paper.pdf"))

    assert response.status_code == 200
    assert response.content == PDF_BYTES
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == 'inline; filename="paper.pdf"'
    assert "content-security-policy" not in response.headers
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["accept-ranges"] == "bytes"


# ── /workspace/raw: errors and path safety ──────────────────────────────


def test_paths_outside_the_workspace_are_refused(workspace, client, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret", encoding="utf-8")
    _write(workspace, "inside/ok.txt", "ok")
    (workspace / "escape.txt").symlink_to(secret)

    traversal = client.get("/workspace/raw/inside/..%2F..%2F..%2Fsecret.txt")
    absolute = client.get("/workspace/raw/" + quote(str(secret), safe=""))
    symlink = client.get("/workspace/raw/escape.txt")
    null_byte = client.get("/workspace/raw/inside%00.txt")

    for response in (traversal, absolute, symlink, null_byte):
        assert response.status_code == 403
        assert response.json() == {"detail": "Access denied"}
        assert "top secret" not in response.text
    # Staying inside the base through ``..`` is still fine.
    assert client.get("/workspace/raw/inside/..%2Finside/ok.txt").text == "ok"


def test_content_route_shares_the_same_boundary(workspace, client, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret", encoding="utf-8")

    response = client.get("/workspace/content", params={"path": "../secret.txt"})

    assert response.status_code == 403
    assert response.json() == {"detail": "Access denied"}


@pytest.mark.parametrize("rel", ["odd/literal%20escape.txt", "odd/50%25 off%2Fnow.md"])
async def test_names_containing_percent_escapes_round_trip(workspace, rel):
    # Starlette's TestClient unquotes the request path twice, so a name that
    # itself contains ``%20`` cannot be requested through it. httpx's ASGI
    # transport decodes once, like uvicorn does.
    import httpx

    _write(workspace, rel, "exact name")
    transport = httpx.ASGITransport(app=server.create_app())

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
        raw = await http.get(workspace_raw_url(rel))
        content = await http.get("/workspace/content", params={"path": rel})

    assert raw.status_code == 200
    assert raw.text == "exact name"
    assert content.json()["path"] == rel
    assert content.json()["raw_url"] == workspace_raw_url(rel)


# ── /workspace/raw: range, conditional and HEAD requests ────────────────


# ── /workspace/content: raw_url and download_url ────────────────────────


# ── /workspace/files: how deep the listing goes ─────────────────────────


# ── Agent file_changed: pairing tool_start inputs with results ──────────


def _start(tool_name, tool_input, call_id=None):
    event = {"type": "tool_start", "tool_name": tool_name, "tool_input": tool_input}
    if call_id:
        event["tool_call_id"] = call_id
    return event


def _result(tool_name, call_id=None, success=True, kind="tool_result"):
    event = {"type": kind, "tool_name": tool_name, "output": "ok", "success": success}
    if call_id:
        event["tool_call_id"] = call_id
    return event


def test_write_result_reports_the_file_with_the_existing_message_shape(tmp_path):
    base = tmp_path / "base"
    target = _write(base, "docs/report.md", "hello")
    tracker = AgentFileChangeTracker()

    tracker.note_start(_start("write_file", {"path": "docs/report.md", "content": "hello"}, "c1"))
    changes = tracker.changes_for_result(_result("write_file", "c1"), base_path=base)

    stat = target.stat()
    assert changes == [{
        "type": "file_changed",
        "path": "docs/report.md",
        "mtime": stat.st_mtime,
        "size": stat.st_size,
        "by": "agent",
    }]
    assert len(tracker) == 0


# ── Wiring: the WebSocket run loop broadcasts file_changed ──────────────


class _WritingAgent:
    """Stands in for the agent: emits the events of one write and one delete."""

    def __init__(self, base: Path):
        self.base = base

    async def run_stream(self, task, **kwargs):
        target = self.base / "out" / "page.html"
        yield {"type": "tool_start", "tool_name": "write_file",
               "tool_input": {"path": "out/page.html", "content": "<p>hi</p>"},
               "tool_call_id": "call_1"}
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("<p>hi</p>", encoding="utf-8")
        # Real tool_result events carry no tool_input.
        yield {"type": "tool_result", "tool_name": "write_file", "tool_call_id": "call_1",
               "output": "Successfully wrote", "success": True}
        yield {"type": "tool_start", "tool_name": "delete_file",
               "tool_input": {"path": "out/page.html"}, "tool_call_id": "call_2"}
        target.unlink()
        yield {"type": "tool_result", "tool_name": "delete_file", "tool_call_id": "call_2",
               "output": "Successfully deleted", "success": True}
        yield {"type": "final_result", "content": "done", "steps": 1, "tool_calls": 2}

    def abort(self, *args, **kwargs):
        pass


def _app_with_agent(monkeypatch, base: Path, agent):
    settings = server.get_settings().model_copy(update={
        "file_base_path": str(base), "agent_no_progress_timeout": 0,
    })
    monkeypatch.setattr(server, "get_settings", lambda: settings)
    app = server.create_app()
    endpoint = next(route.endpoint for route in app.routes if getattr(route, "path", None) == "/ws")
    shared = inspect.getclosurevars(endpoint).nonlocals["shared_state"]
    shared["components"] = SimpleNamespace(agent=agent, scheduler=None)

    @asynccontextmanager
    async def lifespan(app):
        yield

    app.router.lifespan_context = lifespan
    return app


def test_websocket_run_broadcasts_file_changed_for_agent_writes(monkeypatch, tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    app = _app_with_agent(monkeypatch, base, _WritingAgent(base))

    received = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({"task": "write a page", "session_id": "preview-test"})
            for _ in range(40):
                event = websocket.receive_json()
                received.append(event)
                if event["type"] == "final_result":
                    break

    changed = [event for event in received if event["type"] == "file_changed"]
    assert [event["type"] for event in received][-1] == "final_result"
    assert len(changed) == 2
    written, deleted = changed
    assert written["path"] == "out/page.html"
    assert written["by"] == "agent"
    assert written["size"] == len("<p>hi</p>") and written["mtime"] > 0
    assert "deleted" not in written
    assert {key: deleted[key] for key in ("type", "path", "mtime", "size", "by", "deleted")} == {
        "type": "file_changed", "path": "out/page.html", "mtime": 0, "size": 0,
        "by": "agent", "deleted": True,
    }
    # They are stamped with the conversation that caused them.
    assert {event["session_id"] for event in changed} == {"preview-test"}
    # Each notification follows the result it belongs to.
    order = [event["type"] for event in received
             if event["type"] in ("tool_result", "file_changed")]
    assert order == ["tool_result", "file_changed", "tool_result", "file_changed"]


# ── Previewed pages and the API ─────────────────────────────────────────


@pytest.mark.parametrize("make_app", ["server", "gateway"])
def test_a_previewed_page_cannot_use_the_api(workspace, make_app):
    from starlette.websockets import WebSocketDisconnect

    from copanion import gateway

    app = server.create_app() if make_app == "server" else gateway.create_gateway_app()
    # Not entered as a context manager: nothing is started behind the app.
    page = TestClient(app, headers={"origin": "null"})

    for method, path in (
        ("GET", "/workspace/files"), ("GET", "/api/models"), ("POST", "/context/clear"),
        ("OPTIONS", "/workspace/files"), ("DELETE", "/workspace/raw/ws/a.html"),
    ):
        response = page.request(method, path)
        assert response.status_code == 403, path
        assert "access-control-allow-origin" not in response.headers
    with pytest.raises(WebSocketDisconnect) as closed:
        with page.websocket_connect("/ws"):
            pass
    assert closed.value.code == 1008


@pytest.mark.parametrize("folder", ["sessions/s1/workspaces/T001__a", "workspaces/a"])
def test_a_previewed_page_still_loads_its_own_files(workspace, client, folder):
    _write(workspace, f"{folder}/app.js", "export default 1;\n")
    # A module script or a font is requested with the page's own origin.
    response = client.get(f"/workspace/raw/{folder}/app.js", headers={"origin": "null"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] in ("*", "null")
    # Any other caller is served as before.
    assert client.get("/workspace/files", headers={"origin": "http://localhost:3000"}).status_code == 200


@pytest.mark.parametrize("path", [
    "sessions/s1/context.json",
    "sessions/s1/workspaces/T001__a/%2e%2e/%2e%2e/context.json",
    "sessions/s1/workspaces/T001__a/..%5c..%5ccontext.json",
    "sessions/s1/user-files/notes.txt",
    "logs/agent-logs/task.json",
])
def test_a_previewed_page_cannot_read_the_conversation(workspace, client, path):
    for name in ("sessions/s1/context.json", "sessions/s1/user-files/notes.txt", "logs/agent-logs/task.json"):
        _write(workspace, name, "private")
    _write(workspace, "sessions/s1/workspaces/T001__a/page.html", "<p>x</p>")
    refused = client.get(f"/workspace/raw/{path}", headers={"origin": "null"})
    assert refused.status_code == 403 and "private" not in refused.text
    assert "access-control-allow-origin" not in refused.headers


def test_a_previewed_page_sends_nothing_to_other_sites(workspace, client):
    _write(workspace, "workspaces/a/page.html", "<p>x</p>")
    for query in ("", "?panel=1"):
        policy = client.get(f"/workspace/raw/workspaces/a/page.html{query}").headers["content-security-policy"]
        assert "connect-src 'self' data: blob:" in policy
