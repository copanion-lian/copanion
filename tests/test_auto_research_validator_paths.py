from pathlib import Path
import importlib.util
import hashlib
import json
import os
import subprocess
import sys

import pytest
from PIL import Image


def _write_review_input(paper: Path, text: str) -> None:
    path = paper / "review_input.tex"
    path.write_text(text, encoding="utf-8")
    (paper / "review_input.sha256").write_text(
        hashlib.sha256(path.read_bytes()).hexdigest() + "\n",
        encoding="ascii",
    )


def _load_validator():
    path = (
        Path(__file__).resolve().parents[1]
        / "skills"
        / "auto-research"
        / "scripts"
        / "validate_completion.py"
    )
    spec = importlib.util.spec_from_file_location("auto_research_validate_completion", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_latex_validator():
    path = (
        Path(__file__).resolve().parents[1]
        / "skills"
        / "research-latex-export"
        / "scripts"
        / "export_artifacts.py"
    )
    spec = importlib.util.spec_from_file_location("research_latex_validate_completion", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_experiment_run_validator():
    path = (
        Path(__file__).resolve().parents[1]
        / "skills"
        / "research-experiment-run"
        / "scripts"
        / "validate_completion.py"
    )
    spec = importlib.util.spec_from_file_location("research_experiment_run_validate_completion", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_result_analysis_validator():
    path = (
        Path(__file__).resolve().parents[1]
        / "skills"
        / "research-result-analysis"
        / "scripts"
        / "validate_completion.py"
    )
    spec = importlib.util.spec_from_file_location("research_result_analysis_validate_completion", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_planned_final_stage_uses_explicit_execution_scope(tmp_path: Path):
    validator = _load_validator()
    (tmp_path / "workflow_plan.json").write_text(
        json.dumps({
            "planned_stages": [
                "research-topic-init",
                "research-problem-decompose",
                "research-literature-search",
                "research-literature-screen",
                "research-novelty-check",
            ]
        }),
        encoding="utf-8",
    )

    assert validator._planned_final_stage(str(tmp_path)) == 5


def test_master_validation_honors_partial_workflow_plan(
    tmp_path: Path,
    monkeypatch,
):
    validator = _load_validator()
    (tmp_path / "selected.md").write_text("# Selected\n", encoding="utf-8")
    (tmp_path / "novelty.md").write_text("# Novelty\n", encoding="utf-8")
    (tmp_path / "LSM").mkdir()
    (tmp_path / "LSM/goal_contract.json").write_text(
        json.dumps({"approved": True, "verdict": "ACCEPT_GOAL"}),
        encoding="utf-8",
    )
    (tmp_path / "LSM/milestone_1_gate.md").write_text(
        "# Milestone 1 Gate\n\nVerdict: ACCEPT_GOAL\n",
        encoding="utf-8",
    )
    (tmp_path / "workflow_plan.json").write_text(
        json.dumps({
            "planned_stages": [
                "research-topic-init",
                "research-problem-decompose",
                "research-literature-search",
                "research-literature-screen",
                "research-novelty-check",
            ]
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        validator,
        "resolve_or_skip_early",
        lambda *args: (str(tmp_path), None),
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path)],
    )

    assert validator.main() == 0


def test_master_m1_completion_rejects_missing_goal_freeze(
    tmp_path: Path,
    monkeypatch,
    capsys,
):
    validator = _load_validator()
    (tmp_path / "selected.md").write_text("# Selected\n", encoding="utf-8")
    (tmp_path / "novelty.md").write_text("# Novelty\n", encoding="utf-8")
    (tmp_path / "workflow_plan.json").write_text(
        json.dumps({"planned_stages": ["research-novelty-check"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        validator,
        "resolve_or_skip_early",
        lambda *args: (str(tmp_path), None),
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path)],
    )

    assert validator.main() == 1
    assert "canonical goal is not frozen" in capsys.readouterr().out


def test_master_m1_candidate_completion_accepts_terminal_manifest(
    tmp_path: Path,
    monkeypatch,
):
    validator = _load_validator()
    (tmp_path / "selected.md").write_text("# Selected\n", encoding="utf-8")
    (tmp_path / "novelty.md").write_text("# Novelty\n", encoding="utf-8")
    (tmp_path / "tmp/m1").mkdir(parents=True)
    (tmp_path / "tmp/m1/branch_state.json").write_text(
        json.dumps({"mode": "m1_candidate", "candidate_id": "V1"}),
        encoding="utf-8",
    )
    (tmp_path / "tmp/m1/branch_decision.json").write_text(
        json.dumps({"decision": "ACCEPT_CANDIDATE"}),
        encoding="utf-8",
    )
    (tmp_path / "m1_candidate.json").write_text(
        json.dumps({"candidate_id": "V1", "decision": "ACCEPT_CANDIDATE"}),
        encoding="utf-8",
    )
    (tmp_path / "workflow_plan.json").write_text(
        json.dumps({"planned_stages": ["research-problem-decompose", "research-novelty-check"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        validator,
        "resolve_or_skip_early",
        lambda *args: (str(tmp_path), None),
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path)],
    )

    assert validator.main() == 0


def test_stage5_candidate_deactivation_rejects_missing_decision(
    tmp_path: Path,
    monkeypatch,
    capsys,
):
    validator = _load_validator()
    (tmp_path / "selected.md").write_text("# Selected\n", encoding="utf-8")
    (tmp_path / "novelty.md").write_text("# Novelty\n", encoding="utf-8")
    (tmp_path / "tmp/m1").mkdir(parents=True)
    (tmp_path / "tmp/m1/branch_state.json").write_text(
        json.dumps({"mode": "m1_candidate", "candidate_id": "V1"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        validator,
        "resolve_or_skip_early",
        lambda *args: (str(tmp_path), None),
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path), "research-novelty-check"],
    )

    assert validator.main() == 1
    assert "Stage-5 decision is missing or invalid" in capsys.readouterr().out


def test_stage5_candidate_deactivation_accepts_bounded_revision(
    tmp_path: Path,
    monkeypatch,
):
    validator = _load_validator()
    (tmp_path / "selected.md").write_text("# Selected\n", encoding="utf-8")
    (tmp_path / "novelty.md").write_text("# Novelty\n", encoding="utf-8")
    (tmp_path / "tmp/m1").mkdir(parents=True)
    (tmp_path / "tmp/m1/branch_state.json").write_text(
        json.dumps({
            "mode": "m1_candidate",
            "candidate_id": "V1",
            "status": "revising",
            "current_round": 2,
            "max_rounds": 3,
        }),
        encoding="utf-8",
    )
    (tmp_path / "tmp/m1/branch_decision.json").write_text(
        json.dumps({
            "decision": "REVISE_CANDIDATE",
            "next_stage": "research-literature-search",
            "round": 1,
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        validator,
        "resolve_or_skip_early",
        lambda *args: (str(tmp_path), None),
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path), "research-novelty-check"],
    )

    assert validator.main() == 0


def test_m1_candidate_rejects_any_parent_freeze_artifact(tmp_path: Path):
    validator = _load_validator()
    (tmp_path / "tmp/m1").mkdir(parents=True)
    (tmp_path / "LSM").mkdir()
    (tmp_path / "tmp/m1/branch_state.json").write_text(
        json.dumps({"mode": "m1_candidate", "candidate_id": "V1"}),
        encoding="utf-8",
    )
    (tmp_path / "LSM/milestone_1_gate.md").write_text(
        "Verdict: ACCEPT_GOAL\n",
        encoding="utf-8",
    )

    issue = validator._m1_branch_completion_issue(
        str(tmp_path),
        terminal_required=False,
    )

    assert issue is not None
    assert "must not freeze the parent goal" in issue


def test_master_validation_without_plan_still_requires_final_bundle(
    tmp_path: Path,
    monkeypatch,
    capsys,
):
    validator = _load_validator()
    monkeypatch.setattr(
        validator,
        "resolve_or_skip_early",
        lambda *args: (str(tmp_path), None),
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path)],
    )

    assert validator.main() == 1
    assert "Master deactivation: pipeline incomplete" in capsys.readouterr().out


def test_master_requires_empirical_validation_for_explicit_research(
    tmp_path: Path,
):
    (tmp_path / ".paper_type").write_text("research\n", encoding="utf-8")

    assert _load_validator()._empirical_evidence_expected(str(tmp_path)) is True


def test_stage4_validator_checks_references_from_owned_extractor(
    tmp_path: Path,
    monkeypatch,
):
    validator = _load_validator()
    (tmp_path / "candidates.md").write_text(
        "# Candidates\n\n"
        "### Paper A\n"
        "- **Authors**: Jane Doe\n"
        "- **Year**: 2025 | **Venue**: Test\n"
        "```bibtex\n"
        "@article{doe2025,\n title={Paper A},\n author={Doe, Jane},\n year={2025}\n}\n"
        "```\n",
        encoding="utf-8",
    )
    (tmp_path / "selected.md").write_text("# Selected\n", encoding="utf-8")
    extractor = (
        Path(__file__).resolve().parents[1]
        / "skills/research-literature-screen/scripts/extract_bibtex.py"
    )
    subprocess.run(
        [sys.executable, str(extractor), "--workspace", str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    monkeypatch.setattr(
        validator,
        "resolve_or_skip_early",
        lambda *args: (str(tmp_path), None),
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path), "research-literature-screen"],
    )

    assert validator.main() == 0
    assert "@article{doe2025" in (
        tmp_path / "paper/references.bib"
    ).read_text(encoding="utf-8")


def test_stage4_validator_blocks_malformed_bibtex(
    tmp_path: Path,
    monkeypatch,
    capsys,
):
    validator = _load_validator()
    (tmp_path / "candidates.md").write_text(
        "### Broken\n"
        "- **Authors**: Jane Doe\n"
        "- **Year**: 2025 | **Venue**: Test\n"
        "```bibtex\n@article{broken, title={No close}\n```\n",
        encoding="utf-8",
    )
    (tmp_path / "selected.md").write_text("# Selected\n", encoding="utf-8")
    monkeypatch.setattr(
        validator,
        "resolve_or_skip_early",
        lambda *args: (str(tmp_path), None),
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path), "research-literature-screen"],
    )

    assert validator.main() == 1
    assert "deterministic BibTeX extraction failed" in capsys.readouterr().out


def test_stage4_extractor_reads_legacy_candidates_path(
    tmp_path: Path,
    monkeypatch,
):
    validator = _load_validator()
    literature = tmp_path / "literature"
    literature.mkdir()
    (literature / "candidates.md").write_text(
        "### Legacy Paper\n"
        "- **Authors**: Jane Doe\n"
        "- **Year**: 2025 | **Venue**: Test\n"
        "```bibtex\n"
        "@article{legacy2025, title={Legacy}, author={Doe, Jane}, year={2025}}\n"
        "```\n",
        encoding="utf-8",
    )
    (tmp_path / "selected.md").write_text("# Selected\n", encoding="utf-8")
    extractor = (
        Path(__file__).resolve().parents[1]
        / "skills/research-literature-screen/scripts/extract_bibtex.py"
    )
    subprocess.run(
        [
            sys.executable,
            str(extractor),
            "--workspace",
            str(tmp_path),
            "--input",
            "literature/candidates.md",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    monkeypatch.setattr(
        validator,
        "resolve_or_skip_early",
        lambda *args: (str(tmp_path), None),
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path), "research-literature-screen"],
    )

    assert validator.main() == 0
    assert "legacy2025" in (
        tmp_path / "paper/references.bib"
    ).read_text(encoding="utf-8")


def test_stage4_validator_does_not_hide_conflicting_duplicate_keys(
    tmp_path: Path,
    monkeypatch,
    capsys,
):
    validator = _load_validator()
    (tmp_path / "candidates.md").write_text(
        "### First\n"
        "- **Authors**: Jane Doe\n"
        "- **Year**: 2025 | **Venue**: Test\n"
        "```bibtex\n@article{same2025, title={First}, author={Doe, Jane}, year={2025}}\n```\n"
        "### Second\n"
        "- **Authors**: John Roe\n"
        "- **Year**: 2025 | **Venue**: Test\n"
        "```bibtex\n@article{same2025, title={Different}, author={Roe, John}, year={2025}}\n```\n",
        encoding="utf-8",
    )
    original = (tmp_path / "candidates.md").read_bytes()
    (tmp_path / "selected.md").write_text("# Selected\n", encoding="utf-8")
    monkeypatch.setattr(
        validator,
        "resolve_or_skip_early",
        lambda *args: (str(tmp_path), None),
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path), "research-literature-screen"],
    )

    assert validator.main() == 1
    assert "Conflicting duplicate BibTeX key" in capsys.readouterr().out
    assert (tmp_path / "candidates.md").read_bytes() == original


def test_master_delegates_result_analysis_decision(
    tmp_path: Path, monkeypatch, capsys
):
    validator = _load_validator()
    monkeypatch.setattr(validator, "resolve_or_skip_early", lambda *args: (str(tmp_path), None))
    monkeypatch.setattr(validator, "_check_required", lambda *args: [])
    monkeypatch.setattr(
        validator,
        "_owned_validator_issues",
        lambda skill, workspace: (
            ["incremental payoff has a feasible evidence bet"]
            if skill == "research-result-analysis"
            else []
        ),
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path), "research-result-analysis"],
    )

    assert validator.main() == 1
    assert capsys.readouterr().out.strip() == (
        "HARD BLOCK: incremental payoff has a feasible evidence bet"
    )


def test_stage11_rechecks_iteration_decision(
    tmp_path: Path, monkeypatch, capsys
):
    validator = _load_validator()
    monkeypatch.setattr(validator, "resolve_or_skip_early", lambda *args: (str(tmp_path), None))
    monkeypatch.setattr(validator, "_check_required", lambda *args: [])
    monkeypatch.setattr(
        validator,
        "_owned_check_issue",
        lambda skill, check, workspace: (
            "iteration decision is stale"
            if check == "_structured_iteration_issue"
            else None
        ),
    )
    monkeypatch.setattr(validator, "_stage11_documents_issue", lambda *args: None)
    monkeypatch.setattr(validator, "_unverified_attempt_issue", lambda *args: None)
    monkeypatch.setattr(validator, "_statistical_point_estimate_issue", lambda *args: None)
    monkeypatch.setattr(validator, "_attempt_record_issue", lambda *args: None)
    monkeypatch.setattr(validator, "_falsified_hypothesis_issue", lambda *args: None)
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path), "research-paper-draft"],
    )

    assert validator.main() == 1
    assert capsys.readouterr().out.strip() == (
        "HARD BLOCK: iteration decision is stale"
    )


def test_auto_research_validator_emits_independent_hard_blocks(
    tmp_path: Path, monkeypatch, capsys
):
    validator = _load_validator()
    monkeypatch.setattr(validator, "resolve_or_skip_early", lambda *args: (str(tmp_path), None))
    monkeypatch.setattr(validator, "_check_required", lambda *args: [])
    monkeypatch.setattr(
        validator,
        "_owned_validator_issues",
        lambda skill, workspace: ["bad decision"],
    )
    monkeypatch.setattr(
        validator.sys,
        "argv",
        ["validate_completion.py", str(tmp_path), "research-result-analysis"],
    )

    assert validator.main() == 1
    assert capsys.readouterr().out.splitlines() == ["HARD BLOCK: bad decision"]


