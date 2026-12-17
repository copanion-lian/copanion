from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest
from PIL import Image

from copanion.research import (
    commit_transform,
    validate_contract_file,
)
from copanion.research import evidence as evidence_module
from copanion.research.contracts import (
    ContractArtifactPaths,
    canonical_contract_template,
)
from copanion.research.sampling import validate_sampling_manifests
from copanion.research.provenance import validate_provenance_manifests
from copanion.research.statistics import validate_statistics_manifest


_GENERATOR_PATH = (
    Path(__file__).parents[1]
    / "skills/research-experiment-run/scripts/generate_evidence_templates.py"
)
_GENERATOR_SPEC = importlib.util.spec_from_file_location(
    "research_evidence_template_generator",
    _GENERATOR_PATH,
)
assert _GENERATOR_SPEC is not None and _GENERATOR_SPEC.loader is not None
_GENERATOR_MODULE = importlib.util.module_from_spec(_GENERATOR_SPEC)
_GENERATOR_SPEC.loader.exec_module(_GENERATOR_MODULE)
write_evidence_templates = _GENERATOR_MODULE.write_evidence_templates

_EVIDENCE_ADAPTER_PATH = (
    Path(__file__).parents[1]
    / "skills/research-experiment-run/scripts/evidence_validation.py"
)
_EVIDENCE_ADAPTER_SPEC = importlib.util.spec_from_file_location(
    "research_evidence_validation",
    _EVIDENCE_ADAPTER_PATH,
)
assert (
    _EVIDENCE_ADAPTER_SPEC is not None
    and _EVIDENCE_ADAPTER_SPEC.loader is not None
)
_EVIDENCE_ADAPTER_MODULE = importlib.util.module_from_spec(
    _EVIDENCE_ADAPTER_SPEC
)
_EVIDENCE_ADAPTER_SPEC.loader.exec_module(_EVIDENCE_ADAPTER_MODULE)
validate_workspace_evidence = (
    _EVIDENCE_ADAPTER_MODULE.materialize_workspace_evidence
)

_CONSISTENCY_ADAPTER_PATH = (
    Path(__file__).parents[1]
    / "skills/research-experiment-run/scripts/"
    "result_consistency_evidence_verifier.py"
)
_CONSISTENCY_ADAPTER_SPEC = importlib.util.spec_from_file_location(
    "result_consistency_evidence_verifier",
    _CONSISTENCY_ADAPTER_PATH,
)
assert (
    _CONSISTENCY_ADAPTER_SPEC is not None
    and _CONSISTENCY_ADAPTER_SPEC.loader is not None
)
_CONSISTENCY_ADAPTER_MODULE = importlib.util.module_from_spec(
    _CONSISTENCY_ADAPTER_SPEC
)
_CONSISTENCY_ADAPTER_SPEC.loader.exec_module(_CONSISTENCY_ADAPTER_MODULE)
materialize_result_consistency = (
    _CONSISTENCY_ADAPTER_MODULE.materialize_workspace_result_consistency
)

_CLAIM_ADAPTER_PATH = (
    Path(__file__).parents[1]
    / "skills/research-result-analysis/scripts/claim_validation.py"
)
_CLAIM_ADAPTER_SPEC = importlib.util.spec_from_file_location(
    "research_claim_validation",
    _CLAIM_ADAPTER_PATH,
)
assert _CLAIM_ADAPTER_SPEC is not None and _CLAIM_ADAPTER_SPEC.loader is not None
_CLAIM_ADAPTER_MODULE = importlib.util.module_from_spec(_CLAIM_ADAPTER_SPEC)
_CLAIM_ADAPTER_SPEC.loader.exec_module(_CLAIM_ADAPTER_MODULE)
validate_workspace_claim_audit = (
    _CLAIM_ADAPTER_MODULE.validate_workspace_claim_audit
)
refresh_workspace_claim_bindings = (
    _CLAIM_ADAPTER_MODULE.refresh_workspace_claim_bindings
)

_BUDGET_ADAPTER_PATH = (
    Path(__file__).parents[1]
    / "skills/auto-research/scripts/budget_validation.py"
)
_BUDGET_ADAPTER_SPEC = importlib.util.spec_from_file_location(
    "auto_research_budget_validation",
    _BUDGET_ADAPTER_PATH,
)
assert (
    _BUDGET_ADAPTER_SPEC is not None
    and _BUDGET_ADAPTER_SPEC.loader is not None
)
_BUDGET_ADAPTER_MODULE = importlib.util.module_from_spec(_BUDGET_ADAPTER_SPEC)
_BUDGET_ADAPTER_SPEC.loader.exec_module(_BUDGET_ADAPTER_MODULE)
CombinedBudgetLedger = _BUDGET_ADAPTER_MODULE.CombinedBudgetLedger
validate_final_budget = _BUDGET_ADAPTER_MODULE.validate_final_budget

_PUBLICATION_ADAPTER_PATH = (
    Path(__file__).parents[1]
    / "skills/research-presentation-review/scripts/publication_validation.py"
)
_PUBLICATION_ADAPTER_SPEC = importlib.util.spec_from_file_location(
    "research_publication_validation",
    _PUBLICATION_ADAPTER_PATH,
)
assert (
    _PUBLICATION_ADAPTER_SPEC is not None
    and _PUBLICATION_ADAPTER_SPEC.loader is not None
)
_PUBLICATION_ADAPTER_MODULE = importlib.util.module_from_spec(
    _PUBLICATION_ADAPTER_SPEC
)
_PUBLICATION_ADAPTER_SPEC.loader.exec_module(_PUBLICATION_ADAPTER_MODULE)
run_layout_preflight = _PUBLICATION_ADAPTER_MODULE.run_layout_preflight
validate_layout_preflight = (
    _PUBLICATION_ADAPTER_MODULE.validate_layout_preflight
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")


def _write_jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows),
        encoding="utf-8",
    )


def test_research_library_does_not_own_workspace_layout_or_workflow_steps():
    source_root = Path(__file__).parents[1] / "src/copanion/research"
    forbidden = (
        "experiment/",
        "paper/",
        "deliverables/",
        "review/",
        "LSM/",
        ".copanion",
        "task.json",
        "argparse",
        "def main(",
        "stage9",
        "budget_spec",
        "orchestration",
        "allowed_language",
        "manuscripts",
        "paper_type",
        "auto-research",
        "SKILL_DIR",
    )

    for path in [*source_root.glob("*.py"), source_root / "README.md"]:
        text = path.read_text(encoding="utf-8")
        assert not any(token in text for token in forbidden), path


def test_evidence_inspection_does_not_materialize_coverage(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    report = tmp_path / "experiment/coverage_report.json"
    report.unlink(missing_ok=True)

    findings = _EVIDENCE_ADAPTER_MODULE.inspect_workspace_evidence_report(
        tmp_path
    )

    assert "coverage_report_stale" in _codes(findings)
    assert not report.exists()


def test_execution_manifest_reuses_duplicate_binding_checks(
    tmp_path: Path,
    monkeypatch,
):
    artifacts = tmp_path / "experiment/artifacts"
    artifacts.mkdir(parents=True)
    paths = {
        "task": artifacts / "task.json",
        "state": artifacts / "state.json",
        "config": artifacts / "config.json",
    }
    for path in paths.values():
        _write_json(path, {"path": path.name})
    hashes = {name: _sha256(path) for name, path in paths.items()}
    units = [
        {
            "task_instance_id": f"unit-{index}",
            "cell_id": "method",
            "evidence_mode": "response_only",
            "task_spec_path": "experiment/artifacts/task.json",
            "task_spec_sha256": hashes["task"],
            "initial_state_artifact": "experiment/artifacts/state.json",
            "initial_state_sha256": hashes["state"],
            "condition_config_path": "experiment/artifacts/config.json",
            "condition_config_sha256": hashes["config"],
        }
        for index in range(100)
    ]
    manifest = tmp_path / "experiment/execution_manifest.json"
    _write_json(manifest, {
        "schema_version": 1,
        "contract_sha256": "a" * 64,
        "evidence_mode": "response_only",
        "task_units": units,
    })
    original_sha256 = evidence_module._sha256
    calls: dict[Path, int] = {}

    def counted_sha256(path: Path) -> str:
        calls[path] = calls.get(path, 0) + 1
        return original_sha256(path)

    monkeypatch.setattr(evidence_module, "_sha256", counted_sha256)

    findings, indexed = evidence_module._validate_execution_manifest(
        tmp_path,
        "a" * 64,
        manifest,
    )

    assert findings == []
    assert len(indexed) == 100
    assert {path: calls.get(path, 0) for path in paths.values()} == {
        path: 1 for path in paths.values()
    }

    units[-1]["task_spec_sha256"] = "b" * 64
    _write_json(manifest, {
        "schema_version": 1,
        "contract_sha256": "a" * 64,
        "evidence_mode": "response_only",
        "task_units": units,
    })
    calls.clear()

    findings, _ = evidence_module._validate_execution_manifest(
        tmp_path,
        "a" * 64,
        manifest,
    )

    assert [finding.code for finding in findings] == [
        "task_unit_artifact_binding"
    ]
    assert calls[paths["task"]] == 2


def test_coverage_report_inputs_exclude_bulk_payload_and_history(tmp_path: Path):
    canonical = tmp_path / "experiment/execution_manifest.json"
    code = tmp_path / "code/metrics.py"
    excluded = [
        tmp_path / "experiment/data/dataset.csv",
        tmp_path / "experiment/raw/output.jsonl",
        tmp_path / "experiment/results/cases.jsonl",
        tmp_path / "experiment/results_archive/old.json",
        tmp_path / "experiment/tmp/scratch.json",
    ]
    nested_result = tmp_path / "experiment/results/results.jsonl"
    for path in [canonical, code, nested_result, *excluded]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name, encoding="utf-8")

    inputs = set(_EVIDENCE_ADAPTER_MODULE._report_inputs(tmp_path))

    assert canonical in inputs
    assert code in inputs
    assert nested_result in inputs
    assert not inputs.intersection(excluded)


