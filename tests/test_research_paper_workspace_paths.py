"""Paper validators read artifacts within the new problem-local workspace."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

SKILLS = Path(__file__).resolve().parents[1] / "skills"


def validator(stage):
    path = SKILLS / stage / "scripts/validate_completion.py"
    spec = importlib.util.spec_from_file_location(stage.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def paper(workspace, pid="D1"):
    root = workspace / "problems" / pid
    write(root / "paper/figures/figure.json", {"figures": []})
    write(root / "paper/evidence/evidence.json", {"evidence": []})
    report = root / "paper/reviews/paper/overall.md"
    report.parent.mkdir(parents=True)
    report.write_text("# Overall review\n")
    write(root / "paper/reviews/paper_review.json", {"reviews": [{
        "review_id": "R1", "section": "overall", "status": "closed",
        "review_path": report.relative_to(workspace).as_posix(),
    }]})
    pdf = root / "deliverables/paper.pdf"
    pdf.parent.mkdir()
    pdf.write_bytes(b"%PDF-1.4\n")
    return root


@pytest.mark.parametrize("stage", ["research-paper-draft", "research-paper-review", "research-paper-export"])
def test_paper_validators_read_problem_local_artifacts(tmp_path, stage):
    paper(tmp_path)
    module = validator(stage)
    assert module.validate_workspace(tmp_path) == []
    # Framework stage arguments must not be mistaken for problem IDs.
    result = subprocess.run([sys.executable, module.__file__, str(tmp_path), stage],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("stage", ["research-paper-draft", "research-paper-review", "research-paper-export"])
def test_paper_validators_do_not_accept_root_level_fallbacks(tmp_path, stage):
    paper(tmp_path)
    (tmp_path / "problems/D1").rename(tmp_path / "old_problem")
    (tmp_path / "old_problem/paper").rename(tmp_path / "paper")
    (tmp_path / "old_problem/deliverables").rename(tmp_path / "deliverables")
    assert validator(stage).validate_workspace(tmp_path)


def test_review_report_must_belong_to_its_problem(tmp_path):
    first = paper(tmp_path, "D1")
    paper(tmp_path, "D2")
    registry = first / "paper/reviews/paper_review.json"
    data = json.loads(registry.read_text())
    data["reviews"][0]["review_path"] = "problems/D2/paper/reviews/paper/overall.md"
    write(registry, data)
    assert any("current problem" in issue for issue in
               validator("research-paper-review").validate_workspace(tmp_path))


@pytest.mark.parametrize("stage,missing", [
    ("research-paper-draft", "paper/evidence/evidence.json"),
    ("research-paper-review", "paper/reviews/paper_review.json"),
    ("research-paper-export", "deliverables/paper.pdf"),
])
def test_explicit_problem_scope_and_missing_artifacts(tmp_path, stage, missing):
    paper(tmp_path, "D1")
    second = paper(tmp_path, "D2")
    (second / missing).unlink()
    module = validator(stage)
    assert module.validate_workspace(tmp_path)
    assert module.validate_workspace(tmp_path, "D1") == []
    assert module.validate_workspace(tmp_path, "D2")
    assert module.validate_workspace(tmp_path, "../D1")


@pytest.mark.parametrize("stage", ["", "research-paper-export"])
@pytest.mark.parametrize("has_pdf", [True, False])
def test_export_validator_accepts_runtime_arguments(tmp_path, stage, has_pdf):
    root = paper(tmp_path)
    if not has_pdf:
        (root / "deliverables/paper.pdf").unlink()
    module = validator("research-paper-export")
    env = os.environ.copy()
    for key in ("COPANION_WORKSPACE_ROOT", "SKILL_WORKSPACE", "ACTIVE_WORKSPACE"):
        env.pop(key, None)
    env["_COPANION_VALIDATOR_WORKSPACE"] = str(tmp_path)
    visited = "research-paper-plan,research-paper-draft,research-paper-review,research-paper-export"
    # Match the executor's log directory, active stage, and visited-stage CSV.
    result = subprocess.run(
        [sys.executable, module.__file__, str(tmp_path / "outer"), stage, visited],
        capture_output=True, text=True, env=env,
    )
    assert result.returncode == (0 if has_pdf else 1), result.stdout + result.stderr
    assert ("validation passed" if has_pdf else "missing required file") in result.stdout


def test_export_validator_rejects_unknown_arguments(tmp_path):
    paper(tmp_path)
    module = validator("research-paper-export")
    result = subprocess.run(
        [sys.executable, module.__file__, str(tmp_path), "--unsupported"],
        capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "unrecognized arguments" in result.stderr
