"""User-simulation tests for partial-pipeline continuation.

Covers the realistic case where:

  1. The user runs a full auto-research task end-to-end. The
     workspace gets recorded in the registry and on disk.
  2. The user comes back later and asks the agent to polish only
     stage 11 (paper-draft) and stage 12 (review-verification),
     skipping the earlier stages entirely.

Three flavours of "comes back" are tested:

  * Same task text — the registry hits immediately by task hash.
  * Different task text, same process — the agent calls the
    ``lookup_workspaces`` tool, picks the prior workspace, then
    declares its choice via ``set_current_workspace``.
  * Different task text, fresh process (registry miss) — the glob
    fallback in ``_resolve_task_workspace`` finds the existing
    workspace via slug-keyword overlap and writes it to the
    registry.

Each scenario checks that subsequent ``activate_skill`` calls (for
mid-pipeline stages 11 / 12) resolve to the correct workspace and
the registry stays consistent.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import Skill, SkillMetadata
from copanion.skills.workspace_registry import WorkspaceRegistry
from copanion.tools.workspace import (
    LookupWorkspacesTool,
    SetCurrentWorkspaceTool,
)


# ── Helpers ────────────────────────────────────────────────────────


def _run_async(coro):
    """Drive a coroutine without disturbing the thread's event loop."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _make_skill(name: str, master_path: Path, workspace_pattern: str | None = None) -> Skill:
    """Synthesize a minimal Skill matching the auto-research shape.

    Numbered sub-skills (e.g. ``11-paper-draft``) live under
    ``<master>/stages/<sub>`` in the real repo; for tests we only
    need ``skill.path`` to be inside the master so the executor's
    master-detection works.
    """
    sub_dir = master_path / "stages" / name
    if not sub_dir.exists():
        sub_dir.mkdir(parents=True, exist_ok=True)
    return Skill(
        path=sub_dir,
        metadata=SkillMetadata(
            name=name,
            description=f"stub for {name}",
            workspace_pattern=workspace_pattern,
        ),
        instructions=f"# {name}\n",
    )


def _make_master_skill(master_path: Path, pattern: str) -> Skill:
    return Skill(
        path=master_path,
        metadata=SkillMetadata(
            name="auto-research",
            description="auto-research master",
            workspace_pattern=pattern,
        ),
        instructions="# auto-research master\n",
    )


def _make_executor(tmp_path: Path, task_text: str) -> tuple[SkillExecutor, dict, Path]:
    """Build a SkillExecutor with a registry populated for stages 11+12.

    Returns (executor, env_state_dict, master_skill_path) — the env
    dict is the in-memory ``environment_state`` the agent's context
    would back; we expose it so tests can inspect what
    ``set_current_workspace`` writes.
    """
    file_base = tmp_path
    master = file_base / "skills" / "auto-research"
    master.mkdir(parents=True)

    # Skill registry — synthesise the master + the two stages we care
    # about. The numbered sub-skills inherit the master's
    # workspace_pattern via ``_workspace_pattern_for``.
    # Stage skills carry the workspace_pattern directly. The real
    # repo lets numbered stages inherit from a master via path-walk;
    # for tests we keep it explicit so the master-detection logic
    # isn't load-bearing on the test layout.
    pattern = "research/*/workspace"
    master_skill = _make_master_skill(master, pattern)
    s11 = _make_skill("11-paper-draft", master, workspace_pattern=pattern)
    s12 = _make_skill("12-review-verification", master, workspace_pattern=pattern)

    skills_by_name = {
        "auto-research": master_skill,
        "11-paper-draft": s11,
        "12-review-verification": s12,
    }
    registry_mock = MagicMock()
    registry_mock.list_skills.return_value = list(skills_by_name.keys())
    registry_mock.get.side_effect = lambda n: skills_by_name.get(n)

    env: dict = {"active_workspace": None}
    agent = MagicMock()
    agent.context.state.current_task = task_text
    agent.context.get_environment_state = lambda key, default=None: env.get(key, default)
    agent.context.set_environment_state = lambda key, value: env.update({key: value})

    ex = SkillExecutor(agent=agent, registry=registry_mock)
    # Tests need the FILE_BASE_PATH env var set so the registry and
    # glob heuristic find anything at all.
    return ex, env, master


# ── Scenario 1: same task text, registry hits by hash ──────────────