def _base_contract() -> dict:
    return {
        "schema_version": 1,
        "paper_type": "empirical",
        "claims": [{
            "claim_id": "H1",
            "claim_text_sha256": "a" * 64,
            "comparison_ids": ["main"],
            "required_baseline_ids": ["prior"],
            "required_metric_ids": ["score"],
            "minimum_effect_rule": "method_better_than_all_required_baselines",
            "uncertainty_spec_id": "cluster_ci",
        }],
        "comparisons": [{
            "comparison_id": "main",
            "paired": True,
            "independent_unit": "item_id",
            "cluster_unit": "question_id",
            "sampling_spec_id": "sample",
            "required_cells": ["method"],
            "required_controls": ["prior"],
            "required_repetitions": 1,
        }],
        "metrics": [{
            "metric_id": "score",
            "direction": "higher",
            "range": [0.0, 1.0],
            "log_base": None,
            "implementation_test": "experiment/metric_tests/score.json",
        }],
        "cells": [{"cell_id": "method"}],
        "baselines": [{"baseline_id": "prior"}],
        "sampling_specs": [{
            "sampling_spec_id": "sample",
            "dataset_id": "dataset",
            "manifest": "experiment/sampling/dataset.json",
            "row_id_field": "row_id",
            "independent_unit_field": "item_id",
            "cluster_unit_field": "question_id",
            "minimum_unique_units": 2,
            "minimum_unique_clusters": 1,
        }],
        "uncertainty_specs": [{
            "uncertainty_spec_id": "cluster_ci",
            "comparison_id": "main",
            "metric_id": "score",
            "independent_unit": "item_id",
            "cluster_unit": "question_id",
            "method": "cluster_bootstrap",
            "minimum_resamples": 100,
            "confidence_level": 0.95,
            "null_value": 0.0,
            "effect_direction": "positive_is_better",
        }],
        "evaluator_specs": [],
        "parser_specs": [],
        "transformation_specs": [],
        "tuning_parameters": [],
        "budget_spec": {},
    }


def _seed_metric_test(workspace: Path) -> None:
    implementation = workspace / "code/metrics.py"
    implementation.parent.mkdir(parents=True, exist_ok=True)
    implementation.write_text("def score(value):\n    return float(value)\n", encoding="utf-8")
    fixtures = [{
        "name": "simple",
        "actual": 0.25,
        "expected": 0.25,
        "tolerance": 1e-12,
    }]
    raw_output = workspace / "experiment/metric_tests/score-output.json"
    _write_json(raw_output, {"status": "passed", "fixtures": fixtures})
    _write_json(workspace / "experiment/metric_tests/score.json", {
        "status": "passed",
        "exit_code": 0,
        "implementation_path": "code/metrics.py",
        "implementation_sha256": _sha256(implementation),
        "raw_output_path": "experiment/metric_tests/score-output.json",
        "raw_output_sha256": _sha256(raw_output),
        "passed_checks": [
            "hand_calculated",
            "declared_range",
            "degenerate_inputs",
            "normalization",
            "trivial_adversarial_differentiation",
        ],
        "declared_range": [0.0, 1.0],
        "log_base": None,
        "fixtures": fixtures,
    })


def _seed_execution_and_rows(workspace: Path, contract: dict) -> None:
    contract_path = workspace / "experiment/experiment_contract.json"
    _write_json(contract_path, contract)
    contract_hash = _sha256(contract_path)
    unit_ids = ["u1", "u2"]
    artifacts = workspace / "experiment/artifacts"
    task_spec = artifacts / "task.json"
    initial_state = artifacts / "initial-state.json"
    dataset = artifacts / "dataset.jsonl"
    _write_json(task_spec, {"acceptance": "score both units"})
    _write_json(initial_state, {"state": "clean"})
    _write_jsonl(dataset, [
        {"row_id": unit_id, "item_id": unit_id, "question_id": "q1"}
        for unit_id in unit_ids
    ])
    _write_json(workspace / "experiment/sampling/dataset.json", {
        "schema_version": 1,
        "sampling_spec_id": "sample",
        "population_artifact": "experiment/artifacts/dataset.jsonl",
        "population_sha256": _sha256(dataset),
        "population_row_count": 2,
        "selected_ids": unit_ids,
        "split_roles": {"final": unit_ids},
    })
    task_units = []
    for role in ("method", "prior"):
        config = artifacts / f"{role}-config.json"
        _write_json(config, {"role": role})
        for unit_id in unit_ids:
            task_units.append({
                "task_instance_id": unit_id,
                "cell_id": role if role == "method" else None,
                "baseline_id": role if role == "prior" else None,
                "condition": role,
                "evidence_mode": "response_only",
                "task_spec_path": "experiment/artifacts/task.json",
                "task_spec_sha256": _sha256(task_spec),
                "initial_state_artifact": "experiment/artifacts/initial-state.json",
                "initial_state_sha256": _sha256(initial_state),
                "condition_config_path": f"experiment/artifacts/{role}-config.json",
                "condition_config_sha256": _sha256(config),
            })
    _write_json(workspace / "experiment/execution_manifest.json", {
        "schema_version": 1,
        "contract_sha256": contract_hash,
        "evidence_mode": "response_only",
        "task_units": task_units,
    })
    rows = []
    metric_implementation = workspace / "code/metrics.py"
    metric_implementation.parent.mkdir(parents=True, exist_ok=True)
    metric_implementation.write_text("def score(value):\n    return float(value)\n", encoding="utf-8")
    for role in ("method", "prior"):
        config = artifacts / f"{role}-config.json"
        raw = workspace / f"experiment/raw/{role}.jsonl"
        receipt_path = workspace / f"experiment/receipts/{role}.json"
        score = 0.8 if role == "method" else 0.5
        _write_jsonl(raw, [
            {"item_id": unit_id, "output": role, "score": score}
            for unit_id in unit_ids
        ])
        _write_json(receipt_path, {"status": "completed", "role": role})
        rows.append({
            "contract_sha256": contract_hash,
            "claim_ids": ["H1"],
            "comparison_id": "main",
            "cell_id": role if role == "method" else None,
            "baseline_id": role if role == "prior" else None,
            "configuration_manifest": f"experiment/artifacts/{role}-config.json",
            "configuration_sha256": _sha256(config),
            "dataset_snapshot": "experiment/artifacts/dataset.jsonl",
            "dataset_snapshot_sha256": _sha256(dataset),
            "selected_unit_ids": unit_ids,
            "raw_output_manifest": f"experiment/raw/{role}.jsonl",
            "raw_output_sha256": _sha256(raw),
            "metric_implementation": "code/metrics.py",
            "metric_implementation_sha256": _sha256(metric_implementation),
            "execution_receipt": f"experiment/receipts/{role}.json",
            "execution_receipt_sha256": _sha256(receipt_path),
            "metric_ids": ["score"],
            "metrics": {"score": score},
            "metric_evidence": {"score": {
                "source": f"experiment/raw/{role}.jsonl",
                "reducer": "mean",
                "field": "score",
            }},
            "status": "completed",
            "evidence_mode": "response_only",
            "repetition": 1,
        })
    _write_jsonl(workspace / "experiment/results.jsonl", rows)
    assert materialize_result_consistency(workspace) == []
    statistics_code = workspace / "code/statistics.py"
    statistics_code.write_text("def interval(values):\n    return (0.0, 0.2)\n", encoding="utf-8")
    statistics_code_hash = _sha256(statistics_code)
    receipt = workspace / "experiment/statistics/cluster.json"
    _write_json(receipt, {
        "status": "passed",
        "method": "cluster_bootstrap",
        "source_sha256": _sha256(workspace / "experiment/results.jsonl"),
        "code_sha256": statistics_code_hash,
        "seed": 7,
        "resamples": 100,
        "confidence_level": 0.95,
        "null_value": 0.0,
        "point_estimate": 0.1,
        "interval": [0.0, 0.2],
    })
    _write_json(workspace / "experiment/statistics_manifest.json", {
        "schema_version": 1,
        "entries": [{
            "uncertainty_spec_id": "cluster_ci",
            "metric_id": "score",
            "comparison_id": "main",
            "independent_unit": "item_id",
            "cluster_unit": "question_id",
            "method": "cluster_bootstrap",
            "resamples": 100,
            "confidence_level": 0.95,
            "null_value": 0.0,
            "source_artifact": "experiment/results.jsonl",
            "source_sha256": _sha256(workspace / "experiment/results.jsonl"),
            "execution_receipt": "experiment/statistics/cluster.json",
            "execution_receipt_sha256": _sha256(receipt),
            "code_path": "code/statistics.py",
            "code_sha256": statistics_code_hash,
            "seed": 7,
            "point_estimate": 0.1,
            "interval": [0.0, 0.2],
        }],
    })
    _seed_metric_test(workspace)


def _replace_raw_case(workspace: Path, role: str, case: dict) -> None:
    raw = workspace / f"experiment/raw/{role}.jsonl"
    _write_jsonl(raw, [case])
    results_path = workspace / "experiment/results.jsonl"
    rows = [json.loads(line) for line in results_path.read_text().splitlines()]
    for row in rows:
        if row.get("raw_output_manifest") == f"experiment/raw/{role}.jsonl":
            row["raw_output_sha256"] = _sha256(raw)
    _write_jsonl(results_path, rows)
    _refresh_statistics_binding(workspace)


def _codes(findings) -> set[str]:
    return {finding.code for finding in findings if finding.severity == "block"}


def _provenance_paths(workspace: Path) -> dict[str, Path]:
    experiment = workspace / "experiment"
    return {
        "transformation_manifest": experiment / "transformation_manifest.jsonl",
        "parser_manifest": experiment / "parser_manifest.jsonl",
        "evaluator_manifest": experiment / "evaluator_manifest.jsonl",
    }


def _refresh_statistics_binding(workspace: Path) -> None:
    source = workspace / "experiment/results.jsonl"
    receipt_path = workspace / "experiment/statistics/cluster.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["source_sha256"] = _sha256(source)
    _write_json(receipt_path, receipt)
    manifest_path = workspace / "experiment/statistics_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["entries"][0]["source_sha256"] = _sha256(source)
    manifest["entries"][0]["execution_receipt_sha256"] = _sha256(receipt_path)
    _write_json(manifest_path, manifest)


def _comparison_receipt(workspace: Path) -> dict:
    path = workspace / "experiment/comparison_receipts/main.json"
    _write_json(path, {
        "schema_version": 1,
        "status": "passed",
        "contract_sha256": _sha256(workspace / "experiment/experiment_contract.json"),
        "coverage_report_sha256": _sha256(workspace / "experiment/coverage_report.json"),
        "comparison_id": "main",
        "metric_ids": ["score"],
    })
    return {
        "path": path.relative_to(workspace).as_posix(),
        "sha256": _sha256(path),
    }


