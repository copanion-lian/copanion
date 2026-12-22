"""Backend for the WebUI file preview panel.

Covers the inline ``/workspace/raw/...`` route, the ``raw_url`` /
``download_url`` fields of ``/workspace/content``, the ``/workspace/files``
listing, and the pairing of ``tool_start`` inputs with results that drives
agent ``file_changed`` events. No model, network or browser is involved.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urljoin

import pytest
from fastapi.testclient import TestClient

from copanion.api import server
from copanion.api.workspace_preview import (
    AGENT_FILE_TOOLS,
    LISTING_CHAIN_DEPTH,
    PREVIEW_SANDBOX_CSP,
    AgentFileChangeTracker,
    classify_raw_file,
    is_not_modified,
    list_workspace_folder,
    workspace_raw_url,
)
from copanion.tools.file.tools import (
    DeleteFileTool,
    WriteFileTool,
    resolve_mutation_path,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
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


def test_html_that_declares_a_charset_keeps_its_own(workspace, client):
    page = '<html><head><meta charset="gbk"></head><body>'.encode() + "中文".encode("gbk")
    _write(workspace, "legacy.htm", page)

    response = client.get(workspace_raw_url("legacy.htm"))

    assert response.headers["content-type"] == "text/html"
    assert response.content == page
    assert response.headers["content-security-policy"] == PREVIEW_SANDBOX_CSP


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


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("chart.png", "image/png"),
        ("photo.JPG", "image/jpeg"),
        ("anim.gif", "image/gif"),
        ("clip.mp3", "audio/mpeg"),
        ("demo.mp4", "video/mp4"),
        ("demo.webm", "video/webm"),
    ],
)
def test_images_audio_and_video_keep_their_real_type(workspace, client, name, content_type):
    _write(workspace, name, PNG_BYTES)

    response = client.get(workspace_raw_url(name))

    assert response.status_code == 200
    assert response.headers["content-type"] == content_type
    assert response.headers["content-disposition"].startswith("inline")
    assert "content-security-policy" not in response.headers


@pytest.mark.parametrize(
    "name",
    ["main.py", "notes.md", "data.json", "table.csv", "run.log", "app.ts",
     "feed.xml", "Makefile", "no_extension_text"],
)
def test_text_like_files_are_plain_text(workspace, client, name):
    _write(workspace, name, "<script>alert(1)</script>\nplain text\n")

    response = client.get(workspace_raw_url(name))

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.headers["content-disposition"].startswith("inline")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" not in response.headers


@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("style.css", "text/css; charset=utf-8"),
        ("app.js", "text/javascript; charset=utf-8"),
        ("module.mjs", "text/javascript; charset=utf-8"),
    ],
)
def test_stylesheets_and_scripts_stay_loadable_by_a_previewed_page(
    workspace, client, name, content_type
):
    # With nosniff, a sibling stylesheet/script labelled text/plain is refused.
    _write(workspace, name, "body { color: red }")

    response = client.get(workspace_raw_url(name))

    assert response.headers["content-type"] == content_type
    assert response.headers["x-content-type-options"] == "nosniff"


def test_unknown_binary_is_a_download(workspace, client):
    _write(workspace, "model.bin", b"\x00\x01\x02\x03" * 64)

    response = client.get(workspace_raw_url("model.bin"))

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == 'attachment; filename="model.bin"'
    assert response.headers["x-content-type-options"] == "nosniff"


def test_classification_does_not_trust_mime_guesses_for_active_content(workspace):
    compressed_svg = _write(workspace, "figure.svgz", b"\x1f\x8b\x08\x00" + b"\x00" * 16)
    typescript = _write(workspace, "video_like.ts", "export const x = 1\n")

    assert classify_raw_file(compressed_svg, server.is_text_file).disposition == "attachment"
    kind = classify_raw_file(typescript, server.is_text_file)
    assert (kind.content_type, kind.sandbox) == ("text/plain; charset=utf-8", False)


# ── /workspace/raw: errors and path safety ──────────────────────────────


def test_missing_file_and_directory_errors(workspace, client):
    (workspace / "folder").mkdir()

    missing = client.get("/workspace/raw/nope.txt")
    directory = client.get("/workspace/raw/folder")
    root = client.get("/workspace/raw/")

    assert (missing.status_code, missing.json()) == (404, {"detail": "File not found"})
    assert (directory.status_code, directory.json()) == (400, {"detail": "Path is a directory"})
    assert root.status_code == 400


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


@pytest.mark.parametrize(
    "rel",
    [
        "with space/annual report.html",
        "数据/报告 2026.md",
        "odd/a#b?c&d=e f.txt",
        "odd/100% done+more;x.csv",
    ],
)
def test_awkward_names_round_trip_through_raw_url(workspace, client, rel):
    body = f"content of {rel}"
    _write(workspace, rel, body)

    url = workspace_raw_url(rel)
    response = client.get(url)

    assert " " not in url and "#" not in url and "?" not in url
    assert response.status_code == 200
    assert response.text == body
    disposition = response.headers["content-disposition"]
    assert disposition == "inline; filename*=utf-8''" + quote(Path(rel).name)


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


def test_relative_links_in_a_page_resolve_to_sibling_files(workspace, client):
    _write(workspace, "site/sub dir/index.html", '<img src="img/fig 1.png">')
    _write(workspace, "site/sub dir/img/fig 1.png", PNG_BYTES)

    page_url = workspace_raw_url("site/sub dir/index.html")
    sibling_url = urljoin(page_url, quote("img/fig 1.png"))

    assert sibling_url == workspace_raw_url("site/sub dir/img/fig 1.png")
    assert client.get(sibling_url).content == PNG_BYTES


# ── /workspace/raw: range, conditional and HEAD requests ────────────────


def test_range_requests_are_answered_with_partial_content(workspace, client):
    _write(workspace, "paper.pdf", PDF_BYTES)
    url = workspace_raw_url("paper.pdf")

    response = client.get(url, headers={"Range": "bytes=4-11"})

    assert response.status_code == 206
    assert response.content == PDF_BYTES[4:12]
    assert response.headers["content-range"] == f"bytes 4-11/{len(PDF_BYTES)}"
    assert response.headers["content-type"] == "application/pdf"


def test_conditional_requests_revalidate_an_open_preview(workspace, client):
    target = _write(workspace, "report.html", "<p>v1</p>")
    url = workspace_raw_url("report.html")

    first = client.get(url)
    etag = first.headers["etag"]
    unchanged = client.get(url, headers={"If-None-Match": etag})
    weak = client.get(url, headers={"If-None-Match": f'"other", W/{etag}'})
    since = client.get(url, headers={"If-Modified-Since": first.headers["last-modified"]})

    assert etag and first.headers["last-modified"]
    for response in (unchanged, weak, since):
        assert response.status_code == 304
        assert response.content == b""
        assert response.headers["etag"] == etag

    target.write_text("<p>version two</p>", encoding="utf-8")
    os.utime(target, (time.time() + 5, time.time() + 5))
    changed = client.get(url, headers={"If-None-Match": etag})

    assert changed.status_code == 200
    assert changed.text == "<p>version two</p>"
    assert changed.headers["etag"] != etag


def test_head_returns_headers_without_a_body(workspace, client):
    _write(workspace, "paper.pdf", PDF_BYTES)

    response = client.head(workspace_raw_url("paper.pdf"))

    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["content-length"] == str(len(PDF_BYTES))
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["etag"]


def test_is_not_modified_prefers_etag_over_date():
    response_headers = {"etag": '"abc"', "last-modified": "Wed, 21 Oct 2026 07:28:00 GMT"}

    assert is_not_modified({"if-none-match": '"abc"'}, response_headers)
    assert is_not_modified({"if-none-match": "*"}, response_headers)
    assert not is_not_modified(
        {"if-none-match": '"zzz"', "if-modified-since": "Wed, 21 Oct 2026 07:28:00 GMT"},
        response_headers,
    )
    assert not is_not_modified({"if-modified-since": "not a date"}, response_headers)
    assert not is_not_modified({}, response_headers)


# ── /workspace/content: raw_url and download_url ────────────────────────


def test_content_reports_raw_url_for_text_and_keeps_existing_fields(workspace, client):
    rel = "notes/read me #1.md"
    _write(workspace, rel, "# Title\n")

    payload = client.get("/workspace/content", params={"path": rel}).json()

    assert payload["type"] == "text"
    assert payload["name"] == "read me #1.md"
    assert payload["path"] == rel
    assert payload["extension"] == ".md"
    assert payload["content"] == "# Title\n"
    assert payload["size"] == 8 and payload["modified"]
    assert payload["raw_url"] == "/workspace/raw/notes/read%20me%20%231.md"
    assert client.get(payload["raw_url"]).text == "# Title\n"


@pytest.mark.parametrize(
    ("rel", "file_type", "data"),
    [
        ("figs/plot a&b #2.png", "image", PNG_BYTES),
        ("papers/draft v2?.pdf", "pdf", PDF_BYTES),
        ("bin/blob 1.bin", "binary", b"\x00\x01" * 40),
    ],
)
def test_content_urls_for_binary_files_are_encoded_and_usable(
    workspace, client, rel, file_type, data
):
    _write(workspace, rel, data)

    payload = client.get("/workspace/content", params={"path": rel}).json()

    assert payload["type"] == file_type
    assert payload["path"] == rel
    assert payload["raw_url"] == workspace_raw_url(rel)
    assert payload["download_url"] == "/download?path=" + quote(rel, safe="/")
    assert client.get(payload["raw_url"]).content == data
    assert client.get(payload["download_url"]).content == data


# ── /workspace/files: how deep the listing goes ─────────────────────────


def _find(items, *names):
    """The entry reached by going down ``names`` from a listing."""
    entry = None
    for name in names:
        entry = next(item for item in items if item["name"] == name)
        items = entry.get("children", [])
    return entry


def _nested(workspace, depth, *, alone=False):
    """``ws/l1/l2/...`` down to ``depth``. Unless ``alone``, every folder
    also holds a file, so that no folder is all its parent has."""
    rel = "ws"
    for level in range(1, depth + 1):
        if not alone:
            _write(workspace, f"{rel}/note.txt", f"level {level - 1}\n")
        rel = f"{rel}/l{level}"
    _write(workspace, f"{rel}/leaf.txt", "leaf\n")
    return rel


def test_listing_marks_the_folders_it_does_not_list_instead_of_showing_them_empty(workspace, client):
    _nested(workspace, 7)

    listing = client.get("/workspace/files", params={"path": "ws"}).json()

    assert listing["relative"] == "ws"
    note = _find(listing["files"], "l1", "l2", "l3", "l4", "note.txt")
    assert note["path"] == "ws/l1/l2/l3/l4/note.txt" and note["size"] == len("level 4\n")
    # The fifth level of folders is named but not listed.
    assert _find(listing["files"], "l1", "l2", "l3", "l4", "l5") == {
        "name": "l5", "path": "ws/l1/l2/l3/l4/l5", "type": "dir",
        "children": [], "truncated": True,
    }
    # Nothing above that depth is marked.
    assert "truncated" not in _find(listing["files"], "l1", "l2", "l3", "l4")


def test_listing_follows_folders_that_hold_nothing_but_one_folder(workspace, client):
    leaf = _nested(workspace, 9, alone=True)
    assert leaf == "ws/l1/l2/l3/l4/l5/l6/l7/l8/l9"

    listing = client.get("/workspace/files", params={"path": "ws"}).json()

    bottom = _find(listing["files"], *[f"l{level}" for level in range(1, 10)])
    assert [item["path"] for item in bottom["children"]] == [f"{leaf}/leaf.txt"]

    # Not without end: a chain longer than the limit is cut like any folder.
    rel = "long"
    for level in range(LISTING_CHAIN_DEPTH + 4):
        rel = f"{rel}/d{level}"
    _write(workspace, f"{rel}/leaf.txt", "leaf\n")
    entry = {"children": list_workspace_folder(workspace, workspace / "long")}
    levels = 0
    while entry["children"]:
        entry = entry["children"][0]
        levels += 1
    assert levels == LISTING_CHAIN_DEPTH + 1
    assert entry["truncated"] is True


def test_listing_tells_when_a_file_last_changed_by_the_clock_a_task_starts_on(workspace, client):
    earlier = _write(workspace, "ws/earlier.txt", "then")
    os.utime(earlier, (1_700_000_000, 1_700_000_000))
    _write(workspace, "ws/just-now.txt", "now")

    files = {item["name"]: item for item in client.get("/workspace/files", params={"path": "ws"}).json()["files"]}

    # Seconds since the epoch, as in the ``started_at`` of a task: the page
    # sets the two against each other, wherever it is opened.
    assert files["earlier.txt"]["mtime"] == 1_700_000_000
    assert files["just-now.txt"]["mtime"] == pytest.approx(time.time(), abs=120)
    # The text shown to the user is in the server's local time, as before.
    assert files["earlier.txt"]["modified"] == datetime.fromtimestamp(1_700_000_000).isoformat()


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


def test_tracked_tools_are_the_file_mutating_tools():
    assert AGENT_FILE_TOOLS.keys() == {"write_file", "delete_file"}
    assert WriteFileTool().name in AGENT_FILE_TOOLS
    assert DeleteFileTool().name in AGENT_FILE_TOOLS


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


def test_tool_result_alone_carries_no_input_so_nothing_is_reported(tmp_path):
    base = tmp_path / "base"
    _write(base, "report.md", "hello")
    tracker = AgentFileChangeTracker()

    assert tracker.changes_for_result(_result("write_file", "c1"), base_path=base) == []


def test_relative_paths_follow_the_active_workspace_like_the_tool(tmp_path):
    base = tmp_path / "base"
    active = base / "sessions" / "s1" / "workspace"
    active.mkdir(parents=True)
    tool = WriteFileTool(base_path=str(base), get_active_workspace=lambda: str(active))
    tracker = AgentFileChangeTracker()

    for call_id, path in (("a", "notes.md"), ("b", "workspace/deliverables/out.html")):
        tracker.note_start(_start("write_file", {"path": path, "content": "x"}, call_id))
        asyncio.run(tool.execute(path=path, content="x"))

    first = tracker.changes_for_result(
        _result("write_file", "a"), base_path=str(base), active_workspace=str(active)
    )
    second = tracker.changes_for_result(
        _result("write_file", "b"), base_path=str(base), active_workspace=str(active)
    )

    assert [c["path"] for c in first] == ["sessions/s1/workspace/notes.md"]
    # The duplicated ``workspace/`` segment collapses exactly as in the tool.
    assert [c["path"] for c in second] == ["sessions/s1/workspace/deliverables/out.html"]
    assert (active / "deliverables" / "out.html").is_file()
    assert not (active / "workspace").exists()


def test_without_a_bound_workspace_paths_are_relative_to_the_base(tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    tool = WriteFileTool(base_path=str(base))
    tracker = AgentFileChangeTracker()

    tracker.note_start(_start("write_file", {"path": "a/b.txt", "content": "x"}, "c1"))
    asyncio.run(tool.execute(path="a/b.txt", content="x"))
    changes = tracker.changes_for_result(
        _result("write_file", "c1"), base_path=str(base), active_workspace="/does/not/exist"
    )

    assert [c["path"] for c in changes] == ["a/b.txt"]
    resolved = resolve_mutation_path("a/b.txt", str(base), "/does/not/exist")
    assert resolved == str(base / "a" / "b.txt")


def test_absolute_paths_inside_and_outside_the_base(tmp_path):
    base = tmp_path / "base"
    inside = _write(base, "x/in.txt", "in")
    outside = _write(tmp_path, "elsewhere/out.txt", "out")
    tracker = AgentFileChangeTracker()

    tracker.note_start(_start("write_file", {"path": str(inside), "content": "in"}, "in"))
    tracker.note_start(_start("write_file", {"path": str(outside), "content": "out"}, "out"))

    assert [c["path"] for c in tracker.changes_for_result(
        _result("write_file", "in"), base_path=base)] == ["x/in.txt"]
    assert tracker.changes_for_result(_result("write_file", "out"), base_path=base) == []


def test_failed_calls_report_nothing_and_are_forgotten(tmp_path):
    base = tmp_path / "base"
    _write(base, "a.txt", "a")
    _write(base, "b.txt", "b")
    tracker = AgentFileChangeTracker()

    tracker.note_start(_start("write_file", {"path": "a.txt", "content": "a"}, "c1"))
    tracker.note_start(_start("write_file", {"path": "b.txt", "content": "b"}, "c2"))

    assert tracker.changes_for_result(
        _result("write_file", "c1", success=False, kind="tool_error"), base_path=base) == []
    assert tracker.changes_for_result(
        _result("write_file", "c2", success=False), base_path=base) == []
    assert len(tracker) == 0
    # A late duplicate result for the same call finds nothing to pair with.
    assert tracker.changes_for_result(_result("write_file", "c1"), base_path=base) == []


def test_calls_without_ids_pair_in_call_order_per_tool_name(tmp_path):
    base = tmp_path / "base"
    _write(base, "first.txt", "1")
    _write(base, "second.txt", "2")
    _write(base, "gone.txt", "3")
    tracker = AgentFileChangeTracker()

    tracker.note_start(_start("write_file", {"path": "first.txt", "content": "1"}))
    tracker.note_start(_start("delete_file", {"path": "gone.txt"}))
    tracker.note_start(_start("write_file", {"path": "second.txt", "content": "2"}))
    (base / "gone.txt").unlink()

    first = tracker.changes_for_result(_result("write_file"), base_path=base)
    deleted = tracker.changes_for_result(_result("delete_file"), base_path=base)
    second = tracker.changes_for_result(_result("write_file"), base_path=base)

    assert [c["path"] for c in first] == ["first.txt"]
    assert [c["path"] for c in second] == ["second.txt"]
    assert deleted == [{
        "type": "file_changed", "path": "gone.txt", "mtime": 0, "size": 0,
        "by": "agent", "deleted": True,
    }]


def test_delete_that_left_the_file_in_place_reports_nothing(tmp_path):
    base = tmp_path / "base"
    _write(base, "still-here.txt", "x")
    tracker = AgentFileChangeTracker()

    tracker.note_start(_start("delete_file", {"path": "still-here.txt"}, "d1"))

    assert tracker.changes_for_result(_result("delete_file", "d1"), base_path=base) == []


def test_other_tools_and_malformed_events_are_ignored(tmp_path):
    base = tmp_path / "base"
    _write(base, "a.txt", "a")
    tracker = AgentFileChangeTracker()

    tracker.note_start(_start("execute_command", {"command": "echo hi > a.txt"}, "c1"))
    tracker.note_start(_start("read_file", {"path": "a.txt"}, "c2"))
    tracker.note_start(_start("write_file", {"content": "no path"}, "c3"))
    tracker.note_start(_start("write_file", "not a mapping", "c4"))
    tracker.note_start({
        "type": "tool_result", "tool_name": "write_file", "tool_input": {"path": "a.txt"},
    })

    assert len(tracker) == 0
    assert tracker.changes_for_result(_result("execute_command", "c1"), base_path=base) == []
    assert tracker.changes_for_result({"type": "thinking", "content": "x"}, base_path=base) == []


def test_backlog_is_bounded_and_never_keeps_file_contents(tmp_path):
    base = tmp_path / "base"
    for name in ("one.txt", "two.txt", "three.txt"):
        _write(base, name, name)
    tracker = AgentFileChangeTracker(max_pending=2)
    big = "x" * 200_000

    for call_id, name in (("c1", "one.txt"), ("c2", "two.txt"), ("c3", "three.txt")):
        tracker.note_start(_start("write_file", {"path": name, "content": big}, call_id))

    assert len(tracker) == 2
    assert all(big not in repr(pending) for pending in tracker._pending.values())
    assert tracker.changes_for_result(_result("write_file", "c1"), base_path=base) == []
    assert [c["path"] for c in tracker.changes_for_result(
        _result("write_file", "c3"), base_path=base)] == ["three.txt"]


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


def test_agent_file_events_reach_only_their_own_conversation(monkeypatch, tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    app = _app_with_agent(monkeypatch, base, _WritingAgent(base))

    seen = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as bystander, \
                client.websocket_connect("/ws") as websocket:
            bystander.send_json({"type": "subscribe", "session_id": "someone-else"})
            assert bystander.receive_json()["type"] == "subscribed"
            websocket.send_json({"task": "write a page", "session_id": "preview-test"})
            for _ in range(40):
                if websocket.receive_json()["type"] == "final_result":
                    break
            # Whatever reached the other conversation's page sits before this pong.
            bystander.send_json({"type": "ping"})
            for _ in range(40):
                event = bystander.receive_json()
                seen.append(event["type"])
                if event["type"] == "pong":
                    break

    assert seen == ["pong"]


class _WorkspaceAgent(_WritingAgent):
    """Also says which folder it works in, the way the real agent's context does."""

    def __init__(self, base: Path, folder: Path):
        super().__init__(base)
        self.context = SimpleNamespace(
            get_environment_state=lambda key: str(folder) if key == "active_workspace" else None,
        )


