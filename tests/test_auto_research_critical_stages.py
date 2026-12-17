from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import Skill, SkillMetadata, SkillStep, parse_skill_md


def _executor(tmp_path: Path) -> SkillExecutor:
    master = Skill(
        path=tmp_path / "auto-research",
        metadata=SkillMetadata(
            name="auto-research",
            description="orchestrator",
            kind="orchestrator",
            critical_stages_script="legacy.py",
            steps=[
                SkillStep(skill="research-topic-init"),
                SkillStep(skill="research-literature-search"),
                SkillStep(skill="research-paper-draft"),
            ],
        ),
        instructions="# auto-research",
    )
    skills = {
        master.name: master,
        **{
            name: Skill(
                path=tmp_path / name,
                metadata=SkillMetadata(
                    name=name,
                    description=name,
                    parent_skill=master.name,
                ),
                instructions=f"# {name}",
            )
            for name in (
                "research-topic-init",
                "research-literature-search",
                "research-paper-draft",
            )
        },
    }
    registry = MagicMock()
    registry.list_skills.return_value = list(skills)
    registry.get.side_effect = lambda name: skills.get(name)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._active_skill = master
    executor._last_skill_family_key = "parent:auto-research"
    executor._start_orchestrator_workflow(master)
    executor._current_workspace_path = lambda: tmp_path  # type: ignore[method-assign]
    return executor


def test_workflow_plan_is_authoritative_over_legacy_script(tmp_path: Path):
    executor = _executor(tmp_path)
    (tmp_path / "workflow_plan.json").write_text(
        json.dumps(
            {
                "planned_stages": [
                    "research-topic-init",
                    "research-paper-draft",
                ]
            }
        ),
        encoding="utf-8",
    )
    legacy = MagicMock(
        return_value={"critical_stage_ids": ["research-literature-search"]}
    )
    executor._run_critical_stages_script = legacy  # type: ignore[method-assign]

    assert executor._resolve_critical_stage_ids() == {
        "research-topic-init",
        "research-paper-draft",
    }
    legacy.assert_not_called()
    assert executor.is_stage_in_current_scope("research-paper-draft") is True
    assert executor.is_stage_in_current_scope("research-literature-search") is False
    assert executor.get_critical_unvisited_stages() == [
        "research-topic-init",
        "research-paper-draft",
    ]


def test_workflow_plan_stages_cannot_be_skipped(tmp_path: Path):
    executor = _executor(tmp_path)
    (tmp_path / "workflow_plan.json").write_text(
        json.dumps({"planned_stages": ["research-topic-init"]}),
        encoding="utf-8",
    )

    assert executor.skip_stages(
        ["research-topic-init"], reason="attempt to bypass required work"
    ) == []
    assert executor.skip_stages(
        ["research-literature-search"], reason="outside selected workflow"
    ) == ["research-literature-search"]


def test_resume_marks_only_stages_in_workflow_plan(tmp_path: Path):
    executor = _executor(tmp_path)
    (tmp_path / "workflow_plan.json").write_text(
        json.dumps({"planned_stages": ["research-topic-init"]}),
        encoding="utf-8",
    )
    executor._is_framework_pipeline_resume = lambda: True  # type: ignore[method-assign]

    assert executor.mark_stages_completed(
        ["research-topic-init", "research-literature-search"],
        evidence="verified prior workspace",
    ) == ["research-topic-init"]


def test_auto_research_disables_legacy_critical_stage_adapter():
    root = Path(__file__).resolve().parents[1]
    metadata, _ = parse_skill_md(
        (root / "skills" / "auto-research" / "SKILL.md").read_text(
            encoding="utf-8"
        )
    )

    assert metadata.critical_stages_script is None
    assert not (
        root / "skills" / "auto-research" / "scripts" / "critical_stages.py"
    ).exists()
    assert (
        root / "skills" / "auto-research" / "scripts" / "x_critical_stages.py"
    ).exists()


def test_auto_research_disables_redundant_terminal_validator():
    root = Path(__file__).resolve().parents[1]
    metadata, _ = parse_skill_md(
        (root / "skills" / "auto-research" / "SKILL.md").read_text(
            encoding="utf-8"
        )
    )

    assert metadata.on_terminal is None
    assert not (
        root / "skills" / "auto-research" / "scripts" / "terminal_finalize.py"
    ).exists()
    assert (
        root / "skills" / "auto-research" / "scripts" / "x_terminal_finalize.py"
    ).exists()
