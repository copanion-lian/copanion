from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "auto-research" / "scripts" / "m1_portfolio.py"
LSM_SCRIPT = ROOT / "skills" / "auto-research" / "scripts" / "lsm_state.py"
DOSSIER_HEADINGS = (
    "Candidate Summary",
    "User Alignment",
    "Novelty Evidence",
    "Scientific Importance",
    "Falsifiability",
    "Feasibility",
    "Evaluation Availability",
    "Resource Risk",
    "Limitations",
    "Strongest Rejection Case",
    "Novelty Falsifier",
    "Unresolved Evidence Gaps",
    "Evidence-Gap Delegation",
    "Iteration Value",
    "Verdict Confidence",
    "Recommendation",
)


def _run(*args: str, expected: int = 0) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == expected, result.stderr or result.stdout
    return result


def _prepare_parent(tmp_path: Path, *, m1_only: bool = False) -> Path:
    parent = tmp_path / "parent"
    (parent / "tmp/m1/variants").mkdir(parents=True)
    (parent / "paper").mkdir()
    (parent / "tmp/m1/shared_context.md").write_text(
        "# Shared context\n\nSame user intent and constraints.\n",
        encoding="utf-8",
    )
    (parent / "tmp/m1/diversity_matrix.md").write_text(
        "| Candidate | Research question | Contribution strategy | Primary evidence | Main risk |\n"
        "|---|---|---|---|---|\n"
        "| V1 | Q1 | S1 | E1 | R1 |\n"
        "| V2 | Q2 | S2 | E2 | R2 |\n"
        "| V3 | Q3 | S3 | E3 | R3 |\n",
        encoding="utf-8",
    )
    variants = []
    for index in range(1, 4):
        candidate_id = f"V{index}"
        topic = parent / f"tmp/m1/variants/{candidate_id}.md"
        topic.write_text(f"# Topic {candidate_id}\n\nDistinct direction {index}.\n", encoding="utf-8")
        variants.append({
            "id": candidate_id,
            "title": f"Direction {index}",
            "topic_file": topic.relative_to(parent).as_posix(),
            "research_question": f"Research question {index}",
            "contribution_strategy": f"Contribution strategy {index}",
            "primary_evidence": f"Primary evidence {index}",
            "main_risk": f"Main risk {index}",
        })
    (parent / "tmp/m1/variants.json").write_text(
        json.dumps({"variants": variants}), encoding="utf-8"
    )
    (parent / ".paper_type").write_text("research\n", encoding="utf-8")
    (parent / ".paper_profile.json").write_text(
        '{"pipeline_bucket":"research"}\n', encoding="utf-8"
    )
    (parent / "hardware.md").write_text("# Hardware\n", encoding="utf-8")
    command = [
        "--workspace", str(parent),
        "init-portfolio",
        "--variants-file", "tmp/m1/variants.json",
        "--shared-context-file", "tmp/m1/shared_context.md",
    ]
    if m1_only:
        command.append("--m1-only")
    _run(*command)
    return parent


def _write_rationale(parent: Path, selected: str = "V3") -> Path:
    rationale = parent / "tmp/m1/selection.md"
    rationale.write_text(
        "# M1 Selection Rationale\n\n"
        "## Decision Priorities\n\nTask-derived priorities.\n\n"
        "## Candidate Comparison\n\nCompare V1, V2, and V3.\n\n"
        "## Pairwise Dominance\n\nExplain every pair.\n\n"
        f"## Selection Decision\n\nSelect {selected}.\n\n"
        "## Residual Risks\n\nKnown limitations.\n",
        encoding="utf-8",
    )
    return rationale


