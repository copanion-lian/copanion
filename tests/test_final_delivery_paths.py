"""Verify files left by the real CLI after a final export."""

import json
import subprocess
import sys

import pytest


@pytest.mark.e2e
@pytest.mark.parametrize(
    ("request_text", "requested_copy"),
    [
        ("", None),
        ("The operations team wants its copy at ops/release-note.md.", "ops/release-note.md"),
        ("Save the report in the ops/handoff directory.", "ops/handoff/handoff.md"),
        ("Save the report at deliverables/handoff.md.", "deliverables/handoff.md"),
    ],
)
def test_final_delivery_paths(tmp_path, request_text, requested_copy):
    workspace = tmp_path / "workspaces" / "task"
    workspace.mkdir(parents=True)
    result = tmp_path / "result.json"
    task = (
        f"workspace={workspace}\nPrepare a final report named handoff.md stating "
        f"that ticket T7 was resolved. {request_text}"
    )
    subprocess.run(
        [sys.executable, "-m", "copanion.main", "--file-base-path", str(tmp_path),
         "--new-session", "--no-memory", "--no-mcp", "--no-browser", "--output",
         str(result), task],
        check=True, timeout=780,
    )
    assert json.loads(result.read_text(encoding="utf-8"))["success"]
    canonical = workspace / "deliverables" / "handoff.md"
    content = canonical.read_bytes()
    assert b"T7" in content
    expected = {canonical}
    if requested_copy:
        requested = workspace / requested_copy
        assert requested.read_bytes() == content
        expected.add(requested)
    assert set(workspace.rglob("handoff.md")) | set(workspace.rglob("release-note.md")) == expected
