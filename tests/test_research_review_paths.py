"""Research reviewers and artifact validators share workspace-based paths."""
import importlib.util
import json
from pathlib import Path

import pytest

from copanion.core.completion.reflection import ReflectionInput, SelfReflection


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def load(stage):
    path = Path(__file__).resolve().parents[1] / "skills" / stage / "scripts/validate_completion.py"
    spec = importlib.util.spec_from_file_location(stage.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def study(tmp_path):
    root = tmp_path / "attempts/A2/experiment/E3"
    root.mkdir(parents=True)
    (tmp_path / "attempts/A1/experiment/E1").mkdir(parents=True)
    write(tmp_path / "attempts/attempts.json", {"active_attempt_id": "A2"})
    write(root.parent / "experiment_plan.json", {"experiments": [
        {"experiment_id": "E1", "status": "completed"},
        {"experiment_id": "E3", "status": "active"},
    ]})
    write(root / "design/methods.json", {"methods": [
        {"method_id": "M1", "method_name": "Example", "status": "active"}
    ]})
    write(root / "design/method/M1/M1.json", {
        "method_id": "M1", "method_name": "Example", "versions": [{
            "version_id": "M1-V1", "status": "active",
            "design_path": "attempts/A2/experiment/E3/design/method/M1/M1-V1.md",
            "change_summary": "Initial design", "parent_run_id": None,
            "parent_selection_reason": "No prior evaluated version", "version_git_commit": None,
        }]})
    (root / "design/method/M1/M1-V1.md").write_text("# Design")
    (root / "analysis/M1").mkdir(parents=True)
    (root / "analysis/M1/M1-V1.md").write_text("# Analysis M1-V1\nFindings")
    return tmp_path, root


def test_reviewer_receives_workspace_without_derived_roots(study):
    workspace, root = study
    service = SelfReflection(llm_client_provider=lambda: None, temperature_provider=lambda: 0.0)
    prompt = service._build_user_content(ReflectionInput(
        task="Review", final_response="", scope="skill", workspace=str(workspace),
    ))
    assert f"## Workspace\n{workspace}" in prompt
    assert str(root) not in prompt
    assert "## Path Context" not in prompt


def test_design_paths_resolve_from_workspace(study):
    workspace, root = study
    validator = load("research-method-design")
    assert validator.validate_workspace(workspace) == []
    path = root / "design/method/M1/M1.json"
    data = json.loads(path.read_text())
    data["versions"][0]["design_path"] = "design/method/M1/M1-V1.md"
    write(path, data)
    assert any("workspace-relative" in e for e in validator.validate_workspace(workspace))


@pytest.mark.parametrize("path,valid", [
    ("attempts/A2/experiment/E3/analysis/M1/M1-V1.md", True),
    ("analysis/M1/M1-V1.md", False),
    ("attempts/A1/experiment/E1/analysis/M1/M1-V1.md", False),
    ("/tmp/report.md", False),
    ("../analysis/M1/M1-V1.md", False),
])
def test_analysis_path_is_bound_to_registered_experiment(study, path, valid):
    _, root = study
    errors = []
    load("research-result-analysis")._validate_record(
        root, {"version_id": "M1-V1", "markdown_path": path}, set(), errors)
    assert (not errors) == valid
