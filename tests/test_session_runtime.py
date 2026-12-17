from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from copanion.api.server import create_app
from copanion.core.execution_context import ExecutionContext
from copanion.core.write_permission import WritePolicy, is_path_writable
from copanion.core.session_runtime import (
    canonical_task_text,
    cmd_output_dir,
    drop_task_workspace,
    ensure_session,
    get_active_task_workspace,
    get_or_create_current_session_id,
    prune_empty_sessions,
    record_task_workspace_turn,
    rebind_active_task_workspace,
    reserve_task_workspace,
    save_task_plan_payload,
    set_current_session_id,
    set_current_session_id_if_missing,
    task_workspace_is_unused,
    tool_results_dir,
    touch_session,
    user_files_dir,
    user_files_path,
)
from copanion.core.jobs import JobManager
from copanion.tools.shell.tools import StartBackgroundCommandTool


def test_current_session_pointer_and_session_dirs(tmp_path: Path) -> None:
    sid = get_or_create_current_session_id(tmp_path, updated_by="test")

    pointer = json.loads((tmp_path / "current_session.json").read_text())
    assert pointer["current_active_session_id"] == sid
    assert (tmp_path / "sessions" / sid / "status.json").exists()
    assert cmd_output_dir(tmp_path, sid) == tmp_path / "sessions" / sid / "cmd_output"
    assert tool_results_dir(tmp_path, sid) == tmp_path / "sessions" / sid / "tool_results"
    assert user_files_dir(tmp_path, sid) == tmp_path / "sessions" / sid / "user-files"

    explicit = set_current_session_id(tmp_path, "session_custom", updated_by="test")
    assert explicit == "session_custom"
    pointer = json.loads((tmp_path / "current_session.json").read_text())
    assert pointer["current_active_session_id"] == "session_custom"


def test_ensure_session_does_not_touch_existing_activity_time(tmp_path: Path) -> None:
    root = ensure_session(tmp_path, "session_a")
    status_path = root / "status.json"
    status = json.loads(status_path.read_text())
    status["last_run_datetime"] = "2000-01-01T00:00:00+00:00"
    status_path.write_text(json.dumps(status), encoding="utf-8")

    ensure_session(tmp_path, "session_a")

    unchanged = json.loads(status_path.read_text())
    assert unchanged["last_run_datetime"] == "2000-01-01T00:00:00+00:00"

    touch_session(tmp_path, "session_a")
    touched = json.loads(status_path.read_text())
    assert touched["last_run_datetime"] != "2000-01-01T00:00:00+00:00"


def test_read_only_user_files_path_does_not_create_session(tmp_path: Path) -> None:
    path = user_files_path(tmp_path, "session_missing")

    assert path == tmp_path / "sessions" / "session_missing" / "user-files"
    assert not path.exists()
    assert not path.parent.exists()


def test_prune_empty_sessions_preserves_current_and_sessions_with_data(tmp_path: Path) -> None:
    current = set_current_session_id(tmp_path, "session_current", updated_by="test")
    empty = ensure_session(tmp_path, "session_empty")
    populated = ensure_session(tmp_path, "session_populated")
    (populated / "user-files" / "input.txt").write_text("data", encoding="utf-8")
    for status in (
        empty / "status.json",
        populated / "status.json",
        tmp_path / "sessions" / current / "status.json",
    ):
        os.utime(status, (1, 1))

    removed = prune_empty_sessions(tmp_path, older_than_seconds=60, now=3600)

    assert removed == ["session_empty"]
    assert not empty.exists()
    assert populated.exists()
    assert (tmp_path / "sessions" / current).exists()


def test_prune_preserves_session_when_job_index_is_malformed(tmp_path: Path) -> None:
    root = ensure_session(tmp_path, "session_jobs_unknown")
    os.utime(root / "status.json", (1, 1))
    jobs_dir = tmp_path / "agent-jobs" / "session_jobs_unknown"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "jobs.json").write_text("{bad", encoding="utf-8")

    removed = prune_empty_sessions(tmp_path, older_than_seconds=60, now=3600)

    assert removed == []
    assert root.exists()


@pytest.mark.parametrize(
    "job_index",
    ({}, {"jobs": [None]}, {"jobs": [{"status": "running"}]}),
)
def test_prune_preserves_session_when_job_index_shape_is_unknown(
    tmp_path: Path,
    job_index: dict,
) -> None:
    root = ensure_session(tmp_path, "session_jobs_unknown")
    os.utime(root / "status.json", (1, 1))
    jobs_dir = tmp_path / "agent-jobs" / "session_jobs_unknown"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "jobs.json").write_text(json.dumps(job_index), encoding="utf-8")

    assert prune_empty_sessions(tmp_path, older_than_seconds=60, now=3600) == []
    assert root.exists()


