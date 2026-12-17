from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_VERIFIER_PATH = (
    Path(__file__).parents[1]
    / "skills/research-experiment-run/scripts/result_consistency_evidence_verifier.py"
)
_SPEC = importlib.util.spec_from_file_location(
    "result_consistency_evidence_verifier", _VERIFIER_PATH
)
assert _SPEC is not None and _SPEC.loader is not None
verifier = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(verifier)


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _codes(findings) -> set[str]:
    return {finding.code for finding in findings}


def test_mean_is_recomputed_without_contract_or_hashes(tmp_path: Path):
    _write_jsonl(
        tmp_path / "experiment/raw/run.jsonl",
        [{"score": 0.5}, {"score": 0.7}],
    )
    _write_jsonl(
        tmp_path / "experiment/results.jsonl",
        [
            {
                "metrics": {"score": 0.6},
                "metric_evidence": {
                    "score": {
                        "source": "experiment/raw/run.jsonl",
                        "reducer": "mean",
                        "field": "score",
                    }
                },
            }
        ],
    )

    findings = verifier.materialize_workspace_result_consistency(tmp_path)

    assert findings == []
    assert verifier.inspect_workspace_result_consistency_report(tmp_path) == []
    report = json.loads((tmp_path / "experiment/result_consistency_report.json").read_text())
    assert report["status"] == "passed"
    assert report["verified_metrics"][0]["computed"] == 0.6
    assert "sha256" not in json.dumps(report).lower()


def test_reported_performance_mismatch_blocks(tmp_path: Path):
    _write_jsonl(
        tmp_path / "experiment/raw/run.jsonl",
        [{"score": 0.5}, {"score": 0.7}],
    )
    _write_jsonl(
        tmp_path / "experiment/results.jsonl",
        [
            {
                "metrics": {"score": 0.9},
                "metric_evidence": {
                    "score": {
                        "source": "experiment/raw/run.jsonl",
                        "reducer": "mean",
                        "field": "score",
                    }
                },
            }
        ],
    )

    findings, verified, _ = verifier.inspect_workspace_result_consistency(tmp_path)

    assert "reported_performance_mismatch" in _codes(findings)
    assert verified[0]["computed"] == 0.6
    assert verified[0]["consistent"] is False


def test_status_does_not_skip_result_consistency(tmp_path: Path):
    _write_jsonl(tmp_path / "experiment/raw/run.jsonl", [{"score": 0.4}])
    _write_jsonl(
        tmp_path / "experiment/results.jsonl",
        [
            {
                "status": "ok",
                "metrics": {"score": 0.9},
                "metric_evidence": {
                    "score": {
                        "source": "experiment/raw/run.jsonl",
                        "reducer": "mean",
                        "field": "score",
                    }
                },
            }
        ],
    )

    findings, verified, _ = verifier.inspect_workspace_result_consistency(tmp_path)

    assert "reported_performance_mismatch" in _codes(findings)
    assert len(verified) == 1


def test_invalid_json_result_row_blocks(tmp_path: Path):
    path = tmp_path / "experiment/results.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text('{"metrics": {"score": 0.5}\n', encoding="utf-8")

    findings, verified, _ = verifier.inspect_workspace_result_consistency(tmp_path)

    assert "result_row_invalid" in _codes(findings)
    assert "result_rows_missing" in _codes(findings)
    assert verified == []


def test_accuracy_is_recomputed_from_predictions_and_labels(tmp_path: Path):
    _write_jsonl(
        tmp_path / "experiment/raw/cases.jsonl",
        [
            {"prediction": "a", "label": "a"},
            {"prediction": "b", "label": "c"},
            {"prediction": "d", "label": "d"},
        ],
    )
    _write_jsonl(
        tmp_path / "experiment/results.jsonl",
        [
            {
                "metrics": {"accuracy": 200 / 3},
                "metric_evidence": {
                    "accuracy": {
                        "source": "experiment/raw/cases.jsonl",
                        "reducer": "accuracy",
                        "prediction_field": "prediction",
                        "label_field": "label",
                        "scale": 100,
                    }
                },
            }
        ],
    )

    findings, verified, _ = verifier.inspect_workspace_result_consistency(tmp_path)

    assert findings == []
    assert verified[0]["computed"] == pytest.approx(200 / 3)