def test_same_task_text_continuation_finds_workspace_by_hash(tmp_path, monkeypatch):
    """Re-running the identical task → registry hits by ``task_hash``,
    later activations resolve to the same workspace."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    task_text = "Research and write a paper on ternary scaling laws"

    ex, env, _master = _make_executor(tmp_path, task_text)

    # Pretend a prior run created the workspace AND recorded it.
    workspace = tmp_path / "research" / "ternary-scaling-laws" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "goal.md").write_text(task_text, encoding="utf-8")
    (workspace / "paper").mkdir()
    (workspace / "paper" / "draft.md").write_text("# v1 draft\n", encoding="utf-8")
    WorkspaceRegistry(str(tmp_path)).record(
        task_hash=ex._get_task_hash(),
        path=str(workspace),
        task_description=task_text,
    )

    # Activating stage 11 directly (skipping 01-10) should resolve to
    # the same workspace.
    ex.activate_skill("11-paper-draft")
    assert ex._current_workspace_key == str(workspace)
    # In-memory cache populated.
    assert env["active_workspace"] == str(workspace)
    # Registry unchanged in identity (still one entry).
    rows = WorkspaceRegistry(str(tmp_path)).load()
    assert len(rows) == 1
    assert rows[0].path == str(workspace)


# ── Scenario 2: different task text, same process, agent uses tools ─


def test_different_task_text_agent_picks_via_lookup_and_set(tmp_path, monkeypatch):
    """Polish-only follow-up with different task text. The registry
    misses by task hash but the agent inspects ``lookup_workspaces``
    output, decides to continue, and declares the choice via
    ``set_current_workspace``. Subsequent stage activations honour it.
    """
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    # Pretend an earlier task created and recorded the workspace.
    workspace = tmp_path / "research" / "ternary-scaling-laws" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "goal.md").write_text("first pass goal", encoding="utf-8")
    (workspace / "paper").mkdir()
    (workspace / "paper" / "draft.md").write_text("# v1 draft\n", encoding="utf-8")

    prior_registry = WorkspaceRegistry(str(tmp_path))
    prior_registry.record(
        task_hash="prior_hash",
        path=str(workspace),
        task_description=(
            "Write a NeurIPS 2026 paper on ternary scaling laws "
            "for 1-bit quantization"
        ),
    )

    # New session — different task text.
    new_task = "Polish the paper draft for the ternary scaling work"
    ex, env, _master = _make_executor(tmp_path, new_task)
    new_hash = ex._get_task_hash()
    assert new_hash != "prior_hash"

    # Agent calls lookup_workspaces. The prior entry should be
    # surfaced (most-recently-used first).
    lookup_tool = LookupWorkspacesTool(registry=prior_registry)
    listing_json = _run_async(lookup_tool.execute(limit=10))
    listing = json.loads(listing_json)["workspaces"]
    assert len(listing) == 1
    chosen_path = listing[0]["path"]
    assert chosen_path == str(workspace)

    # Agent declares the choice via set_current_workspace. This both
    # writes to env_state AND records a fresh registry entry under
    # the *new* task hash so future runs of THIS task hit by hash.
    set_tool = SetCurrentWorkspaceTool(
        set_active_workspace=lambda p: env.update({"active_workspace": p}),
        get_task_text=lambda: new_task,
        get_task_hash=lambda: new_hash,
        registry=prior_registry,
    )
    set_result = _run_async(set_tool.execute(
        path=chosen_path,
        rationale="Continuing prior ternary-scaling work",
    ))
    assert json.loads(set_result)["status"] == "ok"
    assert env["active_workspace"] == str(workspace)

    # Activating stage 11 mid-pipeline now resolves via the in-memory
    # cache that set_current_workspace populated.
    ex.activate_skill("11-paper-draft")
    assert ex._current_workspace_key == str(workspace)

    # Both task hashes now point to the same workspace path in the
    # registry — concurrent / sequential continuations of either
    # task will hit by hash next time.
    rows = {e.task_hash: e for e in WorkspaceRegistry(str(tmp_path)).load()}
    assert rows["prior_hash"].path == str(workspace)
    assert rows[new_hash].path == str(workspace)


# ── Scenario 3: different task text, fresh process, registry miss ──


def test_fresh_process_with_empty_registry_falls_back_to_glob(tmp_path, monkeypatch):
    """Registry has no entries (e.g. wiped between sessions); the
    workspace dir still exists on disk. ``_resolve_task_workspace``
    should find it via the slug-keyword glob heuristic and record it
    back to the registry."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    # Workspace exists on disk but registry is empty.
    workspace = tmp_path / "research" / "ternary-scaling-laws" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "goal.md").write_text(
        "Write a paper on ternary scaling laws for 1-bit quantization",
        encoding="utf-8",
    )

    new_task = "polish the ternary scaling laws paper"
    ex, env, _master = _make_executor(tmp_path, new_task)

    # No registry entry yet.
    assert WorkspaceRegistry(str(tmp_path)).load() == []

    # Activating stage 11 directly should:
    #   (a) miss in-memory cache,
    #   (b) miss registry (empty),
    #   (c) hit the glob+slug heuristic which finds ``ternary-scaling-laws``,
    #   (d) record back to the registry.
    ex.activate_skill("11-paper-draft")
    assert ex._current_workspace_key == str(workspace)
    assert env["active_workspace"] == str(workspace)
    rows = WorkspaceRegistry(str(tmp_path)).load()
    assert len(rows) == 1
    assert rows[0].path == str(workspace)
    assert rows[0].task_hash == ex._get_task_hash()