def test_prune_ignores_session_directory_scan_errors(tmp_path: Path, monkeypatch) -> None:
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    original_iterdir = Path.iterdir

    def guarded_iterdir(path: Path):
        if path == sessions:
            raise PermissionError("denied")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", guarded_iterdir)

    assert prune_empty_sessions(tmp_path) == []


def test_concurrent_touch_does_not_overwrite_task_status(tmp_path: Path) -> None:
    ensure_session(tmp_path, "session_race")

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [
            pool.submit(touch_session, tmp_path, "session_race")
            for _ in range(20)
        ]
        futures.append(
            pool.submit(
                reserve_task_workspace,
                tmp_path,
                "session_race",
                "Write a report",
            )
        )
        for future in futures:
            future.result()

    status = json.loads(
        (tmp_path / "sessions" / "session_race" / "status.json").read_text()
    )
    assert status["active_task_id"] == "T001"
    assert "T001" in status["task_workspaces"]


def test_concurrent_task_reservations_allocate_distinct_workspaces(tmp_path: Path) -> None:
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                reserve_task_workspace,
                tmp_path,
                "session_race",
                "Same task",
            )
            for _ in range(2)
        ]
        records = [future.result() for future in futures]

    assert {record.task_id for record in records} == {"T001", "T002"}
    assert len({record.workspace_root for record in records}) == 2
    status = json.loads(
        (tmp_path / "sessions" / "session_race" / "status.json").read_text()
    )
    assert set(status["task_workspaces"]) == {"T001", "T002"}


def test_concurrent_plan_saves_keep_file_and_status_consistent(tmp_path: Path) -> None:
    task = reserve_task_workspace(tmp_path, "session_plan", "Plan a report")

    def save(goal: str) -> None:
        save_task_plan_payload(
            tmp_path,
            "session_plan",
            task.workspace_root,
            {"goal": goal, "steps": []},
            task_id=task.task_id,
            task_slug=task.slug,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(save, ("Plan A", "Plan B")))

    plan = json.loads((Path(task.workspace_root) / "plan.json").read_text())
    status = json.loads(
        (tmp_path / "sessions" / "session_plan" / "status.json").read_text()
    )
    assert status["active_plan_goal"] == plan["plan"]["goal"]
    assert status["task_workspaces"][task.task_id]["plan_goal"] == plan["plan"]["goal"]


def test_stale_plan_save_does_not_modify_rebound_workspace_status(tmp_path: Path) -> None:
    task = reserve_task_workspace(tmp_path, "session_plan", "Plan a report")
    save_task_plan_payload(
        tmp_path,
        "session_plan",
        task.workspace_root,
        {"goal": "Original", "steps": []},
        task_id=task.task_id,
        task_slug=task.slug,
    )
    rebound = tmp_path / "rebound"
    rebind_active_task_workspace(
        tmp_path,
        "session_plan",
        rebound,
        task_id=task.task_id,
        task_text="Continue in rebound workspace",
    )
    before = json.loads(
        (tmp_path / "sessions" / "session_plan" / "status.json").read_text()
    )

    save_task_plan_payload(
        tmp_path,
        "session_plan",
        task.workspace_root,
        {"goal": "Stale", "steps": []},
        task_id=task.task_id,
        task_slug=task.slug,
    )

    after = json.loads(
        (tmp_path / "sessions" / "session_plan" / "status.json").read_text()
    )
    assert after["task_workspaces"][task.task_id]["workspace_root"] == str(rebound)
    assert after["task_workspaces"][task.task_id].get("plan_goal") == before[
        "task_workspaces"
    ][task.task_id].get("plan_goal")
    assert after["active_plan_path"] == before["active_plan_path"]


def test_lazy_current_session_publication_is_compare_and_set(tmp_path: Path) -> None:
    first = set_current_session_id_if_missing(
        tmp_path,
        "session_first",
        updated_by="first",
    )
    second = set_current_session_id_if_missing(
        tmp_path,
        "session_second",
        updated_by="second",
    )

    assert first == "session_first"
    assert second == "session_first"
    pointer = json.loads((tmp_path / "current_session.json").read_text())
    assert pointer["current_active_session_id"] == "session_first"
    assert not (tmp_path / "sessions" / "session_second").exists()