def test_missing_or_unsafe_metric_source_blocks(tmp_path: Path):
    _write_jsonl(
        tmp_path / "experiment/results.jsonl",
        [
            {
                "metrics": {"score": 1.0},
                "metric_evidence": {
                    "score": {
                        "source": "../outside.json",
                        "reducer": "value",
                        "field": "score",
                    }
                },
            }
        ],
    )

    findings, _, _ = verifier.inspect_workspace_result_consistency(tmp_path)

    assert "metric_source_missing" in _codes(findings)


def test_missing_planned_metrics_are_not_a_consistency_error(tmp_path: Path):
    (tmp_path / "experiment").mkdir()
    (tmp_path / "experiment/experiment_contract.json").write_text(
        json.dumps({"metrics": [{"metric_id": "unreported_metric"}]})
    )
    (tmp_path / "experiment/raw").mkdir()
    (tmp_path / "experiment/raw/value.json").write_text(json.dumps({"score": 0.25}))
    _write_jsonl(
        tmp_path / "experiment/results.jsonl",
        [
            {
                "metrics": {"score": 0.25},
                "metric_evidence": {
                    "score": {
                        "source": "experiment/raw/value.json",
                        "reducer": "value",
                        "field": "score",
                    }
                },
            }
        ],
    )

    findings, _, _ = verifier.inspect_workspace_result_consistency(tmp_path)

    assert findings == []


def test_fsq_debug_trace_missing_contract_coverage_does_not_block(tmp_path: Path):
    """Replay the FSQ failure mode described in results_exp3_x/debug_report.md."""
    experiment = tmp_path / "experiment"
    experiment.mkdir()
    # The historical verifier expanded these unobserved requirements into many
    # coverage/repetition findings. Result consistency deliberately ignores them.
    (experiment / "experiment_contract.json").write_text(
        json.dumps(
            {
                "required_metrics": ["recon_val", "fid50k_pilot"],
                "required_baselines": ["b1_vq128", "b2_vq256_sensitivity"],
                "required_repetitions": 3,
            }
        ),
        encoding="utf-8",
    )
    _write_jsonl(
        experiment / "raw/vq128_seed0.jsonl",
        [
            {"reconstruction_loss": 0.0618},
            {"reconstruction_loss": 0.0620},
            {"reconstruction_loss": 0.0624808},
        ],
    )
    _write_jsonl(
        experiment / "results.jsonl",
        [
            {
                "metrics": {"recon_val": 0.0620936},
                "metric_evidence": {
                    "recon_val": {
                        "source": "experiment/raw/vq128_seed0.jsonl",
                        "reducer": "mean",
                        "field": "reconstruction_loss",
                    }
                },
            }
        ],
    )

    findings, verified, _ = verifier.inspect_workspace_result_consistency(tmp_path)

    assert findings == []
    assert verified[0]["computed"] == pytest.approx(0.0620936)


def test_graphgpt_debug_trace_donor_metric_mismatch_is_blocked(tmp_path: Path):
    """A donor metric cannot pass when the submitted raw cases compute another value."""
    _write_jsonl(
        tmp_path / "experiment/raw/cora_gcn_seed0.jsonl",
        [
            {"prediction": 0, "label": 0},
            {"prediction": 1, "label": 0},
            {"prediction": 0, "label": 1},
            {"prediction": 1, "label": 1},
            {"prediction": 0, "label": 1},
        ],
    )
    # 0.533 is the donor-copied accuracy_mean called out in the debug report;
    # these submitted cases produce 0.4 instead.
    _write_jsonl(
        tmp_path / "experiment/results.jsonl",
        [
            {
                "metrics": {"accuracy_mean": 0.533},
                "metric_evidence": {
                    "accuracy_mean": {
                        "source": "experiment/raw/cora_gcn_seed0.jsonl",
                        "reducer": "accuracy",
                    }
                },
            }
        ],
    )

    findings, verified, _ = verifier.inspect_workspace_result_consistency(tmp_path)

    assert "reported_performance_mismatch" in _codes(findings)
    assert verified[0]["computed"] == pytest.approx(0.4)
    assert verified[0]["reported"] == pytest.approx(0.533)
