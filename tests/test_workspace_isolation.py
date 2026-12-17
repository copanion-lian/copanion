"""Regression tests for the cross-project workspace contamination bug
(B0 from the 2026-04-28 E2E report) and the cross-pipeline next-stage
hint bug (B1 from the same report).

Both bugs surfaced when *two* different research projects ran in
parallel under the same ``FILE_BASE_PATH``: the validator's "find a
workspace" heuristic guessed wrong, the skill_tools next-stage hint
matched a stage from a sibling skill, and the agent dutifully wrote
deliverables into the *other* task's directory.

The fixes are framework-level (not per-skill), so the tests exercise
the framework primitives directly:

  * B0: ``WorkspaceRegistry`` ownership guarding +
        ``SkillExecutor._persist_active_workspace`` cross-slug refusal +
        ``SetCurrentWorkspaceTool`` cross-task path-stealing refusal.
  * B1: ``DeactivateSkillTool`` next-stage hint must filter by master
        skill path so it never recommends a stage from another pipeline.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from copanion.skills.executor import (
    SkillExecutor,
    _glob_fallback_max_age_hours,
    _slug_from_workspace_path,
)
from copanion.skills.workspace_registry import WorkspaceRegistry
from copanion.tools.skill_tools import DeactivateSkillTool
from copanion.tools.workspace import SetCurrentWorkspaceTool


# ─── Helpers ────────────────────────────────────────────────────────


def _make_workspace(root: Path, slug: str) -> str:
    """Create a ``research/<slug>/workspace`` skeleton under ``root``."""
    ws = root / "research" / slug / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return str(ws)


def _slug(path: str) -> str:
    """Extract the topic slug from a workspace path."""
    return _slug_from_workspace_path(path)


# ─── B0: workspace ownership / contamination ────────────────────────


class TestWorkspaceFallbackFreshness:
    """The ``_resolve_workspace_root`` glob fallback's freshness
    ceiling must accommodate long-horizon research tasks that may
    pause for several days between sessions."""

    def test_default_window_covers_three_day_pause(self, monkeypatch):
        monkeypatch.delenv("COPANION_WORKSPACE_FALLBACK_MAX_AGE_HOURS", raising=False)
        # Default is 30 days = 720 hours, comfortably > 3 days.
        assert _glob_fallback_max_age_hours() > 3 * 24
        assert _glob_fallback_max_age_hours() == 30 * 24

    def test_env_override_accepted(self, monkeypatch):
        monkeypatch.setenv("COPANION_WORKSPACE_FALLBACK_MAX_AGE_HOURS", "168")
        assert _glob_fallback_max_age_hours() == 168.0

    def test_invalid_env_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("COPANION_WORKSPACE_FALLBACK_MAX_AGE_HOURS", "not-a-number")
        assert _glob_fallback_max_age_hours() == 30 * 24
        monkeypatch.setenv("COPANION_WORKSPACE_FALLBACK_MAX_AGE_HOURS", "-5")
        # Negative → fall back, not invert.
        assert _glob_fallback_max_age_hours() == 30 * 24


class TestSlugExtraction:
    def test_standard_layout(self):
        assert _slug("/data/research/foo/workspace") == "foo"

    def test_workspace_subpath(self):
        assert _slug("/data/research/foo/workspace/paper/draft.md") == "foo"

    def test_no_workspace_segment(self):
        # No 'workspace' segment → fall back to leaf name.
        assert _slug("/data/research/foo") == "foo"

    def test_empty(self):
        assert _slug("") == ""


class TestRegistryOwnership:
    def test_get_by_path_returns_owner(self, tmp_path):
        registry = WorkspaceRegistry(str(tmp_path))
        ws_a = _make_workspace(tmp_path, "alpha")
        registry.record(task_hash="taskA", path=ws_a, task_description="A")
        owner = registry.get_by_path(ws_a)
        assert owner is not None
        assert owner.task_hash == "taskA"

    def test_get_by_path_none_for_unknown(self, tmp_path):
        registry = WorkspaceRegistry(str(tmp_path))
        ws_a = _make_workspace(tmp_path, "alpha")
        registry.record(task_hash="taskA", path=ws_a, task_description="A")
        ws_b = _make_workspace(tmp_path, "beta")
        assert registry.get_by_path(ws_b) is None


class TestSetCurrentWorkspaceContaminationGuard:
    """The guard: SetCurrentWorkspaceTool refuses paths owned by another task."""

    def _make_tool(
        self,
        registry: WorkspaceRegistry,
        task_hash: str,
        active_workspace_holder: list,
    ) -> SetCurrentWorkspaceTool:
        return SetCurrentWorkspaceTool(
            set_active_workspace=lambda p: active_workspace_holder.append(p),
            get_task_text=lambda: "task text for " + task_hash,
            get_task_hash=lambda: task_hash,
            registry=registry,
        )

    @pytest.mark.asyncio
    async def test_refuses_repointing_already_bound_task(self, tmp_path):
        """B0's exact pattern: task B *already* owns its own workspace,
        is then asked (e.g. via a misrouted validator message) to
        rebind to task A's workspace. Must be rejected — that is the
        cross-project contamination signature."""
        registry = WorkspaceRegistry(str(tmp_path))
        ws_a = _make_workspace(tmp_path, "alpha")
        ws_b = _make_workspace(tmp_path, "beta")

        # Task A claims alpha first (concurrent peer).
        holder_a: list = []
        tool_a = self._make_tool(registry, task_hash="taskA", active_workspace_holder=holder_a)
        await tool_a.execute(path=ws_a, rationale="task A binds alpha")

        # Task B claims its own beta workspace — legitimate.
        holder_b: list = []
        tool_b = self._make_tool(registry, task_hash="taskB", active_workspace_holder=holder_b)
        await tool_b.execute(path=ws_b, rationale="task B binds its own beta")
        assert holder_b == [ws_b]

        # Task B then tries to REBIND to alpha — this is the exact
        # contamination pattern. Must be rejected.
        result = await tool_b.execute(path=ws_a, rationale="contamination — must reject")
        assert '"status": "error"' in result
        assert "different task" in result
        assert "alpha" in result
        # holder must NOT have been switched.
        assert holder_b == [ws_b]

    @pytest.mark.asyncio
    async def test_allows_resuming_prior_workspace_when_no_self_binding(self, tmp_path):
        """Legitimate "resume an earlier task's work" stays unblocked.

        Pattern: a new task with no existing registry entry of its own
        invokes set_current_workspace on a workspace owned by a prior
        run (different task hash). This is the lookup_workspaces -> set
        flow used by follow-up runs; it must succeed because the new
        task has not yet anchored a workspace.
        """
        registry = WorkspaceRegistry(str(tmp_path))
        ws_a = _make_workspace(tmp_path, "alpha")

        # Prior run by a different task hash recorded ws_a.
        registry.record(task_hash="prior_hash", path=ws_a, task_description="prior")

        # New task (different hash, no own entry yet) binds the same path → allowed.
        holder: list = []
        tool = self._make_tool(registry, task_hash="new_hash", active_workspace_holder=holder)
        result = await tool.execute(path=ws_a, rationale="resuming earlier work")
        assert '"status": "ok"' in result
        assert holder == [ws_a]

    @pytest.mark.asyncio
    async def test_same_task_can_re_bind_same_path(self, tmp_path):
        """The guard is per-task: the same task may re-bind its own path."""
        registry = WorkspaceRegistry(str(tmp_path))
        ws = _make_workspace(tmp_path, "alpha")
        holder: list = []
        tool = self._make_tool(registry, task_hash="taskA", active_workspace_holder=holder)
        await tool.execute(path=ws, rationale="first bind")
        result = await tool.execute(path=ws, rationale="re-bind same task")
        assert '"status": "ok"' in result
        assert holder == [ws, ws]


# ─── B1: next-stage hint must filter by master skill path ───────────


class _FakeSkillObj:
    def __init__(self, name: str, master_path: Path):
        self.name = name
        self.path = master_path  # numbered sub-skills share the master's path


class _FakeRegistry:
    """Minimal SkillRegistry shim for the next-stage hint test."""

    def __init__(self, skills_by_name: dict):
        self._skills = skills_by_name

    def list_skills(self):
        return sorted(self._skills.keys())

    def get(self, name: str):
        return self._skills.get(name)


class _FakeExecutor:
    def __init__(self, registry, active_skill, deactivate_calls: list):
        self.registry = registry
        self._active_skill = active_skill
        self._deactivate_calls = deactivate_calls

    def get_active_skill(self):
        return self._active_skill

    def validate_completion(self):
        # No validation in this isolated unit — keep the test focused on
        # the next-stage filtering logic rather than completion checks.
        return None

    def deactivate_skill(self):
        self._deactivate_calls.append(getattr(self._active_skill, "name", None))
        self._active_skill = None

    # Unused but referenced indirectly — provide stubs so attribute
    # accesses on the executor don't blow up.
    def get_critical_unvisited_stages(self):
        return []


class TestDeactivateNextStageFilter:
    """When the agent deactivates stage 04 of pipeline X, the next-stage
    hint must point at the next stage *of pipeline X* — never at a
    similarly-numbered stage of an unrelated pipeline."""

    @pytest.mark.asyncio
    async def test_next_stage_filtered_by_master_path(self):
        # Two pipelines that share the numeric prefix '05'.
        auto_research = Path("/skills/auto-research")
        deep_research = Path("/skills/deep-research")

        skills = {
            "auto-research": _FakeSkillObj("auto-research", auto_research),
            "01-topic-init": _FakeSkillObj("01-topic-init", auto_research),
            "04-literature-screen": _FakeSkillObj("04-literature-screen", auto_research),
            "05-novelty-check": _FakeSkillObj("05-novelty-check", auto_research),
            "deep-research": _FakeSkillObj("deep-research", deep_research),
            "04-synthesis": _FakeSkillObj("04-synthesis", deep_research),
            "05-report": _FakeSkillObj("05-report", deep_research),
        }
        registry = _FakeRegistry(skills)

        # Deactivating deep-research's 04-synthesis must suggest
        # deep-research's 05-report — NOT auto-research's 05-novelty-check.
        active = skills["04-synthesis"]
        executor = _FakeExecutor(registry, active_skill=active, deactivate_calls=[])
        tool = DeactivateSkillTool(executor)
        result = await tool.execute(skill_name="04-synthesis")

        assert "05-report" in result
        assert "05-novelty-check" not in result, (
            "regression: next-stage hint leaked an auto-research stage "
            "into the deep-research pipeline"
        )

    @pytest.mark.asyncio
    async def test_next_stage_for_auto_research_picks_auto_research_stage(self):
        # Sanity check the inverse: auto-research's 04 → 05-novelty-check.
        auto_research = Path("/skills/auto-research")
        deep_research = Path("/skills/deep-research")
        skills = {
            "auto-research": _FakeSkillObj("auto-research", auto_research),
            "04-literature-screen": _FakeSkillObj("04-literature-screen", auto_research),
            "05-novelty-check": _FakeSkillObj("05-novelty-check", auto_research),
            "deep-research": _FakeSkillObj("deep-research", deep_research),
            "05-report": _FakeSkillObj("05-report", deep_research),
        }
        registry = _FakeRegistry(skills)
        active = skills["04-literature-screen"]
        executor = _FakeExecutor(registry, active_skill=active, deactivate_calls=[])
        tool = DeactivateSkillTool(executor)
        result = await tool.execute(skill_name="04-literature-screen")
        assert "05-novelty-check" in result
        assert "05-report" not in result

    @pytest.mark.asyncio
    async def test_no_next_stage_when_pipeline_ends(self):
        # When the deactivated stage is the last one in its pipeline,
        # no next-stage hint is emitted.
        auto_research = Path("/skills/auto-research")
        skills = {
            "auto-research": _FakeSkillObj("auto-research", auto_research),
            "13-latex-export": _FakeSkillObj("13-latex-export", auto_research),
        }
        registry = _FakeRegistry(skills)
        active = skills["13-latex-export"]
        executor = _FakeExecutor(registry, active_skill=active, deactivate_calls=[])
        tool = DeactivateSkillTool(executor)
        result = await tool.execute(skill_name="13-latex-export")
        assert "NEXT STEP" not in result
        assert "deactivated" in result.lower()