def test_file_listing_is_read_only_but_upload_materializes_session(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.utils.config import get_settings

    get_settings().file_base_path = str(tmp_path)
    client = TestClient(create_app())

    listed = client.get("/files?session_id=session_browser_history")

    assert listed.status_code == 200
    assert listed.json()["files"] == []
    session_root = tmp_path / "sessions" / "session_browser_history"
    assert not session_root.exists()

    uploaded = client.post(
        "/files/upload",
        data={"session_id": "session_browser_history"},
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )

    assert uploaded.status_code == 200
    assert uploaded.json()["success"] is True
    assert (session_root / "user-files" / "notes.txt").read_bytes() == b"hello"


def test_file_delete_and_clear_include_legacy_uploads(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.utils.config import get_settings

    get_settings().file_base_path = str(tmp_path)
    legacy = tmp_path / "user-files" / "session_legacy"
    legacy.mkdir(parents=True)
    (legacy / "old.txt").write_text("old", encoding="utf-8")
    (legacy / "shared.txt").write_text("legacy", encoding="utf-8")
    canonical = user_files_dir(tmp_path, "session_legacy")
    (canonical / "shared.txt").write_text("canonical", encoding="utf-8")
    client = TestClient(create_app())

    duplicate_deleted = client.delete("/files/shared.txt?session_id=session_legacy")
    assert duplicate_deleted.status_code == 200
    assert not (canonical / "shared.txt").exists()
    assert not (legacy / "shared.txt").exists()
    (legacy / "shared.txt").write_text("legacy", encoding="utf-8")
    (canonical / "shared.txt").write_text("canonical", encoding="utf-8")

    deleted = client.delete("/files/old.txt?session_id=session_legacy")
    assert deleted.status_code == 200
    assert not (legacy / "old.txt").exists()

    cleared = client.post("/files/clear?session_id=session_legacy")
    assert cleared.status_code == 200
    assert cleared.json()["deleted_count"] == 2
    assert canonical.is_dir()
    assert list(canonical.iterdir()) == []
    assert not legacy.exists()


def test_legacy_file_routes_sanitize_session_id(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.utils.config import get_settings

    get_settings().file_base_path = str(tmp_path)
    outside = tmp_path / "target"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    client = TestClient(create_app())

    response = client.post("/files/clear?session_id=../../target")

    assert response.status_code == 200
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_task_workspace_has_semantic_slug_and_manifest(tmp_path: Path) -> None:
    task = reserve_task_workspace(
        tmp_path,
        "session_a",
        "Train a SASRec feature model and write the report",
    )

    root = Path(task.workspace_root)
    assert root.parent == tmp_path / "sessions" / "session_a" / "workspaces"
    assert root.name.startswith("T001__")
    assert "train-a-sasrec-feature-model" in root.name
    manifest = json.loads((root / "task.json").read_text(encoding="utf-8"))
    assert manifest["task_id"] == "T001"
    assert manifest["session_id"] == "session_a"
    assert manifest["workspace_root"] == str(root)


def test_task_workspace_is_unused_detects_bookkeeping_only(tmp_path: Path) -> None:
    task = reserve_task_workspace(tmp_path, "session_a", "A quick lookup")
    root = Path(task.workspace_root)
    # Fresh workspace holds only task.json + turns.jsonl -> unused.
    assert task_workspace_is_unused(root) is True

    # A real deliverable makes it "used".
    (root / "report.md").write_text("# result", encoding="utf-8")
    assert task_workspace_is_unused(root) is False

    # A sub-directory also counts as used.
    used2 = reserve_task_workspace(tmp_path, "session_a", "Another task")
    (Path(used2.workspace_root) / "deliverables").mkdir()
    assert task_workspace_is_unused(used2.workspace_root) is False

    # Missing directory counts as unused.
    assert task_workspace_is_unused(tmp_path / "nope") is True

    continued = reserve_task_workspace(tmp_path, "session_a", "Continued task")
    assert record_task_workspace_turn(
        tmp_path,
        "session_a",
        continued.workspace_root,
        "Continue this task",
    ) is not None
    assert task_workspace_is_unused(continued.workspace_root) is False


def test_drop_task_workspace_removes_dir_and_manifest_entry(tmp_path: Path) -> None:
    task = reserve_task_workspace(tmp_path, "session_a", "A quick lookup")
    root = Path(task.workspace_root)
    assert root.is_dir()
    status_path = tmp_path / "sessions" / "session_a" / "status.json"
    before = json.loads(status_path.read_text())
    assert task.task_id in before["task_workspaces"]
    assert before["active_workspace_root"] == task.workspace_root

    removed = drop_task_workspace(
        tmp_path, "session_a", task.workspace_root, task_id=task.task_id
    )

    assert removed is True
    assert not root.exists()
    after = json.loads(status_path.read_text())
    assert task.task_id not in after["task_workspaces"]
    assert after["active_workspace_root"] is None
    assert get_active_task_workspace(tmp_path, "session_a") is None


def test_drop_task_workspace_preserves_running_job_workspace(tmp_path: Path) -> None:
    task = reserve_task_workspace(tmp_path, "session_a", "A quick lookup")
    jobs_dir = tmp_path / "agent-jobs" / "session_a"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "jobs.json").write_text(
        json.dumps({
            "jobs": [{
                "job_id": "job_live",
                "status": "running",
                "workspace_root": task.workspace_root,
                "working_dir": task.workspace_root,
            }]
        }),
        encoding="utf-8",
    )

    removed = drop_task_workspace(
        tmp_path,
        "session_a",
        task.workspace_root,
        task_id=task.task_id,
    )

    assert removed is False
    assert Path(task.workspace_root).exists()
    status = json.loads((tmp_path / "sessions" / "session_a" / "status.json").read_text())
    assert task.task_id in status["task_workspaces"]


def test_drop_task_workspace_preserves_unknown_job_state(tmp_path: Path) -> None:
    task = reserve_task_workspace(tmp_path, "session_a", "A quick lookup")
    jobs_dir = tmp_path / "agent-jobs" / "session_a"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "jobs.json").write_text("{bad", encoding="utf-8")

    assert drop_task_workspace(
        tmp_path,
        "session_a",
        task.workspace_root,
        task_id=task.task_id,
    ) is False
    assert Path(task.workspace_root).exists()


def test_drop_task_workspace_keeps_manifest_when_deletion_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    task = reserve_task_workspace(tmp_path, "session_a", "A quick lookup")
    import shutil

    monkeypatch.setattr(shutil, "rmtree", lambda *args, **kwargs: None)

    assert drop_task_workspace(
        tmp_path,
        "session_a",
        task.workspace_root,
        task_id=task.task_id,
    ) is False
    status = json.loads((tmp_path / "sessions" / "session_a" / "status.json").read_text())
    assert task.task_id in status["task_workspaces"]
    assert Path(task.workspace_root).exists()


def test_drop_task_workspace_falls_back_to_prior_real_workspace(tmp_path: Path) -> None:
    first = reserve_task_workspace(tmp_path, "session_a", "Write the report")
    (Path(first.workspace_root) / "report.md").write_text("# r", encoding="utf-8")
    second = reserve_task_workspace(tmp_path, "session_a", "A quick lookup")
    status_path = tmp_path / "sessions" / "session_a" / "status.json"
    assert json.loads(status_path.read_text())["active_workspace_root"] == second.workspace_root

    # Reaping the latest (unused) workspace restores the active pointer to the
    # previous real task rather than nulling it.
    drop_task_workspace(tmp_path, "session_a", second.workspace_root, task_id=second.task_id)

    after = json.loads(status_path.read_text())
    assert after["active_workspace_root"] == first.workspace_root
    assert after["active_task_id"] == first.task_id
    active = get_active_task_workspace(tmp_path, "session_a")
    assert active is not None and active.workspace_root == first.workspace_root


def test_drop_task_workspace_does_not_orphan_rebound_entry(tmp_path: Path) -> None:
    # Simulate a task that was auto-allocated, then rebound to a different dir
    # mid-turn: the manifest entry for the task_id now points at the rebound
    # path, while the original auto dir is empty.
    task = reserve_task_workspace(tmp_path, "session_a", "Auto allocated")
    rebound = tmp_path / "user_designated_output"
    rebound.mkdir()
    rebind_active_task_workspace(
        tmp_path, "session_a", rebound, task_id=task.task_id, task_text="Auto allocated"
    )
    original_dir = Path(task.workspace_root)
    # The original auto dir still exists but the manifest now points at rebound.
    status_path = tmp_path / "sessions" / "session_a" / "status.json"
    assert json.loads(status_path.read_text())["task_workspaces"][task.task_id][
        "workspace_root"
    ] == str(rebound)

    # Reaping the (empty) original must NOT delete the rebound manifest entry.
    drop_task_workspace(tmp_path, "session_a", task.workspace_root, task_id=task.task_id)

    after = json.loads(status_path.read_text())
    assert task.task_id in after["task_workspaces"]
    assert after["task_workspaces"][task.task_id]["workspace_root"] == str(rebound)
    assert not original_dir.exists()


def test_active_task_workspace_round_trips_through_session_status(tmp_path: Path) -> None:
    task = reserve_task_workspace(tmp_path, "session_a", "Write the first draft")

    active = get_active_task_workspace(tmp_path, "session_a")

    assert active is not None
    assert active.task_id == task.task_id
    assert active.workspace_root == task.workspace_root
    status = json.loads((tmp_path / "sessions" / "session_a" / "status.json").read_text())
    assert status["active_workspace_root"] == task.workspace_root
    assert status["current_workspace_root"] == task.workspace_root


def test_subagent_workspace_does_not_replace_root_session_pointer(tmp_path: Path) -> None:
    root = reserve_task_workspace(tmp_path, "session_a", "Write the first draft")
    child = reserve_task_workspace(
        tmp_path,
        "session_a",
        "Review the draft",
        parent_task_id=root.task_id,
        parent_workspace_root=root.workspace_root,
    )

    status = json.loads((tmp_path / "sessions" / "session_a" / "status.json").read_text())

    assert status["active_task_id"] == root.task_id
    assert status["active_workspace_root"] == root.workspace_root
    assert status["current_workspace_root"] == root.workspace_root
    assert any(
        task["workspace_root"] == child.workspace_root
        for task in status["task_workspaces"].values()
    )


def test_subagent_rebind_does_not_replace_root_session_pointer(tmp_path: Path) -> None:
    root = reserve_task_workspace(tmp_path, "session_a", "Write the first draft")
    child = reserve_task_workspace(
        tmp_path,
        "session_a",
        "Review the draft",
        parent_task_id=root.task_id,
        parent_workspace_root=root.workspace_root,
    )
    explicit = Path(child.workspace_root) / "review-output"

    rebound = rebind_active_task_workspace(
        tmp_path,
        "session_a",
        explicit,
        task_id=child.task_id,
        parent_task_id=root.task_id,
        previous_workspace_root=child.workspace_root,
        task_text="Continue the child review",
    )
    status = json.loads((tmp_path / "sessions" / "session_a" / "status.json").read_text())

    assert rebound.parent_task_id == root.task_id
    assert status["active_task_id"] == root.task_id
    assert status["active_workspace_root"] == root.workspace_root
    assert status["current_workspace_root"] == root.workspace_root
    assert any(
        task["workspace_root"] == str(explicit)
        and task["parent_task_id"] == root.task_id
        for task in status["task_workspaces"].values()
    )


def test_nested_rebind_uses_previous_path_when_ids_repeat(tmp_path: Path) -> None:
    root = reserve_task_workspace(tmp_path, "session_a", "Root task")
    branch_one = reserve_task_workspace(
        tmp_path, "session_a", "Branch one",
        parent_task_id=root.task_id,
        parent_workspace_root=root.workspace_root,
    )
    branch_two = reserve_task_workspace(
        tmp_path, "session_a", "Branch two",
        parent_task_id=root.task_id,
        parent_workspace_root=root.workspace_root,
    )
    parent_one = reserve_task_workspace(
        tmp_path, "session_a", "Nested parent one",
        parent_task_id=branch_one.task_id,
        parent_workspace_root=branch_one.workspace_root,
    )
    parent_two = reserve_task_workspace(
        tmp_path, "session_a", "Nested parent two",
        parent_task_id=branch_two.task_id,
        parent_workspace_root=branch_two.workspace_root,
    )
    child_one = reserve_task_workspace(
        tmp_path, "session_a", "Nested child one",
        parent_task_id=parent_one.task_id,
        parent_workspace_root=parent_one.workspace_root,
    )
    child_two = reserve_task_workspace(
        tmp_path, "session_a", "Nested child two",
        parent_task_id=parent_two.task_id,
        parent_workspace_root=parent_two.workspace_root,
    )
    assert child_one.task_id == child_two.task_id == "SA001"
    assert child_one.parent_task_id == child_two.parent_task_id == "SA001"
    target = Path(child_one.workspace_root) / "rebound"

    rebind_active_task_workspace(
        tmp_path,
        "session_a",
        target,
        task_id=child_one.task_id,
        parent_task_id=child_one.parent_task_id,
        previous_workspace_root=child_one.workspace_root,
    )

    status = json.loads((tmp_path / "sessions/session_a/status.json").read_text())
    child_paths = {
        task["workspace_root"]
        for task in status["task_workspaces"].values()
        if task.get("task_id") == "SA001"
        and task.get("parent_task_id") == "SA001"
    }
    assert str(target) in child_paths
    assert child_two.workspace_root in child_paths
    assert child_one.workspace_root not in child_paths


def test_child_rebind_cannot_overwrite_same_id_root_entry(tmp_path: Path) -> None:
    root = reserve_task_workspace(tmp_path, "session_a", "Root task")
    branch = Path(root.workspace_root) / "subagents/M1__R1"
    branch.mkdir(parents=True)
    (branch / "task.json").write_text(json.dumps({
        "task_id": root.task_id,
        "parent_task_id": root.task_id,
        "slug": "branch",
        "title": "Branch task",
        "workspace_root": str(branch),
    }), encoding="utf-8")
    target = branch / "rebound"

    child = rebind_active_task_workspace(
        tmp_path,
        "session_a",
        target,
        task_id=root.task_id,
        parent_task_id=root.task_id,
        previous_workspace_root=branch,
    )
    status = json.loads((tmp_path / "sessions/session_a/status.json").read_text())

    assert child.parent_task_id == root.task_id
    assert status["task_workspaces"][root.task_id]["parent_task_id"] is None
    assert status["task_workspaces"][root.task_id]["workspace_root"] == root.workspace_root
    child_entries = [
        task
        for key, task in status["task_workspaces"].items()
        if key != root.task_id and task.get("workspace_root") == str(target)
    ]
    assert len(child_entries) == 1
    assert child_entries[0]["parent_task_id"] == root.task_id


def test_record_task_workspace_turn_updates_existing_workspace(tmp_path: Path) -> None:
    task = reserve_task_workspace(tmp_path, "session_a", "Write the first draft")

    updated = record_task_workspace_turn(
        tmp_path,
        "session_a",
        task.workspace_root,
        "Revise the conclusion",
    )

    assert updated is not None
    assert updated.task_id == task.task_id
    manifest = json.loads((Path(task.workspace_root) / "task.json").read_text())
    assert manifest["latest_request"] == "Revise the conclusion"
    turns = (Path(task.workspace_root) / "turns.jsonl").read_text().strip().splitlines()
    assert len(turns) == 2
    assert json.loads(turns[-1])["request"] == "Revise the conclusion"


def test_rebind_active_task_workspace_updates_status_and_manifest(tmp_path: Path) -> None:
    task = reserve_task_workspace(tmp_path, "session_a", "Write the first draft")
    explicit = tmp_path / "deepsearch20260420v4"

    rebound = rebind_active_task_workspace(
        tmp_path,
        "session_a",
        explicit,
        task_id=task.task_id,
        task_text="Continue the first draft in the explicit workspace",
    )

    assert rebound.task_id == task.task_id
    assert rebound.workspace_root == str(explicit)
    manifest = json.loads((explicit / "task.json").read_text(encoding="utf-8"))
    assert manifest["task_id"] == "T001"
    assert manifest["workspace_root"] == str(explicit)
    assert manifest["latest_request"] == "Continue the first draft in the explicit workspace"

    status = json.loads((tmp_path / "sessions" / "session_a" / "status.json").read_text())
    assert status["active_task_id"] == "T001"
    assert status["active_workspace_root"] == str(explicit)
    assert status["current_workspace_root"] == str(explicit)
    assert status["task_workspaces"]["T001"]["workspace_root"] == str(explicit)


def test_rebind_to_existing_workspace_preserves_target_task_identity(tmp_path: Path) -> None:
    prior = reserve_task_workspace(tmp_path, "session_a", "Run the research workflow")
    save_task_plan_payload(
        tmp_path,
        "session_a",
        prior.workspace_root,
        {"goal": "TARGET PLAN", "steps": []},
        task_id=prior.task_id,
        task_slug=prior.slug,
    )
    fresh = reserve_task_workspace(tmp_path, "session_a", "hi")
    save_task_plan_payload(
        tmp_path,
        "session_a",
        fresh.workspace_root,
        {"goal": "SOURCE PLAN", "steps": []},
        task_id=fresh.task_id,
        task_slug=fresh.slug,
    )
    prior_manifest_path = Path(prior.workspace_root) / "task.json"
    prior_manifest = json.loads(prior_manifest_path.read_text(encoding="utf-8"))

    rebound = rebind_active_task_workspace(
        tmp_path,
        "session_a",
        prior.workspace_root,
        task_id=fresh.task_id,
        previous_workspace_root=fresh.workspace_root,
        task_text="Resume the research workflow",
    )

    assert rebound.task_id == prior.task_id
    manifest = json.loads(prior_manifest_path.read_text(encoding="utf-8"))
    assert manifest["task_id"] == prior.task_id
    assert manifest["logical_task_uuid"] == prior_manifest["logical_task_uuid"]
    assert manifest["initial_request"] == "Run the research workflow"
    assert manifest["latest_request"] == "Resume the research workflow"
    target_plan = json.loads(
        (Path(prior.workspace_root) / "plan.json").read_text(encoding="utf-8")
    )
    assert target_plan["plan"]["goal"] == "TARGET PLAN"
    status = json.loads(
        (tmp_path / "sessions/session_a/status.json").read_text(encoding="utf-8")
    )
    assert status["active_task_id"] == prior.task_id
    assert status["active_workspace_root"] == prior.workspace_root
    assert status["active_plan_goal"] == "TARGET PLAN"
    assert status["active_plan_path"] == str(
        Path(prior.workspace_root) / "plan.json"
    )
    assert status["task_workspaces"][fresh.task_id]["workspace_root"] == (
        fresh.workspace_root
    )


def test_rebind_existing_target_keeps_same_id_session_entry_distinct(tmp_path: Path) -> None:
    original = reserve_task_workspace(tmp_path, "session_a", "Original T001 task")
    fresh = reserve_task_workspace(tmp_path, "session_a", "Resume external task")
    external = tmp_path / "external-existing-workspace"
    external.mkdir()
    (external / "task.json").write_text(json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "e" * 32,
        "slug": "external-existing-workspace",
        "title": "External T001 task",
        "workspace_root": str(external),
        "initial_request": "External research task",
        "latest_request": "External research task",
        "parent_task_id": None,
    }), encoding="utf-8")

    rebound = rebind_active_task_workspace(
        tmp_path,
        "session_a",
        external,
        task_id=fresh.task_id,
        previous_workspace_root=fresh.workspace_root,
        task_text="Resume external research task",
    )

    assert rebound.task_id == "T001"
    status = json.loads(
        (tmp_path / "sessions/session_a/status.json").read_text(encoding="utf-8")
    )
    assert status["task_workspaces"]["T001"]["workspace_root"] == (
        original.workspace_root
    )
    external_entries = [
        value
        for key, value in status["task_workspaces"].items()
        if key != "T001" and value.get("workspace_root") == str(external)
    ]
    assert len(external_entries) == 1
    active = get_active_task_workspace(tmp_path, "session_a")
    assert active is not None
    assert active.task_id == "T001"
    assert active.workspace_root == str(external)

    second_external = tmp_path / "second" / external.name
    second_external.mkdir(parents=True)
    (second_external / "task.json").write_text(json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "f" * 32,
        "slug": "second-external-workspace",
        "title": "Second external T001 task",
        "workspace_root": str(second_external),
        "initial_request": "Second external task",
        "latest_request": "Second external task",
        "parent_task_id": None,
    }), encoding="utf-8")
    rebind_active_task_workspace(
        tmp_path,
        "session_a",
        second_external,
        task_id=fresh.task_id,
        previous_workspace_root=str(external),
        task_text="Resume second external task",
    )
    status = json.loads(
        (tmp_path / "sessions/session_a/status.json").read_text(encoding="utf-8")
    )
    same_name_entries = [
        value
        for value in status["task_workspaces"].values()
        if value.get("workspace_root") in {str(external), str(second_external)}
    ]
    assert len(same_name_entries) == 2


