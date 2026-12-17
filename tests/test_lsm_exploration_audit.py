"""Tests for the exploration-audit oracle
(``skills/auto-research/scripts/lsm_audit.py``).

The oracle answers "did this run really explore hypotheses?" from LSM state
alone. These tests pin the verdict rubric on synthetic, content-agnostic states,
including a faithful reconstruction of the diagnosed linear-pass failure (which
must read as NOT_EXPLORED) and a genuine iterate-on-failure run (EXPLORED).
"""

import os
import sys
import json
import time
from datetime import datetime, timezone

_SCRIPTS = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "skills", "auto-research", "scripts")
)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import lsm_audit  # noqa: E402
import lsm_state  # noqa: E402


def _time_snapshot(total_seconds=3600):
    return json.dumps({
        "schema_version": 1,
        "status": "active",
        "ledger": {
            "total_seconds": float(total_seconds),
            "started_at_utc": datetime.fromtimestamp(
                time.time(), timezone.utc
            ).isoformat(),
            "source": "current_user_request",
            "revision": 1,
        },
    })


import pytest


@pytest.fixture(autouse=True)
def _clean_time_snapshot(monkeypatch):
    monkeypatch.delenv("COPANION_TIME_AWARENESS_SNAPSHOT", raising=False)


def _store(tmp_path, **kw):
    store = lsm_state.LSMStore(tmp_path)
    total_seconds = kw.pop("budget_seconds", 3600)
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = _time_snapshot(total_seconds)
    store.init(**kw)
    return store


# ── the diagnosed failure must read as NOT_EXPLORED ──────────────────────


def test_diagnosed_linear_pass_reads_not_explored(tmp_path):
    # Faithful shape of the copanion356 run: one accepted attempt, empty
    # key_metrics, empty result_ledger, no hypotheses/verdicts/lessons.
    store = _store(tmp_path)
    store.add_attempt("RAPID integrated persona-drift audit (H1-H4)")
    store.set_attempt_status("A001", "accepted", decision="ACCEPT", make_best=True)
    report = lsm_audit.audit(str(tmp_path))
    assert report["verdict"] == "NOT_EXPLORED"
    assert report["signals"]["proposed"] is False
    assert report["signals"]["verified"] is False
    assert report["metrics"]["result_ledger_rows"] == 0