# ── Scenario 4: stages 11+12 activate in sequence on the same workspace ─


def test_stage11_then_stage12_keep_same_workspace(tmp_path, monkeypatch):
    """Activating stage 11 then stage 12 (the "polish 1-2 stages"
    flow) keeps the workspace stable; the executor's stage tracking
    correctly attributes both visits to the resolved workspace."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    task_text = "Polish stage 11 and 12 of the ternary scaling paper"

    workspace = tmp_path / "research" / "ternary-scaling-laws" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "goal.md").write_text(task_text, encoding="utf-8")

    ex, env, _master = _make_executor(tmp_path, task_text)
    WorkspaceRegistry(str(tmp_path)).record(
        task_hash=ex._get_task_hash(),
        path=str(workspace),
        task_description=task_text,
    )

    ex.activate_skill("11-paper-draft")
    key_after_11 = ex._current_workspace_key
    assert "11-paper-draft" in ex._activated_stages

    ex.activate_skill("12-review-verification")
    key_after_12 = ex._current_workspace_key
    assert key_after_11 == key_after_12 == str(workspace)
    # Both stages tracked under the same workspace key.
    assert {"11-paper-draft", "12-review-verification"} <= ex._activated_stages


# ── Scenario: user-explicit workspace path / slug ──────────────────


def test_explicit_absolute_path_in_task_resolves_directly(tmp_path, monkeypatch):
    """User pastes an absolute workspace path. Resolution short-circuits
    every heuristic and returns the path immediately."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    workspace = tmp_path / "research" / "my-project" / "workspace"
    workspace.mkdir(parents=True)

    task_text = (
        f"Continue working in {workspace} — re-run stage 11 with the "
        f"new evaluation rubric"
    )
    ex, env, _master = _make_executor(tmp_path, task_text)

    resolved = ex._resolve_task_workspace()
    assert resolved == str(workspace)
    # Side-effect: cache populated, registry recorded.
    assert env["active_workspace"] == str(workspace)
    rows = WorkspaceRegistry(str(tmp_path)).load()
    assert any(r.path == str(workspace) for r in rows)


def test_explicit_absolute_path_outside_file_base_is_ignored(tmp_path, monkeypatch):
    """A path mentioned in passing but outside FILE_BASE_PATH should
    NOT latch (defence against the agent picking up an unrelated path
    in user prose)."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    foreign = tmp_path.parent / "elsewhere" / "research" / "x" / "workspace"
    foreign.mkdir(parents=True)
    workspace = tmp_path / "research" / "real" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "goal.md").write_text("real goal", encoding="utf-8")

    task_text = (
        f"Like the experiment we did at {foreign}, polish the real project"
    )
    ex, _env, _master = _make_executor(tmp_path, task_text)

    resolved = ex._resolve_task_workspace()
    # The foreign path is rejected; the real workspace is found via
    # the slug-keyword fallback ("real" is in the task text).
    assert resolved == str(workspace)


def test_explicit_log_directory_in_task_is_not_treated_as_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    log_dir = tmp_path / "task-logs"
    log_dir.mkdir()
    workspace = tmp_path / "research" / "real" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "goal.md").write_text("real goal", encoding="utf-8")

    task_text = f"Check the validator note in {log_dir} and continue the real project"
    ex, _env, _master = _make_executor(tmp_path, task_text)

    resolved = ex._resolve_task_workspace()

    assert resolved == str(workspace)


def test_explicit_slug_in_task_resolves_to_workspace(tmp_path, monkeypatch):
    """User says 'continue the ternary-scaling-laws project' — the slug
    matches a known workspace directory and we resolve to it."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    workspace = tmp_path / "research" / "ternary-scaling-laws" / "workspace"
    workspace.mkdir(parents=True)

    task_text = "Continue the ternary-scaling-laws project — polish the Method section"
    ex, env, _master = _make_executor(tmp_path, task_text)

    resolved = ex._resolve_task_workspace()
    assert resolved == str(workspace)
    assert env["active_workspace"] == str(workspace)