def test_rebind_existing_target_without_plan_clears_active_plan_pointer(tmp_path: Path) -> None:
    source = reserve_task_workspace(tmp_path, "session_a", "Source task")
    save_task_plan_payload(
        tmp_path,
        "session_a",
        source.workspace_root,
        {"goal": "SOURCE PLAN", "steps": []},
        task_id=source.task_id,
        task_slug=source.slug,
    )
    target = reserve_task_workspace(tmp_path, "session_a", "Target task")
    target_plan = Path(target.workspace_root) / "plan.json"
    target_plan.unlink(missing_ok=True)

    rebind_active_task_workspace(
        tmp_path,
        "session_a",
        target.workspace_root,
        task_id=source.task_id,
        previous_workspace_root=source.workspace_root,
        task_text="Adopt target task",
    )

    status = json.loads(
        (tmp_path / "sessions/session_a/status.json").read_text(encoding="utf-8")
    )
    assert status["active_workspace_root"] == target.workspace_root
    assert "active_plan_path" not in status
    assert "active_plan_goal" not in status


def test_task_workspace_slug_uses_canonical_user_task_from_runner_prompt(tmp_path: Path) -> None:
    wrapped = """MODE-B E2E task execution for debugging the generalist agent.
Complete the user task normally. Preserve the task tag and intent.

Task T04:
请列出MSRA的历任院长。"""

    assert canonical_task_text(wrapped) == "请列出MSRA的历任院长。"
    task = reserve_task_workspace(tmp_path, "session_a", wrapped)

    root = Path(task.workspace_root)
    assert "mode-b-e2e" not in root.name
    manifest = json.loads((root / "task.json").read_text(encoding="utf-8"))
    assert manifest["display_request"] == "请列出MSRA的历任院长。"