def test_unresolved_falsified_reads_not_explored(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("h")
    store.append_result({"attempt_id": "A001", "score": 0.5})
    store.set_attempt_status("A001", "accepted", key_metrics={"acc": 0.5},
                             make_best=True)
    store.set_hypothesis_verdict("H3", "unsupported")  # falsified, unresolved
    report = lsm_audit.audit(str(tmp_path))
    assert report["verdict"] == "NOT_EXPLORED"
    assert report["signals"]["iterated_or_justified"] is False


# ── genuine iterate-on-failure must read as EXPLORED ─────────────────────


def test_iterated_run_reads_explored(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("H3 attribute predictor")
    store.append_result({"attempt_id": "A001", "r2": -6.9})
    store.set_hypothesis_verdict(
        "H3",
        "unsupported",
        disposition="RETEST",
        disposition_reason="a nonlinear predictor can test a distinct mechanism",
    )
    store.add_lesson("H3 predictor underperformed baselines; try nonlinear + more data")
    store.set_attempt_status("A001", "rejected", decision="REFINE")
    store.add_attempt(
        "H3b nonlinear predictor, more personas",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H3"],
        evidence_kind="fresh nonlinear control",
    )
    store.append_result({"attempt_id": "A002", "r2": 0.31})
    store.set_attempt_status("A002", "accepted", decision="ACCEPT",
                             key_metrics={"r2": 0.31},
                             make_best=True)
    report = lsm_audit.audit(str(tmp_path))
    assert report["verdict"] == "EXPLORED"
    assert all(report["signals"][k] for k in
               ("proposed", "verified", "iterated_or_justified", "iterated"))


def test_analysis_only_attempt_does_not_count_as_exploration(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("initial empirical comparison", substages=["7", "8", "9"])
    store.append_result({"attempt_id": "A001", "score": 0.5})
    store.set_attempt_status("A001", "partial", decision="REFINE")
    store.set_hypothesis_verdict(
        "H1", "unsupported", note="negative result retained"
    )
    store.add_attempt(
        "paper viability checkpoint",
        substages=["10"],
        attempt_type="analysis",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H1"],
        evidence_kind="reanalyze existing results",
    )
    store.set_attempt_status(
        "A002", "accepted", key_metrics={"score": 0.5}, make_best=True
    )

    report = lsm_audit.audit(str(tmp_path))

    assert report["verdict"] == "NOT_EXPLORED"
    assert report["signals"]["iterated"] is False
    assert report["signals"]["verified"] is False
    assert report["metrics"]["evidence_bearing_attempt_ids"] == ["A001"]
    assert report["metrics"]["effective_iteration_attempt_ids"] == []


def test_empirical_child_with_only_copied_metrics_does_not_count(tmp_path):
    store = _store(tmp_path)
    store.register_hypothesis("H1", "fresh evidence should change the result")
    store.add_attempt("initial empirical comparison")
    store.append_result({"attempt_id": "A001", "score": 0.5})
    store.set_attempt_status("A001", "partial", decision="REFINE")
    store.add_attempt(
        "nominal follow-up",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H1"],
        evidence_kind="claimed fresh comparison",
    )
    store.set_attempt_status(
        "A002", "accepted", key_metrics={"score": 0.5}, make_best=True
    )

    report = lsm_audit.audit(str(tmp_path))

    assert report["verdict"] == "NOT_EXPLORED"
    assert report["signals"]["iterated"] is False
    assert report["metrics"]["evidence_bearing_attempt_ids"] == ["A001"]


def test_bundled_single_attempt_reads_weak(tmp_path):
    # One attempt testing several hypotheses with per-hypothesis verdicts is a
    # real improvement over a rubber-stamp accept, but it is NOT iteration — a
    # single bundled attempt did not try an ALTERNATIVE approach. -> WEAK.
    store = _store(tmp_path)
    store.add_attempt("H1-H3 integrated")
    store.append_result({"attempt_id": "A001", "acc": 0.7})
    store.set_attempt_status("A001", "accepted", decision="ACCEPT",
                             key_metrics={"acc": 0.7},
                             make_best=True)
    store.set_hypothesis_verdict("H1", "supported")
    store.set_hypothesis_verdict(
        "H2",
        "inconclusive",
        disposition="BLOCKED",
        disposition_reason="the required matched evaluation data is unavailable",
    )
    store.set_hypothesis_verdict("H3", "unsupported",
                                 note="negative result kept as contribution")
    report = lsm_audit.audit(str(tmp_path))
    assert report["verdict"] == "WEAK"
    assert report["signals"]["iterated"] is False
    assert report["signals"]["multi_hypothesis_verdicts"] is True
    assert report["metrics"]["n_distinct_verdicts"] == 3


# ── grounded-but-not-demonstrated is WEAK, not EXPLORED ──────────────────


def test_single_supported_success_reads_weak(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("h")
    store.append_result({"attempt_id": "A001", "acc": 0.9})
    store.set_attempt_status("A001", "accepted", decision="ACCEPT",
                             key_metrics={"acc": 0.9},
                             make_best=True)
    store.set_hypothesis_verdict("H1", "supported")
    report = lsm_audit.audit(str(tmp_path))
    assert report["verdict"] == "WEAK"  # verified, but no alternatives tried


def test_justified_single_failure_without_iteration_reads_weak(tmp_path):
    # A failure that is merely justified (not re-attempted) clears the HARD gate
    # but does not DEMONSTRATE exploration → WEAK, not EXPLORED.
    store = _store(tmp_path)
    store.add_attempt("h")
    store.append_result({"attempt_id": "A001", "acc": 0.5})
    store.set_attempt_status("A001", "accepted", decision="ACCEPT",
                             key_metrics={"acc": 0.5},
                             make_best=True)
    store.set_hypothesis_verdict("H3", "unsupported",
                                 note="budget exhausted; kept as negative result")
    report = lsm_audit.audit(str(tmp_path))
    assert report["verdict"] == "WEAK"
    assert report["signals"]["iterated_or_justified"] is True
    assert report["signals"]["iterated"] is False


# ── N/A cases ────────────────────────────────────────────────────────────


def test_survey_reads_non_empirical(tmp_path):
    store = _store(tmp_path, paper_type="survey")
    store.add_attempt("h")
    store.set_attempt_status("A001", "accepted", make_best=True)
    assert lsm_audit.audit(str(tmp_path))["verdict"] == "NON_EMPIRICAL"


def test_uninitialized_reads_no_lsm(tmp_path):
    assert lsm_audit.audit(str(tmp_path))["verdict"] == "NO_LSM"


# ── --strict exit codes (for CI after a live run) ────────────────────────


def test_strict_exit_codes(tmp_path):
    # NOT_EXPLORED / WEAK → exit 1; EXPLORED / NON_EMPIRICAL / NO_LSM → 0.
    store = _store(tmp_path)
    store.add_attempt("h")
    store.set_attempt_status("A001", "accepted", make_best=True)  # unverified
    assert lsm_audit.main(["--workspace", str(tmp_path), "--strict", "--json"]) == 1

    store.append_result({"attempt_id": "A001", "acc": 0.5})
    store.set_attempt_status("A001", "accepted", key_metrics={"acc": 0.5})
    store.set_hypothesis_verdict("H1", "supported")  # verified but WEAK
    assert lsm_audit.main(["--workspace", str(tmp_path), "--strict", "--json"]) == 1

    store.set_attempt_status("A001", "partial", decision="REFINE")
    store.add_attempt(
        "h2",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H1"],
        evidence_kind="fresh comparison",
    )
    store.append_result({"attempt_id": "A002", "acc": 0.6})
    store.set_attempt_status("A002", "accepted", decision="ACCEPT",
                             key_metrics={"acc": 0.6},
                             make_best=True)
    assert lsm_audit.main(["--workspace", str(tmp_path), "--strict", "--json"]) == 0