def test_websocket_run_names_the_folder_the_task_works_in(monkeypatch, tmp_path):
    base = tmp_path / "base"
    folder = base / "sessions" / "preview-test" / "workspaces" / "T001__write-a-page"
    folder.mkdir(parents=True)
    app = _app_with_agent(monkeypatch, base, _WorkspaceAgent(base, folder))

    received = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({"task": "write a page", "session_id": "preview-test"})
            for _ in range(40):
                event = websocket.receive_json()
                received.append(event)
                if event["type"] == "final_result":
                    break

    named = [event for event in received if event["type"] == "workspace"]
    # Once, relative to the base like every other workspace path, and before
    # the first thing the task does.
    assert [event["path"] for event in named] == [
        "sessions/preview-test/workspaces/T001__write-a-page",
    ]
    assert named[0]["session_id"] == "preview-test"
    kinds = [event["type"] for event in received]
    assert kinds.index("workspace") < kinds.index("tool_start")


def test_a_run_without_a_bound_folder_names_none(monkeypatch, tmp_path):
    base = tmp_path / "base"
    base.mkdir()
    app = _app_with_agent(monkeypatch, base, _WritingAgent(base))

    kinds = []
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({"task": "write a page", "session_id": "preview-test"})
            for _ in range(40):
                kinds.append(websocket.receive_json()["type"])
                if kinds[-1] == "final_result":
                    break

    assert "workspace" not in kinds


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


def test_a_previewed_page_still_loads_its_own_files(workspace, client):
    _write(workspace, "ws/app.js", "export default 1;\n")
    # A module script or a font is requested with the page's own origin.
    response = client.get("/workspace/raw/ws/app.js", headers={"origin": "null"})
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] in ("*", "null")
    # Any other caller is served as before.
    assert client.get("/workspace/files", headers={"origin": "http://localhost:3000"}).status_code == 200