def test_task_workspace_slug_prefers_explicit_skill_tag_after_debug_preface(tmp_path: Path) -> None:
    wrapped = """MODE-A fix-as-you-go E2E debug task. Preserve generalist agent behavior.

[auto research]
Title: Synthesizing High-Density Value Prompts

Research Vision: build value-centric prompting.

Target venue: ICML 2026."""

    canonical = canonical_task_text(wrapped)

    assert canonical.startswith("[auto research]")
    assert "MODE-A" not in canonical
    assert "Research Vision" in canonical
    task = reserve_task_workspace(tmp_path, "session_a", wrapped)
    root = Path(task.workspace_root)
    assert "mode-a-fix-as-you-go" not in root.name
    assert "auto-research" in root.name
    manifest = json.loads((root / "task.json").read_text(encoding="utf-8"))
    assert manifest["display_request"] == canonical


def test_subagent_workspace_nests_under_parent_workspace(tmp_path: Path) -> None:
    parent = reserve_task_workspace(tmp_path, "session_a", "Parent task")
    child = reserve_task_workspace(
        tmp_path,
        "session_a",
        "Audit citations",
        parent_task_id=parent.task_id,
        parent_workspace_root=parent.workspace_root,
    )

    child_root = Path(child.workspace_root)
    assert child_root.parent == Path(parent.workspace_root) / "subagents"
    assert child.parent_task_id == "T001"
    assert child_root.name.startswith("SA001__")

    active = get_active_task_workspace(tmp_path, "session_a")
    assert active is not None
    assert active.task_id == parent.task_id
    assert active.workspace_root == parent.workspace_root