def _prepare_candidate(parent: Path, candidate_id: str, decision: str) -> Path:
    child = parent / "subagents" / candidate_id
    child.mkdir(parents=True)
    _run(
        "--workspace", str(child),
        "init-branch",
        "--parent-workspace", str(parent),
        "--candidate-id", candidate_id,
    )
    for relative in (
        "problem.md",
        "candidates.md",
        "selected.md",
        "novelty.md",
        "hypotheses.md",
        "synthesis.md",
        "literature/search_protocol.md",
        "literature/evidence_matrix.md",
        "paper/references.bib",
    ):
        path = child / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {candidate_id} {relative}\n", encoding="utf-8")
    dossier = "\n\n".join(
        f"## {heading}\n\n{candidate_id}: {heading} evidence."
        for heading in DOSSIER_HEADINGS
    )
    (child / "m1_candidate.md").write_text(dossier + "\n", encoding="utf-8")
    _run(
        "--workspace", str(child),
        "decide",
        "--decision", decision,
        "--reason", f"Terminal decision for {candidate_id}",
    )
    return child


def test_branch_rounds_are_bounded_and_stage_scoped(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    child = parent / "subagents/V1"
    child.mkdir(parents=True)

    initialized = json.loads(_run(
        "--workspace", str(child),
        "init-branch",
        "--parent-workspace", str(parent),
        "--candidate-id", "V1",
    ).stdout)

    assert initialized["current_round"] == 1
    assert (child / "topic.md").read_text(encoding="utf-8").startswith("# Topic V1")
    workflow_plan = json.loads((child / "workflow_plan.json").read_text(encoding="utf-8"))
    assert workflow_plan["planned_stages"] == [
        "research-problem-decompose",
        "research-literature-search",
        "research-literature-screen",
        "research-novelty-check",
    ]
    assert (child / "LSM/state.json").is_file()

    for round_number, next_stage in (
        (2, "research-literature-search"),
        (3, "research-problem-decompose"),
    ):
        state = json.loads(_run(
            "--workspace", str(child),
            "decide",
            "--decision", "REVISE_CANDIDATE",
            "--next-stage", next_stage,
            "--reason", "Repair the owning M1 evidence",
        ).stdout)
        assert state["current_round"] == round_number

    rejected = _run(
        "--workspace", str(child),
        "decide",
        "--decision", "REVISE_CANDIDATE",
        "--next-stage", "research-literature-screen",
        "--reason", "A fourth pass must not start",
        expected=2,
    )
    assert "exhausted its 3 rounds" in rejected.stderr


def test_m1_only_portfolio_scopes_parent_and_branch_init_is_idempotent(
    tmp_path: Path,
) -> None:
    parent = _prepare_parent(tmp_path, m1_only=True)
    parent_plan = json.loads((parent / "workflow_plan.json").read_text(encoding="utf-8"))
    assert parent_plan["planned_stages"] == [
        "research-topic-init",
        "research-problem-decompose",
        "research-literature-search",
        "research-literature-screen",
        "research-novelty-check",
    ]
    child = parent / "subagents/V1"
    child.mkdir(parents=True)
    first = json.loads(_run(
        "--workspace", str(child), "init-branch",
        "--parent-workspace", str(parent), "--candidate-id", "V1",
    ).stdout)
    child_plan_path = child / "workflow_plan.json"
    legacy_plan = json.loads(child_plan_path.read_text(encoding="utf-8"))
    legacy_plan.pop("completed_stages", None)
    legacy_plan["compatible_extra"] = "preserved"
    child_plan_path.write_text(json.dumps(legacy_plan), encoding="utf-8")
    _run(
        "--workspace", str(child), "decide",
        "--decision", "REVISE_CANDIDATE",
        "--next-stage", "research-problem-decompose",
        "--reason", "First bounded revision",
    )
    second = json.loads(_run(
        "--workspace", str(child), "init-branch",
        "--parent-workspace", str(parent), "--candidate-id", "V1",
    ).stdout)
    assert first["current_round"] == 1
    assert second["current_round"] == 2
    migrated_plan = json.loads(child_plan_path.read_text(encoding="utf-8"))
    assert migrated_plan["completed_stages"] == ["research-topic-init"]
    assert migrated_plan["compatible_extra"] == "preserved"

    consumed = json.loads(_run(
        "--workspace", str(child), "begin-round",
        "--stage", "research-problem-decompose",
    ).stdout)
    assert consumed["status"] == "active"
    assert consumed["current_round"] == 2
    assert not (child / "tmp/m1/branch_decision.json").exists()


def test_candidate_branch_cannot_initialize_nested_portfolio(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    child = parent / "subagents/V1"
    child.mkdir(parents=True)
    _run(
        "--workspace", str(child), "init-branch",
        "--parent-workspace", str(parent), "--candidate-id", "V1",
    )
    (child / "tmp/m1/variants.json").write_text(
        (parent / "tmp/m1/variants.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    rejected = _run(
        "--workspace", str(child), "init-portfolio",
        "--variants-file", "tmp/m1/variants.json",
        "--shared-context-file", "tmp/m1/shared_context.md",
        expected=2,
    )

    assert "cannot initialize another portfolio" in rejected.stderr


def test_selection_archives_all_candidates_and_promotes_only_selected(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    candidates = [
        _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE"),
        _prepare_candidate(parent, "V2", "DROP_CANDIDATE"),
        _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE"),
    ]
    rationale = _write_rationale(parent)
    command = [
        "--workspace", str(parent),
        "select",
        "--selected-candidate", "V3",
        "--rationale-file", "tmp/m1/selection.md",
    ]

    selected = json.loads(_run(*command).stdout)

    assert selected["selected_candidate_id"] == "V3"
    assert (parent / "topic.md").read_text(encoding="utf-8").startswith("# Topic V3")
    assert "V3" in (parent / "problem.md").read_text(encoding="utf-8")
    assert not (parent / "tmp/m1/branch_state.json").exists()
    for candidate_id in ("V1", "V2", "V3"):
        archive = parent / "LSM/m1_candidates" / candidate_id
        assert (archive / "manifest.json").is_file()
        assert (archive / "candidate.md").is_file()
        assert (archive / "artifacts/novelty.md").is_file()
    assert (parent / "LSM/m1_candidates/_parent_seed/manifest.json").is_file()
    assert (parent / "LSM/m1_selection.json").is_file()
    assert (parent / "LSM/m1_selection.md").read_bytes() == rationale.read_bytes()


def test_branch_registry_tracks_terminal_manifest(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    child = _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE")

    receipt = json.loads(
        (parent / "LSM/m1_branches/V1.json").read_text(encoding="utf-8")
    )

    assert receipt["candidate_id"] == "V1"
    assert receipt["workspace"] == str(child)
    assert receipt["status"] == "accepted"
    assert receipt["decision"] == "ACCEPT_CANDIDATE"
    assert receipt["manifest_path"] == str(child / "m1_candidate.json")
    assert receipt["manifest_sha256"]


def test_prepare_branches_initializes_exact_idempotent_workspaces(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)

    first = json.loads(_run(
        "--workspace", str(parent), "prepare-branches",
    ).stdout)
    second = json.loads(_run(
        "--workspace", str(parent), "prepare-branches",
    ).stdout)

    assert first == second
    assert first["candidate_ids"] == ["V1", "V2", "V3"]
    for candidate_id, branch in first["branches"].items():
        workspace = Path(branch["workspace_root"])
        assert workspace == parent / "subagents" / f"M1__{candidate_id}"
        assert (workspace / "tmp/m1/branch_state.json").is_file()
        assert (workspace / "tmp/m1/candidate_dossier_template.md").is_file()
        assert (workspace / "workflow_plan.json").is_file()
        assert (parent / f"LSM/m1_branches/{candidate_id}.json").is_file()


def test_reinitializing_branch_repairs_missing_registry_receipt(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    child = parent / "subagents/V1"
    child.mkdir(parents=True)
    _run(
        "--workspace", str(child), "init-branch",
        "--parent-workspace", str(parent), "--candidate-id", "V1",
    )
    receipt = parent / "LSM/m1_branches/V1.json"
    receipt.unlink()

    _run(
        "--workspace", str(child), "init-branch",
        "--parent-workspace", str(parent), "--candidate-id", "V1",
    )

    assert receipt.is_file()


def test_portfolio_rejects_variant_without_diversity_contract(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    (parent / "tmp/m1/variants").mkdir(parents=True)
    (parent / "tmp/m1/shared_context.md").write_text("context\n", encoding="utf-8")
    (parent / "tmp/m1/diversity_matrix.md").write_text("matrix\n", encoding="utf-8")
    (parent / "tmp/m1/variants/V1.md").write_text("topic\n", encoding="utf-8")
    variants = {
        "variants": [{
            "id": "V1",
            "title": "Incomplete",
            "topic_file": "tmp/m1/variants/V1.md",
        }]
    }
    (parent / "tmp/m1/variants.json").write_text(json.dumps(variants), encoding="utf-8")

    rejected = _run(
        "--workspace", str(parent), "init-portfolio",
        "--variants-file", "tmp/m1/variants.json",
        "--shared-context-file", "tmp/m1/shared_context.md",
        "--expected-candidates", "1",
        expected=2,
    )

    assert "missing diversity field" in rejected.stderr


def test_verify_selection_checks_promoted_artifacts_and_receipts(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE")
    _prepare_candidate(parent, "V2", "DROP_CANDIDATE")
    _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE")
    _write_rationale(parent)
    _run(
        "--workspace", str(parent), "select",
        "--selected-candidate", "V3",
        "--rationale-file", "tmp/m1/selection.md",
    )

    verified = json.loads(_run(
        "--workspace", str(parent), "verify-selection",
    ).stdout)

    assert verified["verified"] is True
    assert verified["selected_candidate_id"] == "V3"
    assert set(verified["branch_receipts"]) == {"V1", "V2", "V3"}
    assert verified["promoted_artifact_count"] > 0
    assert verified["canonical_goal"] == str(parent / "goal.md")


def test_comparison_inputs_returns_exact_validated_branch_paths(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    branches = {
        "V1": _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE"),
        "V2": _prepare_candidate(parent, "V2", "DROP_CANDIDATE"),
        "V3": _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE"),
    }

    inputs = json.loads(_run(
        "--workspace", str(parent), "comparison-inputs",
    ).stdout)

    assert inputs["candidate_ids"] == ["V1", "V2", "V3"]
    assert inputs["diversity_matrix"] == str(parent / "tmp/m1/diversity_matrix.md")
    for candidate_id, branch in branches.items():
        item = inputs["candidates"][candidate_id]
        assert item["workspace"] == str(branch)
        assert item["dossier"] == str(branch / "m1_candidate.md")
        assert item["novelty"] == str(branch / "novelty.md")
        assert item["receipt"] == str(parent / f"LSM/m1_branches/{candidate_id}.json")


def test_prepare_selection_writes_structured_candidate_template(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE")
    _prepare_candidate(parent, "V2", "DROP_CANDIDATE")
    _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE")

    result = json.loads(_run(
        "--workspace", str(parent), "prepare-selection",
    ).stdout)
    text = (parent / "tmp/m1/selection.md").read_text(encoding="utf-8")

    assert result["candidate_ids"] == ["V1", "V2", "V3"]
    for heading in (
        "## Decision Priorities",
        "## Candidate Comparison",
        "## Pairwise Dominance",
        "## Selection Decision",
        "## Residual Risks",
    ):
        assert heading in text
    assert "| V1 |" in text
    assert "| V2 |" in text
    assert "| V3 |" in text


def test_select_rejects_unfilled_selection_template(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE")
    _prepare_candidate(parent, "V2", "DROP_CANDIDATE")
    _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE")
    _run("--workspace", str(parent), "prepare-selection")

    rejected = _run(
        "--workspace", str(parent), "select",
        "--selected-candidate", "V3",
        "--rationale-file", "tmp/m1/selection.md",
        expected=2,
    )

    assert "still contains template placeholders" in rejected.stderr


def test_check_m1_wrapper_reports_pass(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    initialized = subprocess.run(
        [
            sys.executable,
            str(LSM_SCRIPT),
            "--workspace",
            str(parent),
            "init",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert initialized.returncode == 0, initialized.stderr
    store_path = parent / "LSM/state.json"
    state = json.loads(store_path.read_text(encoding="utf-8"))
    state["current_milestone"] = 1
    store_path.write_text(json.dumps(state), encoding="utf-8")
    (parent / "LSM/goal_contract.json").write_text(
        json.dumps({"approved": True, "verdict": "ACCEPT_GOAL"}),
        encoding="utf-8",
    )
    (parent / "LSM/milestone_1_gate.md").write_text(
        "# Milestone 1 Gate\n\nVerdict: ACCEPT_GOAL\n",
        encoding="utf-8",
    )

    result = json.loads(_run(
        "--workspace", str(parent), "check-m1",
    ).stdout)

    assert result["passed"] is True
    assert {finding["code"] for finding in result["findings"]} == {
        "goal_contract_present",
        "m1_gate_accept",
    }


def test_cli_aliases_and_default_paths(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE")
    _prepare_candidate(parent, "V2", "DROP_CANDIDATE")
    _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE")
    _write_rationale(parent)

    selected = json.loads(_run(
        "--workspace", str(parent), "select",
        "--candidate-id", "V3",
        "--selection-file", "tmp/m1/selection.md",
    ).stdout)

    assert selected["selected_candidate_id"] == "V3"


def test_status_before_initialization_is_nonfailing(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = json.loads(_run(
        "--workspace", str(workspace), "status",
    ).stdout)

    assert result["status"] == "not_initialized"
    assert result["workspace"] == str(workspace)


def test_branch_status_reports_terminal_readiness(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    child = parent / "subagents/V1"
    child.mkdir(parents=True)
    _run(
        "--workspace", str(child), "init-branch",
        "--parent-workspace", str(parent), "--candidate-id", "V1",
    )

    incomplete = json.loads(_run(
        "--workspace", str(child), "status",
    ).stdout)

    assert incomplete["terminal_ready"] is False
    assert "novelty.md" in incomplete["missing_terminal_artifacts"]
    assert incomplete["dossier_issue"] == "Missing m1_candidate.md"

    for relative in (
        "problem.md",
        "candidates.md",
        "selected.md",
        "novelty.md",
        "paper/references.bib",
    ):
        path = child / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("evidence\n", encoding="utf-8")
    dossier = "\n\n".join(
        f"## {heading}\n\nevidence" for heading in DOSSIER_HEADINGS
    )
    (child / "m1_candidate.md").write_text(dossier + "\n", encoding="utf-8")

    complete = json.loads(_run(
        "--workspace", str(child), "status",
    ).stdout)

    assert complete["terminal_ready"] is True
    assert complete["missing_terminal_artifacts"] == []
    assert complete["dossier_issue"] is None


def test_verify_selection_rejects_promoted_artifact_drift(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE")
    _prepare_candidate(parent, "V2", "DROP_CANDIDATE")
    _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE")
    _write_rationale(parent)
    _run(
        "--workspace", str(parent), "select",
        "--selected-candidate", "V3",
        "--rationale-file", "tmp/m1/selection.md",
    )
    (parent / "goal.md").write_text("changed\n", encoding="utf-8")

    rejected = _run(
        "--workspace", str(parent), "verify-selection",
        expected=2,
    )

    assert "Promoted artifact does not match selection" in rejected.stderr


def test_registry_selection_rejects_nonterminal_candidate(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE")
    _prepare_candidate(parent, "V2", "DROP_CANDIDATE")
    child = parent / "subagents/V3"
    child.mkdir(parents=True)
    _run(
        "--workspace", str(child), "init-branch",
        "--parent-workspace", str(parent), "--candidate-id", "V3",
    )
    _write_rationale(parent, selected="V1")

    rejected = _run(
        "--workspace", str(parent), "select",
        "--selected-candidate", "V1",
        "--rationale-file", "tmp/m1/selection.md",
        expected=2,
    )

    assert "Candidate V3 is not terminal" in rejected.stderr


def test_decide_rejects_unfilled_candidate_dossier_template(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    child = parent / "subagents/V1"
    child.mkdir(parents=True)
    _run(
        "--workspace", str(child), "init-branch",
        "--parent-workspace", str(parent), "--candidate-id", "V1",
    )
    (child / "m1_candidate.md").write_text(
        (child / "tmp/m1/candidate_dossier_template.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    rejected = _run(
        "--workspace", str(child), "decide",
        "--decision", "DROP_CANDIDATE",
        "--reason", "Template is not evidence",
        expected=2,
    )

    assert "still contains template placeholders" in rejected.stderr


def test_branch_init_rejects_workspace_outside_parent_subagents(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    external = tmp_path / "external"
    external.mkdir()

    rejected = _run(
        "--workspace", str(external),
        "init-branch",
        "--parent-workspace", str(parent),
        "--candidate-id", "V1",
        expected=2,
    )

    assert "must be allocated below" in rejected.stderr


def test_selection_rejects_missing_portfolio_candidate(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    candidates = [
        _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE"),
        _prepare_candidate(parent, "V2", "DROP_CANDIDATE"),
    ]
    rationale = _write_rationale(parent, selected="V1")
    command = ["--workspace", str(parent), "select"]
    for candidate in candidates:
        command.extend(["--candidate-workspace", str(candidate)])
    command.extend(["--selected-candidate", "V1", "--rationale-file", str(rationale)])

    rejected = _run(*command, expected=2)

    assert "must match the initialized portfolio" in rejected.stderr


def test_explicit_legacy_selection_repairs_missing_branch_receipts(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    candidates = [
        _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE"),
        _prepare_candidate(parent, "V2", "DROP_CANDIDATE"),
        _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE"),
    ]
    shutil.rmtree(parent / "LSM/m1_branches")
    _write_rationale(parent)
    command = ["--workspace", str(parent), "select"]
    for candidate in candidates:
        command.extend(["--candidate-workspace", str(candidate)])
    command.extend([
        "--selected-candidate", "V3",
        "--rationale-file", "tmp/m1/selection.md",
    ])

    selection = json.loads(_run(*command).stdout)

    assert set(selection["branch_receipts"]) == {"V1", "V2", "V3"}
    for candidate_id in ("V1", "V2", "V3"):
        assert (parent / f"LSM/m1_branches/{candidate_id}.json").is_file()


def test_selection_rejects_manifest_artifact_outside_m1_allowlist(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    candidates = [
        _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE"),
        _prepare_candidate(parent, "V2", "DROP_CANDIDATE"),
        _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE"),
    ]
    malicious = candidates[0] / "LSM/state.json"
    manifest_path = candidates[0] / "m1_candidate.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    import hashlib
    manifest["artifacts"].append({
        "path": "LSM/state.json",
        "size": malicious.stat().st_size,
        "sha256": hashlib.sha256(malicious.read_bytes()).hexdigest(),
    })
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    rationale = _write_rationale(parent)
    command = ["--workspace", str(parent), "select"]
    for candidate in candidates:
        command.extend(["--candidate-workspace", str(candidate)])
    command.extend(["--selected-candidate", "V3", "--rationale-file", str(rationale)])

    rejected = _run(*command, expected=2)

    assert "non-M1 artifact" in rejected.stderr


def test_selection_rejects_symlinked_destination_ancestor(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    candidates = [
        _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE"),
        _prepare_candidate(parent, "V2", "DROP_CANDIDATE"),
        _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE"),
    ]
    outside = tmp_path / "outside"
    outside.mkdir()
    (parent / "literature").symlink_to(outside, target_is_directory=True)
    rationale = _write_rationale(parent)
    command = ["--workspace", str(parent), "select"]
    for candidate in candidates:
        command.extend(["--candidate-workspace", str(candidate)])
    command.extend(["--selected-candidate", "V3", "--rationale-file", str(rationale)])

    rejected = _run(*command, expected=2)

    assert "Symlinks are not allowed in portfolio destinations" in rejected.stderr
    assert list(outside.iterdir()) == []


def test_selection_replay_repairs_partial_outputs(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    candidates = [
        _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE"),
        _prepare_candidate(parent, "V2", "DROP_CANDIDATE"),
        _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE"),
    ]
    rationale = _write_rationale(parent)
    command = ["--workspace", str(parent), "select"]
    for candidate in candidates:
        command.extend(["--candidate-workspace", str(candidate)])
    command.extend(["--selected-candidate", "V3", "--rationale-file", str(rationale)])
    first = json.loads(_run(*command).stdout)
    seed_manifest = parent / "LSM/m1_candidates/_parent_seed/manifest.json"
    seed_hash = seed_manifest.read_bytes()

    (parent / "topic.md").unlink()
    shutil.rmtree(parent / "LSM/m1_candidates/V3")
    portfolio_path = parent / "LSM/m1_portfolio.json"
    portfolio = json.loads(portfolio_path.read_text(encoding="utf-8"))
    portfolio["status"] = "initialized"
    portfolio_path.write_text(json.dumps(portfolio), encoding="utf-8")

    replay = json.loads(_run(*command).stdout)

    assert replay == first
    assert (parent / "topic.md").read_text(encoding="utf-8").startswith("# Topic V3")
    assert (parent / "LSM/m1_candidates/V3/manifest.json").is_file()
    assert seed_manifest.read_bytes() == seed_hash
    repaired = json.loads(portfolio_path.read_text(encoding="utf-8"))
    assert repaired["status"] == "selected"


def test_selection_replay_rejects_changed_candidate_manifest(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    candidates = [
        _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE"),
        _prepare_candidate(parent, "V2", "DROP_CANDIDATE"),
        _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE"),
    ]
    rationale = _write_rationale(parent)
    command = ["--workspace", str(parent), "select"]
    for candidate in candidates:
        command.extend(["--candidate-workspace", str(candidate)])
    command.extend(["--selected-candidate", "V3", "--rationale-file", str(rationale)])
    _run(*command)

    topic = candidates[2] / "topic.md"
    topic.write_text("# Topic V3\n\nChanged after selection.\n", encoding="utf-8")
    manifest_path = candidates[2] / "m1_candidate.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    import hashlib
    for artifact in manifest["artifacts"]:
        if artifact["path"] == "topic.md":
            artifact["size"] = topic.stat().st_size
            artifact["sha256"] = hashlib.sha256(topic.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    rejected = _run(*command, expected=2)

    assert "changed after M1 selection was frozen" in rejected.stderr


def test_concurrent_selection_calls_serialize_and_agree(tmp_path: Path) -> None:
    parent = _prepare_parent(tmp_path)
    candidates = [
        _prepare_candidate(parent, "V1", "ACCEPT_CANDIDATE"),
        _prepare_candidate(parent, "V2", "DROP_CANDIDATE"),
        _prepare_candidate(parent, "V3", "ACCEPT_CANDIDATE"),
    ]
    rationale = _write_rationale(parent)
    argv = [sys.executable, str(SCRIPT), "--workspace", str(parent), "select"]
    for candidate in candidates:
        argv.extend(["--candidate-workspace", str(candidate)])
    argv.extend(["--selected-candidate", "V3", "--rationale-file", str(rationale)])

    processes = [
        subprocess.Popen(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for _ in range(2)
    ]
    results = [process.communicate() + (process.returncode,) for process in processes]

    assert [returncode for _stdout, _stderr, returncode in results] == [0, 0]
    selections = [json.loads(stdout) for stdout, _stderr, _returncode in results]
    assert selections[0] == selections[1]
    assert selections[0]["selected_candidate_id"] == "V3"
    assert (parent / "LSM/m1_candidates/V3/manifest.json").is_file()
    assert (parent / "topic.md").read_text(encoding="utf-8").startswith("# Topic V3")