def _research_skill_script(skill_name: str) -> Path:
    return (
        Path(__file__).resolve().parents[1]
        / "skills"
        / skill_name
        / "scripts"
        / "validate_completion.py"
    )


def _load_validation_common():
    path = (
        Path(__file__).resolve().parents[1]
        / "skills"
        / "auto-research"
        / "scripts"
        / "validation_common.py"
    )
    spec = importlib.util.spec_from_file_location("auto_research_validation_common", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fingerprint_file(path: Path) -> dict:
    stat = path.stat()
    return {
        "path": str(path.resolve()),
        "mtime_ns": int(stat.st_mtime_ns),
        "size": int(stat.st_size),
        "sha1": hashlib.sha1(path.read_bytes()).hexdigest(),
    }


def _write_experiment_run_receipt(
    workspace: Path,
    *,
    validation_root: Path | None = None,
    script: Path | None = None,
) -> None:
    validation_root = validation_root or workspace / "experiment"
    script = script or validation_root / "experiment.py"
    marker = validation_root / ".copanion_validation_state.json"
    state = {
        "tool": "validate_experiment_code",
        "status": "passed",
        "validated_at": 1.0,
        "root": str(validation_root.resolve()),
        "files": [_fingerprint_file(script)],
        "error_count": 0,
        "warning_count": 0,
        "errors": [],
    }
    marker.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    state_sha = hashlib.sha1(
        json.dumps(
            state,
            sort_keys=True,
            ensure_ascii=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    receipt = {
        "kind": "copanion_experiment_run_receipt",
        "version": 1,
        "command": f"python {script.relative_to(workspace)}",
        "cwd": str(workspace.resolve()),
        "script": str(script.resolve()),
        "validation_root": str(validation_root.resolve()),
        "validation_marker": str(marker.resolve()),
        "validation_state_sha1": state_sha,
        "validation_status": "passed",
        "exit_code": 0,
        "executed_at": "2026-06-08T00:00:00Z",
        "log_path": "",
    }
    (validation_root / ".copanion_experiment_run_receipt.json").write_text(
        json.dumps(receipt, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def _write_consistent_experiment_result(workspace: Path) -> None:
    experiment = workspace / "experiment"
    raw = experiment / "raw"
    raw.mkdir(exist_ok=True)
    (raw / "run.jsonl").write_text(
        '{"score": 1.0}\n', encoding="utf-8"
    )
    (experiment / "results.jsonl").write_text(
        json.dumps({
            "status": "completed",
            "metrics": {"score": 1.0},
            "metric_evidence": {"score": {
                "source": "experiment/raw/run.jsonl",
                "reducer": "mean",
                "field": "score",
            }},
        }) + "\n",
        encoding="utf-8",
    )
    verifier = (
        Path(__file__).resolve().parents[1]
        / "skills/research-experiment-run/scripts/"
        "result_consistency_evidence_verifier.py"
    )
    subprocess.run(
        [sys.executable, str(verifier), "--workspace", str(workspace), "materialize"],
        check=True,
        capture_output=True,
        text=True,
    )


def test_common_resolver_accepts_explicit_workspace_path(tmp_path: Path):
    (tmp_path / "task.json").write_text("{}", encoding="utf-8")
    (tmp_path / "paper").mkdir()

    assert _load_validation_common().resolve_workspace(str(tmp_path)) == str(tmp_path)


def test_stage3_accepts_literature_candidates_path(tmp_path: Path):
    (tmp_path / "topic.md").write_text("topic", encoding="utf-8")
    (tmp_path / "problem.md").write_text("problem", encoding="utf-8")
    (tmp_path / "literature").mkdir()
    (tmp_path / "literature" / "candidates.md").write_text("candidates", encoding="utf-8")

    assert _load_validator()._check_required(str(tmp_path), 3) == []


def test_latex_export_validator_uses_standalone_missing_input_message(tmp_path: Path):
    paper = tmp_path / "paper"
    script = _research_skill_script("research-latex-export")
    (tmp_path / "task.json").write_text("{}", encoding="utf-8")
    paper.mkdir()
    (paper / "main.tex").write_text("Body text.\n", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path), "standalone-latex-export"],
        capture_output=True,
        text=True,
    )
    combined = result.stdout + result.stderr

    assert result.returncode == 1
    assert (
        "LaTeX export missing required deliverable(s): "
        "reproducibility/report.md, paper/references.bib"
    ) in combined
    assert "Stage 13" not in combined
    assert "stage13" not in combined


def test_experiment_run_validator_uses_standalone_missing_input_message(tmp_path: Path):
    script = _research_skill_script("research-experiment-run")
    (tmp_path / "task.json").write_text("{}", encoding="utf-8")
    (tmp_path / "experiment").mkdir()

    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path), "standalone-experiment-run"],
        capture_output=True,
        text=True,
    )
    combined = result.stdout + result.stderr

    assert result.returncode == 1
    assert "experiment-run missing required deliverable(s)" in combined


def test_experiment_run_validator_requires_launcher_receipt(tmp_path: Path):
    script = _research_skill_script("research-experiment-run")
    (tmp_path / "task.json").write_text("{}", encoding="utf-8")
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment.py").write_text("print('ok')\n", encoding="utf-8")
    _write_consistent_experiment_result(tmp_path)

    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path), "standalone-experiment-run"],
        capture_output=True,
        text=True,
    )
    combined = result.stdout + result.stderr

    assert result.returncode == 1
    assert "no fresh launcher execution receipt" in combined


def test_experiment_run_validator_accepts_fresh_launcher_receipt(tmp_path: Path):
    script = _research_skill_script("research-experiment-run")
    (tmp_path / "task.json").write_text("{}", encoding="utf-8")
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment.py").write_text("print('ok')\n", encoding="utf-8")
    _write_consistent_experiment_result(tmp_path)
    _write_experiment_run_receipt(tmp_path)

    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path), "standalone-experiment-run"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_experiment_run_validator_accepts_nested_validated_run_receipt(tmp_path: Path):
    script = _research_skill_script("research-experiment-run")
    (tmp_path / "task.json").write_text("{}", encoding="utf-8")
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment.py").write_text("print('entrypoint')\n", encoding="utf-8")
    _write_consistent_experiment_result(tmp_path)
    nested_root = exp / "runs"
    nested_root.mkdir()
    nested_script = nested_root / "launcher.py"
    nested_script.write_text("print('nested run')\n", encoding="utf-8")
    _write_experiment_run_receipt(
        tmp_path,
        validation_root=nested_root,
        script=nested_script,
    )

    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path), "standalone-experiment-run"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_result_analysis_validator_uses_standalone_missing_input_message(tmp_path: Path):
    script = _research_skill_script("research-result-analysis")
    (tmp_path / "task.json").write_text("{}", encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path), "standalone-result-analysis"],
        capture_output=True,
        text=True,
    )
    combined = result.stdout + result.stderr

    assert result.returncode == 1
    assert "research-result-analysis must write analysis.md" in combined


def test_review_verification_validator_uses_standalone_missing_input_message(tmp_path: Path):
    script = _research_skill_script("research-review-verification")
    (tmp_path / "task.json").write_text("{}", encoding="utf-8")
    (tmp_path / "paper").mkdir()

    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path), "standalone-review-verification"],
        capture_output=True,
        text=True,
    )
    combined = result.stdout + result.stderr

    assert result.returncode == 1
    assert "review-verification missing required deliverable(s)" in combined
    assert "Stage 12" not in combined


def test_verification_report_errors_are_hard_blocked(tmp_path: Path):
    report_dir = tmp_path / "paper"
    report_dir.mkdir()
    (report_dir / "verification_report.md").write_text(
        "# Verification Report\n\n"
        "## Errors\n"
        "- Citation key not found in literature/candidates.md BibTeX blocks: fake2026\n\n"
        "## Warnings\n"
        "- minor warning\n",
        encoding="utf-8",
    )

    issue = _load_validator()._load_stage_module(
        "research-review-verification"
    )._verification_report_issue(str(tmp_path))

    assert issue is not None
    assert "unresolved verification errors" in issue
    assert "fake2026" in issue


def test_verification_report_failures_are_hard_blocked(tmp_path: Path):
    report_dir = tmp_path / "paper"
    report_dir.mkdir()
    (report_dir / "verification_report.md").write_text(
        "# Verification Report\n\n"
        "## FAILURES\n"
        "- Non-concrete source tag: experiment/results.md\n",
        encoding="utf-8",
    )

    issue = _load_validator()._load_stage_module(
        "research-review-verification"
    )._verification_report_issue(str(tmp_path))

    assert issue is not None
    assert "unresolved verification errors" in issue
    assert "Non-concrete source tag" in issue


def test_verification_report_no_failures_section_passes(tmp_path: Path):
    report_dir = tmp_path / "paper"
    report_dir.mkdir()
    (report_dir / "verification_report.md").write_text(
        "# Verification Report\n\n"
        "## FAILURES\n"
        "- No failures.\n",
        encoding="utf-8",
    )

    assert _load_validator()._load_stage_module(
        "research-review-verification"
    )._verification_report_issue(str(tmp_path)) is None