def test_active_workspace_falls_back_from_stale_subagent_pointer(tmp_path: Path) -> None:
    parent = reserve_task_workspace(tmp_path, "session_a", "Parent task")
    child = reserve_task_workspace(
        tmp_path,
        "session_a",
        "Audit citations",
        parent_task_id=parent.task_id,
        parent_workspace_root=parent.workspace_root,
    )
    status_path = tmp_path / "sessions" / "session_a" / "status.json"
    status = json.loads(status_path.read_text())
    status["active_task_id"] = child.task_id
    status_path.write_text(json.dumps(status), encoding="utf-8")

    active = get_active_task_workspace(tmp_path, "session_a")

    assert active is not None
    assert active.task_id == parent.task_id
    assert active.parent_task_id is None


def test_job_record_persists_task_ownership(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    log.write_text("running\n")
    manager = JobManager(tmp_path, session_id="session_a")
    record = manager.register_start(
        pid=99999999,
        command="echo hi",
        working_dir=str(tmp_path),
        log_file=str(log),
        task_id="T001",
        parent_task_id=None,
        workspace_root=str(tmp_path / "sessions" / "session_a" / "workspaces" / "T001__task"),
    )

    reloaded = JobManager(tmp_path, session_id="session_a").get(record.job_id)
    assert reloaded is not None
    assert reloaded.task_id == "T001"
    assert reloaded.workspace_root and "T001__task" in reloaded.workspace_root


def test_write_policy_blocks_sibling_session_workspace_escape(tmp_path: Path) -> None:
    active = tmp_path / "sessions" / "session_a" / "workspaces" / "T001__task"
    sibling = tmp_path / "sessions" / "session_a" / "workspaces" / "T002__other"
    active.mkdir(parents=True)
    sibling.mkdir(parents=True)
    policy = WritePolicy(
        level="whitelist",
        file_base_path=str(tmp_path),
        workspace=str(active),
    )

    ok, _ = is_path_writable(policy, str(active / "report.md"))
    assert ok
    ok, reason = is_path_writable(policy, str(sibling / "report.md"))
    assert not ok
    assert "escapes the active task workspace" in reason

    policy.extra_whitelist.add(str(sibling))
    ok, _ = is_path_writable(policy, str(sibling / "report.md"))
    assert ok


@pytest.mark.asyncio
async def test_background_command_rejects_working_dir_escape(tmp_path: Path) -> None:
    workspace = tmp_path / "sessions" / "session_a" / "workspaces" / "T001__task"
    workspace.mkdir(parents=True)
    outside = tmp_path / "sessions" / "session_a" / "workspaces" / "T002__other"
    outside.mkdir(parents=True)
    ctx = ExecutionContext(
        session_id="session_a",
        cwd=str(workspace),
        workspace_root=str(workspace),
        task_id="T001",
    )
    tool = StartBackgroundCommandTool(log_dir=str(tmp_path))

    with pytest.raises(Exception, match="working_dir escapes"):
        await tool.execute_with_context(
            ctx,
            command="echo hi",
            working_dir=str(outside),
        )
