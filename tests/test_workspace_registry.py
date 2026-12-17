"""Tests for the workspace registry, lookup tools, and executor integration.

Covers:
* Round-trip persistence and LRU eviction at MAX_ENTRIES.
* Atomic write under concurrent writers (in-process threads — full
  multi-process is hard to simulate in pytest, but threading already
  exercises the fcntl + os.replace cycle).
* `lookup_workspaces` tool returns recent entries with metadata.
* `set_current_workspace` tool sets the working-memory entry, records
  the registry, and rejects bogus paths.
* `SkillExecutor._resolve_task_workspace` reads from the registry as
  the primary path; the slug-keyword glob heuristic is the fallback
  when the registry has no entry.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest


# ── WorkspaceRegistry ──────────────────────────────────────────────


@pytest.fixture
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.skills.workspace_registry import WorkspaceRegistry

    return WorkspaceRegistry(str(tmp_path))


def test_registry_round_trip(registry, tmp_path):
    ws = tmp_path / "research" / "topic-a" / "workspace"
    ws.mkdir(parents=True)
    entry = registry.record(
        task_hash="abc123",
        path=str(ws),
        task_description="Research the foo problem",
        slug="topic-a",
    )
    assert entry is not None
    assert entry.task_hash == "abc123"
    assert entry.path == str(ws)
    loaded = registry.load()
    assert len(loaded) == 1
    assert loaded[0].task_description == "Research the foo problem"


def test_registry_upsert_does_not_duplicate(registry, tmp_path):
    ws = tmp_path / "research" / "topic-b" / "workspace"
    ws.mkdir(parents=True)
    registry.record(task_hash="h1", path=str(ws), task_description="v1")
    time.sleep(0.01)
    registry.record(task_hash="h1", path=str(ws), task_description="v2")
    rows = registry.load()
    assert len(rows) == 1
    assert rows[0].task_description == "v2"
    # last_used_at advanced
    assert rows[0].last_used_at >= rows[0].created_at


def test_registry_lru_eviction(registry, tmp_path, monkeypatch):
    """Cap at MAX_ENTRIES; oldest by ``last_used_at`` is dropped."""
    from copanion.skills.workspace_registry import MAX_ENTRIES

    ws = tmp_path / "research" / "scratch" / "workspace"
    ws.mkdir(parents=True)
    for i in range(MAX_ENTRIES + 5):
        registry.record(
            task_hash=f"hash_{i:03d}",
            path=str(ws),
            task_description=f"desc {i}",
        )
        # ensure monotonically-increasing last_used_at so the LRU
        # ordering is unambiguous.
        time.sleep(0.001)
    rows = registry.load()
    assert len(rows) == MAX_ENTRIES
    # The oldest (lowest index) entries are evicted.
    surviving = {r.task_hash for r in rows}
    assert "hash_000" not in surviving
    assert f"hash_{MAX_ENTRIES + 4:03d}" in surviving


def test_registry_get_by_task_hash_skips_missing_path(registry, tmp_path):
    real = tmp_path / "real_ws"
    real.mkdir()
    registry.record(task_hash="h-real", path=str(real))
    registry.record(task_hash="h-gone", path="/nonexistent/path")
    assert registry.get_by_task_hash("h-real") is not None
    assert registry.get_by_task_hash("h-gone") is None


def test_registry_concurrent_writes_dont_corrupt(tmp_path, monkeypatch):
    """N threads each insert a distinct row; final document has all N
    rows and parses as valid JSON. Validates the fcntl + os.replace
    critical section."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.skills.workspace_registry import WorkspaceRegistry

    workspace = tmp_path / "ws"
    workspace.mkdir()

    def worker(i: int) -> None:
        # Each thread gets its own registry instance — that's the
        # realistic case (different processes own the registry).
        r = WorkspaceRegistry(str(tmp_path))
        r.record(
            task_hash=f"thread_{i}",
            path=str(workspace),
            task_description=f"task from thread {i}",
        )

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # File still parses as valid JSON.
    raw = (tmp_path / ".active_workspace").read_text()
    doc = json.loads(raw)
    assert "entries" in doc
    hashes = {row["task_hash"] for row in doc["entries"]}
    # Every thread's entry should be present (no lost updates under
    # the lock).
    assert hashes == {f"thread_{i}" for i in range(20)}