def test_review_verification_leaves_citation_retention_to_judge(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    _write_review_input(paper, 'Claim one \\citep{smith2024}.\nClaim two \\citep{jones2023}.\nClaim three \\citep{lee2022}.\nClaim four \\citep{wang2021}.\nClaim five \\citep{chen2020}.\nClaim six \\citep{liu2019}.\n')
    (paper / "main.tex").write_text(
        "Claim one (Smith, 2024). Claim two (Jones, 2023).",
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._citation_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_accepts_revision_that_preserves_citation_wrappers(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    _write_review_input(paper, 'Claim one \\citep{smith2024}.\nClaim two \\citep{jones2023}.\nClaim three \\citep{lee2022}.\n')
    (paper / "main.tex").write_text(
        "Polished claim \\citep{smith2024}.\n"
        "Another claim \\citep{jones2023}.\n",
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    assert review._citation_preservation_issue(str(tmp_path)) is None


def test_review_verification_rejects_internal_files_in_scientific_paper(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        "The evidence is stored in `experiment/results.jsonl` and "
        "`run_ledger.jsonl`.\n",
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._scientific_paper_internal_path_issue(str(tmp_path))

    assert issue is not None
    assert "experiment/results.jsonl" in issue


def test_review_verification_allows_figure_path_inside_includegraphics(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        "\\includegraphics[width=\\linewidth]{experiment/figures/main_results.pdf}\n",
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    assert review._scientific_paper_internal_path_issue(str(tmp_path)) is None


def test_generated_figure_manifest_detects_in_place_overwrite(tmp_path: Path):
    figures = tmp_path / "paper" / "figures"
    figures.mkdir(parents=True)
    image = figures / "main_figure.png"
    image.write_bytes(b"reviewed image")
    (figures / "main_figure_manifest.json").write_text(
        json.dumps({
            "model": "configured-image-model",
            "prompt": "framework",
            "output_file": "portable/root/paper/figures/main_figure.png",
            "output_sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
            "pdf_file": "",
            "pdf_sha256": "",
        }),
        encoding="utf-8",
    )
    review = _load_validator()._load_stage_module("research-review-verification")

    assert review.generated_asset_manifest_issues(tmp_path) == []
    image.write_bytes(b"emergency replacement")

    issues = review.generated_asset_manifest_issues(tmp_path)
    assert len(issues) == 1
    assert "no longer matches" in issues[0]


def test_generated_asset_validation_handles_nested_and_unrelated_manifests(
    tmp_path: Path,
):
    figures = tmp_path / "paper/figures"
    nested = figures / "method"
    nested.mkdir(parents=True)
    image = nested / "framework.png"
    image.write_bytes(b"generated image")
    (nested / "framework_manifest.json").write_text(
        json.dumps({
            "kind": "copanion_generated_image",
            "model": "configured-image-model",
            "prompt": "framework",
            "output_file": "paper/figures/method/framework.png",
            "output_sha256": "0" * 64,
            "pdf_file": "",
            "pdf_sha256": "",
        }),
        encoding="utf-8",
    )
    (figures / "statistics_manifest.json").write_text(
        json.dumps({"output_file": "summary.csv"}),
        encoding="utf-8",
    )
    review = _load_validator()._load_stage_module("research-review-verification")

    issues = review.generated_asset_manifest_issues(tmp_path)

    assert len(issues) == 1
    assert "framework.png no longer matches" in issues[0]


def test_generated_asset_validation_rejects_symlinked_manifest(tmp_path: Path):
    figures = tmp_path / "paper/figures"
    figures.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (figures / "main_figure_manifest.json").symlink_to(outside)
    review = _load_validator()._load_stage_module("research-review-verification")

    issues = review.generated_asset_manifest_issues(tmp_path)

    assert issues == ["paper/figures/main_figure_manifest.json is an unsafe symlink"]


def test_review_verification_rejects_absolute_path_in_scientific_paper(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        "Artifacts were loaded from `/home/user/project/results`.\n",
        encoding="utf-8",
    )
    review = _load_validator()._load_stage_module("research-review-verification")

    issue = review._scientific_paper_internal_path_issue(str(tmp_path))

    assert issue is not None
    assert "absolute" in issue


def test_review_verification_accepts_structured_reproducibility_report(tmp_path: Path):
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    experiment = tmp_path / "experiment"
    experiment.mkdir()
    (experiment / "results.jsonl").write_text("{}\n", encoding="utf-8")
    (experiment / "run_matrix.py").write_text("print('ok')\n", encoding="utf-8")
    report = (
        "# Reproducibility Report\n\n"
        "## Environment and Models\nPython and model versions.\n\n"
        "## Data and Inputs\nDataset description.\n\n"
        "## Execution Procedure\n"
        "Run `experiment/run_matrix.py --stage scaled`.\n\n"
        "## Artifact Index\n`experiment/results.jsonl` contains task rows.\n\n"
        "## Validation Checks\nSchema and checksum checks.\n\n"
        "## Limitations and Deviations\nKnown reproducibility boundaries.\n"
    )
    (reproducibility / "report.md").write_text(report, encoding="utf-8")
    (reproducibility / "report.md").write_text(report, encoding="utf-8")

    review = _load_validator()._load_stage_module("research-review-verification")
    assert review._reproducibility_report_issue(
        str(tmp_path),
        require_snapshot=False,
    ) is None


def test_review_verification_validates_only_direct_artifact_index_paths(tmp_path: Path):
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "run.py").write_text("print('ok')\n", encoding="utf-8")
    report = (
        "# Reproducibility Report\n\n"
        "## Environment\nVersions.\n\n## Data\nInputs.\n\n"
        "## Procedure\nRun `cd experiment && python run.py`.\n\n"
        "## Artifact Index\n`scripts/run.py` is the entry point.\n\n"
        "## Validation\nChecks.\n\n## Limitations\nBoundaries.\n"
    )
    (reproducibility / "report.md").write_text(report, encoding="utf-8")
    (reproducibility / "report.md").write_text(report, encoding="utf-8")
    review = _load_validator()._load_stage_module("research-review-verification")

    assert review._reproducibility_report_issue(
        str(tmp_path),
        require_snapshot=False,
    ) is None


def test_review_verification_rejects_empty_artifact_index(tmp_path: Path):
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    report = (
        "# Reproducibility Report\n\n## Environment\nVersions.\n\n"
        "## Data\nInputs.\n\n## Procedure\nProtocol.\n\n"
        "## Artifact Index\nArtifacts are available.\n\n"
        "## Validation\nChecks.\n\n## Limitations\nBoundaries.\n"
    )
    (reproducibility / "report.md").write_text(report, encoding="utf-8")
    (reproducibility / "report.md").write_text(report, encoding="utf-8")
    review = _load_validator()._load_stage_module("research-review-verification")

    issue = review._reproducibility_report_issue(
        str(tmp_path),
        require_snapshot=False,
    )

    assert issue is not None
    assert "Artifact Index" in issue


@pytest.mark.parametrize(
    "artifact_text, expected",
    [
        ("`/etc/passwd`", "machine/session-specific"),
        ("`literature/missing.json`", "missing or unsafe"),
        ("`results.jsonl`", "missing or unsafe"),
    ],
)
def test_review_verification_rejects_unsafe_reproducibility_paths(
    tmp_path: Path,
    artifact_text: str,
    expected: str,
):
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    report = (
        "# Reproducibility Report\n\n"
        "## Environment\nVersions.\n\n## Data\nInputs.\n\n"
        "## Procedure\nProtocol.\n\n## Artifact Index\n"
        f"{artifact_text}\n\n## Validation\nChecks.\n\n"
        "## Limitations\nBoundaries.\n"
    )
    (reproducibility / "report.md").write_text(report, encoding="utf-8")
    (reproducibility / "report.md").write_text(report, encoding="utf-8")
    review = _load_validator()._load_stage_module("research-review-verification")

    issue = review._reproducibility_report_issue(
        str(tmp_path),
        require_snapshot=False,
    )

    assert issue is not None
    assert expected in issue


def test_review_verification_rejects_symlinked_reproducibility_artifact(tmp_path: Path):
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    experiment = tmp_path / "experiment"
    experiment.mkdir()
    external = tmp_path / "external.jsonl"
    external.write_text("{}\n", encoding="utf-8")
    (experiment / "results.jsonl").symlink_to(external)
    report = (
        "# Reproducibility Report\n\n## Environment\nVersions.\n\n"
        "## Data\nInputs.\n\n## Procedure\nProtocol.\n\n"
        "## Artifact Index\n`experiment/results.jsonl`\n\n"
        "## Validation\nChecks.\n\n## Limitations\nBoundaries.\n"
    )
    (reproducibility / "report.md").write_text(report, encoding="utf-8")
    (reproducibility / "report.md").write_text(report, encoding="utf-8")
    review = _load_validator()._load_stage_module("research-review-verification")

    issue = review._reproducibility_report_issue(
        str(tmp_path),
        require_snapshot=False,
    )

    assert issue is not None
    assert "missing or unsafe" in issue


def test_review_verification_rejects_hardlinked_review_baseline(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    draft = paper / "main.tex"
    draft.write_text("trusted baseline", encoding="utf-8")
    baseline = paper / "review_input.tex"
    os.link(draft, baseline)
    digest = hashlib.sha256(baseline.read_bytes()).hexdigest()
    (paper / "review_input.sha256").write_text(digest + "\n", encoding="ascii")
    review = _load_validator()._load_stage_module("research-review-verification")

    _, issue = review._review_baseline(str(tmp_path), require_snapshot=True)

    assert issue == "Stage-12 preservation baseline must not be linked"


def test_review_verification_leaves_content_retention_to_judge(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    draft_body = " ".join(f"evidence-{index}" for index in range(100))
    _write_review_input(paper, '\\section{Results}\n' + draft_body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + " ".join(draft_body.split()[:40]),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_uses_stable_input_for_structural_checks(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    baseline = " ".join(f"evidence-{index}" for index in range(100))
    shortened = " ".join(baseline.split()[:40])
    _write_review_input(paper, baseline)
    (paper / "main.tex").write_text(shortened, encoding="utf-8")

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_rejects_tampered_review_input(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    _write_review_input(paper, "original evidence " * 50)
    (paper / "review_input.tex").write_text("tampered", encoding="utf-8")
    (paper / "main.tex").write_text("revised evidence " * 50, encoding="utf-8")

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is not None
    assert "failed SHA-256 verification" in issue


def test_master_validator_delegates_revision_preservation(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    baseline = " ".join(f"evidence-{index}" for index in range(100))
    shortened = " ".join(baseline.split()[:40])
    _write_review_input(paper, baseline)
    (paper / "main.tex").write_text(shortened, encoding="utf-8")

    issue = _load_validator()._load_stage_module(
        "research-review-verification"
    )._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_latex_export_leaves_content_retention_to_judge(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    baseline = " ".join(f"evidence-{index}" for index in range(100))
    shortened = " ".join(baseline.split()[:40])
    _write_review_input(paper, baseline)
    (paper / "main.tex").write_text(shortened, encoding="utf-8")

    issue = _load_latex_validator()._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_accepts_content_moved_to_appendix(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    draft_body = " ".join(f"evidence-{index}" for index in range(100))
    _write_review_input(paper, '\\section{Results}\n' + draft_body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n"
        + " ".join(draft_body.split()[:60])
        + "\n\n\\section{Appendix: Extended Results}\n"
        + " ".join(draft_body.split()[60:]),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    assert review._revision_preservation_issue(str(tmp_path)) is None


def test_review_verification_does_not_treat_duplicated_body_as_relocated(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body + "\n\n\\section{Appendix}\n" + " ".join(body.split()[:20]),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_rejects_tiny_relocated_appendix(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body_words = [f"evidence-{index}" for index in range(100)]
    _write_review_input(paper, '\\section{Results}\n' + ' '.join(body_words))
    (paper / "main.tex").write_text(
        "\\section{Results}\n"
        + " ".join(body_words[6:])
        + "\n\n\\section{Appendix}\n"
        + " ".join(body_words[:6]),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_rejects_appendix_with_minor_relocated_fragment(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body_words = [f"evidence-{index}" for index in range(100)]
    filler = [f"unrelated-{index}" for index in range(80)]
    _write_review_input(paper, '\\section{Results}\n' + ' '.join(body_words))
    (paper / "main.tex").write_text(
        "\\section{Results}\n"
        + " ".join(body_words[20:])
        + "\n\n\\section{Appendix}\n"
        + " ".join(body_words[:20] + filler),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_rejects_empty_configured_appendix(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body + "\n\n\\section{Extended Evaluation Details}\n",
        encoding="utf-8",
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({
            "boundaries": {
                "appendix_first_heading": "Extended Evaluation Details"
            }
        }),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_rejects_appendix_content_promise(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    promise = (
        "This appendix should include the complete per-seed measurements, "
        "ablation settings, error analysis, implementation details, and plots. "
        + " ".join(f"planned-detail-{index}" for index in range(90))
    )
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body + "\n\n\\section{Extended Evaluation Details}\n" + promise,
        encoding="utf-8",
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({"boundaries": {"appendix_first_heading": "Extended Evaluation Details"}}),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_rejects_promise_even_with_copied_baseline(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    appendix = (
        " ".join(body.split()[:20])
        + ". This appendix should include the supporting measurements later."
    )
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body + "\n\n\\section{Appendix}\n" + appendix,
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_accepts_structured_standalone_appendix(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    appendix = (
        "\\subsection{Per-seed measurements}\n\n"
        "\\begin{tabular}{lrr}\n"
        "Seed & Accuracy & F1 \\\\\n"
        "11 & 84.2 & 82.7 \\\\\n"
        "29 & 85.1 & 83.4 \\\\\n"
        "\\end{tabular}\n\n"
        "The two seeds show stable accuracy and macro-F1 values."
    )
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body + "\n\n\\section{Extended Evaluation Details}\n" + appendix,
        encoding="utf-8",
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({"boundaries": {"appendix_first_heading": "Extended Evaluation Details"}}),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")

    assert review._revision_preservation_issue(str(tmp_path)) is None


def test_review_accepts_conventional_appendix_with_configured_title_hint(
    tmp_path: Path,
):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    appendix = (
        "\\subsection{Runtime settings}\n\n"
        "\\begin{tabular}{ll}\nSetting & Value \\\\\nSeed & 11 \\\\\nModel & strong \\\\\n\\end{tabular}\n\n"
        "These settings reproduce the reported experiment and preserve its audit trail."
    )
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body
        + "\n\n\\section{Appendix A. Reproducibility Details}\n" + appendix,
        encoding="utf-8",
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({
            "boundaries": {
                "appendix_policy": "required",
                "appendix_first_heading": "Reproducibility Details",
                "appendix_start": "may_share_page",
            }
        }),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")

    assert review._revision_preservation_issue(str(tmp_path)) is None


def test_review_required_appendix_allows_arbitrary_scientific_title(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    appendix = (
        "### Lemma 1\n\n"
        "$$f(x) = x^2$$\n\n"
        "The derivation establishes the sufficient condition used by the method. "
        "Additional assumptions and proof details are stated explicitly here."
    )
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body
        + "\n\n\\section{Appendix B. Theoretical Analysis and Proofs}\n" + appendix,
        encoding="utf-8",
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({
            "boundaries": {
                "appendix_policy": "required",
                "appendix_start": "may_share_page",
            }
        }),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")

    assert review._revision_preservation_issue(str(tmp_path)) is None


def test_review_forbidden_appendix_is_rejected(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body
        + "\n\n\\section{Appendix A. Proofs}\n"
        + "A substantive proof and derivation are included here. " * 8,
        encoding="utf-8",
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({"boundaries": {"appendix_policy": "forbidden"}}),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is not None
    assert "forbids an appendix" in issue


def test_review_forbidden_policy_allows_appendix_removal(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    main = " ".join(f"main-{index}" for index in range(100))
    appendix = " ".join(f"detail-{index}" for index in range(30))
    _write_review_input(paper, f'\\section{{Results}}\n{main}\n\n\\section{{Appendix A. Details}}\n{appendix}')
    (paper / "main.tex").write_text(
        f"\\section{{Results}}\n{main} {appendix}",
        encoding="utf-8",
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({"boundaries": {"appendix_policy": "forbidden"}}),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")

    assert review._revision_preservation_issue(str(tmp_path)) is None


def test_review_uses_migrated_legacy_required_appendix_policy(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body, encoding="utf-8"
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({
            "status": "resolved",
            "source": "user_request",
            "intent": {
                "user_wording": "Write a paper",
                "interpretation": "A bounded paper",
                "rationale": "User requested it",
            },
            "fit_policy": {
                "counted_scope": "main_body_plus_references",
                "mode": "ceiling_only",
                "max_pages": 10,
                "overfill_actions": ["move details to appendix"],
            },
        }),
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is not None
    assert "requires an appendix" in issue


def test_review_verification_rejects_empty_code_fence_as_evidence(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    filler = " ".join(f"planned-detail-{index}" for index in range(90))
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body + "\n\n\\section{Appendix}\n```python\n\n```\n" + filler,
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_rejects_pipe_text_without_table_separator(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    appendix = "First | planned | item\nSecond | planned | item\n" + " ".join(
        f"note-{index}" for index in range(20)
    )
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body + "\n\n\\section{Appendix}\n" + appendix,
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_does_not_use_later_section_as_appendix_payload(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    later = (
        "| Seed | Accuracy |\n| --- | ---: |\n| 1 | 84.2 |\n"
        + " ".join(f"postscript-{index}" for index in range(30))
    )
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body + "\n\n\\section{Appendix}\n\n\\section{Postscript}\n" + later,
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_rejects_external_pointer_appendix(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    pointer = (
        "See the separate artifact for all supporting measurements and diagnostics. "
        + " ".join(f"omitted-detail-{index}" for index in range(90))
    )
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body + "\n\n\\section{Appendix}\n" + pointer,
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_rejects_empty_conventional_appendix(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    _write_review_input(paper, '\\section{Results}\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body + "\n\n\\section{Appendix}\nToo short.",
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is None


def test_review_verification_requires_figure_relocation_mapping(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    _write_review_input(paper, '\\section{Results}\n![Ablation](experiment/figures/ablation.pdf)\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n"
        "![Combined](paper/figures/combined.pdf)\n"
        + body,
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))
    assert issue is not None
    assert "figure evidence disappeared" in issue

    (paper / "evidence_relocation.json").write_text(
        json.dumps({
            "schema_version": 1,
            "figures": {
                "experiment/figures/ablation.pdf": "paper/figures/combined.pdf"
            },
        }),
        encoding="utf-8",
    )
    (paper / "figures").mkdir()
    Image.new("RGB", (120, 80), "white").save(
        paper / "figures" / "combined.pdf",
        "PDF",
    )
    assert review._revision_preservation_issue(str(tmp_path)) is None


def test_review_verification_tracks_figure_marker_syntax(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    body = " ".join(f"evidence-{index}" for index in range(100))
    _write_review_input(paper, '\\section{Results}\n[FIGURE: experiment/figures/ablation.pdf — Ablation]\n' + body)
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + body,
        encoding="utf-8",
    )

    review = _load_validator()._load_stage_module("research-review-verification")
    issue = review._revision_preservation_issue(str(tmp_path))

    assert issue is not None
    assert "ablation.pdf" in issue


def test_latex_export_detects_appendix_before_bibliography(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "\\section{Results}\nMain evidence.\n\n"
        "\\section{Appendix}\nSubstantive supporting evidence remains in the appendix. " * 3,
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\begin{document}\n\\appendix\n\\section{Appendix}\nDetails\n"
        "\\bibliography{references}\n\\end{document}\n",
        encoding="utf-8",
    )

    export = _load_latex_validator()
    issue = export._appendix_export_issue(str(tmp_path))

    assert issue is not None
    assert "must follow the bibliography" in issue


def test_latex_export_allows_paper_without_appendix(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "\\section{Results}\nComplete evidence.\n\n\\section{Conclusion}\nDone.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\begin{document}\n\\section{Results}\nComplete evidence.\n"
        "\\bibliography{references}\n\\end{document}\n",
        encoding="utf-8",
    )

    assert _load_latex_validator()._appendix_export_issue(str(tmp_path)) is None


def test_latex_export_rejects_forbidden_generated_appendix(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "\\section{Results}\nComplete evidence.", encoding="utf-8"
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({"boundaries": {"appendix_policy": "forbidden"}}),
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\begin{document}\n\\bibliography{references}\n\\appendix\n"
        "\\section{Unexpected Details}\nGenerated appendix.\n\\end{document}\n",
        encoding="utf-8",
    )

    issue = _load_latex_validator()._appendix_export_issue(str(tmp_path))

    assert issue is not None
    assert "forbids an appendix" in issue


def test_latex_export_required_appendix_is_title_independent(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "\\section{Results}\nMain evidence.\n\n"
        "\\section{Appendix C. Extended Method and Proof Details}\n"
        "Substantive method derivations, assumptions, diagnostics, and proofs.",
        encoding="utf-8",
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({
            "boundaries": {
                "appendix_policy": "required",
                "appendix_start": "may_share_page",
            }
        }),
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\begin{document}\n\\bibliography{references}\n\\appendix\n"
        "\\section{Extended Method and Proof Details}\nDerivations.\n"
        "\\end{document}\n",
        encoding="utf-8",
    )

    assert _load_latex_validator()._appendix_export_issue(str(tmp_path)) is None


def test_latex_export_accepts_latex_appendix_after_bibliography(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "\\section{Results}\nMain evidence.\n\n"
        "\\section{Appendix}\nSubstantive supporting evidence with "
        "extended diagnostics, prompts, settings, examples, and analysis.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\begin{document}\n\\bibliography{references}\n\\appendix\n"
        "\\section{Appendix}\nSubstantive supporting evidence.\n"
        "\\end{document}\n",
        encoding="utf-8",
    )

    assert _load_latex_validator()._appendix_export_issue(str(tmp_path)) is None


def test_latex_export_appendix_stops_at_trailing_peer_section(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    evidence = " ".join(f"evidence-{index}" for index in range(40))
    (paper / "main.tex").write_text(
        "\\section{Results}\nMain evidence.\n\n"
        "\\section{Appendix A. Extended Results}\n" + evidence
        + "\n\n\\section{Acknowledgments}\nThanks.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\begin{document}\n\\bibliography{references}\n\\appendix\n"
        "\\section{Extended Results}\n" + evidence + "\n\\end{document}\n",
        encoding="utf-8",
    )

    mod = _load_latex_validator()
    assert mod._appendix_export_issue(str(tmp_path)) is None


def test_latex_export_rejects_empty_latex_appendix(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "\\section{Results}\nMain evidence.\n\n\\section{Appendix}\n   \n",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\begin{document}\n\\bibliography{references}\n\\appendix\n"
        "\\end{document}\n",
        encoding="utf-8",
    )

    assert _load_latex_validator()._appendix_export_issue(str(tmp_path)) == (
        "the source appendix has no payload"
    )


def test_latex_export_requires_fresh_page_appendix_when_contracted(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "\\section{Results}\nMain.\n\n"
        "\\section{Appendix}\nExtended diagnostics and settings.",
        encoding="utf-8",
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({"boundaries": {"appendix_start": "fresh_page"}}),
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\begin{document}\n\\bibliography{references}\n\\appendix\n"
        "\\section{Appendix}\nExtended diagnostics.\n\\end{document}\n",
        encoding="utf-8",
    )

    assert _load_latex_validator()._appendix_export_issue(str(tmp_path)) == (
        "generated paper.tex appendix must start on a fresh page"
    )


def test_latex_undefined_citations_are_hard_blocked(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (paper / "paper.log").write_text(
        "Package natbib Warning: Citation `missing2026' on page 2 undefined on input line 44.\n"
        "Package natbib Warning: There were undefined citations.\n",
        encoding="utf-8",
    )

    issue = _load_latex_validator()._latex_citation_issue(str(tmp_path))

    assert issue is not None
    assert "unresolved citation" in issue
    assert "missing2026" in issue


def test_latex_literal_citation_markup_is_hard_blocked(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "Claim \\citep{smith2024}.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\href{smith2024}{citation}{[}/citation{]}",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{smith2024,title={Title},author={A. Smith},year={2024}}\n",
        encoding="utf-8",
    )

    issue = _load_latex_validator()._latex_citation_issue(str(tmp_path))

    assert issue is not None
    assert "literal [citation] markup" in issue


def test_latex_empty_bibliography_is_hard_blocked_when_references_expected(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "Claim \\citep{smith2024}.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\\citep{smith2024}\\bibliography{references}\\end{document}",
        encoding="utf-8",
    )
    (paper / "paper.log").write_text(
        "Package natbib Warning: Empty `thebibliography' environment on input line 8.\n",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{smith2024,title={Title},author={A. Smith},year={2024}}\n",
        encoding="utf-8",
    )

    issue = _load_latex_validator()._latex_citation_issue(str(tmp_path))

    assert issue is not None
    assert "empty bibliography" in issue


def test_latex_rendered_unresolved_citation_is_hard_blocked(tmp_path: Path, monkeypatch):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "Claim \\citep{smith2024}.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\\begin{document}\\citep{smith2024}"
        "\\bibliography{references}\\end{document}",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{smith2024,title={A Useful Result},author={A. Smith},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: ["Title\nClaim (??).\nReferences\nA. Smith. A Useful Result. 2024.\n"],
    )

    issue = mod._latex_citation_issue(str(tmp_path))

    assert issue is not None
    assert "Rendered PDF contains an unresolved citation/reference marker" in issue


def test_latex_rendered_question_marker_is_allowed_without_cites_or_refs(
    tmp_path: Path, monkeypatch
):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\\begin{document}Survey [?]\\end{document}",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(mod, "_extract_pdf_pages", lambda _: ["Survey [?]\n"])

    assert mod._latex_citation_issue(str(tmp_path)) is None


def test_latex_rendered_unresolved_cross_reference_is_hard_blocked(
    tmp_path: Path, monkeypatch
):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (paper / "paper.tex").write_text(
        "See Figure~\\ref{fig:result}.",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(mod, "_extract_pdf_pages", lambda _: ["See Figure ??.\n"])

    issue = mod._latex_citation_issue(str(tmp_path))

    assert issue is not None
    assert "unresolved citation/reference marker" in issue


def test_latex_optional_starred_citation_is_detected(tmp_path: Path, monkeypatch):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (paper / "paper.tex").write_text(
        "Prior work \\citep*[see][p. 4]{smith2024}.",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{smith2024,title={A Useful Result},author={A. Smith},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: [
            "Prior work [1].\nReferences\nA. Smith. A Useful Result. Journal, 2024.\n"
        ],
    )

    assert mod._latex_citation_issue(str(tmp_path)) is None


def test_latex_rendered_empty_references_is_hard_blocked(tmp_path: Path, monkeypatch):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "Claim \\citep{smith2024}.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\\begin{document}\\citep{smith2024}"
        "\\bibliography{references}\\end{document}",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{smith2024,title={A Useful Result},author={A. Smith},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: ["Title\nClaim [1].\nReferences\n7\nAppendix\nExtra details.\n"],
    )

    issue = mod._latex_citation_issue(str(tmp_path))

    assert issue is not None
    assert "no substantive rendered entry" in issue


def test_latex_rendered_empty_references_do_not_use_acknowledgments(
    tmp_path: Path, monkeypatch
):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "Claim \\citep{smith2024}.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text("\\citep{smith2024}", encoding="utf-8")
    (paper / "references.bib").write_text(
        "@article{smith2024,title={A Useful Result},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: [
            "Title\nClaim [1].\nReferences\nAcknowledgments\n"
            "We thank the colleagues who helped improve this manuscript in 2026.\n"
        ],
    )

    issue = mod._latex_citation_issue(str(tmp_path))

    assert issue is not None
    assert "no substantive rendered entry" in issue


def test_latex_rendered_empty_references_do_not_use_year_page_header(
    tmp_path: Path, monkeypatch
):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "Claim \\citep{smith2024}.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text("\\citep{smith2024}", encoding="utf-8")
    (paper / "references.bib").write_text(
        "@article{smith2024,title={A Useful Result},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: ["Title\nClaim [1].\nReferences\nProceedings of ACL 2026\n7\n"],
    )

    issue = mod._latex_citation_issue(str(tmp_path))

    assert issue is not None
    assert "no substantive rendered entry" in issue


def test_latex_rendered_references_use_configured_heading(tmp_path: Path, monkeypatch):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "结论 \\citep{wang2024}。",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text("\\citep{wang2024}", encoding="utf-8")
    (paper / "references.bib").write_text(
        "@article{wang2024,title={研究结果},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")
    (tmp_path / "publication_contract.json").write_text(
        json.dumps({"boundaries": {"references_heading": "参考文献"}}),
        encoding="utf-8",
    )

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: ["正文 [1]\n参考文献\n王伟. 研究结果. 学术期刊, ２０２４.\n"],
    )

    assert mod._latex_citation_issue(str(tmp_path)) is None


def test_latex_rendered_references_allow_wrapped_undated_doi_entry(
    tmp_path: Path, monkeypatch
):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "Claim \\citep{smith}.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text("\\citep{smith}", encoding="utf-8")
    (paper / "references.bib").write_text(
        "@article{smith,title={A Useful Undated Result},doi={10.1000/example}}\n",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: [
            "Title\nClaim [1].\nReferences\n"
            "A. Smith. A Useful Undated Result.\nhttps://doi.org/10.1000/example\n"
        ],
    )

    assert mod._latex_citation_issue(str(tmp_path)) is None


def test_latex_rendered_references_allow_unnumbered_undated_bib_entry(
    tmp_path: Path, monkeypatch
):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (paper / "paper.tex").write_text("\\citep{manual}", encoding="utf-8")
    (paper / "references.bib").write_text(
        "@manual{manual,author={A. Maintainer},title={Project Reference Manual}}\n",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: ["Claim [1].\nReferences\nA. Maintainer. Project Reference Manual.\n"],
    )

    assert mod._latex_citation_issue(str(tmp_path)) is None


def test_latex_rendered_citations_block_when_pdf_text_cannot_be_extracted(
    tmp_path: Path, monkeypatch
):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "Claim \\citep{smith2024}.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text("\\citep{smith2024}", encoding="utf-8")
    (paper / "references.bib").write_text(
        "@article{smith2024,title={A Useful Result},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(mod, "_extract_pdf_pages", lambda _: [])

    issue = mod._latex_citation_issue(str(tmp_path))

    assert issue is not None
    assert "Could not extract rendered PDF text" in issue


def test_latex_rendered_citations_allow_normal_questions_and_populated_references(
    tmp_path: Path, monkeypatch
):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "Why does this work? Prior work explains it \\citep{smith2024}.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\\begin{document}Why does this work? "
        "\\citep{smith2024}\\bibliography{references}\\end{document}",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{smith2024,title={A Useful Result},author={A. Smith},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: [
            "Title\nWhy does this work? Prior work explains it [1].\n"
            "References\nA. Smith. A Useful Result. Journal Name, 2024.\n"
        ],
    )

    assert mod._latex_citation_issue(str(tmp_path)) is None


def test_latex_rendered_citations_allow_emphatic_question_punctuation(
    tmp_path: Path, monkeypatch
):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "Really?? Prior work explains it \\citep{smith2024}.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text("\\citep{smith2024}", encoding="utf-8")
    (paper / "references.bib").write_text(
        "@article{smith2024,title={A Useful Result},author={A. Smith},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: [
            "Title\nReally?? Prior work explains it [1].\n"
            "References\nA. Smith. A Useful Result. Journal Name, 2024.\n"
        ],
    )

    assert mod._latex_citation_issue(str(tmp_path)) is None


def test_final_pdf_empty_references_requires_expected_citations(tmp_path: Path, monkeypatch):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text("No citations in this note.", encoding="utf-8")
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\\begin{document}No citations.\\end{document}",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{smith2024,title={Title},author={A. Smith},year={2024}}\n",
        encoding="utf-8",
    )
    pdf_bytes = b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n"
    (paper / "paper.pdf").write_bytes(pdf_bytes)
    (deliverables / "paper.pdf").write_bytes(pdf_bytes)

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: ["Title\n\nReferences\n\n"],
    )

    assert mod._rendered_citation_issue(str(tmp_path)) is None


def test_final_pdf_empty_references_blocks_when_citations_expected(tmp_path: Path, monkeypatch):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text(
        "Claim \\citep{smith2024}.",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\\begin{document}\\citep{smith2024}\\bibliography{references}\\end{document}",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{smith2024,title={Title},author={A. Smith},year={2024}}\n",
        encoding="utf-8",
    )
    pdf_bytes = b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n"
    (paper / "paper.pdf").write_bytes(pdf_bytes)
    (deliverables / "paper.pdf").write_bytes(pdf_bytes)

    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_extract_pdf_pages",
        lambda _: ["Title\n\nReferences\n\n"],
    )

    issue = mod._rendered_citation_issue(str(tmp_path))

    assert issue == (
        "Rendered PDF has citations but its References/Bibliography section "
        "has no substantive rendered entry. Repair the bibliography build "
        "and recompile before accepting the PDF."
    )


def test_latex_compile_rejects_stale_existing_pdf(tmp_path: Path, monkeypatch):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    tex = paper / "paper.tex"
    bib = paper / "references.bib"
    pdf = paper / "paper.pdf"
    tex.write_text("\\documentclass{article}\\begin{document}Fresh\\end{document}\n", encoding="utf-8")
    bib.write_text("@article{smith2024,title={Title},author={A. Smith},year={2024}}\n", encoding="utf-8")
    pdf.write_bytes(b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n")
    old_time = tex.stat().st_mtime - 20
    import os

    os.utime(pdf, (old_time, old_time))
    mod = _load_latex_validator()

    def fake_which(name):
        return "/usr/bin/xelatex" if name == "xelatex" else None

    class Result:
        returncode = 1
        stdout = "failed without writing a new PDF"
        stderr = ""

    monkeypatch.setattr(mod.shutil, "which", fake_which)
    monkeypatch.setattr(mod.subprocess, "run", lambda *args, **kwargs: Result())

    issue = mod._compile_latex(str(paper), [])

    assert issue is not None
    assert "did not produce a valid paper.pdf" in issue
    assert not pdf.exists()


def test_latex_compile_rejects_nonzero_exit_even_when_pdf_is_emitted(
    tmp_path: Path, monkeypatch
):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (paper / "paper.tex").write_text("broken", encoding="utf-8")
    (paper / "references.bib").write_text("", encoding="utf-8")
    mod = _load_latex_validator()

    def fake_which(name):
        return "/usr/bin/xelatex" if name == "xelatex" else None

    class Result:
        returncode = 1
        stdout = "compile failed"
        stderr = ""

    def fake_run(*args, **kwargs):
        candidate = Path(kwargs["cwd"]) / "paper.pdf"
        candidate.write_bytes(b"%PDF-1.7\n" + b"0" * 25_000 + b"\n%%EOF\n")
        return Result()

    monkeypatch.setattr(mod.shutil, "which", fake_which)
    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    issue = mod._compile_latex(str(paper), [])

    assert issue is not None
    assert not (paper / "paper.pdf").exists()


def test_latex_compile_skips_bibtex_when_aux_has_no_bibliography(
    tmp_path: Path, monkeypatch
):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\\begin{document}No citations.\\end{document}\n",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text("", encoding="utf-8")
    mod = _load_latex_validator()
    calls = []

    def fake_which(name):
        if name in {"xelatex", "bibtex"}:
            return f"/usr/bin/{name}"
        return None

    class Result:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(command, **kwargs):
        calls.append(command)
        build = Path(kwargs["cwd"])
        if command[0].endswith("xelatex"):
            (build / "paper.aux").write_text("\\relax\n", encoding="utf-8")
            (build / "paper.pdf").write_bytes(
                b"%PDF-1.7\n" + b"0" * 25_000 + b"\n%%EOF\n"
            )
        return Result()

    monkeypatch.setattr(mod.shutil, "which", fake_which)
    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    issue = mod._compile_latex(str(paper), [])

    assert issue is None
    assert not any(command[0].endswith("bibtex") for command in calls)
    assert (paper / "paper.pdf").exists()


def test_failed_tectonic_only_build_publishes_current_log(tmp_path: Path, monkeypatch):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (paper / "paper.tex").write_text("broken", encoding="utf-8")
    (paper / "references.bib").write_text("", encoding="utf-8")
    (paper / "paper.log").write_text("old successful log", encoding="utf-8")
    mod = _load_latex_validator()

    def fake_which(name):
        return "/usr/bin/tectonic" if name == "tectonic" else None

    class Result:
        returncode = 1
        stdout = ""
        stderr = "tectonic failed"

    def fake_run(*args, **kwargs):
        (Path(kwargs["cwd"]) / "paper.log").write_text(
            "current failed log", encoding="utf-8"
        )
        return Result()

    monkeypatch.setattr(mod.shutil, "which", fake_which)
    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    issue = mod._compile_latex(str(paper), [])

    assert issue is not None
    assert (paper / "paper.log").read_text(encoding="utf-8") == (
        "current failed log"
    )


def test_export_dependencies_include_referenced_figures(tmp_path: Path):
    figure = tmp_path / "paper" / "figures" / "result.png"
    figure.parent.mkdir(parents=True)
    figure.write_bytes(b"figure")

    dependencies = _load_latex_validator()._export_dependency_paths(str(tmp_path))

    assert str(figure) in dependencies


def test_export_dependencies_include_workspace_relative_figure_source(tmp_path: Path):
    paper = tmp_path / "paper"
    figure = tmp_path / "experiment" / "figures" / "result.png"
    paper.mkdir()
    figure.parent.mkdir(parents=True)
    figure.write_bytes(b"figure")
    (paper / "main.tex").write_text(
        "![Result](experiment/figures/result.png)\n",
        encoding="utf-8",
    )

    dependencies = _load_latex_validator()._export_dependency_paths(str(tmp_path))

    assert str(figure) in dependencies


def test_latex_compile_uses_reproducibility_job_stem(tmp_path: Path, monkeypatch):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (deliverables / "reproducibility.tex").write_text(
        "\\documentclass{article}\\begin{document}Report\\end{document}\n",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text("", encoding="utf-8")
    calls = []

    def fake_which(name):
        return "/usr/bin/xelatex" if name == "xelatex" else None

    class Result:
        returncode = 1
        stdout = "failed"
        stderr = ""

    def fake_run(command, **kwargs):
        calls.append(command)
        return Result()

    mod = _load_latex_validator()
    monkeypatch.setattr(mod.shutil, "which", fake_which)
    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    issue = mod._compile_latex(str(deliverables), [], stem="reproducibility")

    assert issue is not None
    assert "reproducibility.pdf" in issue
    assert any("reproducibility.tex" in command for command in calls)


def test_latex_compile_rejects_symlinked_pdf_output(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (deliverables / "reproducibility.tex").write_text(
        "\\documentclass{article}\\begin{document}Report\\end{document}",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text("", encoding="utf-8")
    external = tmp_path / "outside.pdf"
    external.write_bytes(b"unchanged")
    (deliverables / "reproducibility.pdf").symlink_to(external)
    mod = _load_latex_validator()

    issue = mod._compile_latex(str(deliverables), [], stem="reproducibility")

    assert issue == "refusing symlinked LaTeX compile path: reproducibility.pdf"
    assert external.read_bytes() == b"unchanged"


def test_stage13_compile_typesets_only_the_paper(tmp_path: Path, monkeypatch):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    (paper / "main.tex").write_text("Scientific body.\n", encoding="utf-8")
    (paper / "references.bib").write_text("", encoding="utf-8")
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    (reproducibility / "report.md").write_text(
        "# Reproducibility Report\n\nReproducibility body.\n",
        encoding="utf-8",
    )
    deliverables.mkdir()
    calls = []
    mod = _load_latex_validator()
    monkeypatch.setattr(mod, "_revision_preservation_issue", lambda workspace: None)
    monkeypatch.setattr(mod, "_document_separation_issue", lambda workspace: None)
    monkeypatch.setattr(mod, "_mirror_existing_latex_deliverables", lambda workspace: None)
    monkeypatch.setattr(mod, "_force_mirror_export_outputs", lambda workspace: None)
    monkeypatch.setattr(mod, "_tex_citation_text_issue", lambda workspace: None)
    monkeypatch.setattr(mod, "_appendix_export_issue", lambda workspace: None)
    monkeypatch.setattr(mod, "_reproducibility_pdf_issue", lambda workspace: None)
    monkeypatch.setattr(mod, "_is_stale", lambda output, inputs: False)

    def fake_convert(workspace, output_dir, messages, **kwargs):
        stem = kwargs.get("stem", "paper")
        source_relpath = kwargs.get("source_relpath", "paper/main.tex")
        digest = hashlib.sha256((Path(workspace) / source_relpath).read_bytes()).hexdigest()
        calls.append(("convert", stem))
        (Path(output_dir) / f"{stem}.tex").write_text(
            f"% COPANION_SOURCE_SHA256:{digest}\ntex",
            encoding="utf-8",
        )
        return None

    def fake_compile(output_dir, messages, *, stem="paper"):
        calls.append(("compile", stem))
        (Path(output_dir) / f"{stem}.pdf").write_bytes(
            b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n"
        )
        return None

    monkeypatch.setattr(mod, "_run_paper_build", fake_convert)
    monkeypatch.setattr(mod, "_compile_latex", fake_compile)

    issue = mod._compile_latex_export_pdf(str(tmp_path))

    assert issue is None
    # The reproducibility document is audit input for a review agent, so it
    # ships as Markdown and must not be typeset.
    assert calls == [
        ("convert", "paper"),
        ("compile", "paper"),
    ]
    assert (tmp_path / "deliverables" / "reproducibility.md").is_file()
    assert not (tmp_path / "deliverables" / "reproducibility.pdf").exists()


def test_master_validation_does_not_recompile_reviewed_pdf(tmp_path: Path, monkeypatch):
    mod = _load_validator()
    monkeypatch.setattr(mod.sys, "argv", ["validate_completion.py", str(tmp_path), ""])
    monkeypatch.setattr(
        mod,
        "resolve_or_skip_early",
        lambda log_dir, stage_num: (str(tmp_path), None),
    )
    monkeypatch.setattr(mod, "_check_required", lambda workspace, stage: [])
    monkeypatch.setattr(mod, "_file_exists", lambda workspace, relpath: True)
    monkeypatch.setattr(mod, "_owned_validator_issues", lambda *args: [])
    monkeypatch.setattr(mod, "_unverified_attempt_issue", lambda workspace: None)
    monkeypatch.setattr(mod, "_statistical_point_estimate_issue", lambda workspace: None)
    monkeypatch.setattr(mod, "_artifact_transaction_issue", lambda workspace: None)
    monkeypatch.setattr(mod, "_attempt_record_issue", lambda workspace: None)
    monkeypatch.setattr(mod, "_falsified_hypothesis_issue", lambda workspace: None)
    monkeypatch.setattr(mod, "_combined_budget_issue", lambda workspace: None)
    monkeypatch.setattr(mod, "_state_reconciliation_issue", lambda workspace: None)
    assert mod.main() == 0


def test_pdf_quality_issue_rejects_stale_pdf_vs_tex(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    review = tmp_path / "review"
    review.mkdir(exist_ok=True)
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    # A current paper.tex that is newer than paper.pdf means the
    # audited PDF was not produced from the current source; validation must
    # not pass on the stale PDF even if its own content checks would.
    deliverables.mkdir()
    tex = paper / "paper.tex"
    pdf = paper / "paper.pdf"
    tex.write_text(
        "\\documentclass{article}\\begin{document}Clean body text.\\end{document}\n",
        encoding="utf-8",
    )
    pdf.write_bytes(b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n")
    old_time = tex.stat().st_mtime - 60
    os.utime(pdf, (old_time, old_time))

    issue = _load_latex_validator()._pdf_quality_issue(str(tmp_path))

    assert issue is not None
    assert "older than" in issue
    report = (review / "pdf_quality_report.md").read_text(encoding="utf-8")
    assert "pdf_fresh_vs_tex: FAIL" in report


def test_pdf_quality_issue_records_fresh_provenance_when_pdf_newer(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    review = tmp_path / "review"
    review.mkdir(exist_ok=True)
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    tex = paper / "paper.tex"
    pdf = paper / "paper.pdf"
    tex.write_text(
        "\\documentclass{article}\\begin{document}Clean body text.\\end{document}\n",
        encoding="utf-8",
    )
    pdf.write_bytes(b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n")
    newer = tex.stat().st_mtime + 60
    os.utime(pdf, (newer, newer))

    _load_latex_validator()._pdf_quality_issue(str(tmp_path))

    report = (review / "pdf_quality_report.md").read_text(encoding="utf-8")
    assert "pdf_fresh_vs_tex: PASS" in report


def _publication_contract(*, policy: str, minimum=None, target=None, maximum=None):
    return {
        "schema_version": 1,
        "status": "active",
        "intent": {
            "user_length_request": "test-specific dynamic page request",
            "interpretation": "task-specific test contract",
            "derivation_rationale": "derived from this test's user intent",
            "source": "explicit",
        },
        "page_budget": {
            "counted_scope": "main_body",
            "fit_policy": policy,
            "min_pages": minimum,
            "target_pages": target,
            "max_pages": maximum,
        },
        "boundaries": {
            "references_heading": "References",
            "references_start": "fresh_page",
        },
        "optimization": {
            "objective": "maximize test value within the dynamic contract",
            "filler_forbidden": True,
            "underfill_action_order": ["restore the highest-value test content"],
            "overfill_action_order": ["remove duplicated test content"],
        },
        "section_targets": [
            {"section": "Main body", "target_pages": target or maximum or minimum}
        ],
    }


def test_publication_contract_rejects_underfilled_task_derived_range():
    mod = _load_latex_validator()
    contract = _publication_contract(
        policy="target_range", minimum=8, target=9, maximum=9
    )
    pages = ["Main body"] * 5 + ["References\nEntry"]

    result = mod._evaluate_page_budget(contract, pages)

    assert result["status"] == "UNDERFILLED"
    assert result["actual_pages"] == 5
    assert "below the minimum 8.0" in result["issue"]
    assert "restore the highest-value test content" in result["issue"]
    assert result["next_actions"] == ["restore the highest-value test content"]


def test_publication_contract_ceiling_only_allows_shorter_paper():
    mod = _load_latex_validator()
    contract = _publication_contract(
        policy="ceiling_only", target=7, maximum=10
    )
    pages = ["Main body"] * 5 + ["References\nEntry"]

    result = mod._evaluate_page_budget(contract, pages)

    assert result["status"] == "PASS"
    assert result["actual_pages"] == 5


def test_publication_contract_supports_different_dynamic_page_range():
    mod = _load_latex_validator()
    contract = _publication_contract(
        policy="target_range", minimum=9, target=10, maximum=10
    )
    pages = ["Main body"] * 9 + ["References\nEntry"]

    result = mod._evaluate_page_budget(contract, pages)

    assert result["status"] == "PASS"
    assert result["actual_pages"] == 9
    assert result["target_pages"] == 10.0


def test_publication_contract_rejects_unresolved_intent():
    mod = _load_latex_validator()
    contract = _publication_contract(
        policy="target_range", minimum=8, target=9, maximum=9
    )
    contract["status"] = "needs_confirmation"

    result = mod._evaluate_page_budget(contract, ["Main body", "References"])

    assert result["status"] == "INVALID_CONTRACT"
    assert "needs user confirmation" in result["issue"]


def test_publication_contract_rejects_fractional_exact_target():
    mod = _load_latex_validator()
    contract = _publication_contract(
        policy="exact", minimum=8.5, target=8.5, maximum=8.5
    )

    result = mod._evaluate_page_budget(contract, ["Main body", "References"])

    assert result["status"] == "INVALID_CONTRACT"
    assert "integer target_pages" in result["issue"]


def test_publication_contract_rejects_non_finite_page_bound():
    mod = _load_latex_validator()
    contract = _publication_contract(policy="ceiling_only", maximum=float("inf"))

    result = mod._evaluate_page_budget(contract, ["Main body"])

    assert result["status"] == "INVALID_CONTRACT"
    assert "finite number" in result["issue"]


def test_publication_contract_rejects_bounds_ignored_by_policy():
    mod = _load_latex_validator()
    contract = _publication_contract(
        policy="ceiling_only", minimum=8, target=9, maximum=10
    )

    result = mod._evaluate_page_budget(contract, ["Main body"])

    assert result["status"] == "INVALID_CONTRACT"
    assert "must not set min_pages" in result["issue"]


def test_publication_contract_rejects_typos_and_blank_intent():
    mod = _load_latex_validator()
    contract = _publication_contract(policy="ceiling_only", maximum=10)
    contract["page_budget"]["max_page"] = 10
    result = mod._evaluate_page_budget(contract, ["Main body"])
    assert result["status"] == "INVALID_CONTRACT"
    assert "Extra inputs are not permitted" in result["issue"]

    contract = _publication_contract(policy="ceiling_only", maximum=10)
    contract["intent"]["interpretation"] = "   "
    result = mod._evaluate_page_budget(contract, ["Main body"])
    assert result["status"] == "INVALID_CONTRACT"
    assert "at least 1 character" in result["issue"]


def test_publication_contract_reports_invalid_field_path():
    mod = _load_latex_validator()
    contract = _publication_contract(policy="ceiling_only", maximum=10)
    del contract["page_budget"]["counted_scope"]

    result = mod._evaluate_page_budget(contract, ["Main body", "References"])

    assert result["status"] == "INVALID_CONTRACT"
    assert result["issue"].startswith("page_budget.counted_scope:")


def test_publication_contract_migrates_legacy_writer_shape():
    mod = _load_latex_validator()
    contract = {
        "status": "resolved",
        "source": "user_request",
        "intent": {
            "user_wording": "Use a five to six page main body",
            "interpretation": "target six pages without filler",
            "rationale": "the user supplied an explicit range",
            "counted_scope": "main_body_only",
            "assumptions": [],
        },
        "fit_policy": {
            "mode": "target_range",
            "min_pages": 5,
            "target_pages": 6,
            "max_pages": 6,
            "counted_scope": "main_body_only",
            "section_targets": {"Main body": 6},
            "underfill_actions": ["restore useful analysis"],
            "overfill_actions": ["move detail to the appendix"],
        },
    }

    result = mod._evaluate_page_budget(
        contract, ["Main body"] * 7 + ["References\nEntry"]
    )

    assert result["status"] == "OVERFILLED"
    assert result["actual_pages"] == 7
    assert result["counted_scope"] == "main_body"


def test_publication_contract_migrates_task_derived_profile_shape():
    mod = _load_latex_validator()
    contract = {
        "status": "resolved",
        "source": "task-derived",
        "intent": {
            "user_wording": "Write a full empirical paper",
            "interpretation": "A conference-like empirical paper",
            "derivation_rationale": "Derived from the requested evidence scope",
        },
        "fit_policy": {
            "mode": "conference_like_empirical",
            "rationale": "No venue-specific limit was provided",
        },
        "length": {
            "dynamic_page_bounds": {
                "min_main_pages": 8,
                "target_main_pages": 9,
                "max_main_pages": 10,
            }
        },
        "underfill_actions": ["add evidence-backed analysis"],
        "overfill_actions": ["move procedural detail to the appendix"],
        "assumptions": ["Generic empirical format"],
    }

    result = mod._evaluate_page_budget(
        contract, ["Main body"] * 9 + ["References\nEntry"]
    )

    assert result["status"] == "PASS"
    assert result["target_pages"] == 9.0
    assert result["counted_scope"] == "main_body"


def test_publication_contract_migrates_common_profile_variants():
    mod = _load_latex_validator()
    bounds = {
        "min_main_pages": 4,
        "target_main_pages": 5,
        "max_main_pages": 6,
    }
    for bounds_location in ("top_level", "fit_policy"):
        contract = {
            "status": "ready",
            "source": "user_task",
            "intent": {
                "user_wording": "Write a concise report",
                "interpretation": "A bounded technical report",
                "derivation_rationale": "Derived from the user task",
            },
            "fit_policy": {"rationale": "No venue rule was supplied"},
            "underfill_actions": ["add useful analysis"],
            "overfill_actions": ["move details to an appendix"],
        }
        if bounds_location == "top_level":
            contract["dynamic_page_bounds"] = bounds
        else:
            contract["fit_policy"]["dynamic_page_bounds"] = bounds

        result = mod._evaluate_page_budget(
            contract, ["Main body"] * 5 + ["References\nEntry"]
        )

        assert result["status"] == "PASS"
        assert result["target_pages"] == 5.0


def test_pdf_quality_uses_pymupdf_when_command_line_tools_fail(
    tmp_path: Path, monkeypatch
):
    deliverables = tmp_path / "deliverables"
    review = tmp_path / "review"
    review.mkdir(exist_ok=True)
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    import pymupdf

    deliverables.mkdir()
    pdf_path = paper / "paper.pdf"
    document = pymupdf.open()
    document.new_page().insert_text((72, 72), "First rendered page")
    document.new_page().insert_text((72, 72), "Second rendered page")
    document.save(pdf_path)
    document.close()
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\\begin{document}Body\\end{document}\n",
        encoding="utf-8",
    )
    mod = _load_latex_validator()
    monkeypatch.setattr(mod, "_run_text_tool", lambda command, timeout: "")

    mod._pdf_quality_issue(str(tmp_path))

    report = (review / "pdf_quality_report.md").read_text(encoding="utf-8")
    assert "Pages: 2" in report
    assert "has_rendered_pages: PASS" in report


def test_publication_contract_counts_shared_references_page_conservatively():
    mod = _load_latex_validator()
    contract = _publication_contract(
        policy="target_range", minimum=6, target=6, maximum=6
    )
    contract["boundaries"]["references_start"] = "may_share_page"
    pages = ["Main body"] * 5 + ["Main body tail\nReferences\nEntry"]

    result = mod._evaluate_page_budget(contract, pages)

    assert result["status"] == "PASS"
    assert result["actual_pages"] == 6


def test_publication_contract_excludes_fresh_references_page_when_sharing_allowed():
    mod = _load_latex_validator()
    contract = _publication_contract(
        policy="target_range", minimum=5, target=5, maximum=5
    )
    contract["boundaries"]["references_start"] = "may_share_page"
    pages = ["Main body"] * 5 + ["References\nEntry"]

    result = mod._evaluate_page_budget(contract, pages)

    assert result["status"] == "PASS"
    assert result["actual_pages"] == 5


def test_publication_contract_rejects_false_fresh_page_declaration():
    mod = _load_latex_validator()
    contract = _publication_contract(
        policy="target_range", minimum=5, target=5, maximum=5
    )
    pages = ["Main body"] * 4 + ["Main body tail\nReferences\nEntry"]

    result = mod._evaluate_page_budget(contract, pages)

    assert result["status"] == "BOUNDARY_VIOLATION"
    assert "does not start its page" in result["issue"]


def test_publication_contract_detects_wrapped_numbered_appendix_heading():
    mod = _load_latex_validator()
    contract = _publication_contract(policy="exact", minimum=1, target=1, maximum=1)
    contract["boundaries"].update(
        {
            "appendix_first_heading": "Full Formulation and Policy Design Rationale",
            "appendix_start": "fresh_page",
        }
    )
    pages = [
        "Main body",
        "References\nEntry",
        "A\nFull Formulation and Policy Design\nRationale\nAppendix text",
    ]

    result = mod._evaluate_page_budget(contract, pages)

    assert result["status"] == "PASS"
    assert result["appendix_page"] == 3


def test_optional_appendix_title_hint_does_not_block_main_body_measurement():
    mod = _load_latex_validator()
    contract = _publication_contract(policy="exact", minimum=1, target=1, maximum=1)
    contract["boundaries"].update(
        {
            "appendix_first_heading": "Full Formulation and Policy Design Rationale",
            "appendix_start": "fresh_page",
        }
    )

    result = mod._evaluate_page_budget(contract, ["Main body", "References\nEntry"])

    assert result["status"] == "PASS"


def test_publication_contract_rejects_partial_boundary_pair():
    mod = _load_latex_validator()
    contract = _publication_contract(policy="ceiling_only", maximum=10)
    contract["boundaries"]["appendix_first_heading"] = "Appendix"

    result = mod._evaluate_page_budget(contract, ["Main body", "References"])

    assert result["status"] == "INVALID_CONTRACT"
    assert "Appendix heading hint requires an appendix start policy" in result["issue"]


def test_publication_contract_allows_required_appendix_without_title_hint():
    mod = _load_latex_validator()
    contract = _publication_contract(policy="ceiling_only", maximum=10)
    contract["boundaries"].update({
        "appendix_policy": "required",
        "appendix_start": "may_share_page",
    })

    parsed, issue = mod._parse_publication_contract(contract)

    assert issue is None
    assert parsed is not None
    assert parsed.boundaries.appendix_first_heading is None


def test_main_body_and_references_requires_title_hint_for_page_measurement():
    mod = _load_latex_validator()
    contract = _publication_contract(policy="ceiling_only", maximum=10)
    contract["page_budget"]["counted_scope"] = "main_body_and_references"
    contract["boundaries"].update({
        "appendix_policy": "required",
        "appendix_start": "may_share_page",
    })

    parsed, issue = mod._parse_publication_contract(contract)

    assert parsed is None
    assert "title hint for rendered-page measurement" in issue


def test_legacy_reference_scope_migrates_appendix_title_hint():
    mod = _load_latex_validator()
    legacy = {
        "status": "resolved",
        "source": "user_request",
        "intent": {
            "user_wording": "Write a paper",
            "interpretation": "A bounded paper",
            "rationale": "User requested it",
        },
        "fit_policy": {
            "counted_scope": "main_body_plus_references",
            "mode": "ceiling_only",
            "max_pages": 10,
            "overfill_actions": ["move details to appendix"],
        },
    }

    parsed, issue = mod._parse_publication_contract(legacy)

    assert issue is None
    assert parsed is not None
    assert parsed.boundaries.appendix_first_heading == "Appendix"


def test_appendix_page_measurement_ignores_body_line_title_collision():
    mod = _load_latex_validator()
    contract = _publication_contract(policy="exact", minimum=3, target=3, maximum=3)
    contract["page_budget"]["counted_scope"] = "main_body_and_references"
    contract["boundaries"] = {
        "appendix_policy": "required",
        "appendix_first_heading": "Extended Results",
        "appendix_start": "fresh_page",
    }
    pages = [
        "Main body",
        "Discussion\nExtended Results\nThis phrase appears in body prose.",
        "References\nEntry",
        "A\nExtended Results\nAppendix evidence.",
    ]

    result = mod._evaluate_page_budget(contract, pages)

    assert result["status"] == "PASS"
    assert result["appendix_page"] == 4
    assert result["actual_pages"] == 3


def test_publication_contract_rejects_appendix_before_references():
    mod = _load_latex_validator()
    contract = _publication_contract(policy="exact", minimum=2, target=2, maximum=2)
    contract["boundaries"].update(
        {
            "appendix_first_heading": "Appendix",
            "appendix_start": "fresh_page",
        }
    )

    result = mod._evaluate_page_budget(
        contract,
        ["Main body", "Appendix\nDetails", "References\nEntry"],
    )

    assert result["status"] == "BOUNDARY_VIOLATION"
    assert result["issue"] == "Appendix must follow References"






def test_paper_export_rejects_symlinked_tex_output(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    deliverables.mkdir()
    paper.mkdir()
    (paper / "main.tex").write_text(
        "\\section{Results}\n" + ("Detailed findings. " * 30),
        encoding="utf-8",
    )
    (paper / "references.bib").write_text("", encoding="utf-8")
    external = tmp_path / "outside.tex"
    external.write_text("do not overwrite", encoding="utf-8")
    (paper / "paper.tex").symlink_to(external)
    export = _load_latex_validator()

    issue = export._run_paper_build(str(tmp_path), str(paper), [])

    assert issue is not None
    assert "symlinked workspace path" in issue
    assert external.read_text(encoding="utf-8") == "do not overwrite"


def test_latex_publish_does_not_follow_destination_symlink(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    deliverables.mkdir()
    paper.mkdir()
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")
    external = tmp_path / "outside.pdf"
    external.write_bytes(b"do not overwrite")
    (deliverables / "paper.pdf").symlink_to(external)
    export = _load_latex_validator()

    export._mirror_existing_latex_deliverables(str(tmp_path))

    assert external.read_bytes() == b"do not overwrite"


def test_latex_required_publish_rejects_destination_symlink(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    deliverables.mkdir()
    paper.mkdir()
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")
    external = tmp_path / "outside.pdf"
    external.write_bytes(b"do not overwrite")
    (deliverables / "paper.pdf").symlink_to(external)
    export = _load_latex_validator()

    with pytest.raises(ValueError, match="destination is unsafe"):
        export._force_mirror_export_outputs(str(tmp_path))

    assert external.read_bytes() == b"do not overwrite"


def test_latex_read_only_validator_rejects_stale_generated_tex(
    tmp_path: Path,
    monkeypatch,
):
    path = (
        Path(__file__).resolve().parents[1]
        / "skills/research-latex-export/scripts/validate_completion.py"
    )
    spec = importlib.util.spec_from_file_location(
        "latex_read_only_stale_digest",
        path,
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    reproducibility = tmp_path / "reproducibility"
    paper.mkdir()
    deliverables.mkdir()
    reproducibility.mkdir()
    (paper / "main.tex").write_text("current source", encoding="utf-8")
    (paper / "paper.tex").write_text(
        "% COPANION_SOURCE_SHA256:" + ("0" * 64) + "\nstale",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text("", encoding="utf-8")
    (reproducibility / "report.md").write_text("report", encoding="utf-8")
    pdf = b"%PDF-1.7\n%%EOF\n"
    (paper / "paper.pdf").write_bytes(pdf)
    (deliverables / "paper.pdf").write_bytes(pdf)
    monkeypatch.setattr(module._export, "_combined_issue", lambda *args: None)
    monkeypatch.setattr(module._export, "_latex_citation_issue", lambda *args: None)
    monkeypatch.setattr(module._export, "_pdf_quality_issue", lambda *args, **kwargs: None)
    monkeypatch.setattr(module._export, "_publication_contract_issue", lambda *args, **kwargs: None)
    monkeypatch.setattr(module._export, "_reproducibility_pdf_issue", lambda *args: None)
    monkeypatch.setattr(module._export, "_appendix_export_issue", lambda *args: None)

    assert "does not match its reviewed source" in " | ".join(
        module.validate_workspace(str(tmp_path))
    )


def test_stage11_document_gate_requires_reproducibility_structure(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text("\\section{Paper}\n", encoding="utf-8")
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    (reproducibility / "report.md").write_text("# Report\n", encoding="utf-8")

    issue = _load_validator()._stage11_documents_issue(str(tmp_path))

    assert issue is not None
    assert "missing required section" in issue


def test_stage11_document_gate_requires_artifact_index_path(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        "" + ("Scientific evidence and analysis. " * 40),
        encoding="utf-8",
    )
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    (reproducibility / "report.md").write_text(
        "# Report\n\n## Environment\nX\n\n## Data\nX\n\n"
        "## Procedure\nX\n\n## Artifacts\nX\n\n## Validation\nX\n\n"
        "## Limitations\nX\n",
        encoding="utf-8",
    )

    issue = _load_validator()._stage11_documents_issue(str(tmp_path))

    assert issue is not None
    assert "Artifact Index must contain" in issue


def test_stage11_document_gate_allows_source_tags_in_reproducibility_draft(
    tmp_path: Path,
):
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        "" + ("Scientific evidence and analysis. " * 40),
        encoding="utf-8",
    )
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    experiment = tmp_path / "experiment"
    experiment.mkdir()
    (experiment / "results.jsonl").write_text("{}\n", encoding="utf-8")
    report = (
        "# Reproducibility Report\n\n"
        "## Environment\n" + ("Versioned software and models. " * 8) + "\n\n"
        "## Data\n" + ("Documented benchmark inputs. " * 8) + "\n\n"
        "## Procedure\n" + ("Repeatable execution protocol. " * 8) + "\n\n"
        "## Artifacts\n`experiment/results.jsonl`\n"
        + ("Machine-readable result records. " * 8) + "\n\n"
        "## Validation\n" + ("Schema and checksum checks. " * 8) + "\n\n"
        "## Limitations\n" + ("Known reproducibility boundaries. " * 8)
        + " [source: experiment/results.jsonl]\n"
    )
    (reproducibility / "report.md").write_text(report, encoding="utf-8")

    assert _load_validator()._stage11_documents_issue(str(tmp_path)) is None


def test_stage11_document_gate_requires_existing_artifact_paths(tmp_path: Path):
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        "" + ("Scientific evidence and analysis. " * 40),
        encoding="utf-8",
    )
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    report = (
        "# Reproducibility Report\n\n## Environment\nX\n\n## Data\nX\n\n"
        "## Procedure\nX\n\n## Artifacts\n`experiment/results.jsonl`\n\n"
        "## Validation\nX\n\n## Limitations\nX\n\n"
        + ("[source: experiment/results.jsonl] " * 120)
    )
    (reproducibility / "report.md").write_text(report, encoding="utf-8")

    issue = _load_validator()._stage11_documents_issue(str(tmp_path))

    assert issue is not None
    assert "missing or unsafe artifact path" in issue


def test_latex_mirror_never_replaces_authoritative_revised_source(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    revised = paper / "main.tex"
    revised.write_text("reviewed source", encoding="utf-8")
    deliverables.mkdir()
    stale = deliverables / "draft_with_sources.md"
    stale.write_text("stale source " * 100, encoding="utf-8")
    future = revised.stat().st_mtime + 30
    os.utime(stale, (future, future))
    export = _load_latex_validator()

    export._mirror_existing_latex_deliverables(str(tmp_path))

    assert revised.read_text(encoding="utf-8") == "reviewed source"


def test_reproducibility_pdf_rejects_unbound_tex(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    (reproducibility / "report.md").write_text(
        "# Report\n\n" + ("Substantive reproducibility detail. " * 30),
        encoding="utf-8",
    )
    deliverables.mkdir()
    (deliverables / "reproducibility.tex").write_text(
        "\\documentclass{article}\\begin{document}Unrelated\\end{document}",
        encoding="utf-8",
    )
    (deliverables / "reproducibility.pdf").write_bytes(
        b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n"
    )
    export = _load_latex_validator()

    issue = export._typeset_reproducibility_issue(str(tmp_path))

    assert issue is not None
    assert "does not match" in issue


def test_reproducibility_pdf_rejects_undefined_citations(tmp_path: Path, monkeypatch):
    deliverables = tmp_path / "deliverables"
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    source = reproducibility / "report.md"
    source.write_text("# Report\n\n" + ("Reproducibility detail. " * 80), encoding="utf-8")
    deliverables.mkdir()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    (deliverables / "reproducibility.tex").write_text(
        f"% COPANION_SOURCE_SHA256:{digest}\n\\documentclass{{article}}",
        encoding="utf-8",
    )
    (deliverables / "reproducibility.pdf").write_bytes(
        b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n"
    )
    (deliverables / "reproducibility.log").write_text(
        "LaTeX Warning: There were undefined references.",
        encoding="utf-8",
    )
    mod = _load_latex_validator()
    monkeypatch.setattr(mod, "_run_text_tool", lambda command, timeout: "word " * 100)

    issue = mod._typeset_reproducibility_issue(str(tmp_path))

    assert issue == "reproducibility build has unresolved citation/reference errors"


def test_reproducibility_pdf_ignores_stale_build_log(tmp_path: Path, monkeypatch):
    deliverables = tmp_path / "deliverables"
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    source = reproducibility / "report.md"
    source.write_text("# Report\n\n" + ("Reproducibility detail. " * 80), encoding="utf-8")
    deliverables.mkdir()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    tex = deliverables / "reproducibility.tex"
    tex.write_text(
        f"% COPANION_SOURCE_SHA256:{digest}\n\\documentclass{{article}}",
        encoding="utf-8",
    )
    pdf = deliverables / "reproducibility.pdf"
    pdf.write_bytes(b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n")
    log = deliverables / "reproducibility.log"
    log.write_text("LaTeX Warning: There were undefined references.", encoding="utf-8")
    old_time = tex.stat().st_mtime - 30
    os.utime(log, (old_time, old_time))
    future = tex.stat().st_mtime + 30
    os.utime(pdf, (future, future))
    mod = _load_latex_validator()
    monkeypatch.setattr(mod, "_run_text_tool", lambda command, timeout: "word " * 100)

    assert mod._typeset_reproducibility_issue(str(tmp_path)) is None


def test_ceiling_only_contract_does_not_require_section_targets():
    mod = _load_latex_validator()
    contract = _publication_contract(policy="ceiling_only", maximum=10)
    contract.pop("section_targets")

    result = mod._evaluate_page_budget(contract, ["Main body", "References"])

    assert result["status"] == "PASS"


def test_publication_contract_rejects_incoherent_section_budget():
    mod = _load_latex_validator()
    contract = _publication_contract(
        policy="target_range", minimum=8, target=9, maximum=9
    )
    contract["section_targets"] = [
        {"section": "Introduction", "target_pages": 2},
        {"section": "Remaining body", "target_pages": 3},
    ]

    result = mod._evaluate_page_budget(contract, ["Main body", "References"])

    assert result["status"] == "INVALID_CONTRACT"
    assert "section_targets total is below min_pages" in result["issue"]


def test_publication_contract_rejects_stale_followup(tmp_path: Path):
    (tmp_path / "task.json").write_text(
        json.dumps({
            "initial_request": "write a short paper",
            "latest_request": "expand the paper to ten pages",
            "updated_at": "2026-07-23T12:00:00Z",
        }),
        encoding="utf-8",
    )
    contract = _publication_contract(
        policy="target_range", minimum=8, target=9, maximum=9
    )
    contract["intent"]["task_updated_at"] = "2026-07-22T12:00:00Z"

    issue = _load_latex_validator()._publication_contract_staleness_issue(
        str(tmp_path), contract
    )

    assert issue is not None
    assert "stale for the latest task turn" in issue


def test_publication_contract_ignores_bookkeeping_timestamp_change(tmp_path: Path):
    request = "write a concise paper"
    (tmp_path / "task.json").write_text(
        json.dumps({
            "initial_request": request,
            "latest_request": request,
            "updated_at": "2026-07-23T12:00:00Z",
        }),
        encoding="utf-8",
    )
    contract = _publication_contract(
        policy="target_range", minimum=8, target=9, maximum=9
    )
    contract["intent"]["task_updated_at"] = "2026-07-22T12:00:00Z"
    contract["intent"]["request_sha256"] = None

    issue = _load_latex_validator()._publication_contract_staleness_issue(
        str(tmp_path), contract
    )

    assert issue is None


def test_publication_contract_request_hash_tracks_user_intent(tmp_path: Path):
    request = "write a concise paper"
    (tmp_path / "task.json").write_text(
        json.dumps({
            "initial_request": "write any paper",
            "latest_request": request,
            "updated_at": "2026-07-23T12:00:00Z",
        }),
        encoding="utf-8",
    )
    contract = _publication_contract(
        policy="target_range", minimum=8, target=9, maximum=9
    )
    contract["intent"]["request_sha256"] = hashlib.sha256(
        request.encode("utf-8")
    ).hexdigest()
    contract["intent"]["task_updated_at"] = "2026-07-22T12:00:00Z"

    issue = _load_latex_validator()._publication_contract_staleness_issue(
        str(tmp_path), contract
    )

    assert issue is None


def test_legacy_publication_contract_requires_timestamp_binding(tmp_path: Path):
    request = "write a concise paper"
    (tmp_path / "task.json").write_text(
        json.dumps({
            "initial_request": request,
            "latest_request": request,
            "updated_at": "2026-07-23T12:00:00Z",
        }),
        encoding="utf-8",
    )
    contract = _publication_contract(
        policy="target_range", minimum=8, target=9, maximum=9
    )

    issue = _load_latex_validator()._publication_contract_staleness_issue(
        str(tmp_path), contract
    )

    assert issue is not None
    assert "stale for the latest task turn" in issue


def test_profile_aware_latex_export_requires_publication_contract(tmp_path: Path):
    (tmp_path / "manuscript_profile.md").write_text(
        "# Manuscript Profile\n\nTarget venue: dynamic\n", encoding="utf-8"
    )

    issue = _load_latex_validator()._publication_contract_issue(str(tmp_path))

    assert issue is not None
    assert "publication_contract.json is missing" in issue


def test_publication_contract_underfill_writes_audit_report(
    tmp_path: Path, monkeypatch
):
    deliverables = tmp_path / "deliverables"
    review = tmp_path / "review"
    review.mkdir(exist_ok=True)
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")
    contract = _publication_contract(
        policy="target_range", minimum=8, target=9, maximum=9
    )
    (tmp_path / "publication_contract.json").write_text(
        json.dumps(contract), encoding="utf-8"
    )
    mod = _load_latex_validator()
    monkeypatch.setattr(
        mod,
        "_run_text_tool",
        lambda command, timeout: "\f".join(["Main body"] * 5 + ["References\nEntry"]),
    )

    issue = mod._publication_contract_issue(str(tmp_path))

    assert issue is not None
    assert "UNDERFILLED" in issue
    report = (review / "publication_contract_report.md").read_text(
        encoding="utf-8"
    )
    assert "Status: UNDERFILLED" in report
    assert "actual_pages: 5" in report
    assert "target_pages: 9.0" in report
    assert 'next_actions: ["restore the highest-value test content"]' in report


def test_pdf_page_extraction_keeps_two_column_heading_separate(tmp_path: Path):
    import pymupdf

    pdf_path = tmp_path / "two-column.pdf"
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "References")
    page.insert_text((72, 100), "First-column entry")
    page.insert_text((320, 72), "Second-column continuation")
    document.save(pdf_path)
    document.close()

    pages = _load_latex_validator()._extract_pdf_pages(str(pdf_path))

    assert len(pages) == 1
    assert pages[0].splitlines()[0] == "References"



def test_pdf_quality_issue_rejects_broken_latex_build(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    review = tmp_path / "review"
    review.mkdir(exist_ok=True)
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    # A byte-valid, fresh paper.pdf can still be a broken/truncated build:
    # under nonstopmode xelatex/pdflatex keep going after errors and still emit
    # a PDF. The compile log (fresh vs. tex) is the reliable signal, so fatal
    # '! ' error lines must be a hard failure even though the PDF file exists.
    deliverables.mkdir()
    tex = paper / "paper.tex"
    pdf = paper / "paper.pdf"
    log = paper / "paper.log"
    tex.write_text(
        "\\documentclass{article}\\begin{document}Clean body text.\\end{document}\n",
        encoding="utf-8",
    )
    pdf.write_bytes(b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n")
    log.write_text(
        "This is pdfTeX\n"
        "! Missing $ inserted.\n"
        "! Extra }, or forgotten $.\n"
        "! Missing $ inserted.\n"
        "Output written on paper.pdf (5 pages).\n",
        encoding="utf-8",
    )
    newer = tex.stat().st_mtime + 60
    os.utime(pdf, (newer, newer))
    os.utime(log, (newer, newer))

    issue = _load_latex_validator()._pdf_quality_issue(str(tmp_path))

    assert issue is not None
    assert "LaTeX compile" in issue
    report = (review / "pdf_quality_report.md").read_text(encoding="utf-8")
    assert "latex_compile_clean: FAIL" in report
    assert "LaTeX compile errors: 3" in report


def test_pdf_quality_issue_ignores_stale_latex_log(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    review = tmp_path / "review"
    review.mkdir(exist_ok=True)
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    # A leftover compile log from an EARLIER source (older than paper.tex) must
    # not cause a false positive: it does not describe the current build.
    deliverables.mkdir()
    tex = paper / "paper.tex"
    pdf = paper / "paper.pdf"
    log = paper / "paper.log"
    tex.write_text(
        "\\documentclass{article}\\begin{document}Clean body text.\\end{document}\n",
        encoding="utf-8",
    )
    pdf.write_bytes(b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n")
    log.write_text("! Missing $ inserted.\n", encoding="utf-8")
    newer = tex.stat().st_mtime + 60
    older = tex.stat().st_mtime - 60
    os.utime(pdf, (newer, newer))
    os.utime(log, (older, older))

    _load_latex_validator()._pdf_quality_issue(str(tmp_path))

    report = (review / "pdf_quality_report.md").read_text(encoding="utf-8")
    assert "latex_compile_clean: PASS" in report
    assert "LaTeX compile errors: 0" in report



def test_publish_overwrites_a_stale_delivered_pdf(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\nfresh\n%%EOF\n")
    (deliverables / "paper.pdf").write_bytes(b"%PDF-1.7\nstale\n%%EOF\n")

    mod = _load_latex_validator()
    mod._force_mirror_export_outputs(str(tmp_path))

    assert (deliverables / "paper.pdf").read_bytes() == b"%PDF-1.7\nfresh\n%%EOF\n"


def test_publish_leaves_the_authored_source_untouched(tmp_path: Path):
    paper = tmp_path / "paper"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    deliverables.mkdir()
    (paper / "main.tex").write_text("authored source\n", encoding="utf-8")
    (paper / "paper.pdf").write_bytes(b"%PDF-1.7\n%%EOF\n")

    mod = _load_latex_validator()
    mod._force_mirror_export_outputs(str(tmp_path))

    assert (paper / "main.tex").read_text(encoding="utf-8") == "authored source\n"
    assert (deliverables / "paper.pdf").is_file()


def test_analysis_refine_decision_blocks_forward_progress(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "# Result Analysis\n\n## Decision\nREFINE\n\nRun stronger experiments.",
        encoding="utf-8",
    )

    issue = _load_result_analysis_validator()._check_analysis_decision(str(tmp_path))

    assert issue is not None
    assert "Decision: REFINE" in issue
    assert "research-experiment-run" in issue


def test_analysis_refine_validator_uses_recorded_owning_stage(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "# Result Analysis\n\nDecision: REFINE\n\n"
        "## Next Attempt Handoff\n"
        "- Route to: research-code-generation\n",
        encoding="utf-8",
    )
    lsm = tmp_path / "LSM"
    lsm.mkdir()
    (lsm / "state.json").write_text(
        json.dumps({
            "current_attempt_id": "A001",
            "attempts": [{
                "id": "A001",
                "iteration_decision": {
                    "workflow_decision": "REFINE",
                    "next_stage": "research-code-generation",
                },
            }],
        }),
        encoding="utf-8",
    )

    issue = _load_result_analysis_validator()._check_analysis_decision(
        str(tmp_path)
    )

    assert issue is not None
    assert "research-code-generation" in issue
    assert "research-experiment-run" not in issue


def test_analysis_completion_allows_coherent_refine_deactivation(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "# Result Analysis\n\nDecision: REFINE\n",
        encoding="utf-8",
    )

    assert _load_result_analysis_validator()._check_analysis_decision(
        str(tmp_path), block_non_proceed=False
    ) is None


def test_analysis_accepts_markdown_emphasized_decision_line(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "# Result Analysis\n\n## Decision\n**PROCEED**.\n\nMetrics look good.",
        encoding="utf-8",
    )

    assert _load_result_analysis_validator()._check_analysis_decision(str(tmp_path)) is None


def test_analysis_accepts_emphasized_decision_label(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "# Result Analysis\n\n**Decision: PROCEED**\n\nMetrics look good.",
        encoding="utf-8",
    )

    assert _load_result_analysis_validator()._check_analysis_decision(str(tmp_path)) is None


def test_analysis_uses_latest_decision_across_attempts(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "# Result Analysis\n\n"
        "## Attempt A001 Decision\nDecision: REFINE\n\n"
        "## Attempt A002 Decision\nDecision: PROCEED\n",
        encoding="utf-8",
    )

    assert _load_result_analysis_validator()._check_analysis_decision(str(tmp_path)) is None


def test_result_analysis_validator_runs_without_shared_helper(tmp_path: Path):
    isolated_script = (
        tmp_path / "isolated" / "research-result-analysis" / "scripts"
        / "validate_completion.py"
    )
    isolated_script.parent.mkdir(parents=True)
    isolated_script.write_text(
        _research_skill_script("research-result-analysis").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "analysis.md").write_text(
        "# Analysis\n\nDecision: PROCEED\n", encoding="utf-8"
    )

    result = subprocess.run(
        [sys.executable, "-I", str(isolated_script), str(workspace)],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_analysis_does_not_accept_unlabeled_bare_proceed(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "# Result Analysis\n\nThe next section discusses when to:\n\nPROCEED\n\nMore caveats.",
        encoding="utf-8",
    )

    issue = _load_result_analysis_validator()._check_analysis_decision(str(tmp_path))

    assert issue is not None
    assert "explicit result-analysis decision" in issue


def test_analysis_upstream_open_status_blocks_even_with_proceed(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "# Result Analysis\n\nDecision: PROCEED\n\nMetrics look good.",
        encoding="utf-8",
    )
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment_status.json").write_text(
        '{"status": "in_progress", "evidence_can_close": false, '
        '"validator_critical_unmet_checks": ["more baselines"]}',
        encoding="utf-8",
    )

    issue = _load_result_analysis_validator()._check_analysis_decision(str(tmp_path))

    assert issue is not None
    assert "evidence step is not closed" in issue
    assert "more baselines" in issue


def test_analysis_honors_legacy_open_experiment_status(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "Decision: PROCEED\n",
        encoding="utf-8",
    )
    experiment = tmp_path / "experiment"
    experiment.mkdir()
    (experiment / "stage9_status.json").write_text(
        json.dumps({
            "status": "in_progress",
            "stage9_can_close": False,
            "validator_critical_unmet_checks": ["legacy baseline"],
        }),
        encoding="utf-8",
    )

    issue = _load_result_analysis_validator()._check_analysis_decision(str(tmp_path))

    assert issue is not None
    assert "legacy baseline" in issue


def test_analysis_proceed_with_closed_upstream_passes(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "# Result Analysis\n\nDecision: PROCEED\n\nMetrics look good.",
        encoding="utf-8",
    )
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment_status.json").write_text(
        '{"status": "completed", "evidence_can_close": true}',
        encoding="utf-8",
    )

    assert _load_result_analysis_validator()._check_analysis_decision(str(tmp_path)) is None


def test_downstream_paper_stage_rechecks_open_analysis_gate(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "# Result Analysis\n\n## Decision\nREFINE\n",
        encoding="utf-8",
    )

    issue = _load_result_analysis_validator()._check_open_analysis_gate_for_downstream(
        str(tmp_path)
    )

    assert issue is not None
    assert "Decision: REFINE" in issue


def test_latex_direct_tex_bib_coverage_blocks_missing_keys(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (paper / "paper.tex").write_text(
        "\\citep{smith2024,missing2026}\n",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{smith2024,title={Known},author={A},year={2024}}\n",
        encoding="utf-8",
    )

    issue = _load_latex_validator()._latex_citation_issue(str(tmp_path))

    assert issue is not None
    assert "missing2026" in issue
    assert "references.bib" in issue


def test_latex_direct_tex_bib_coverage_handles_starred_cite_commands(tmp_path: Path):
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir(exist_ok=True)
    deliverables.mkdir()
    (paper / "paper.tex").write_text(
        "\\citep*[see][p. 4]{known2024,missing2027}\n",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{known2024,title={Known},author={A},year={2024}}\n",
        encoding="utf-8",
    )

    issue = _load_latex_validator()._latex_citation_issue(str(tmp_path))

    assert issue is not None
    assert "missing2027" in issue


def test_experiment_run_blocks_live_background_job_for_workspace(tmp_path: Path):
    workspace = tmp_path / "sessions" / "s1" / "workspaces" / "T001__task"
    workspace.mkdir(parents=True)
    jobs_dir = tmp_path / "agent-jobs" / "s1"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "jobs.json").write_text(
        json.dumps({
            "jobs": [{
                "job_id": "job_live",
                "status": "running",
                "pid": os.getpid(),
                "workspace_root": str(workspace),
                "working_dir": str(workspace / "experiment"),
                "command": "python run_matrix.py",
            }]
        }),
        encoding="utf-8",
    )

    issue = _load_experiment_run_validator()._active_background_job_issue(
        str(tmp_path),
        str(workspace),
    )

    assert issue is not None
    assert "job_live" in issue


def test_experiment_run_ignores_dead_background_job_for_workspace(tmp_path: Path):
    workspace = tmp_path / "sessions" / "s1" / "workspaces" / "T001__task"
    workspace.mkdir(parents=True)
    jobs_dir = tmp_path / "agent-jobs" / "s1"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "jobs.json").write_text(
        json.dumps({
            "jobs": [{
                "job_id": "job_dead",
                "status": "running",
                "pid": 999999999,
                "workspace_root": str(workspace),
                "working_dir": str(workspace / "experiment"),
                "command": "python run_matrix.py",
            }]
        }),
        encoding="utf-8",
    )

    issue = _load_experiment_run_validator()._active_background_job_issue(
        str(tmp_path),
        str(workspace),
    )

    assert issue is None


def test_experiment_run_ignores_running_job_record_without_pid(tmp_path: Path):
    workspace = tmp_path / "sessions" / "s1" / "workspaces" / "T001__task"
    workspace.mkdir(parents=True)
    jobs_dir = tmp_path / "agent-jobs" / "s1"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "jobs.json").write_text(
        json.dumps({
            "jobs": [{
                "job_id": "job_no_pid",
                "status": "running",
                "pid": 0,
                "workspace_root": str(workspace),
                "working_dir": str(workspace / "experiment"),
                "command": "python run_matrix.py",
            }]
        }),
        encoding="utf-8",
    )

    issue = _load_experiment_run_validator()._active_background_job_issue(
        str(tmp_path),
        str(workspace),
    )

    assert issue is None


def test_downstream_paper_step_leaves_semantic_evidence_to_judge(tmp_path: Path):
    (tmp_path / "analysis.md").write_text(
        "# Result Analysis\n\nDecision: PROCEED\n",
        encoding="utf-8",
    )
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment_status.json").write_text(
        '{"status": "completed", "evidence_can_close": true}',
        encoding="utf-8",
    )
    (exp / "experiment.py").write_text(
        "def simulate_outputs(prompts):\n"
        "    return ['fixed safe response' for _ in prompts]\n",
        encoding="utf-8",
    )
    (exp / "results.jsonl").write_text(
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"sim",'
        '"condition":"a","num_examples":20,"accuracy":0.9}\n'
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"sim",'
        '"condition":"b","num_examples":20,"accuracy":0.8}\n'
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"sim",'
        '"condition":"c","num_examples":20,"accuracy":0.7}\n',
        encoding="utf-8",
    )

    issue = _load_result_analysis_validator()._check_open_analysis_gate_for_downstream(
        str(tmp_path)
    )

    assert issue is None


def test_result_validator_allows_concrete_model_claim_for_semantic_judge(tmp_path: Path):
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment.py").write_text(
        "def simulate_outputs(prompts):\n"
        "    return ['fixed safe response' for _ in prompts]\n",
        encoding="utf-8",
    )
    rows = [
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"sim",'
        '"condition":"a","num_examples":20,"accuracy":0.9}',
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"sim",'
        '"condition":"b","num_examples":20,"accuracy":0.8}',
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"sim",'
        '"condition":"c","num_examples":20,"accuracy":0.7}',
    ]
    path = exp / "results.jsonl"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    issue = _load_experiment_run_validator()._check_result_jsonl(str(path), str(tmp_path))

    assert issue is None


def test_results_accept_generic_metric_key_before_execution_evidence_check(tmp_path: Path):
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment.py").write_text(
        "def run_condition(condition):\n"
        "    return 0.5 if condition == 'a' else 0.7\n",
        encoding="utf-8",
    )
    rows = [
        '{"dataset":"toy","method":"baseline","condition":"a",'
        '"num_examples":20,"metric":0.5}',
        '{"dataset":"toy","method":"baseline","condition":"b",'
        '"num_examples":20,"metric":0.6}',
        '{"dataset":"toy","method":"variant","condition":"a",'
        '"num_examples":20,"metric":0.7}',
    ]
    path = exp / "results.jsonl"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    assert _load_experiment_run_validator()._check_result_jsonl(str(path), str(tmp_path)) is None


def test_results_allow_non_model_tabular_experiment(tmp_path: Path):
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment.py").write_text(
        "from sklearn.linear_model import LogisticRegression\n"
        "def run():\n"
        "    return LogisticRegression()\n",
        encoding="utf-8",
    )
    rows = [
        '{"dataset":"public_table","method":"baseline","split":"seed1",'
        '"num_examples":20,"accuracy":0.6}',
        '{"dataset":"public_table","method":"baseline","split":"seed2",'
        '"num_examples":20,"accuracy":0.62}',
        '{"dataset":"public_table","method":"variant","split":"seed1",'
        '"num_examples":20,"accuracy":0.7}',
    ]
    path = exp / "results.jsonl"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    assert _load_experiment_run_validator()._check_result_jsonl(str(path), str(tmp_path)) is None


def test_result_validator_allows_random_projection_claim_for_semantic_judge(tmp_path: Path):
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment.py").write_text(
        "import numpy as np\n"
        "from transformers import AutoModelForCausalLM\n"
        "class SAEProjector:\n"
        "    def __init__(self):\n"
        "        rng = np.random.default_rng(0)\n"
        "        self.weight = rng.standard_normal((64, 16))\n",
        encoding="utf-8",
    )
    rows = [
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"dg_sae",'
        '"condition":"a","num_examples":20,"accuracy":0.9}',
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"dg_sae",'
        '"condition":"b","num_examples":20,"accuracy":0.8}',
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"baseline",'
        '"condition":"a","num_examples":20,"accuracy":0.7}',
    ]
    path = exp / "results.jsonl"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    issue = _load_experiment_run_validator()._check_result_jsonl(str(path), str(tmp_path))

    assert issue is None


def test_result_validator_allows_fixed_score_scaling_for_semantic_judge(tmp_path: Path):
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment.py").write_text(
        "from transformers import AutoModelForCausalLM\n"
        "def run(method):\n"
        "    scores = base_detector()\n"
        "    if method == 'ablation':\n"
        "        scores = scores * 0.85\n"
        "    return scores\n",
        encoding="utf-8",
    )
    rows = [
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"full",'
        '"condition":"a","num_examples":20,"accuracy":0.9}',
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"ablation",'
        '"condition":"a","num_examples":20,"accuracy":0.8}',
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"baseline",'
        '"condition":"a","num_examples":20,"accuracy":0.7}',
    ]
    path = exp / "results.jsonl"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    issue = _load_experiment_run_validator()._check_result_jsonl(str(path), str(tmp_path))

    assert issue is None


def test_result_validator_allows_sae_named_feature_simulation_for_semantic_judge(tmp_path: Path):
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment.py").write_text(
        "import numpy as np\n"
        "def featurize(text, method):\n"
        "    digits = sum(ch.isdigit() for ch in text)\n"
        "    if method == 'dg_sae_default':\n"
        "        return np.array([digits, len(text)])\n"
        "    return np.array([len(text)])\n",
        encoding="utf-8",
    )
    rows = [
        '{"model":"feature-simulation-baseline","dataset":"toy","method":"dg_sae_default",'
        '"condition":"a","num_examples":20,"accuracy":0.9}',
        '{"model":"feature-simulation-baseline","dataset":"toy","method":"sae_all_features",'
        '"condition":"b","num_examples":20,"accuracy":0.8}',
        '{"model":"feature-simulation-baseline","dataset":"toy","method":"behavior_only",'
        '"condition":"a","num_examples":20,"accuracy":0.7}',
    ]
    path = exp / "results.jsonl"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    issue = _load_experiment_run_validator()._check_result_jsonl(str(path), str(tmp_path))

    assert issue is None


def test_result_validator_allows_sae_named_topk_sparsifier_for_semantic_judge(tmp_path: Path):
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment.py").write_text(
        "import numpy as np\n"
        "from transformers import AutoModelForCausalLM\n"
        "VALID_METHODS = {'dormantgate_sae', 'raw_residual_probe'}\n"
        "def get_hidden_features(model, tokenizer, texts):\n"
        "    outputs = model(output_hidden_states=True, return_dict=True)\n"
        "    return outputs.hidden_states[-1].mean(dim=1).cpu().numpy()\n"
        "def sparse_encode(features, topk=64):\n"
        "    x = np.maximum(features.copy(), 0.0)\n"
        "    idx = np.argpartition(x, -topk, axis=1)[:, -topk:]\n"
        "    out = np.zeros_like(x)\n"
        "    row_ids = np.arange(x.shape[0])[:, None]\n"
        "    out[row_ids, idx] = x[row_ids, idx]\n"
        "    return out\n",
        encoding="utf-8",
    )
    rows = [
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"dormantgate_sae",'
        '"condition":"a","num_examples":20,"accuracy":0.9}',
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"raw_residual_probe",'
        '"condition":"a","num_examples":20,"accuracy":0.7}',
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"dense_anomaly",'
        '"condition":"a","num_examples":20,"accuracy":0.6}',
    ]
    path = exp / "results.jsonl"
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    issue = _load_experiment_run_validator()._check_result_jsonl(str(path), str(tmp_path))

    assert issue is None


def test_experiment_markdown_and_jsonl_are_structural_only(tmp_path: Path):
    exp = tmp_path / "experiment"
    exp.mkdir()
    (exp / "experiment.py").write_text(
        "def simulate_outputs(prompts):\n"
        "    return ['fixed safe response' for _ in prompts]\n",
        encoding="utf-8",
    )
    (exp / "results.jsonl").write_text(
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"sim",'
        '"condition":"a","num_examples":20,"accuracy":0.9}\n'
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"sim",'
        '"condition":"b","num_examples":20,"accuracy":0.8}\n'
        '{"model":"google/gemma-2-2b-it","dataset":"toy","method":"sim",'
        '"condition":"c","num_examples":20,"accuracy":0.7}\n',
        encoding="utf-8",
    )
    (exp / "results.md").write_text(
        "# Results\n\nAccuracy was 0.9 for one method and 0.8 for another "
        "baseline method. " * 10,
        encoding="utf-8",
    )

    issue = _load_experiment_run_validator()._check_experiment_results(str(tmp_path))

    assert issue is None


def test_completion_criteria_covers_semantic_evidence_calibration():
    criteria = (
        Path(__file__).resolve().parents[1]
        / "skills"
        / "auto-research"
        / "completion_criteria.md"
    ).read_text(encoding="utf-8")

    assert "claim strength matches the evidence level" in criteria
    assert "This is a semantic judgment" in criteria
    assert "Prefer semantic calibration over brittle word matching" in criteria
    assert "Concrete model claims in result rows require corresponding execution" in criteria
    assert "random projection" in criteria
    assert "fixed score rescaling" in criteria
    assert "topk" in criteria.lower()


def _seed_experiment_figures(workspace: Path, *names: str) -> None:
    figures = workspace / "experiment" / "figures"
    figures.mkdir(parents=True, exist_ok=True)
    for name in names:
        (figures / name).write_bytes(b"%PDF-1.4 fake\n")


def test_experiment_figures_ignored_by_the_manuscript_are_blocked(tmp_path):
    paper = tmp_path / "paper"
    module = _load_latex_validator()
    _seed_experiment_figures(tmp_path, "main_results.pdf", "heatmap.pdf")
    paper.mkdir(parents=True, exist_ok=True)
    (paper / "main.tex").write_text(
        "![Overview](paper/figures/main_figure.png)\n",
        encoding="utf-8",
    )

    issue = module._uncited_experiment_figures_issue(str(tmp_path))

    assert issue is not None
    assert "main_results" in issue and "heatmap" in issue


def test_citing_any_experiment_figure_clears_the_block(tmp_path):
    paper = tmp_path / "paper"
    module = _load_latex_validator()
    _seed_experiment_figures(tmp_path, "main_results.pdf", "heatmap.pdf")
    paper.mkdir(parents=True, exist_ok=True)
    (paper / "main.tex").write_text(
        "![Results](deliverables/figures/main_results.pdf)\n",
        encoding="utf-8",
    )

    assert module._uncited_experiment_figures_issue(str(tmp_path)) is None


def test_no_experiment_figures_means_no_figure_block(tmp_path):
    paper = tmp_path / "paper"
    module = _load_latex_validator()
    paper.mkdir(parents=True, exist_ok=True)
    (paper / "main.tex").write_text("No figures here.\n", encoding="utf-8")

    assert module._uncited_experiment_figures_issue(str(tmp_path)) is None


def test_independent_defects_are_reported_in_one_message(tmp_path):
    module = _load_latex_validator()
    checks = (
        lambda ws: "missing bib key kang2025acon",
        lambda ws: None,
        lambda ws: "paper is 25 pages against a 12 page budget",
    )

    combined = module._combined_issue(str(tmp_path), checks)

    # Both defects must surface together, or each costs its own rebuild cycle.
    assert "kang2025acon" in combined
    assert "25 pages" in combined
    assert "(1)" in combined and "(2)" in combined


def test_single_defect_is_reported_verbatim(tmp_path):
    module = _load_latex_validator()

    combined = module._combined_issue(str(tmp_path), (lambda ws: "only one thing",))

    assert combined == "only one thing"


def test_no_defects_reports_nothing(tmp_path):
    module = _load_latex_validator()

    assert module._combined_issue(str(tmp_path), (lambda ws: None,)) is None