def test_short_or_generic_words_dont_latch_as_slug(tmp_path, monkeypatch):
    """Slugs shorter than 5 chars don't bare-match against task text —
    avoids 'the', 'paper', etc. accidentally selecting a workspace."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    short_slug_ws = tmp_path / "research" / "ai" / "workspace"
    short_slug_ws.mkdir(parents=True)

    task_text = "Tell me about ai in three sentences"
    ex, _env, _master = _make_executor(tmp_path, task_text)

    # The slug 'ai' is too short to bare-match; no other resolution
    # path applies → returns None.
    assert ex._resolve_task_workspace() is None


# ── Scenario 5: simple no-workspace task leaves env_state at None ───


def test_simple_task_without_workspace_keeps_env_none(tmp_path, monkeypatch):
    """A simple Q&A task that calls ``set_current_workspace(path=null)``
    leaves ``active_workspace`` at None — we don't accidentally bind
    a stale workspace from the registry to a follow-up that doesn't
    need one."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    # A prior workspace exists and is in the registry.
    workspace = tmp_path / "research" / "old-topic" / "workspace"
    workspace.mkdir(parents=True)
    WorkspaceRegistry(str(tmp_path)).record(
        task_hash="old_hash", path=str(workspace), task_description="old task"
    )

    env: dict = {"active_workspace": None}
    set_tool = SetCurrentWorkspaceTool(
        set_active_workspace=lambda p: env.update({"active_workspace": p}),
        get_task_text=lambda: "What is the weather of Beijing tomorrow?",
        get_task_hash=lambda: "weather_hash",
        registry=WorkspaceRegistry(str(tmp_path)),
    )
    result = _run_async(set_tool.execute(path=None, rationale="simple Q&A"))
    assert json.loads(result)["status"] == "cleared"
    assert env["active_workspace"] is None
    # Registry was not appended for the no-workspace case.
    rows = {e.task_hash for e in WorkspaceRegistry(str(tmp_path)).load()}
    assert "weather_hash" not in rows
    # Old entry still there for future research-style tasks.
    assert "old_hash" in rows


# ── Scenario: mark_stages_completed (resume protocol, agent-driven) ─


def test_mark_stages_completed_seeds_activated_set(tmp_path, monkeypatch):
    """The agent has analyzed the workspace (via spawn_subagent) and
    declares which numbered stages were already done. The executor
    seeds ``_activated_stages`` so the gate doesn't block later
    activations."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    ex, _env, _master = _make_executor(tmp_path, "resume the paper task")

    # Pretend a prior run created the workspace.
    workspace = tmp_path / "research" / "topic" / "workspace"
    workspace.mkdir(parents=True)
    WorkspaceRegistry(str(tmp_path)).record(
        task_hash=ex._get_task_hash(),
        path=str(workspace),
        task_description="resume the paper task",
    )

    # Activate any stage to bind workspace scope, then declare completed.
    ex.activate_skill("11-paper-draft")
    marked = ex.mark_stages_completed(
        ["11-paper-draft", "12-review-verification"],
        evidence="paper/draft.md is 12KB of substantive prose; "
                 "review_verification_notes.md exists with checked items",
    )
    # 11 was already activated by the explicit activate_skill above, so
    # only 12 should be newly-marked.
    assert "12-review-verification" in marked
    assert "11-paper-draft" not in marked
    ws_stages = ex._activated_stages_by_ws[str(workspace)]
    assert "11-paper-draft" in ws_stages
    assert "12-review-verification" in ws_stages


def test_mark_stages_completed_ignores_unknowns(tmp_path, monkeypatch):
    """Hallucinated names (not in the registry) and non-numbered names
    (e.g. master skill name) must not pollute the activated set."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    ex, _env, _master = _make_executor(tmp_path, "validation task")

    workspace = tmp_path / "research" / "v" / "workspace"
    workspace.mkdir(parents=True)
    WorkspaceRegistry(str(tmp_path)).record(
        task_hash=ex._get_task_hash(),
        path=str(workspace),
        task_description="validation task",
    )
    ex.activate_skill("11-paper-draft")

    marked = ex.mark_stages_completed(
        [
            "99-not-a-stage",        # unknown
            "auto-research",         # known but not numbered
            "12-review-verification",  # valid
        ],
        evidence="testing input validation",
    )
    assert marked == ["12-review-verification"]
    ws_stages = ex._activated_stages_by_ws[str(workspace)]
    assert "99-not-a-stage" not in ws_stages
    assert "auto-research" not in ws_stages