def test_registry_disabled_when_file_base_unset(monkeypatch):
    monkeypatch.delenv("FILE_BASE_PATH", raising=False)
    from copanion.skills.workspace_registry import WorkspaceRegistry

    r = WorkspaceRegistry()
    assert not r.is_enabled
    assert r.load() == []
    assert r.record(task_hash="x", path="/tmp") is None


# ── LookupWorkspacesTool / SetCurrentWorkspaceTool ─────────────────


def _run_async(coro):
    """Run a coroutine without disturbing the thread's default event loop.

    ``asyncio.run`` closes the loop on exit and unsets the thread's
    current loop, which then breaks any *other* test in the same
    pytest session that calls ``asyncio.get_event_loop()`` to drive
    its own coroutine. We use a fresh loop per call and DO NOT
    install it as the thread's default, so the global state stays
    untouched.
    """
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_lookup_workspaces_returns_recent_entries(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.skills.workspace_registry import WorkspaceRegistry
    from copanion.tools.workspace import LookupWorkspacesTool

    r = WorkspaceRegistry(str(tmp_path))
    ws_a = tmp_path / "research" / "topic-a" / "workspace"
    ws_b = tmp_path / "research" / "topic-b" / "workspace"
    ws_a.mkdir(parents=True)
    ws_b.mkdir(parents=True)
    r.record(task_hash="a", path=str(ws_a), task_description="task A")
    time.sleep(0.01)
    r.record(task_hash="b", path=str(ws_b), task_description="task B")

    tool = LookupWorkspacesTool(registry=r)
    result = _run_async(tool.execute(limit=10))
    payload = json.loads(result)
    workspaces = payload["workspaces"]
    assert len(workspaces) == 2
    # Most-recently-used first → "b" before "a".
    assert workspaces[0]["task_description"] == "task B"
    assert workspaces[1]["task_description"] == "task A"
    assert workspaces[0]["age"]  # human-readable age string present


def test_lookup_workspaces_filters_missing_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.skills.workspace_registry import WorkspaceRegistry
    from copanion.tools.workspace import LookupWorkspacesTool

    r = WorkspaceRegistry(str(tmp_path))
    real = tmp_path / "real"
    real.mkdir()
    r.record(task_hash="real", path=str(real), task_description="real one")
    r.record(task_hash="ghost", path="/no/such/dir", task_description="vanished")

    tool = LookupWorkspacesTool(registry=r)
    result = _run_async(tool.execute(limit=10, include_path_check=True))
    workspaces = json.loads(result)["workspaces"]
    assert len(workspaces) == 1
    assert workspaces[0]["task_description"] == "real one"

    # With include_path_check=False, both entries are returned.
    result_all = _run_async(tool.execute(limit=10, include_path_check=False))
    assert len(json.loads(result_all)["workspaces"]) == 2


def test_set_current_workspace_records_and_sets_state(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.skills.workspace_registry import WorkspaceRegistry
    from copanion.tools.workspace import SetCurrentWorkspaceTool

    r = WorkspaceRegistry(str(tmp_path))
    ws = tmp_path / "chosen_ws"
    ws.mkdir()

    state = {"active_workspace": None}

    def setter(path):
        state["active_workspace"] = path

    tool = SetCurrentWorkspaceTool(
        set_active_workspace=setter,
        get_task_text=lambda: "Continue research on foo",
        get_task_hash=lambda: "hash_foo",
        registry=r,
    )

    result = _run_async(tool.execute(path=str(ws), rationale="continuing prior work"))
    payload = json.loads(result)
    assert payload["status"] == "ok"
    assert state["active_workspace"] == str(ws)
    # Entry persisted to registry.
    assert r.get_by_task_hash("hash_foo").path == str(ws)


def test_set_current_workspace_clear(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.skills.workspace_registry import WorkspaceRegistry
    from copanion.tools.workspace import SetCurrentWorkspaceTool

    state = {"active_workspace": "/leftover/path"}

    tool = SetCurrentWorkspaceTool(
        set_active_workspace=lambda p: state.__setitem__("active_workspace", p),
        get_task_text=lambda: "What is the weather?",
        get_task_hash=lambda: "weather_q",
        registry=WorkspaceRegistry(str(tmp_path)),
    )

    result = _run_async(tool.execute(path=None, rationale="simple Q&A, no workspace"))
    payload = json.loads(result)
    assert payload["status"] == "cleared"
    assert state["active_workspace"] is None


def test_set_current_workspace_rejects_relative_or_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.skills.workspace_registry import WorkspaceRegistry
    from copanion.tools.workspace import SetCurrentWorkspaceTool

    tool = SetCurrentWorkspaceTool(
        set_active_workspace=lambda p: None,
        get_task_text=lambda: "x",
        get_task_hash=lambda: "x",
        registry=WorkspaceRegistry(str(tmp_path)),
    )

    rel = _run_async(tool.execute(path="relative/path"))
    assert json.loads(rel)["status"] == "error"
    assert "absolute" in json.loads(rel)["error"]

    missing = _run_async(tool.execute(path="/no/such/path"))
    assert json.loads(missing)["status"] == "error"
    assert "not an existing directory" in json.loads(missing)["error"]


def test_set_current_workspace_rejects_log_and_file_reference_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.skills.workspace_registry import WorkspaceRegistry
    from copanion.tools.workspace import SetCurrentWorkspaceTool

    state = {"active_workspace": None}
    log_dir = tmp_path / "task-logs"
    log_dir.mkdir()
    log_file = log_dir / "T12.log"
    log_file.write_text("stderr", encoding="utf-8")

    tool = SetCurrentWorkspaceTool(
        set_active_workspace=lambda p: state.__setitem__("active_workspace", p),
        get_task_text=lambda: "x",
        get_task_hash=lambda: "x",
        registry=WorkspaceRegistry(str(tmp_path)),
    )

    log_ref = _run_async(tool.execute(path=f"{log_file}:1194-1205"))
    assert json.loads(log_ref)["status"] == "error"
    assert "line number" in json.loads(log_ref)["error"]

    log_folder = _run_async(tool.execute(path=str(log_dir)))
    assert json.loads(log_folder)["status"] == "error"
    assert "runtime log/status/output" in json.loads(log_folder)["error"]
    assert state["active_workspace"] is None


# ── SkillExecutor integration ──────────────────────────────────────


def _make_executor(tmp_path):
    from copanion.skills.executor import SkillExecutor

    agent = MagicMock()
    agent.context.state.current_task = "Research a thing"
    # MagicMock auto-creates environment_state attrs; emulate the dict
    # API the executor reads.
    env = {"active_workspace": None}
    agent.context.get_environment_state = lambda key, default=None: env.get(key, default)
    agent.context.set_environment_state = lambda key, value: env.update({key: value})
    return SkillExecutor(
        agent=agent, registry=MagicMock(list_skills=lambda: [])
    ), env


def test_executor_load_persisted_uses_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.skills.workspace_registry import WorkspaceRegistry

    ws = tmp_path / "research" / "topic" / "workspace"
    ws.mkdir(parents=True)

    ex, _env = _make_executor(tmp_path)
    task_hash = ex._get_task_hash()
    WorkspaceRegistry(str(tmp_path)).record(
        task_hash=task_hash, path=str(ws), task_description="Research a thing"
    )
    assert ex._load_persisted_workspace() == str(ws)


def test_executor_persist_writes_to_registry(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.skills.workspace_registry import WorkspaceRegistry

    ws = tmp_path / "research" / "topic" / "workspace"
    ws.mkdir(parents=True)

    ex, _env = _make_executor(tmp_path)
    ex._persist_active_workspace(str(ws))

    rows = WorkspaceRegistry(str(tmp_path)).load()
    assert len(rows) == 1
    assert rows[0].path == str(ws)
    assert rows[0].task_description == "Research a thing"
