from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from copanion.tools.shell.tools import _rewrite_workspace_scratch_targets


def _ctx(file_base: Path):
    workspace = file_base / "sessions" / "session_1" / "workspaces" / "T001__task"
    workspace.mkdir(parents=True)
    return SimpleNamespace(
        session_id="session_1",
        session_root=str(file_base / "sessions" / "session_1"),
        workspace_root=str(workspace),
        cwd=str(workspace),
    )


def test_scratch_rewrite_preserves_paths_under_file_base(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    ctx = _ctx(tmp_path)
    external_workspace = tmp_path / "deepsearch20260420v4"
    command = (
        f"mkdir -p {external_workspace}/deliverables && "
        f"cp deliverables/report.md {external_workspace}/deliverables/report.md"
    )

    rewritten, replacements = _rewrite_workspace_scratch_targets(ctx, command)

    assert rewritten == command
    assert replacements == {}


def test_scratch_rewrite_preserves_paths_under_active_workspace(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    ctx = _ctx(tmp_path)
    workspace_file = Path(ctx.workspace_root) / "deliverables" / "report.md"
    command = f"mkdir -p {workspace_file.parent} && cp report.md {workspace_file}"

    rewritten, replacements = _rewrite_workspace_scratch_targets(ctx, command)

    assert rewritten == command
    assert replacements == {}


def test_scratch_rewrite_moves_external_tmp_targets_once(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path / "file-base"))
    ctx = _ctx(tmp_path / "file-base")
    external = Path("/tmp/copanion-external-probe")
    command = f"mkdir -p {external} && cp report.md {external}/report.md"

    rewritten, replacements = _rewrite_workspace_scratch_targets(ctx, command)

    expected_dir = Path(ctx.workspace_root) / "tmp" / external.relative_to("/tmp")
    assert replacements[str(external)] == str(expected_dir)
    assert replacements[str(external / "report.md")] == str(expected_dir / "report.md")
    assert str(expected_dir / "report.md") in rewritten
    assert f"{ctx.workspace_root}/tmp{ctx.workspace_root}/tmp" not in rewritten
