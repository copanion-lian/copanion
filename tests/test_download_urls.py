from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient

from copanion.cli.rendering.download_links import append_local_download_paths
from copanion.api.server import create_app
from copanion.core.runtime.output import sanitize_final_response
from copanion.utils.deliverables import (
    extract_deliverables_from_text,
    rewrite_download_links_for_attachments,
)
from copanion.utils.downloads import (
    download_url_for_path,
    local_path_for_download_url,
    normalize_internal_url,
    normalize_internal_urls,
)


def test_internal_url_normalization_is_route_scoped():
    content = (
        "[PDF](//download?path=sessions/s1/paper.pdf) "
        "![plot](///download?path=sessions/s1/plot.png) "
        "[CDN](//cdn.example.com/file.pdf) "
        "https://cdn.example.com//static/app.js "
        "`[example](//download?path=example)` "
        "```md\n[example](//download?path=example)\n``` "
        "[Static host](//static/logo.png)"
    )

    normalized = normalize_internal_urls(content)

    assert "[PDF](/download?path=sessions/s1/paper.pdf)" in normalized
    assert "![plot](/download?path=sessions/s1/plot.png)" in normalized
    assert "[CDN](//cdn.example.com/file.pdf)" in normalized
    assert "https://cdn.example.com//static/app.js" in normalized
    assert "`[example](//download?path=example)`" in normalized
    assert "```md\n[example](//download?path=example)\n```" in normalized
    assert "[Static host](//static/logo.png)" in normalized
    assert normalize_internal_url("//download?path=sessions/s1/paper.pdf") == (
        "/download?path=sessions/s1/paper.pdf"
    )
    assert normalize_internal_url("//cdn.example.com/file.pdf") == (
        "//cdn.example.com/file.pdf"
    )


def test_final_response_normalizes_internal_links_and_images():
    response = (
        "[PDF](//download?path=sessions/s1/paper.pdf)\n\n"
        "## Figures\n\n"
        "![Plot](//download?path=sessions/s1/plot.svg)"
    )

    cleaned = sanitize_final_response(response)

    assert "[PDF](/download?path=sessions/s1/paper.pdf)" in cleaned
    assert "![Plot](/download?path=sessions/s1/plot.svg)" in cleaned
    assert "## Figures" in cleaned


def test_download_url_prefers_file_base_relative_path(tmp_path: Path, monkeypatch):
    base = tmp_path / "base"
    target = base / "sessions" / "s1" / "workspaces" / "T001" / "deliverables" / "paper file.pdf"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"%PDF-test")

    monkeypatch.setenv("FILE_BASE_PATH", str(base))
    assert (
        download_url_for_path(target)
        == "/download?path=sessions/s1/workspaces/T001/deliverables/paper%20file.pdf"
    )
    assert (
        download_url_for_path(target, inline=True)
        == "/download?path=sessions/s1/workspaces/T001/deliverables/paper%20file.pdf&inline=1"
    )


def test_download_url_preserves_relative_paths():
    assert (
        download_url_for_path("sessions/s1/workspaces/T001/deliverables/paper file.pdf")
        == "/download?path=sessions/s1/workspaces/T001/deliverables/paper%20file.pdf"
    )


def test_download_route_serves_relative_path(tmp_path: Path, monkeypatch):
    base = tmp_path / "base"
    target = base / "sessions" / "s1" / "workspaces" / "T001" / "deliverables" / "paper.pdf"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"%PDF-test")

    monkeypatch.setenv("FILE_BASE_PATH", str(base))
    client = TestClient(create_app())
    rel = "sessions/s1/workspaces/T001/deliverables/paper.pdf"
    response = client.get("/download?path=" + quote(rel, safe="/"))

    assert response.status_code == 200
    assert response.content == b"%PDF-test"
    assert 'filename="paper.pdf"' in response.headers.get("content-disposition", "")


def test_local_path_for_download_url_resolves_under_file_base(tmp_path: Path, monkeypatch):
    base = tmp_path / "base"
    target = base / "sessions" / "s1" / "deliverables" / "paper.pdf"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"%PDF-test")

    monkeypatch.setenv("FILE_BASE_PATH", str(base))
    url = "/download?path=sessions/s1/deliverables/paper.pdf"

    assert local_path_for_download_url(url) == target.resolve()
    assert local_path_for_download_url("/" + url) == target.resolve()
    assert local_path_for_download_url("https://example.com" + url) is None
    assert local_path_for_download_url("//example.com" + url) is None
    assert local_path_for_download_url("/download?path=../secret.txt") is None


def test_cli_rewrites_download_links_to_local_paths(tmp_path: Path, monkeypatch):
    base = tmp_path / "base"
    target = base / "sessions" / "s1" / "deliverables" / "paper.pdf"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"%PDF-test")

    monkeypatch.setenv("FILE_BASE_PATH", str(base))
    content = "Final PDF: [Download paper.pdf](/download?path=sessions/s1/deliverables/paper.pdf)"

    rendered = append_local_download_paths(content)

    assert "/download?path=" not in rendered
    assert f"Download paper.pdf: `{target.resolve()}`" in rendered


def test_cli_removes_download_link_when_path_already_visible(tmp_path: Path, monkeypatch):
    base = tmp_path / "base"
    target = base / "sessions" / "s1" / "deliverables" / "paper.pdf"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"%PDF-test")

    monkeypatch.setenv("FILE_BASE_PATH", str(base))
    content = (
        "Final PDF: [Download paper.pdf](/download?path=sessions/s1/deliverables/paper.pdf)\n"
        f"Path: `{target.resolve()}`"
    )

    rendered = append_local_download_paths(content)

    assert "/download?path=" not in rendered
    assert rendered.count(str(target.resolve())) == 1
    assert "Download paper.pdf" in rendered


def test_deliverable_extraction_and_attachment_rewrite(tmp_path: Path, monkeypatch):
    base = tmp_path / "base"
    target = base / "sessions" / "s1" / "deliverables" / "paper.md"
    target.parent.mkdir(parents=True)
    target.write_text("paper", encoding="utf-8")
    monkeypatch.setenv("FILE_BASE_PATH", str(base))

    content = (
        "I created the report.\n"
        "[📥 paper.md](/download?path=sessions/s1/deliverables/paper.md)"
    )

    refs = extract_deliverables_from_text(content)
    rewritten = rewrite_download_links_for_attachments(content)

    assert len(refs) == 1
    assert refs[0].label == "📥 paper.md"
    assert refs[0].path == target.resolve()
    assert "/download?path=" not in rewritten
    assert "📥 paper.md" in rewritten