def test_execution_manifest_schema_v2_accepts_response_only_units(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    manifest_path = tmp_path / "experiment/execution_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["schema_version"] = 2
    _write_json(manifest_path, manifest)

    findings, indexed = evidence_module._validate_execution_manifest(
        tmp_path,
        _sha256(tmp_path / "experiment/experiment_contract.json"),
        manifest_path,
    )

    assert findings == []
    assert len(indexed) == 4


def test_schema_v2_data_access_matches_generated_minimal_shape():
    execution = {
        "data_access": {
            "prediction_input_fields": ["question", "context"],
            "evaluation_only_fields": ["reference_answer"],
            "evaluation_fields_accessed_during_prediction": [],
        },
    }

    assert evidence_module._validate_v2_data_access(execution) is None


@pytest.mark.parametrize(
    ("data_access", "expected"),
    [
        (None, "requires data_access"),
        (
            {
                "prediction_input_fields": "question",
                "evaluation_only_fields": ["reference_answer"],
                "evaluation_fields_accessed_during_prediction": [],
            },
            "prediction_input_fields must be an array",
        ),
        (
            {
                "prediction_input_fields": ["question"],
                "evaluation_only_fields": ["reference_answer"],
                "evaluation_fields_accessed_during_prediction": [
                    "reference_answer"
                ],
            },
            "prediction accessed evaluation-only fields: reference_answer",
        ),
    ],
)
def test_schema_v2_data_access_rejects_invalid_minimal_shape(
    data_access,
    expected: str,
):
    issue = evidence_module._validate_v2_data_access({
        "data_access": data_access,
    })

    assert issue is not None
    assert expected in issue


def test_contract_rejects_unresolved_baseline(tmp_path: Path):
    contract = _base_contract()
    contract["baselines"] = []
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)

    contract_path = tmp_path / "experiment/experiment_contract.json"
    assert "contract_methods_missing" in _codes(validate_contract_file(contract_path))
    assert "claim_contract_unresolved" in _codes(validate_contract_file(contract_path))


def test_canonical_contract_template_is_exact_but_cannot_be_final(tmp_path: Path):
    contract = canonical_contract_template(ContractArtifactPaths(
        sampling_manifest="experiment/sampling/dataset.json",
        metric_test="experiment/metric_tests/primary_metric.json",
    ))
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    contract_path = tmp_path / "experiment/experiment_contract.json"
    findings = validate_contract_file(contract_path)

    assert "contract_template_unresolved" in _codes(findings)
    contract.pop("template")
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    assert validate_contract_file(contract_path) == []


def test_evidence_template_generator_covers_every_contract_role_and_spec(tmp_path: Path):
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": "c" * 64,
        "required_categories": ["orchestration", "local_compute"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)

    index_path = write_evidence_templates(tmp_path)

    generated = index_path.parent
    index = json.loads(index_path.read_text(encoding="utf-8"))
    execution = json.loads(
        (generated / "execution_manifest.template.json").read_text(encoding="utf-8")
    )
    result_rows = [
        json.loads(line)
        for line in (generated / "results.template.jsonl")
        .read_text(encoding="utf-8").splitlines()
    ]
    statistics = json.loads(
        (generated / "statistics_manifest.template.json").read_text(encoding="utf-8")
    )

    assert index["contract_sha256"] == _sha256(
        tmp_path / "experiment/experiment_contract.json"
    )
    assert {unit["condition"] for unit in execution["task_units"]} == {
        "method", "prior"
    }
    assert {
        row["cell_id"] or row["baseline_id"] for row in result_rows
    } == {"method", "prior"}
    assert all(
        row["metric_evidence"]["score"]["reducer"] == "mean"
        for row in result_rows
    )
    assert all(not any("sha" in key.lower() for key in row) for row in result_rows)
    assert statistics["entries"][0]["uncertainty_spec_id"] == "cluster_ci"
    assert (generated / "sampling/sample.template.json").is_file()
    assert (generated / "metric_tests/score.template.json").is_file()
    assert (generated / "metric_tests/score.raw.template.json").is_file()
    assert (generated / "statistics/cluster_ci.receipt.template.json").is_file()
    assert (generated / "budget/orchestration.event.template.json").is_file()
    assert (generated / "budget/local_compute.event.template.json").is_file()
    claim_audit = json.loads(
        (generated / "claim_audit.template.json").read_text(encoding="utf-8")
    )
    assert [row["claim_id"] for row in claim_audit["claims"]] == ["H1"]
    assert (generated / "comparison_receipts/main.template.json").is_file()


def test_evidence_template_regeneration_requires_force(tmp_path: Path):
    _write_json(tmp_path / "experiment/experiment_contract.json", _base_contract())
    index = write_evidence_templates(tmp_path)
    stale = index.parent / "stale-from-old-contract.json"
    stale.write_text("{}\n", encoding="utf-8")

    with pytest.raises(FileExistsError, match="--force"):
        write_evidence_templates(tmp_path)

    assert write_evidence_templates(tmp_path, force=True).is_file()
    assert not stale.exists()


@pytest.mark.parametrize("unsafe", [".", "experiment", "../outside"])
def test_evidence_template_generator_rejects_destructive_output_paths(
    tmp_path: Path, unsafe: str
):
    _write_json(tmp_path / "experiment/experiment_contract.json", _base_contract())
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("keep\n", encoding="utf-8")

    with pytest.raises(ValueError, match="output directory"):
        write_evidence_templates(tmp_path, unsafe, force=True)

    assert sentinel.read_text(encoding="utf-8") == "keep\n"
    assert (tmp_path / "experiment/experiment_contract.json").is_file()


def test_evidence_templates_cover_mixed_modes_evaluator_cardinality_and_metric_union(
    tmp_path: Path,
):
    contract = _base_contract()
    contract["claims"] = [
        contract["claims"][0],
        {
            "claim_id": "H2",
            "claim_text_sha256": "b" * 64,
            "comparison_ids": ["main"],
            "required_baseline_ids": ["prior"],
            "required_metric_ids": ["score2"],
            "minimum_effect_rule": "method_better_than_all_required_baselines",
            "uncertainty_spec_id": "cluster_ci_2",
            "required_evidence_mode": "end_to_end",
        },
    ]
    contract["metrics"].append({
        "metric_id": "score2",
        "direction": "lower",
        "range": [0.0, 1.0],
        "log_base": None,
        "implementation_test": "experiment/metric_tests/score2.json",
        "symmetric": True,
    })
    second = dict(contract["uncertainty_specs"][0])
    second.update({
        "uncertainty_spec_id": "cluster_ci_2",
        "metric_id": "score2",
    })
    contract["uncertainty_specs"].append(second)
    contract["evaluator_specs"] = [{
        "evaluator_spec_id": "audit",
        "minimum_unique_units": 3,
        "required_controls": ["single_judge", "rights_off"],
    }]
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)

    generated = write_evidence_templates(tmp_path).parent
    execution = json.loads(
        (generated / "execution_manifest.template.json").read_text(encoding="utf-8")
    )
    receipt = json.loads(
        (generated / "comparison_receipts/main.template.json").read_text(encoding="utf-8")
    )

    assert execution["evidence_mode"] == "end_to_end"
    assert all(unit["evidence_mode"] == "end_to_end" for unit in execution["task_units"])
    assert list((generated / "verifiers").glob("*.template.json"))
    assert set(receipt["metric_ids"]) == {"score", "score2"}
    assert len(list((generated / "provenance").glob("evaluator__*.template.json"))) == 6
    score2 = json.loads(
        (generated / "metric_tests/score2.template.json").read_text(encoding="utf-8")
    )
    assert "symmetry" in score2["passed_checks"]


def test_generated_parser_template_cannot_be_canonical_evidence(tmp_path: Path):
    contract = _base_contract()
    contract["parser_specs"] = [{
        "cell_id": "method",
        "maximum_fallback_rate": 0.05,
    }]
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    generated = write_evidence_templates(tmp_path).parent
    parser_row = json.loads(
        (generated / "provenance/parser__method.template.json").read_text(
            encoding="utf-8"
        )
    )
    _write_jsonl(tmp_path / "experiment/parser_manifest.jsonl", [parser_row])

    assert "parser_template_unresolved" in _codes(
        validate_provenance_manifests(
            tmp_path,
            contract,
            **_provenance_paths(tmp_path),
        )
    )


