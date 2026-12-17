from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "research-topic-init" / "scripts"
RESEARCH_STAGES = (
    "research-topic-init",
    "research-literature-search",
    "research-direction-formulation",
    "research-direction-literature-review",
    "research-novelty-check",
    "research-method-design",
    "research-experiment-design",
    "research-code-generation",
    "research-experiment-run",
    "research-result-analysis",
    "research-paper-draft",
    "research-manuscript-review",
    "research-presentation-review",
    "research-latex-export",
)


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def validator():
    return _load(
        "topic_init_validate_completion", SCRIPTS / "validate_completion.py"
    )


def _write_required_files(tmp_path: Path, plan: dict) -> None:
    (tmp_path / "user").mkdir()
    (tmp_path / "env").mkdir()
    (tmp_path / "user" / "initial_instruction.md").write_text(
        "Write a literature survey.", encoding="utf-8"
    )
    (tmp_path / "env" / "hardware.md").write_text(
        "CPU observed.", encoding="utf-8"
    )
    (tmp_path / "workflow_plan.json").write_text(
        json.dumps(plan), encoding="utf-8"
    )


@pytest.mark.parametrize("version", [2, 2.0, "2", "2.0", " 2.0 "])
def test_completion_validator_accepts_agent_selected_plan(
    tmp_path: Path,
    validator,
    version,
):
    plan = {
        "schema_version": version,
        "planned_stages": [
            "research-topic-init",
            "research-literature-search",
            "research-paper-draft",
            "research-latex-export",
        ],
        "rationale": "These stages are sufficient for the requested survey.",
    }
    _write_required_files(tmp_path, plan)

    before = (tmp_path / "workflow_plan.json").read_bytes()
    assert validator.validate_workspace(tmp_path) == []
    assert (tmp_path / "workflow_plan.json").read_bytes() == before


@pytest.mark.parametrize(
    ("plan_update", "message"),
    (
        ({"workflow_template": "non_empirical"}, "unexpected field"),
        ({"schema_version": 1}, "schema_version"),
        ({"rationale": ""}, "rationale"),
        ({"planned_stages": []}, "non-empty list"),
        (
            {"planned_stages": ["research-topic-init", "unknown-stage"]},
            "unknown stage",
        ),
        (
            {
                "planned_stages": [
                    "research-topic-init",
                    "research-literature-search",
                    "research-literature-search",
                ]
            },
            "duplicates",
        ),
        (
            {
                "planned_stages": [
                    "research-literature-search",
                    "research-topic-init",
                ]
            },
            "must start",
        ),
        ({"completed_stages": []}, "unexpected field"),
    ),
)
def test_completion_validator_rejects_invalid_plan(
    tmp_path: Path,
    validator,
    plan_update: dict,
    message: str,
):
    plan = {
        "schema_version": 2,
        "planned_stages": [
            "research-topic-init",
            "research-literature-search",
        ],
        "rationale": "Grounded selection.",
    }
    plan.update(plan_update)
    _write_required_files(tmp_path, plan)

    errors = validator.validate_workspace(tmp_path)

    assert any(message in error for error in errors)


def test_completion_validator_does_not_enforce_canonical_stage_order(
    tmp_path: Path,
    validator,
):
    plan = {
        "schema_version": 2,
        "planned_stages": [
            "research-topic-init",
            "research-paper-draft",
            "research-literature-search",
        ],
        "rationale": "The agent is responsible for selecting the execution order.",
    }
    _write_required_files(tmp_path, plan)

    assert validator.validate_workspace(tmp_path) == []


def test_skill_routes_to_stage_selection_guide_and_workflow_plan_template():
    skill = (ROOT / "skills" / "research-topic-init" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "2. **Select the required stages" in skill
    assert "references/stage-selection-guide.md" in skill
    assert "templates/workflow_plan.template.json" in skill
    assert "build_workflow_plan.py" not in skill
    assert "workflow_selection.json" not in skill


def test_every_stage_routes_forward_through_workspace_workflow_plan():
    for stage in RESEARCH_STAGES:
        skill = (ROOT / "skills" / stage / "SKILL.md").read_text(encoding="utf-8")
        assert "`workflow_plan.json`" in skill
        assert "activate the next uncompleted stage" in " ".join(skill.split())
