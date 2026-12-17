"""End-to-end resume tests for durable skill workflow-stage state.

These drive a **real** ``SkillExecutor`` against a **real** on-disk workspace and
simulate a process restart by constructing a *second*, brand-new executor that
binds the same workspace. The goal is to prove that the persisted
``<workspace>/.workflow_state.json`` actually round-trips through the real
``activate_skill`` / ``skip_stages`` / ``bind_workspace_scope`` code paths — not
just the storage helpers in isolation.

The differential value over the pre-existing *continuation-detection* heuristic is
verified explicitly: continuation detection only re-marks earlier stages as
*visited*; it does NOT restore which stages were *skipped* or *why*. The resume
feature does, and the disabled-flag test confirms the skip state is gone without
it.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import Skill, SkillMetadata, SkillStep
from copanion.skills.workspace_registry import WorkspaceRegistry


# ── Helpers ────────────────────────────────────────────────────────


def _make_skill(name: str, master_path: Path, pattern: str | None = None) -> Skill:
    sub_dir = master_path / "stages" / name
    sub_dir.mkdir(parents=True, exist_ok=True)
    return Skill(
        path=sub_dir,
        metadata=SkillMetadata(name=name, description=f"stub for {name}", workspace_pattern=pattern),
        instructions=f"# {name}\n",
    )


def _build_executor(tmp_path: Path, task_text: str) -> SkillExecutor:
    """A fresh SkillExecutor wired to a synthetic auto-research-shaped registry.

    Tolerant of an already-existing skills/ tree so it can be called twice
    (process 1 then the simulated restart in process 2)."""
    master = tmp_path / "skills" / "auto-research"
    master.mkdir(parents=True, exist_ok=True)
    pattern = "research/*/workspace"

    master_skill = Skill(
        path=master,
        metadata=SkillMetadata(name="auto-research", description="master", workspace_pattern=pattern),
        instructions="# auto-research master\n",
    )
    s11 = _make_skill("11-paper-draft", master, pattern)
    s12 = _make_skill("12-review-verification", master, pattern)
    skills_by_name = {
        "auto-research": master_skill,
        "11-paper-draft": s11,
        "12-review-verification": s12,
    }
    registry = MagicMock()
    registry.list_skills.return_value = list(skills_by_name.keys())
    registry.get.side_effect = lambda n: skills_by_name.get(n)

    env: dict = {"active_workspace": None}
    agent = MagicMock()
    agent.context.state.current_task = task_text
    agent.context.get_environment_state = lambda key, default=None: env.get(key, default)
    agent.context.set_environment_state = lambda key, value: env.update({key: value})

    return SkillExecutor(agent=agent, registry=registry)


def _seed_workspace(tmp_path: Path, task_text: str, executor: SkillExecutor) -> Path:
    """Create the workspace dir + goal.md and record it in the registry by hash."""
    workspace = tmp_path / "research" / "ternary-scaling-laws" / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "goal.md").write_text(task_text, encoding="utf-8")
    WorkspaceRegistry(str(tmp_path)).record(
        task_hash=executor._get_task_hash(),
        path=str(workspace),
        task_description=task_text,
    )
    return workspace


# ── Tests ──────────────────────────────────────────────────────────


def test_resume_restores_stage_and_skip_state_across_restart(tmp_path, monkeypatch):
    """Activate a mid-pipeline stage + skip a later one in 'process 1', then a
    brand-new executor in 'process 2' must restore BOTH the visited stage and
    the skip + its reason from disk."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    task_text = "Research and write a paper on ternary scaling laws"

    # ── process 1: do partial work ──────────────────────────────────
    ex1 = _build_executor(tmp_path, task_text)
    workspace = _seed_workspace(tmp_path, task_text, ex1)

    ex1.activate_skill("11-paper-draft")
    assert ex1._current_workspace_key == str(workspace)

    skipped = ex1.skip_stages(["12-review-verification"], reason="user already verified offline")
    assert skipped, "stage should have been skipped"

    # Persistence happened as a side effect of the real mutations.
    state_file = workspace / ".workflow_state.json"
    assert state_file.exists(), "workflow state should be persisted to the workspace"
    on_disk = json.loads(state_file.read_text(encoding="utf-8"))
    assert on_disk["schema_version"] == 2
    assert on_disk["task_hash"] == ex1._get_task_hash()
    assert on_disk["activated"], "expected at least one activated stage on disk"
    assert on_disk["skipped"], "expected the skipped stage on disk"
    assert on_disk["skip_reasons"], "expected the skip reason on disk"

    activated_snapshot = set(ex1._activated_stages)
    skipped_snapshot = set(ex1._skipped_stages)
    reasons_snapshot = dict(ex1._skip_reasons)
    assert skipped_snapshot, "sanity: in-memory skipped set non-empty"

    # ── process 2: simulated restart — brand-new executor, empty memory ─
    ex2 = _build_executor(tmp_path, task_text)
    assert ex2._skipped_stages == set(), "fresh executor starts with no skip state"

    # Binding the same workspace (the resume path) hydrates from disk.
    ex2.bind_workspace_scope(str(workspace))

    assert ex2._activated_stages == activated_snapshot, "visited stages restored"
    assert ex2._skipped_stages == skipped_snapshot, "skipped stages restored"
    assert ex2._skip_reasons == reasons_snapshot, "skip reasons restored"

    # And the restored skip survives a subsequent real activation (no clobber).
    ex2.activate_skill("11-paper-draft")
    assert ex2._skipped_stages == skipped_snapshot, "resume skip state not clobbered by activation"