def test_mark_stages_completed_respects_skipped_set(tmp_path, monkeypatch):
    """Stages that were explicitly skipped must not be silently moved
    into the activated set — caller has to unskip first."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    ex, _env, _master = _make_executor(tmp_path, "skip-conflict task")

    workspace = tmp_path / "research" / "sc" / "workspace"
    workspace.mkdir(parents=True)
    WorkspaceRegistry(str(tmp_path)).record(
        task_hash=ex._get_task_hash(),
        path=str(workspace),
        task_description="skip-conflict task",
    )
    ex.activate_skill("11-paper-draft")
    ex.skip_stages(["12-review-verification"], reason="not needed for survey")

    marked = ex.mark_stages_completed(
        ["12-review-verification"],
        evidence="actually it does have a review note on disk",
    )
    assert marked == []
    ws_stages = ex._activated_stages_by_ws[str(workspace)]
    assert "12-review-verification" not in ws_stages
    # Caller should call unskip_stages first; once they do, mark works.
    ex.unskip_stages(["12-review-verification"], reason="re-evaluated")
    marked = ex.mark_stages_completed(
        ["12-review-verification"], evidence="now valid"
    )
    assert marked == ["12-review-verification"]


def test_mark_stages_completed_tool_requires_evidence(tmp_path, monkeypatch):
    """The tool wrapper rejects empty evidence."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.tools.skill_tools import MarkStagesCompletedTool

    ex, _env, _master = _make_executor(tmp_path, "tool-wrapper test")
    workspace = tmp_path / "research" / "tw" / "workspace"
    workspace.mkdir(parents=True)
    WorkspaceRegistry(str(tmp_path)).record(
        task_hash=ex._get_task_hash(),
        path=str(workspace),
        task_description="tool-wrapper test",
    )
    ex.activate_skill("11-paper-draft")

    tool = MarkStagesCompletedTool(ex)
    out = _run_async(tool.execute(stage_names=["12-review-verification"], evidence=""))
    assert "evidence is required" in out.lower()
    out = _run_async(tool.execute(stage_names=[], evidence="anything"))
    assert "no stage names" in out.lower()
    out = _run_async(tool.execute(
        stage_names=["12-review-verification"],
        evidence="review/figure_review.md exists with substantive notes",
    ))
    assert "marked 1 stage" in out.lower() or "12-review-verification" in out


def test_mark_stages_completed_tool_surfaces_validation_failure(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    from copanion.tools.skill_tools import MarkStagesCompletedTool

    ex, _env, _master = _make_executor(tmp_path, "validation failure test")
    workspace = tmp_path / "research" / "vf" / "workspace"
    workspace.mkdir(parents=True)
    WorkspaceRegistry(str(tmp_path)).record(
        task_hash=ex._get_task_hash(),
        path=str(workspace),
        task_description="validation failure test",
    )
    ex.activate_skill("11-paper-draft")
    monkeypatch.setattr(
        ex,
        "validate_stage_completion",
        lambda _name: "HARD BLOCK: current review is missing",
    )

    out = _run_async(MarkStagesCompletedTool(ex).execute(
        stage_names=["12-review-verification"],
        evidence="A prose review file exists.",
    ))

    assert "remain pending" in out
    assert "HARD BLOCK: current review is missing" in out
    assert "Ignored (unknown" not in out
    assert "12-review-verification" in ex.get_unvisited_stages()