def test_generated_templates_do_not_change_coverage_digest(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    before = _sha256(tmp_path / "experiment/coverage_report.json")

    write_evidence_templates(tmp_path)
    assert validate_workspace_evidence(tmp_path) == []

    assert _sha256(tmp_path / "experiment/coverage_report.json") == before


def test_validation_marker_does_not_change_coverage_digest(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    before = _sha256(tmp_path / "experiment/coverage_report.json")

    _write_json(tmp_path / "experiment/.copanion_validation_state.json", {
        "status": "passed",
        "validated_at": 123.0,
    })
    assert validate_workspace_evidence(tmp_path) == []

    assert _sha256(tmp_path / "experiment/coverage_report.json") == before


def test_excluded_raw_output_mutation_invalidates_evidence(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []

    raw = tmp_path / "experiment/raw/method.jsonl"
    raw.write_text('{"item_id":"changed"}\n', encoding="utf-8")

    findings = _EVIDENCE_ADAPTER_MODULE.inspect_workspace_evidence_report(
        tmp_path
    )

    assert "row_provenance_stale" in _codes(findings)
    assert "coverage_report_stale" in _codes(findings)


@pytest.mark.parametrize(
    "failure_category",
    [
        None,
        "assertion_failure",
        "infra_error",
        "parser_failure",
        "test_failure",
        "timeout",
    ],
)
def test_completed_evidence_blocks_unresolved_raw_failures(
    tmp_path: Path,
    failure_category: str | None,
):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    case = {
        "item_id": "u1",
        "task_success": False,
        "validator_details": {"returncode": 1},
    }
    if failure_category is not None:
        case["failure_category"] = failure_category
    _replace_raw_case(tmp_path, "method", case)

    findings = validate_workspace_evidence(tmp_path)

    assert "raw_failure_unresolved" in _codes(findings)


def test_completed_evidence_allows_categorized_task_failure(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    _replace_raw_case(tmp_path, "method", {
        "item_id": "u1",
        "task_success": False,
        "failure_category": "task_failure",
        "validator_details": {"returncode": 1},
    })

    assert validate_workspace_evidence(tmp_path) == []


def test_completed_evidence_blocks_status_only_infrastructure_failure(
    tmp_path: Path,
):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    _replace_raw_case(tmp_path, "method", {
        "item_id": "u1",
        "status": "infra_error",
        "failure_category": "infra_error",
    })

    assert "raw_failure_unresolved" in _codes(
        validate_workspace_evidence(tmp_path)
    )


def test_legacy_results_remain_unverified_and_non_claim_bearing(tmp_path: Path):
    _write_jsonl(tmp_path / "experiment/results.jsonl", [{"score": 0.9}])

    findings = validate_workspace_evidence(tmp_path)

    assert [(finding.severity, finding.code) for finding in findings] == [
        ("info", "legacy_unverified")
    ]


def test_explicit_research_workspace_requires_empirical_contract(tmp_path: Path):
    (tmp_path / ".paper_type").write_text("research\n", encoding="utf-8")

    findings = _EVIDENCE_ADAPTER_MODULE.inspect_workspace_evidence(tmp_path)

    assert "experiment_contract_missing" in _codes(findings)


def test_evidence_inspection_rejects_symlinked_contract(tmp_path: Path):
    experiment = tmp_path / "experiment"
    experiment.mkdir()
    external = tmp_path / "external-contract.json"
    _write_json(external, _base_contract())
    (experiment / "experiment_contract.json").symlink_to(external)

    findings = _EVIDENCE_ADAPTER_MODULE.inspect_workspace_evidence(tmp_path)

    assert "evidence_input_unsafe" in _codes(findings)


def test_claim_inspection_rejects_symlinked_audit(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    external = tmp_path / "external-audit.json"
    _write_json(external, {"schema_version": 1, "claims": []})
    (tmp_path / "experiment/claim_audit.json").symlink_to(external)

    findings = validate_workspace_claim_audit(tmp_path)

    assert "claim_input_unsafe" in _codes(findings)


def test_evidence_omitted_baseline_and_response_only_deterministic_pass_block(tmp_path: Path):
    contract = _base_contract()
    contract["claims"][0]["required_evidence_mode"] = "end_to_end"
    _seed_execution_and_rows(tmp_path, contract)
    rows = [json.loads(line) for line in (tmp_path / "experiment/results.jsonl").read_text().splitlines()]
    rows = [row for row in rows if row.get("cell_id") == "method"]
    rows[0]["deterministic_pass"] = True
    _write_jsonl(tmp_path / "experiment/results.jsonl", rows)

    codes = _codes(validate_workspace_evidence(tmp_path))

    assert "experiment_coverage_incomplete" in codes
    assert "deterministic_pass_requires_end_to_end" in codes
    assert "claim_evidence_mode_mismatch" in codes
    assert (tmp_path / "experiment/coverage_report.json").is_file()


def test_excluded_required_row_does_not_satisfy_coverage(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    rows = [json.loads(line) for line in (tmp_path / "experiment/results.jsonl").read_text().splitlines()]
    next(row for row in rows if row.get("baseline_id") == "prior")["status"] = "excluded"
    _write_jsonl(tmp_path / "experiment/results.jsonl", rows)
    _refresh_statistics_binding(tmp_path)

    assert "experiment_coverage_incomplete" in _codes(
        validate_workspace_evidence(tmp_path)
    )


def test_historical_failed_row_does_not_poison_successful_repair(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    rows = [json.loads(line) for line in (tmp_path / "experiment/results.jsonl").read_text().splitlines()]
    failed = dict(next(row for row in rows if row.get("baseline_id") == "prior"))
    failed["status"] = "failed"
    rows.insert(1, failed)
    _write_jsonl(tmp_path / "experiment/results.jsonl", rows)
    _refresh_statistics_binding(tmp_path)

    findings = validate_workspace_evidence(tmp_path)

    assert not _codes(findings)
    assert any(finding.code == "failed_rows_retained" for finding in findings)


def test_result_role_must_belong_to_selected_comparison(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    rows = [json.loads(line) for line in (tmp_path / "experiment/results.jsonl").read_text().splitlines()]
    rows[0]["cell_id"] = "unplanned_method"
    _write_jsonl(tmp_path / "experiment/results.jsonl", rows)
    _refresh_statistics_binding(tmp_path)

    assert "row_method_role" in _codes(validate_workspace_evidence(tmp_path))


def test_result_row_must_match_each_cited_claim_contract(tmp_path: Path):
    contract = _base_contract()
    other = dict(contract["comparisons"][0])
    other["comparison_id"] = "other"
    contract["comparisons"].append(other)
    _seed_execution_and_rows(tmp_path, contract)
    rows = [
        json.loads(line)
        for line in (tmp_path / "experiment/results.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    rows[0]["comparison_id"] = "other"
    _write_jsonl(tmp_path / "experiment/results.jsonl", rows)
    _refresh_statistics_binding(tmp_path)

    assert "row_claim_comparison_mismatch" in _codes(
        validate_workspace_evidence(tmp_path)
    )


def test_end_to_end_lexical_verifier_is_rejected(tmp_path: Path):
    contract = _base_contract()
    contract["claims"][0]["required_evidence_mode"] = "end_to_end"
    _seed_execution_and_rows(tmp_path, contract)
    manifest_path = tmp_path / "experiment/execution_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["evidence_mode"] = "end_to_end"
    for index, unit in enumerate(manifest["task_units"]):
        unit["evidence_mode"] = "end_to_end"
        execution_relative = f"experiment/execution/u{index}.json"
        verifier_relative = f"experiment/verifiers/u{index}.json"
        final_relative = f"experiment/execution/u{index}-final.json"
        verifier_input_relative = f"experiment/verifiers/u{index}-input.json"
        verifier_output_relative = f"experiment/verifiers/u{index}-output.txt"
        _write_json(tmp_path / final_relative, {"changed": True, "unit": index})
        _write_json(tmp_path / verifier_input_relative, {"unit": index})
        output_path = tmp_path / verifier_output_relative
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text("PASS\n", encoding="utf-8")
        unit["execution_receipt"] = execution_relative
        unit["verifier_receipt"] = verifier_relative
        _write_json(tmp_path / execution_relative, {
            "initial_state_sha256": unit["initial_state_sha256"],
            "task_spec_sha256": unit["task_spec_sha256"],
            "condition_config_sha256": unit["condition_config_sha256"],
            "final_state_artifact": final_relative,
            "final_state_sha256": _sha256(tmp_path / final_relative),
            "started_at": "2026-01-01T00:00:00+00:00",
            "ended_at": "2026-01-01T00:00:01+00:00",
            "terminal_state": "completed",
        })
        _write_json(tmp_path / verifier_relative, {
            "verifier_type": "lexical",
            "status": "passed",
            "input_path": verifier_input_relative,
            "input_sha256": _sha256(tmp_path / verifier_input_relative),
            "final_state_sha256": _sha256(tmp_path / final_relative),
            "raw_output_path": verifier_output_relative,
            "raw_output_sha256": _sha256(output_path),
            "mandatory_requirements_checked": ["contains fix"],
        })
    _write_json(manifest_path, manifest)
    rows = [json.loads(line) for line in (tmp_path / "experiment/results.jsonl").read_text().splitlines()]
    for row in rows:
        row["evidence_mode"] = "end_to_end"
    _write_jsonl(tmp_path / "experiment/results.jsonl", rows)

    assert "verifier_receipt_invalid" in _codes(
        validate_workspace_evidence(tmp_path)
    )


def test_claim_audit_forbids_supported_when_baseline_or_uncertainty_fails(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    coverage = tmp_path / "experiment/coverage_report.json"
    comparison_receipt = _comparison_receipt(tmp_path)
    _write_json(tmp_path / "experiment/claim_audit.json", {
        "schema_version": 1,
        "contract_sha256": _sha256(tmp_path / "experiment/experiment_contract.json"),
        "coverage_report_sha256": _sha256(coverage),
        "claims": [{
            "claim_id": "H1",
            "status": "supported",
            "comparison_receipts": [comparison_receipt],
            "required_baselines_passed": False,
            "controls_passed": True,
            "metric_conformance_passed": True,
            "uncertainty_passed": False,
            "contradictory_results": ["prior wins"],
            "allowed_language": "exploratory observation only",
        }],
    })

    findings = validate_workspace_claim_audit(tmp_path)

    assert _codes(findings) == {"claim_support_forbidden"}


def test_claim_audit_reopens_when_result_inputs_change(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    coverage = tmp_path / "experiment/coverage_report.json"
    comparison_receipt = _comparison_receipt(tmp_path)
    _write_json(tmp_path / "experiment/claim_audit.json", {
        "schema_version": 1,
        "contract_sha256": _sha256(tmp_path / "experiment/experiment_contract.json"),
        "coverage_report_sha256": _sha256(coverage),
        "claims": [{
            "claim_id": "H1",
            "status": "qualified",
            "comparison_receipts": [comparison_receipt],
            "contradictory_results": [],
            "allowed_language": "qualified observation",
        }],
    })
    assert validate_workspace_claim_audit(tmp_path) == []

    rows = [json.loads(line) for line in (tmp_path / "experiment/results.jsonl").read_text().splitlines()]
    rows[0]["metrics"]["score"] = 0.1
    _write_jsonl(tmp_path / "experiment/results.jsonl", rows)
    _refresh_statistics_binding(tmp_path)

    assert "claim_evidence_invalid" in _codes(
        validate_workspace_claim_audit(tmp_path)
    )


def test_claim_language_matches_rendered_tex_not_raw_source(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    comparison_receipt = _comparison_receipt(tmp_path)
    allowed = (
        "Subject-aware 95% uncertainty was about 1.13x wider, "
        "so the result remains qualified."
    )
    _write_json(tmp_path / "experiment/claim_audit.json", {
        "schema_version": 1,
        "contract_sha256": _sha256(
            tmp_path / "experiment/experiment_contract.json"
        ),
        "coverage_report_sha256": _sha256(
            tmp_path / "experiment/coverage_report.json"
        ),
        "claims": [{
            "claim_id": "H1",
            "status": "qualified",
            "comparison_receipts": [comparison_receipt],
            "contradictory_results": [],
            "allowed_language": allowed,
        }],
    })
    manuscript = tmp_path / "paper/main.tex"
    manuscript.parent.mkdir(parents=True, exist_ok=True)
    manuscript.write_text(
        r"Subject-aware 95\% uncertainty was about $1.13\times$ wider, "
        "so the result remains qualified.\n",
        encoding="utf-8",
    )

    assert validate_workspace_claim_audit(tmp_path) == []

    manuscript.write_text(
        r"\begin{document}"
        r"\newcommand{\HiddenClaim}{Subject-aware 95\% uncertainty was "
        r"about $1.13\times$ wider, so the result remains qualified.}"
        r"Different rendered prose.\end{document}",
        encoding="utf-8",
    )
    assert "claim_language_not_enforced" in _codes(
        validate_workspace_claim_audit(tmp_path)
    )


def test_claim_language_must_be_visible_in_final_pdf(tmp_path: Path):
    import shutil
    import pymupdf

    if not shutil.which("pdftotext"):
        pytest.skip("pdftotext is required for rendered claim validation")
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    comparison_receipt = _comparison_receipt(tmp_path)
    allowed = "The qualified claim must be visible to readers."
    _write_json(tmp_path / "experiment/claim_audit.json", {
        "schema_version": 1,
        "contract_sha256": _sha256(
            tmp_path / "experiment/experiment_contract.json"
        ),
        "coverage_report_sha256": _sha256(
            tmp_path / "experiment/coverage_report.json"
        ),
        "claims": [{
            "claim_id": "H1",
            "status": "qualified",
            "comparison_receipts": [comparison_receipt],
            "contradictory_results": [],
            "allowed_language": allowed,
        }],
    })
    manuscript = tmp_path / "paper/main.tex"
    manuscript.parent.mkdir(parents=True, exist_ok=True)
    manuscript.write_text(
        r"\begin{document}\phantom{The qualified claim must be visible to "
        r"readers.}Different rendered prose.\end{document}",
        encoding="utf-8",
    )
    pdf = tmp_path / "deliverables/paper.pdf"
    pdf.parent.mkdir(parents=True)
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "Different rendered prose.")
    document.save(pdf)
    document.close()

    assert "claim_language_not_enforced" in _codes(
        validate_workspace_claim_audit(tmp_path)
    )


def test_claim_binding_refresh_rebinds_stable_semantic_audit(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    comparison_receipt = _comparison_receipt(tmp_path)
    _write_json(tmp_path / "experiment/claim_audit.json", {
        "schema_version": 1,
        "contract_sha256": _sha256(
            tmp_path / "experiment/experiment_contract.json"
        ),
        "coverage_report_sha256": _sha256(
            tmp_path / "experiment/coverage_report.json"
        ),
        "claims": [{
            "claim_id": "H1",
            "status": "qualified",
            "comparison_receipts": [comparison_receipt],
            "contradictory_results": [],
            "allowed_language": "qualified observation",
        }],
    })
    _write_json(tmp_path / "experiment/additional_audit_input.json", {"v": 1})
    assert validate_workspace_evidence(tmp_path) == []
    assert "claim_audit_coverage_stale" in _codes(
        validate_workspace_claim_audit(tmp_path)
    )

    refresh_workspace_claim_bindings(tmp_path)

    assert validate_workspace_claim_audit(tmp_path) == []


def test_claim_binding_refresh_preflights_every_receipt(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    valid_binding = _comparison_receipt(tmp_path)
    valid_path = tmp_path / valid_binding["path"]
    original = valid_path.read_bytes()
    invalid_path = tmp_path / "experiment/comparison_receipts/invalid.json"
    _write_json(invalid_path, {"status": "failed"})
    _write_json(tmp_path / "experiment/claim_audit.json", {
        "schema_version": 1,
        "contract_sha256": "0" * 64,
        "coverage_report_sha256": "0" * 64,
        "claims": [{
            "claim_id": "H1",
            "status": "qualified",
            "comparison_receipts": [
                valid_binding,
                {
                    "path": invalid_path.relative_to(tmp_path).as_posix(),
                    "sha256": _sha256(invalid_path),
                },
            ],
            "contradictory_results": [],
            "allowed_language": "qualified observation",
        }],
    })

    with pytest.raises(ValueError, match="not passed"):
        refresh_workspace_claim_bindings(tmp_path)

    assert valid_path.read_bytes() == original


def test_claim_binding_refresh_rejects_symlinked_receipt_directory(
    tmp_path: Path,
):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    receipt_directory = tmp_path / "experiment/comparison_receipts"
    receipt_directory.mkdir(parents=True, exist_ok=True)
    external = tmp_path / "external-receipts"
    external.mkdir()
    receipt = external / "main.json"
    _write_json(receipt, {"status": "passed"})
    receipt_directory.rmdir()
    receipt_directory.symlink_to(external, target_is_directory=True)
    _write_json(tmp_path / "experiment/claim_audit.json", {
        "schema_version": 1,
        "contract_sha256": "0" * 64,
        "coverage_report_sha256": "0" * 64,
        "claims": [{
            "claim_id": "H1",
            "status": "qualified",
            "comparison_receipts": [{
                "path": "experiment/comparison_receipts/main.json",
                "sha256": _sha256(receipt),
            }],
            "contradictory_results": [],
            "allowed_language": "qualified observation",
        }],
    })
    original = receipt.read_bytes()

    with pytest.raises(ValueError, match="directory contains a symlink"):
        refresh_workspace_claim_bindings(tmp_path)

    assert receipt.read_bytes() == original


def test_claim_binding_refresh_rejects_symlinked_audit(tmp_path: Path):
    contract = _base_contract()
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    external = tmp_path / "external-audit.json"
    _write_json(external, {"claims": []})
    audit_path = tmp_path / "experiment/claim_audit.json"
    audit_path.symlink_to(external)
    original = external.read_bytes()

    with pytest.raises(ValueError, match="claim audit path contains a symlink"):
        refresh_workspace_claim_bindings(tmp_path)

    assert external.read_bytes() == original


def test_metric_fixture_rejects_double_normalization(tmp_path: Path):
    from copanion.research.metrics import validate_metric_conformance

    contract = _base_contract()
    _seed_metric_test(tmp_path)
    receipt_path = tmp_path / "experiment/metric_tests/score.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["fixtures"][0].update({
        "name": "base2_jsd",
        "actual": 0.4486,
        "expected": 0.3110,
        "tolerance": 1e-4,
    })
    _write_json(receipt_path, receipt)

    assert "metric_fixture_failed" in _codes(validate_metric_conformance(tmp_path, contract))


def test_clustered_sampling_and_row_bootstrap_are_rejected(tmp_path: Path):
    population = []
    for index in range(120):
        population.append({
            "row_id": f"r{index}",
            "item_id": f"u{index}",
            "question_id": "q0" if index < 58 else f"q{1 + (index % 6)}",
            "entropy": "high",
        })
    _write_jsonl(tmp_path / "data/population.jsonl", population)
    contract = _base_contract()
    contract["sampling_specs"] = [{
        "sampling_spec_id": "sample",
        "dataset_id": "d",
        "manifest": "experiment/sampling/d.json",
        "row_id_field": "row_id",
        "independent_unit_field": "item_id",
        "cluster_unit_field": "question_id",
        "stratum_fields": ["entropy"],
        "stratum_targets": {"entropy": {"low": 40, "mid": 40, "high": 40}},
        "minimum_unique_units": 100,
        "minimum_unique_clusters": 20,
        "maximum_cluster_share": 0.25,
    }]
    _write_json(tmp_path / "experiment/sampling/d.json", {
        "schema_version": 1,
        "sampling_spec_id": "sample",
        "population_artifact": "data/population.jsonl",
        "population_sha256": _sha256(tmp_path / "data/population.jsonl"),
        "population_row_count": 120,
        "selected_ids": [row["row_id"] for row in population],
        "split_roles": {},
    })
    source = tmp_path / "experiment/results.jsonl"
    _write_jsonl(source, [{"score": 0.1}])
    receipt = tmp_path / "experiment/stat.json"
    _write_json(receipt, {"point_estimate": 0.1, "interval": [0.0, 0.2]})
    _write_json(tmp_path / "experiment/statistics_manifest.json", {
        "schema_version": 1,
        "entries": [{
            "uncertainty_spec_id": "cluster_ci",
            "independent_unit": "item_id",
            "cluster_unit": "question_id",
            "method": "row_bootstrap",
            "resamples": 100,
            "source_artifact": "experiment/results.jsonl",
            "source_sha256": _sha256(source),
            "execution_receipt": "experiment/stat.json",
            "point_estimate": 0.1,
            "interval": [0.0, 0.2],
        }],
    })

    sampling_codes = _codes(validate_sampling_manifests(tmp_path, contract))
    statistics_codes = _codes(validate_statistics_manifest(
        tmp_path,
        contract,
        tmp_path / "experiment/statistics_manifest.json",
    ))

    assert {"sampling_information_insufficient", "sampling_cluster_concentration", "sampling_strata_mismatch"} <= sampling_codes
    assert "statistics_dependence_mismatch" in statistics_codes


def test_split_overlap_is_computed_on_independent_units(tmp_path: Path):
    rows = [
        {"row_id": "t1", "item_id": "shared", "question_id": "q1"},
        {"row_id": "f1", "item_id": "shared", "question_id": "q1"},
    ]
    _write_jsonl(tmp_path / "data/p.jsonl", rows)
    contract = _base_contract()
    contract["sampling_specs"] = [{
        "sampling_spec_id": "split",
        "dataset_id": "d",
        "manifest": "experiment/sampling/d.json",
        "row_id_field": "row_id",
        "independent_unit_field": "item_id",
        "cluster_unit_field": "question_id",
        "disjoint_split_roles": ["tune", "final"],
    }]
    _write_json(tmp_path / "experiment/sampling/d.json", {
        "schema_version": 1,
        "sampling_spec_id": "split",
        "population_artifact": "data/p.jsonl",
        "population_sha256": _sha256(tmp_path / "data/p.jsonl"),
        "population_row_count": 2,
        "selected_ids": ["t1", "f1"],
        "split_roles": {"tune": ["t1"], "final": ["f1"]},
    })

    assert "sampling_split_overlap" in _codes(validate_sampling_manifests(tmp_path, contract))


def test_sampling_rejects_duplicate_population_and_selection_ids(tmp_path: Path):
    rows = [
        {"row_id": "r1", "item_id": "u1", "question_id": "q1"},
        {"row_id": "r1", "item_id": "u2", "question_id": "q2"},
    ]
    _write_jsonl(tmp_path / "data/p.jsonl", rows)
    contract = _base_contract()
    contract["sampling_specs"] = [{
        "sampling_spec_id": "duplicates",
        "dataset_id": "d",
        "manifest": "experiment/sampling/d.json",
        "row_id_field": "row_id",
        "independent_unit_field": "item_id",
        "cluster_unit_field": "question_id",
    }]
    _write_json(tmp_path / "experiment/sampling/d.json", {
        "schema_version": 1,
        "sampling_spec_id": "duplicates",
        "population_artifact": "data/p.jsonl",
        "population_sha256": _sha256(tmp_path / "data/p.jsonl"),
        "population_row_count": 2,
        "selected_ids": ["r1", "r1"],
        "split_roles": {},
    })

    assert "sampling_population_ids_invalid" in _codes(
        validate_sampling_manifests(tmp_path, contract)
    )


def test_transform_cache_conflict_is_rejected(tmp_path: Path):
    cache = tmp_path / "cache"
    first = {"output_sha256": "a" * 64}
    assert commit_transform(cache, "same-key", first).is_file()
    assert commit_transform(cache, "same-key", first).is_file()
    with pytest.raises(ValueError, match="conflicting immutable transform"):
        commit_transform(cache, "same-key", {"output_sha256": "b" * 64})


def test_provenance_blocks_fallback_regenerated_judge_and_parser(tmp_path: Path):
    contract = _base_contract()
    contract.update({
        "transformation_specs": [{"transformation_spec_id": "zh"}],
        "parser_specs": [{"cell_id": "method", "maximum_fallback_rate": 0.05}],
        "evaluator_specs": [{
            "evaluator_spec_id": "audit",
            "minimum_unique_units": 2,
            "required_controls": ["rights_off"],
        }],
    })
    _write_jsonl(tmp_path / "experiment/transformation_manifest.jsonl", [{
        "transform_id": "t1",
        "transform_key": "k",
        "source_sha256": "a" * 64,
        "output_sha256": "a" * 64,
        "status": "fallback",
        "canonical_eligible": True,
    }])
    _write_jsonl(tmp_path / "experiment/parser_manifest.jsonl", [{
        "cell_id": "method",
        "strategy": "first_numbers",
        "fallback": True,
        "headline_eligible": True,
    }])
    _write_jsonl(tmp_path / "experiment/evaluator_manifest.jsonl", [{
        "evaluator_spec_id": "audit",
        "source_item_id": "i1",
        "primary_target_response_sha256": "a" * 64,
        "audit_target_response_sha256": "b" * 64,
        "control_id": "single_judge",
    }])

    codes = _codes(validate_provenance_manifests(
        tmp_path,
        contract,
        **_provenance_paths(tmp_path),
    ))

    assert {"transform_silent_fallback", "parser_positional_invalid", "parser_fallback_exceeded", "evaluator_target_regenerated", "evaluator_coverage_insufficient", "evaluator_controls_missing"} <= codes


def _budget_identity(workspace: Path) -> tuple[str, str, str, str]:
    logical_task_uuid = "a" * 32
    budget_id = "b" * 32
    request = "budgeted research task"
    request_hash = hashlib.sha256(request.encode("utf-8")).hexdigest()
    _write_json(workspace / "task.json", {
        "task_id": "T001",
        "logical_task_uuid": logical_task_uuid,
        "initial_request": request,
        "time_awareness": {"ledger_id": budget_id},
    })
    workspace_id = hashlib.sha256(str(workspace.resolve()).encode("utf-8")).hexdigest()
    return logical_task_uuid, workspace_id, budget_id, request_hash


def _budget_event(workspace: Path, request_id: str, *, cost=1.0) -> dict:
    logical_task_uuid, workspace_id, budget_id, _ = _budget_identity(workspace)
    receipt = workspace / f"receipts/{request_id}.json"
    _write_json(receipt, {"provider_request_id": request_id, "cost": cost})
    return {
        "logical_task_uuid": logical_task_uuid,
        "workspace_id": workspace_id,
        "budget_id": budget_id,
        "category": "subject_generation",
        "provider": "provider",
        "model": "model",
        "provider_request_id": request_id,
        "prompt_tokens": 10,
        "cached_tokens": 0,
        "completion_tokens": 5,
        "reasoning_tokens": 0,
        "billed_cost": cost,
        "estimated_cost": None,
        "pricing_table_id": "rates-v1",
        "started_at": "2026-01-01T00:00:00+00:00",
        "ended_at": "2026-01-01T00:00:01+00:00",
        "source_receipt": receipt.relative_to(workspace).as_posix(),
        "artifact_sha256": _sha256(receipt),
    }


def _append_generic_usage(workspace: Path, request_id: str = "orchestration-request") -> None:
    from copanion.core.usage_ledger import append_usage_event

    logical_task_uuid, workspace_id, _, _ = _budget_identity(workspace)
    append_usage_event(workspace / ".copanion/usage/events.jsonl", {
        "logical_task_uuid": logical_task_uuid,
        "task_id": "T001",
        "workspace_id": workspace_id,
        "provider": "provider",
        "model": "model",
        "provider_request_id": request_id,
        "prompt_tokens": 20,
        "cached_tokens": 0,
        "completion_tokens": 5,
        "reasoning_tokens": 0,
        "estimated_cost": 0.02,
    })


def test_combined_budget_deduplicates_and_reconciles_current_ledger(tmp_path: Path):
    _, _, _, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    _append_generic_usage(tmp_path)
    ledger = CombinedBudgetLedger(tmp_path)
    ledger.append(_budget_event(tmp_path, "req-1"))
    duplicate = _budget_event(tmp_path, "req-1")
    duplicate["category"] = "orchestration"
    duplicate["ended_at"] = "2026-01-01T00:00:02+00:00"
    ledger.append(duplicate)
    final = ledger.reconcile(ceiling_usd=10.0, user_request_sha256=request_hash)

    assert final["event_count"] == 2
    assert final["total_spend_usd"] == 1.02
    assert validate_final_budget(tmp_path) == []

    ledger.append(_budget_event(tmp_path, "req-2"))
    assert "budget_final_mismatch" in _codes(validate_final_budget(tmp_path))


def test_unpriced_budget_event_cannot_claim_exact_reconciliation(tmp_path: Path):
    _, _, _, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    _append_generic_usage(tmp_path)
    ledger = CombinedBudgetLedger(tmp_path)
    event = _budget_event(tmp_path, "req-unpriced", cost=None)
    ledger.append(event)
    final = ledger.reconcile(ceiling_usd=10.0, user_request_sha256=request_hash)

    assert final["reconciliation_status"] == "unpriced"
    assert "budget_not_reconciled" in _codes(validate_final_budget(tmp_path))


def test_budget_validation_recomputes_forged_totals(tmp_path: Path):
    _, _, _, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    _append_generic_usage(tmp_path)
    ledger = CombinedBudgetLedger(tmp_path)
    ledger.append(_budget_event(tmp_path, "subject", cost=9.0))
    ledger.reconcile(ceiling_usd=10.0, user_request_sha256=request_hash)
    final = json.loads(ledger.final_path.read_text(encoding="utf-8"))
    final.update({"total_spend_usd": 0.0, "exact_spend_usd": 0.0})
    _write_json(ledger.final_path, final)

    assert "budget_final_mismatch" in _codes(validate_final_budget(tmp_path))


def test_budget_validation_rejects_tampered_source_receipt(tmp_path: Path):
    _, _, _, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    _append_generic_usage(tmp_path)
    ledger = CombinedBudgetLedger(tmp_path)
    event = _budget_event(tmp_path, "subject", cost=0.2)
    ledger.append(event)
    ledger.reconcile(ceiling_usd=10.0, user_request_sha256=request_hash)
    (tmp_path / event["source_receipt"]).write_text("tampered\n", encoding="utf-8")

    assert "budget_final_invalid" in _codes(validate_final_budget(tmp_path))


@pytest.mark.parametrize("budget_spec", [None, {"combined_ceiling_usd": -1}])
def test_final_budget_rejects_malformed_budget_policy(
    tmp_path: Path,
    budget_spec,
):
    contract = _base_contract()
    contract["budget_spec"] = budget_spec
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)

    assert "budget_spec_invalid" in _codes(validate_final_budget(tmp_path))


def test_budget_validation_rejects_forged_negative_ledger_cost(tmp_path: Path):
    _, _, _, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    ledger = CombinedBudgetLedger(tmp_path)
    ledger.append(_budget_event(tmp_path, "forged", cost=1.0))
    event = json.loads(ledger.events_path.read_text(encoding="utf-8"))
    event["billed_cost"] = -5.0
    event["event_sha256"] = hashlib.sha256(
        _BUDGET_ADAPTER_MODULE._canonical({
            key: value for key, value in event.items() if key != "event_sha256"
        })
    ).hexdigest()
    ledger.events_path.write_text(json.dumps(event) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="billed_cost must be non-negative"):
        ledger.reconcile(ceiling_usd=10.0, user_request_sha256=request_hash)


def test_budget_append_normalizes_numeric_string_cost(tmp_path: Path):
    _, _, _, request_hash = _budget_identity(tmp_path)
    event = _budget_event(tmp_path, "numeric-string", cost=1.25)
    event["billed_cost"] = "1.25"
    ledger = CombinedBudgetLedger(tmp_path)

    appended = ledger.append(event)
    final = ledger.reconcile(
        ceiling_usd=10.0,
        user_request_sha256=request_hash,
    )

    assert appended["billed_cost"] == 1.25
    assert final["total_spend_usd"] == 1.25


def test_budget_reads_legacy_numeric_string_cost(tmp_path: Path):
    _, _, _, request_hash = _budget_identity(tmp_path)
    ledger = CombinedBudgetLedger(tmp_path)
    ledger.append(_budget_event(tmp_path, "legacy-string", cost=1.25))
    event = json.loads(ledger.events_path.read_text(encoding="utf-8"))
    event["billed_cost"] = "1.25"
    event["event_sha256"] = hashlib.sha256(
        _BUDGET_ADAPTER_MODULE._canonical({
            key: value for key, value in event.items() if key != "event_sha256"
        })
    ).hexdigest()
    ledger.events_path.write_text(json.dumps(event) + "\n", encoding="utf-8")

    final = ledger.reconcile(
        ceiling_usd=10.0,
        user_request_sha256=request_hash,
    )

    assert final["total_spend_usd"] == 1.25


def test_budget_import_rejects_unsafe_usage_event_id(tmp_path: Path):
    from copanion.core.usage_ledger import append_usage_event

    logical_task_uuid, workspace_id, _, _ = _budget_identity(tmp_path)
    append_usage_event(tmp_path / ".copanion/usage/events.jsonl", {
        "event_id": "../../../../escaped-budget-receipt",
        "logical_task_uuid": logical_task_uuid,
        "task_id": "T001",
        "workspace_id": workspace_id,
        "provider": "provider",
        "model": "model",
        "provider_request_id": "unsafe-event",
        "prompt_tokens": 1,
        "completion_tokens": 1,
        "estimated_cost": 0.01,
    })

    with pytest.raises(ValueError, match="event_id is unsafe"):
        CombinedBudgetLedger(tmp_path).import_orchestration_usage()

    assert not (tmp_path.parent / "escaped-budget-receipt.json").exists()


def test_budget_ledger_rejects_symlinked_storage_root(tmp_path: Path):
    external = tmp_path / "external-budget"
    external.mkdir()
    copanion_dir = tmp_path / ".copanion"
    copanion_dir.mkdir()
    (copanion_dir / "budget").symlink_to(external, target_is_directory=True)

    with pytest.raises(ValueError, match="storage contains a symlink"):
        CombinedBudgetLedger(tmp_path).append(
            _budget_event(tmp_path, "symlink-root")
        )

    assert not list(external.iterdir())


def test_budget_import_rejects_symlinked_receipt_directory(tmp_path: Path):
    _budget_identity(tmp_path)
    _append_generic_usage(tmp_path)
    budget_root = tmp_path / ".copanion/budget"
    budget_root.mkdir(parents=True)
    external = tmp_path / "external-receipts"
    external.mkdir()
    (budget_root / "receipts").symlink_to(external, target_is_directory=True)

    with pytest.raises(ValueError, match="source receipt contains a symlink"):
        CombinedBudgetLedger(tmp_path).import_orchestration_usage()

    assert not list(external.iterdir())


def test_budget_validation_rejects_foreign_task_event(tmp_path: Path):
    _, _, _, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    _append_generic_usage(tmp_path)
    ledger = CombinedBudgetLedger(tmp_path)
    foreign = _budget_event(tmp_path, "foreign", cost=0.1)
    foreign["logical_task_uuid"] = "f" * 32
    ledger.append(foreign)
    ledger.reconcile(ceiling_usd=10.0, user_request_sha256=request_hash)

    assert "budget_event_identity_mismatch" in _codes(validate_final_budget(tmp_path))


def test_combined_budget_imports_generic_orchestration_usage_once(tmp_path: Path):
    _, _, _, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    _append_generic_usage(tmp_path)
    ledger = CombinedBudgetLedger(tmp_path)
    ledger.append(_budget_event(tmp_path, "subject-request", cost=0.25))

    first = ledger.reconcile(ceiling_usd=10.0, user_request_sha256=request_hash)
    second = ledger.reconcile(ceiling_usd=10.0, user_request_sha256=request_hash)

    assert first["event_count"] == second["event_count"] == 2
    assert set(second["spend_by_category"]) == {"orchestration", "subject_generation"}
    assert validate_final_budget(tmp_path) == []


def test_budget_bulk_import_reads_existing_ledger_once_per_batch(
    tmp_path: Path, monkeypatch
):
    _budget_identity(tmp_path)
    for index in range(25):
        _append_generic_usage(tmp_path, f"orchestration-{index}")
    ledger = CombinedBudgetLedger(tmp_path)
    original_events = ledger._events
    calls = 0

    def counted_events():
        nonlocal calls
        calls += 1
        return original_events()

    monkeypatch.setattr(ledger, "_events", counted_events)

    assert ledger.import_orchestration_usage() == 25
    assert calls == 2
    assert len(original_events()) == 25


def test_budget_recovers_completed_clock_identity_after_reference_removed(
    tmp_path: Path,
):
    logical_task_uuid, _, budget_id, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    ledger = CombinedBudgetLedger(tmp_path)
    ledger.append(_budget_event(tmp_path, "subject-request", cost=0.25))
    _append_generic_usage(tmp_path, "terminal-response")
    task = json.loads((tmp_path / "task.json").read_text(encoding="utf-8"))
    task.pop("time_awareness")
    _write_json(tmp_path / "task.json", task)

    final = ledger.reconcile(
        ceiling_usd=10.0,
        user_request_sha256=request_hash,
    )

    events = ledger._events()
    assert final["event_count"] == 2
    assert {event["budget_id"] for event in events} == {budget_id}
    assert logical_task_uuid != budget_id
    assert validate_final_budget(tmp_path) == []


def test_budget_accepts_legacy_fallback_alias_after_reference_removed(
    tmp_path: Path,
):
    logical_task_uuid, _, budget_id, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    ledger = CombinedBudgetLedger(tmp_path)
    ledger.append(_budget_event(tmp_path, "canonical", cost=0.25))
    alias = _budget_event(tmp_path, "legacy-fallback", cost=0.25)
    alias["budget_id"] = logical_task_uuid
    _append_generic_usage(tmp_path, "orchestration-after-completion")
    task = json.loads((tmp_path / "task.json").read_text(encoding="utf-8"))
    task.pop("time_awareness")
    _write_json(tmp_path / "task.json", task)
    ledger.append(alias)
    ledger.reconcile(ceiling_usd=10.0, user_request_sha256=request_hash)

    assert {event["budget_id"] for event in ledger._events()} == {
        budget_id,
        logical_task_uuid,
    }
    assert validate_final_budget(tmp_path) == []


def test_budget_allows_only_one_post_reconciliation_terminal_response(
    tmp_path: Path,
):
    _, _, _, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    _append_generic_usage(tmp_path, "orchestration-before-reconcile")
    ledger = CombinedBudgetLedger(tmp_path)
    ledger.append(_budget_event(tmp_path, "subject-request", cost=0.25))
    ledger.reconcile(ceiling_usd=10.0, user_request_sha256=request_hash)

    _append_generic_usage(tmp_path, "terminal-response")
    findings = validate_final_budget(tmp_path)
    assert not _codes(findings)
    assert any(
        finding.code == "budget_terminal_usage_pending" for finding in findings
    )

    _append_generic_usage(tmp_path, "unreconciled-extra-response")
    assert "budget_orchestration_missing" in _codes(
        validate_final_budget(tmp_path)
    )


def test_budget_request_ids_are_provider_scoped(
    tmp_path: Path,
):
    from copanion.core.usage_ledger import append_usage_event

    logical_task_uuid, workspace_id, _, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    _append_generic_usage(tmp_path, "represented")
    ledger = CombinedBudgetLedger(tmp_path)
    ledger.append(_budget_event(tmp_path, "subject", cost=0.01))
    ledger.reconcile(ceiling_usd=10.0, user_request_sha256=request_hash)
    append_usage_event(tmp_path / ".copanion/usage/events.jsonl", {
        "logical_task_uuid": logical_task_uuid,
        "task_id": "T001",
        "workspace_id": workspace_id,
        "provider": "different-provider",
        "model": "different-model",
        "provider_request_id": "represented",
        "prompt_tokens": 100,
        "cached_tokens": 0,
        "completion_tokens": 10,
        "reasoning_tokens": 0,
        "estimated_cost": 9.0,
        "recorded_at": "2025-01-01T00:00:00+00:00",
    })
    final = json.loads(ledger.final_path.read_text(encoding="utf-8"))
    final["created_at"] = "2020-01-01T00:00:00+00:00"
    _write_json(ledger.final_path, final)

    codes = _codes(validate_final_budget(tmp_path))
    assert "budget_orchestration_missing" in codes
    assert "budget_orchestration_conflict" not in codes


def test_budget_terminal_allowance_requires_literal_last_usage_row(
    tmp_path: Path,
):
    from datetime import datetime, timezone
    from copanion.core.usage_ledger import append_usage_event

    logical_task_uuid, workspace_id, budget_id, request_hash = _budget_identity(
        tmp_path
    )
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 10.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _write_json(tmp_path / "experiment/experiment_contract.json", contract)
    usage_path = tmp_path / ".copanion/usage/events.jsonl"
    omitted = append_usage_event(usage_path, {
        "logical_task_uuid": logical_task_uuid,
        "task_id": "T001",
        "workspace_id": workspace_id,
        "provider": "provider-a",
        "model": "model",
        "provider_request_id": "omitted-first",
        "prompt_tokens": 1,
        "completion_tokens": 1,
        "estimated_cost": 0.01,
        "recorded_at": "2099-01-01T00:00:00+00:00",
    })
    represented_usage = append_usage_event(usage_path, {
        "logical_task_uuid": logical_task_uuid,
        "task_id": "T001",
        "workspace_id": workspace_id,
        "provider": "provider-b",
        "model": "model",
        "provider_request_id": "represented-last",
        "prompt_tokens": 2,
        "completion_tokens": 1,
        "estimated_cost": 0.02,
    })
    ledger = CombinedBudgetLedger(tmp_path)
    ledger.append(_budget_event(tmp_path, "subject", cost=0.1))
    receipt = tmp_path / ".copanion/budget/receipts/represented-last.json"
    _write_json(receipt, represented_usage)
    ledger.append({
        "logical_task_uuid": logical_task_uuid,
        "workspace_id": workspace_id,
        "budget_id": budget_id,
        "category": "orchestration",
        "provider": "provider-b",
        "model": "model",
        "deployment": "",
        "provider_request_id": "represented-last",
        "prompt_tokens": 2,
        "cached_tokens": 0,
        "completion_tokens": 1,
        "reasoning_tokens": 0,
        "billed_cost": None,
        "estimated_cost": 0.02,
        "currency": "USD",
        "started_at": represented_usage["recorded_at"],
        "ended_at": represented_usage["recorded_at"],
        "source_receipt": receipt.relative_to(tmp_path).as_posix(),
        "artifact_sha256": _sha256(receipt),
    })
    events = ledger._events()
    event_bytes = ledger.events_path.read_bytes()
    final = ledger._summary(
        events,
        event_bytes,
        ceiling_usd=10.0,
        user_request_sha256=request_hash,
    )
    final["created_at"] = datetime.now(timezone.utc).isoformat()
    _write_json(ledger.final_path, final)

    assert omitted["event_id"] != represented_usage["event_id"]
    findings = validate_final_budget(tmp_path)
    assert "budget_orchestration_missing" in _codes(findings)
    assert not any(
        finding.code == "budget_terminal_usage_pending" for finding in findings
    )


def _make_pdf(path: Path, variant: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (200 + variant, 300), "white").save(path, "PDF", resolution=72.0)


def test_layout_preflight_blocks_overfull_log_and_stale_digest(tmp_path: Path):
    _make_pdf(tmp_path / "deliverables/paper.pdf")
    (tmp_path / "deliverables/paper.tex").write_text("\\documentclass{article}\n", encoding="utf-8")
    (tmp_path / "deliverables/paper.log").write_text(
        "Overfull \\hbox (44.7pt too wide) in paragraph at lines 10--12\n",
        encoding="utf-8",
    )
    (tmp_path / "deliverables/paper.pdf").touch()

    report = run_layout_preflight(tmp_path)

    assert report["status"] == "BLOCK"
    assert any(item["code"] == "overfull_box" for item in report["findings"])

    (tmp_path / "deliverables/paper.log").write_text("clean build\n", encoding="utf-8")
    assert run_layout_preflight(tmp_path)["status"] == "PASS"
    assert validate_layout_preflight(tmp_path) == []
    (tmp_path / "deliverables/paper.log").write_text(
        "Overfull \\hbox (44.7pt too wide) in paragraph at lines 10--12\n",
        encoding="utf-8",
    )
    assert "layout_preflight_inputs_stale" in _codes(validate_layout_preflight(tmp_path))
    (tmp_path / "deliverables/paper.log").write_text("clean build\n", encoding="utf-8")
    assert run_layout_preflight(tmp_path)["status"] == "PASS"
    _make_pdf(tmp_path / "deliverables/paper.pdf", variant=1)
    assert "layout_preflight_stale" in _codes(validate_layout_preflight(tmp_path))


def test_publication_v2_requires_identical_declared_mirror(tmp_path: Path):
    _make_pdf(tmp_path / "deliverables/paper.pdf")
    _make_pdf(tmp_path / "paper/paper.pdf", variant=1)
    (tmp_path / "deliverables/paper.tex").write_text("source", encoding="utf-8")
    _write_json(tmp_path / "publication_contract.json", {
        "schema_version": 2,
        "artifacts": {
            "canonical_source": "deliverables/paper.tex",
            "canonical_pdf": "deliverables/paper.pdf",
            "pdf_mirrors": ["paper/paper.pdf"],
            "venue_mode": "final",
            "metadata_policy": {"anonymous": False},
            "layout": {},
        },
    })

    with pytest.raises(ValueError, match="mirror differs"):
        run_layout_preflight(tmp_path)


def test_present_malformed_publication_contract_fails_closed(tmp_path: Path):
    _make_pdf(tmp_path / "deliverables/paper.pdf")
    (tmp_path / "publication_contract.json").write_text("{", encoding="utf-8")

    with pytest.raises(ValueError, match="unreadable"):
        run_layout_preflight(tmp_path)


def test_two_column_preflight_allows_centered_title_and_binds_source_policy(tmp_path: Path):
    import pymupdf

    pdf = tmp_path / "deliverables/paper.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    document = pymupdf.open()
    page = document.new_page(width=612, height=792)
    page.insert_textbox(
        pymupdf.Rect(40, 30, 572, 80),
        "A Conventional Full-Width Paper Title",
        fontsize=16,
        align=1,
    )
    page.insert_textbox(
        pymupdf.Rect(45, 140, 288, 700),
        "Left-column body text. " * 40,
        fontsize=10,
    )
    page.insert_textbox(
        pymupdf.Rect(324, 140, 567, 700),
        "Right-column body text. " * 40,
        fontsize=10,
    )
    document.save(pdf)
    document.close()
    source = tmp_path / "deliverables/paper.tex"
    source.write_text("\\documentclass{article}\n", encoding="utf-8")
    (tmp_path / "deliverables/paper.log").write_text("clean build\n", encoding="utf-8")
    pdf.touch()
    (tmp_path / "deliverables/paper.log").touch()
    contract = {
        "schema_version": 2,
        "artifacts": {
            "canonical_source": "deliverables/paper.tex",
            "canonical_pdf": "deliverables/paper.pdf",
            "pdf_mirrors": [],
            "venue_mode": "final",
            "metadata_policy": {"anonymous": False},
            "layout": {"two_column": True, "minimum_margin_pt": 18.0},
        },
    }
    _write_json(tmp_path / "publication_contract.json", contract)

    assert run_layout_preflight(tmp_path)["status"] == "PASS"
    assert validate_layout_preflight(tmp_path) == []

    source.write_text("\\documentclass{article}\n% changed source\n", encoding="utf-8")
    assert "layout_preflight_inputs_stale" in _codes(validate_layout_preflight(tmp_path))
    assert run_layout_preflight(tmp_path)["status"] == "BLOCK"
    pdf.touch()
    (tmp_path / "deliverables/paper.log").touch()
    assert run_layout_preflight(tmp_path)["status"] == "PASS"

    contract["artifacts"]["layout"]["minimum_font_size_pt"] = 20.0
    _write_json(tmp_path / "publication_contract.json", contract)
    assert "layout_preflight_inputs_stale" in _codes(validate_layout_preflight(tmp_path))


def _load_script(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_result_analysis_structured_iteration_gate_is_reachable(monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "skills/research-result-analysis/scripts"
    module = _load_script(
        scripts / "validate_completion.py",
        "result_analysis_iteration_probe",
    )

    class Gate:
        @staticmethod
        def blocking_iteration_decision_message(_workspace):
            return "iteration must block"

    monkeypatch.setattr(module, "lsm_gate", Gate())
    assert module._structured_iteration_issue("/tmp/workspace") == "iteration must block"


def test_contract_to_digest_bound_review_end_to_end(tmp_path: Path):
    """Exercise evidence, budget, and official digest-bound review end to end."""
    _, _, _, request_hash = _budget_identity(tmp_path)
    contract = _base_contract()
    contract["budget_spec"] = {
        "combined_ceiling_usd": 5.0,
        "user_request_sha256": request_hash,
        "required_categories": ["orchestration", "subject_generation"],
    }
    _seed_execution_and_rows(tmp_path, contract)
    assert validate_contract_file(
        tmp_path / "experiment/experiment_contract.json"
    ) == []

    complete_rows = [
        json.loads(line)
        for line in (tmp_path / "experiment/results.jsonl")
        .read_text(encoding="utf-8").splitlines()
    ]
    _write_jsonl(
        tmp_path / "experiment/results.jsonl",
        [row for row in complete_rows if row.get("cell_id") == "method"],
    )
    assert "experiment_coverage_incomplete" in _codes(
        validate_workspace_evidence(tmp_path)
    )

    _seed_execution_and_rows(tmp_path, contract)
    assert validate_workspace_evidence(tmp_path) == []
    coverage = json.loads(
        (tmp_path / "experiment/coverage_report.json").read_text(encoding="utf-8")
    )
    assert coverage["status"] == "passed"
    comparison_receipt = _comparison_receipt(tmp_path)

    _write_json(tmp_path / "experiment/claim_audit.json", {
        "schema_version": 1,
        "contract_sha256": _sha256(tmp_path / "experiment/experiment_contract.json"),
        "coverage_report_sha256": _sha256(tmp_path / "experiment/coverage_report.json"),
        "claims": [{
            "claim_id": "H1",
            "status": "qualified",
            "comparison_receipts": [comparison_receipt],
            "required_baselines_passed": True,
            "controls_passed": True,
            "metric_conformance_passed": True,
            "uncertainty_passed": True,
            "contradictory_results": [],
            "allowed_language": "qualified observation on the measured units",
        }],
    })
    assert validate_workspace_claim_audit(tmp_path) == []

    _append_generic_usage(tmp_path)
    ledger = CombinedBudgetLedger(tmp_path)
    ledger.append(_budget_event(tmp_path, "subject-1", cost=0.25))
    ledger.reconcile(ceiling_usd=5.0, user_request_sha256=request_hash)
    assert validate_final_budget(tmp_path) == []

    _make_pdf(tmp_path / "deliverables/paper.pdf")
    assert run_layout_preflight(tmp_path)["status"] == "PASS"

    scripts = Path(__file__).resolve().parents[1] / "skills/research-presentation-review/scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    prepare = _load_script(scripts / "prepare_review.py", "contract_e2e_prepare")
    validator = _load_script(scripts / "validate_completion.py", "contract_e2e_validate")
    finalizer = _load_script(scripts / "finalize_review.py", "contract_e2e_finalize")
    manifest = prepare.prepare(tmp_path, 120)
    review_dir = Path(manifest["review_dir"])
    answer = {
        "schema_version": 2,
        "pdf_sha256": manifest["pdf_sha256"],
        "render_set_sha256": manifest["render_set_sha256"],
        "routing_status": "PASS",
        "vision_reviewed": True,
        "pages_reviewed": list(range(1, manifest["page_count"] + 1)),
        "findings": [],
        "limitations": [],
    }
    report = tmp_path / "subagent_reports/reviewer.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        "# Subagent Report\n\n- Mode: read-only\n\n## Final Answer\n"
        + json.dumps(answer)
        + "\n",
        encoding="utf-8",
    )
    log = tmp_path / "agent-logs/2026-01-01/task_reviewer.json"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(json.dumps({
        "outcome": json.dumps(answer),
        "action_history": [{
            "tool_name": "view_image",
            "tool_input": {
                "path": str(review_dir / f"pages/page-{page:03d}.jpg")
            },
            "tool_output": "page inspected with vision",
            "success": True,
        } for page in range(1, manifest["page_count"] + 1)],
    }), encoding="utf-8")
    _write_json(report.with_suffix(".md.receipt.json"), {
        "kind": "copanion_subagent_report_receipt",
        "version": 2,
        "report_path": str(report.resolve()),
        "report_sha256": _sha256(report),
        "mode": "read-only",
        "full_log_path": str(log.resolve()),
        "full_log_sha256": _sha256(log),
    })
    _write_json(review_dir / "review.json", {
        "schema_version": 2,
        "pdf_sha256": manifest["pdf_sha256"],
        "render_set_sha256": manifest["render_set_sha256"],
        "reviewer_report_path": str(report.resolve()),
    })

    current = validator.validate_current_review(tmp_path)
    assert current.answer.routing_status == "PASS"
    finalizer.finalize(tmp_path)
    assert (review_dir / "validated.json").is_file()

    _make_pdf(tmp_path / "deliverables/paper.pdf", variant=1)
    with pytest.raises(ValueError, match="stale for the current PDF"):
        validator.validate_current_review(tmp_path)