def test_resume_restores_workflow_state_with_new_continuation_text(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    original_task = "Research and write a paper on ternary scaling laws"
    ex1 = _build_executor(tmp_path, original_task)
    workspace = _seed_workspace(tmp_path, original_task, ex1)
    (workspace / "task.json").write_text(
        json.dumps({"initial_request": original_task}),
        encoding="utf-8",
    )
    ex1.activate_skill("11-paper-draft")
    activated_snapshot = set(ex1._activated_stages)

    ex2 = _build_executor(
        tmp_path,
        f"Resume the exact existing workspace: {workspace}",
    )
    ex2.bind_workspace_scope(str(workspace))

    assert ex2._activated_stages == activated_snapshot


def test_failed_workflow_persistence_does_not_advance_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    task_text = "Research and write a paper on ternary scaling laws"
    executor = _build_executor(tmp_path, task_text)
    workspace = _seed_workspace(tmp_path, task_text, executor)
    executor.bind_workspace_scope(str(workspace))
    sync_plan = executor.agent._sync_current_plan_from_workflow
    sync_plan.reset_mock()
    monkeypatch.setattr(
        "copanion.skills.executor.workspace.os.replace",
        MagicMock(side_effect=OSError("disk unavailable")),
    )

    executor._save_workflow_state()

    sync_plan.assert_not_called()


def test_hydration_ignores_state_written_for_a_different_task(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    first = _build_executor(tmp_path, "Write the original paper")
    workspace = _seed_workspace(tmp_path, "Write the original paper", first)
    first.activate_skill("11-paper-draft")
    first.skip_stages(["12-review-verification"], reason="old task decision")

    followup = _build_executor(tmp_path, "Revise the paper with new experiments")
    followup.bind_workspace_scope(str(workspace))

    assert followup._activated_stages == set()
    assert followup._skipped_stages == set()
    assert followup._skip_reasons == {}
    assert not followup._workflow_state.get("steps")


def test_hydration_ignores_legacy_snapshot_without_task_identity(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    task_text = "Revise an existing paper"
    executor = _build_executor(tmp_path, task_text)
    workspace = _seed_workspace(tmp_path, task_text, executor)
    (workspace / ".workflow_state.json").write_text(
        json.dumps({
            "schema_version": 1,
            "activated": ["11-paper-draft"],
            "skipped": ["12-review-verification"],
            "skip_reasons": {"12-review-verification": "stale"},
            "workflow": None,
        }),
        encoding="utf-8",
    )

    executor.bind_workspace_scope(str(workspace))

    assert executor._activated_stages == set()
    assert executor._skipped_stages == set()


def test_resume_is_noop_when_persistence_disabled(tmp_path, monkeypatch):
    """With the feature flag off, a restart does NOT restore skip state — proving
    it is the persistence layer (not continuation detection) doing the work."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    task_text = "Research and write a paper on ternary scaling laws"

    # process 1 writes the state file (persistence ON).
    ex1 = _build_executor(tmp_path, task_text)
    workspace = _seed_workspace(tmp_path, task_text, ex1)
    ex1.activate_skill("11-paper-draft")
    ex1.skip_stages(["12-review-verification"], reason="verified offline")
    assert (workspace / ".workflow_state.json").exists()

    # process 2 with persistence DISABLED — bind must not hydrate.
    ex2 = _build_executor(tmp_path, task_text)
    ex2._workflow_persistence_enabled_cache = False  # force-disable for this instance
    ex2.bind_workspace_scope(str(workspace))

    assert ex2._skipped_stages == set(), "skip state must NOT be restored when disabled"
    assert ex2._skip_reasons == {}, "skip reasons must NOT be restored when disabled"


def test_hydration_unions_with_in_memory_and_runs_once(tmp_path, monkeypatch):
    """Hydration merges (not overwrites) and only runs once per key per process."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    task_text = "Research and write a paper on ternary scaling laws"

    ex1 = _build_executor(tmp_path, task_text)
    workspace = _seed_workspace(tmp_path, task_text, ex1)
    ex1.activate_skill("11-paper-draft")
    ex1.skip_stages(["12-review-verification"], reason="verified offline")
    disk_skipped = set(ex1._skipped_stages)

    ex2 = _build_executor(tmp_path, task_text)
    # Pre-existing in-memory skip carried over from a session scope.
    ex2._skipped_stages_by_ws[str(workspace)] = {"some-other-stage"}
    ex2.bind_workspace_scope(str(workspace))

    # Union: both the carried-over stage and the disk stage are present.
    assert {"some-other-stage"}.issubset(ex2._skipped_stages)
    assert disk_skipped.issubset(ex2._skipped_stages)

    # Hydration is once-only: a later live mutation isn't re-overwritten by disk.
    ex2._skipped_stages_by_ws[str(workspace)].add("live-added")
    # Re-binding the same key must not re-read the (now stale) disk snapshot.
    ex2.bind_workspace_scope("__session__")  # switch away
    ex2.bind_workspace_scope(str(workspace))  # and back
    assert "live-added" in ex2._skipped_stages, "once-only hydrate must not wipe live state"


def test_resume_reconciles_new_orchestrator_step_without_resetting_progress(
    tmp_path,
    monkeypatch,
):
    """A legacy persisted workflow gains newly introduced canonical stages."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    task_text = "Resume a completed paper for presentation review"
    executor = _build_executor(tmp_path, task_text)
    workspace = _seed_workspace(tmp_path, task_text, executor)
    persisted = {
        "schema_version": 2,
        "task_hash": executor._get_task_hash(),
        "activated": ["research-paper-draft", "research-latex-export"],
        "skipped": [],
        "skip_reasons": {},
        "workflow": {
            "orchestrator": "auto-research",
            "steps": [
                {
                    "id": "research-paper-draft",
                    "skill": "research-paper-draft",
                    "description": "old draft description",
                    "status": "done",
                    "result": "drafted",
                    "order": 1,
                },
                {
                    "id": "research-latex-export",
                    "skill": "research-latex-export",
                    "description": "old export description",
                    "status": "done",
                    "result": "compiled",
                    "order": 2,
                },
            ],
        },
    }
    (workspace / ".workflow_state.json").write_text(
        json.dumps(persisted), encoding="utf-8"
    )
    executor.bind_workspace_scope(str(workspace))
    master = Skill(
        path=tmp_path / "skills" / "auto-research",
        metadata=SkillMetadata(
            name="auto-research",
            description="master",
            kind="orchestrator",
            steps=[
                SkillStep(
                    skill="research-paper-draft",
                    description="Draft the paper.",
                ),
                SkillStep(
                    skill="research-latex-export",
                    description="Export the paper.",
                ),
                SkillStep(
                    skill="research-presentation-review",
                    description="Review the rendered paper.",
                ),
            ],
        ),
        instructions="# auto-research",
    )

    executor._start_orchestrator_workflow(master)

    steps = executor._workflow_state["steps"]
    assert [step["skill"] for step in steps] == [
        "research-paper-draft",
        "research-latex-export",
        "research-presentation-review",
    ]
    assert [step["status"] for step in steps] == ["done", "done", "todo"]
    assert [step["result"] for step in steps] == ["drafted", "compiled", ""]
    on_disk = json.loads(
        (workspace / ".workflow_state.json").read_text(encoding="utf-8")
    )
    assert on_disk["workflow"]["steps"][-1]["skill"] == (
        "research-presentation-review"
    )


def test_reconciliation_archives_retired_children_and_preserves_dynamic_steps(
    tmp_path,
):
    master_dir = tmp_path / "skills" / "workflow"
    master_dir.mkdir(parents=True)
    master = Skill(
        path=master_dir,
        metadata=SkillMetadata(
            name="workflow",
            description="workflow",
            kind="orchestrator",
            steps=[SkillStep(skill="canonical")],
        ),
        instructions="# workflow",
    )
    canonical = Skill(
        path=tmp_path / "canonical",
        metadata=SkillMetadata(
            name="canonical", description="canonical", parent_skill="workflow"
        ),
        instructions="# canonical",
    )
    retired = Skill(
        path=tmp_path / "retired",
        metadata=SkillMetadata(
            name="retired", description="retired", parent_skill="workflow"
        ),
        instructions="# retired",
    )
    dynamic = Skill(
        path=tmp_path / "dynamic",
        metadata=SkillMetadata(name="dynamic", description="dynamic"),
        instructions="# dynamic",
    )
    skills = {
        skill.name: skill for skill in (master, canonical, retired, dynamic)
    }
    registry = MagicMock()
    registry.get.side_effect = skills.get
    registry.list_skills.return_value = list(skills)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._workflow_state.update({
        "orchestrator": "workflow",
        "steps": [
            {
                "id": "canonical",
                "skill": "canonical",
                "status": "done",
                "result": "kept",
                "order": 1,
            },
            {
                "id": "retired",
                "skill": "retired",
                "status": "todo",
                "result": "",
                "order": 2,
                "origin": "canonical",
            },
            {
                "id": "dynamic",
                "skill": "dynamic",
                "status": "todo",
                "result": "",
                "order": 3,
                "origin": "dynamic",
            },
        ],
    })

    executor._start_orchestrator_workflow(master)

    assert [step["skill"] for step in executor._workflow_state["steps"]] == [
        "canonical",
        "dynamic",
    ]
    assert executor._workflow_state["steps"][1]["origin"] == "dynamic"
    assert [
        step["skill"] for step in executor._workflow_state["retired_steps"]
    ] == ["retired"]
    assert "retired" not in executor._activated_stages
    assert "retired" not in executor._skipped_stages
    assert "retired" not in executor._skip_reasons

    # Reintroducing the stage later must not inherit its retired completion.
    master.metadata.steps.append(SkillStep(skill="retired"))
    executor._start_orchestrator_workflow(master)
    reintroduced = next(
        step for step in executor._workflow_state["steps"]
        if step["skill"] == "retired"
    )
    assert reintroduced["status"] == "todo"


def test_reconciliation_preserves_ambiguous_legacy_extra_step(tmp_path):
    master = Skill(
        path=tmp_path / "workflow",
        metadata=SkillMetadata(
            name="workflow",
            description="workflow",
            kind="orchestrator",
            steps=[SkillStep(skill="canonical")],
        ),
        instructions="# workflow",
    )
    canonical = Skill(
        path=tmp_path / "canonical",
        metadata=SkillMetadata(
            name="canonical", description="canonical", parent_skill="workflow"
        ),
        instructions="# canonical",
    )
    legacy_extra = Skill(
        path=tmp_path / "legacy-extra",
        metadata=SkillMetadata(
            name="legacy-extra", description="legacy", parent_skill="workflow"
        ),
        instructions="# legacy",
    )
    skills = {skill.name: skill for skill in (master, canonical, legacy_extra)}
    registry = MagicMock()
    registry.get.side_effect = skills.get
    registry.list_skills.return_value = list(skills)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._workflow_state.update({
        "orchestrator": "workflow",
        "steps": [
            {"skill": "canonical", "status": "done", "order": 1},
            {
                "skill": "legacy-extra",
                "status": "todo",
                "order": 2,
                # No origin: persisted by a pre-origin framework version.
            },
        ],
    })

    executor._start_orchestrator_workflow(master)

    preserved = executor._workflow_state["steps"][1]
    assert preserved["skill"] == "legacy-extra"
    assert preserved["origin"] == "legacy_unclassified"
