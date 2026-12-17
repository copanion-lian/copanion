"""Regression tests for the generic deliverable-integrity gates in
``skills/auto-research/scripts/lsm_gate.py`` (and the frozen-artifact manifest in
``lsm_state.py``).

All fixtures are SYNTHETIC and content-agnostic (no task/dataset/method words) to
prove the gates check structural invariants, not this session's paper.
"""

import json
import os
import sys
import time
from datetime import datetime, timezone

import pytest

_SCRIPTS = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "skills", "auto-research", "scripts")
)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import lsm_gate  # noqa: E402
import lsm_state  # noqa: E402


def _ws(tmp_path):
    (tmp_path / "paper").mkdir(parents=True, exist_ok=True)
    (tmp_path / "experiment").mkdir(parents=True, exist_ok=True)
    return tmp_path


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _results(tmp_path, rows):
    _write(
        tmp_path / "experiment" / "results.jsonl",
        "\n".join(json.dumps(r) for r in rows) + "\n",
    )


@pytest.fixture(autouse=True)
def _clean_time_snapshot(monkeypatch):
    monkeypatch.delenv("COPANION_TIME_AWARENESS_SNAPSHOT", raising=False)


def _time_snapshot(total_seconds=3600, *, status="active"):
    return json.dumps({
        "schema_version": 1,
        "status": status,
        "ledger": {
            "total_seconds": float(total_seconds),
            "started_at_utc": datetime.now(timezone.utc).isoformat(),
            "source": "current_user_request",
            "revision": 1,
        },
    })


def _init_store(store, total_seconds=3600):
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = _time_snapshot(total_seconds)
    return store.init()


# ── (a) claims-grounded ──────────────────────────────────────────────────


def test_claims_grounded_passes_when_numbers_back_to_artifacts(tmp_path):
    ws = _ws(tmp_path)
    _write(ws / "paper" / "main.tex",
           r"The mean is $0.53 \pm 0.01$ on the held-out split.")
    _results(ws, [{"method": "a", "primary_metric": "score", "score": 0.5298}])
    store = lsm_state.LSMStore(ws)
    findings = lsm_gate.check_claims_grounded(store, {})
    assert [f.code for f in findings] == ["claims_grounded"]
    assert lsm_gate.blocking_claims_message(str(ws)) is None


def test_claims_grounded_blocks_fabricated_number(tmp_path):
    ws = _ws(tmp_path)
    _write(ws / "paper" / "main.tex",
           r"Our method reaches $0.99 \pm 0.01$, far ahead of baselines.")
    _results(ws, [{"method": "a", "score": 0.5298}])
    msg = lsm_gate.blocking_claims_message(str(ws))
    assert msg is not None
    assert "0.99" in msg


def test_claims_grounded_inert_without_results(tmp_path):
    ws = _ws(tmp_path)
    _write(ws / "paper" / "main.tex", r"A survey with $0.99 \pm 0.01$ in prose.")
    assert lsm_gate.check_claims_grounded(lsm_state.LSMStore(ws), {}) == []


def test_claims_grounded_tolerates_percentage_and_rounding(tmp_path):
    ws = _ws(tmp_path)
    _write(ws / "paper" / "main.tex",
           r"\begin{tabular}{cc}\hline score & 53.0 \\ acc & 0.384 \end{tabular}")
    _results(ws, [{"score": 0.5298, "acc": 0.3840}])
    assert lsm_gate.blocking_claims_message(str(ws)) is None


def test_claims_grounded_accepts_canonical_derived_analysis(tmp_path):
    ws = _ws(tmp_path)
    _write(
        ws / "paper" / "main.tex",
        r"\begin{tabular}{cc}\hline mean saving & 69.79 \\ error & 0.004451 \end{tabular}",
    )
    _results(ws, [{"method": "a", "cost": 1.0}])
    _write(
        ws / "experiment" / "statistical_analysis.json",
        json.dumps({"mean_paired_saving_percent": 69.79, "bootstrap_error": 0.004451}),
    )

    assert lsm_gate.blocking_claims_message(str(ws)) is None


# ── (b) build-freshness ──────────────────────────────────────────────────


def test_build_freshness_blocks_when_pdf_older_than_source(tmp_path):
    ws = _ws(tmp_path)
    pdf = ws / "deliverables" / "paper.pdf"
    _write(pdf, "%PDF-1.4 dummy")
    src = ws / "paper" / "main.tex"
    _write(src, r"content $0.50 \pm 0.01$")
    old = time.time() - 600
    os.utime(pdf, (old, old))  # pdf older than the just-written source
    store = lsm_state.LSMStore(ws)
    codes = [f.code for f in lsm_gate.check_build_freshness(store, {})]
    assert "stale_build_mtime" in codes
    assert lsm_gate.blocking_stale_build_message(str(ws)) is not None


def test_build_freshness_inert_without_pdf(tmp_path):
    ws = _ws(tmp_path)
    _write(ws / "paper" / "main.tex", "content")
    assert lsm_gate.check_build_freshness(lsm_state.LSMStore(ws), {}) == []


def test_build_freshness_blocks_on_latex_compile_errors(tmp_path):
    # A byte-valid, fresh PDF can still be a broken/truncated build: under
    # nonstopmode TeX keeps going after errors. The compile log is the signal.
    ws = _ws(tmp_path)
    (ws / "deliverables").mkdir(parents=True, exist_ok=True)
    pdf = ws / "deliverables" / "paper.pdf"
    tex = ws / "deliverables" / "paper.tex"
    log = ws / "deliverables" / "paper.log"
    src = ws / "paper" / "main.tex"
    _write(src, "content")
    _write(tex, "content")
    _write(pdf, "%PDF-1.4 dummy")
    _write(log, "! Missing $ inserted.\n! Extra }, or forgotten $.\n")
    now = time.time()
    os.utime(src, (now - 100, now - 100))   # source older than the PDF
    os.utime(tex, (now - 100, now - 100))
    os.utime(pdf, (now, now))               # fresh PDF (no stale_build_mtime)
    os.utime(log, (now, now))               # log describes the current build
    codes = [f.code for f in lsm_gate.check_build_freshness(lsm_state.LSMStore(ws), {})]
    assert "broken_build_log" in codes
    assert "compile error" in (lsm_gate.blocking_stale_build_message(str(ws)) or "")


def test_build_freshness_ignores_stale_compile_log(tmp_path):
    # A leftover log older than the current tex must not cause a false positive.
    ws = _ws(tmp_path)
    (ws / "deliverables").mkdir(parents=True, exist_ok=True)
    pdf = ws / "deliverables" / "paper.pdf"
    tex = ws / "deliverables" / "paper.tex"
    log = ws / "deliverables" / "paper.log"
    src = ws / "paper" / "main.tex"
    _write(src, "content")
    _write(tex, "content")
    _write(pdf, "%PDF-1.4 dummy")
    _write(log, "! Missing $ inserted.\n")
    now = time.time()
    os.utime(src, (now - 100, now - 100))
    os.utime(pdf, (now, now))
    os.utime(tex, (now, now))               # tex newer than the leftover log
    os.utime(log, (now - 200, now - 200))
    codes = [f.code for f in lsm_gate.check_build_freshness(lsm_state.LSMStore(ws), {})]
    assert "broken_build_log" not in codes



# ── (c) attempt-produced-artifacts ───────────────────────────────────────


def test_attempt_artifacts_pass_when_deliverable_changed(tmp_path):
    ws = _ws(tmp_path)
    store = lsm_state.LSMStore(ws)
    _init_store(store)
    att = store.add_attempt("h", substages=["1"])
    _write(ws / "paper" / "main.tex", "fresh content")  # changed after start
    state = store.load()
    state["best_attempt_id"] = att["id"]
    codes = [f.code for f in lsm_gate.check_attempt_produced_artifacts(store, state)]
    assert codes == ["attempt_produced_artifacts"]


def test_attempt_artifacts_warns_when_nothing_changed(tmp_path):
    ws = _ws(tmp_path)
    _write(ws / "paper" / "main.tex", "stale content")
    time.sleep(0.05)
    store = lsm_state.LSMStore(ws)
    _init_store(store)
    att = store.add_attempt("h")
    # bump the attempt start_time into the future so nothing post-dates it
    state = store.load()
    a = lsm_state.LSMStore._find_attempt(state, att["id"])
    from datetime import datetime, timedelta
    a["start_time"] = (datetime.now().astimezone() + timedelta(hours=1)).isoformat()
    state["best_attempt_id"] = att["id"]
    findings = lsm_gate.check_attempt_produced_artifacts(store, state)
    assert [f.severity for f in findings] == ["warn"]
    assert findings[0].code == "attempt_no_artifacts"


# ── (d) artifact-integrity (frozen manifest) ─────────────────────────────


def test_artifact_integrity_detects_drift(tmp_path):
    ws = _ws(tmp_path)
    store = lsm_state.LSMStore(ws)
    _init_store(store)
    _results(ws, [{"score": 0.5}])
    store.add_attempt("h")
    store.set_attempt_status("A001", "accepted", make_best=True)  # freezes manifest
    state = store.load()
    assert state.get("frozen_artifacts"), "acceptance should freeze a manifest"
    # intact first
    assert [f.code for f in lsm_gate.check_artifact_integrity(store, state)] == [
        "artifacts_intact"
    ]
    # now an auxiliary run mutates the canonical file
    _results(ws, [{"score": 0.5}, {"score": 0.7, "stage": "ablation"}])
    findings = lsm_gate.check_artifact_integrity(store, store.load())
    assert [f.severity for f in findings] == ["warn"]
    assert findings[0].code == "artifact_drift"


# ── (e) degenerate-conditions ────────────────────────────────────────────


def test_result_health_flags_inert_ablation(tmp_path):
    ws = _ws(tmp_path)
    _write(
        ws / "experiment" / "results_ablation.jsonl",
        "\n".join(json.dumps({"setting": s, "primary_metric": "score", "score": 0.42})
                  for s in (0, 1, 2)) + "\n",
    )
    findings = lsm_gate.check_result_health(lsm_state.LSMStore(ws), {})
    assert [f.code for f in findings] == ["degenerate_ablation"]
    assert "0.42" in findings[0].message


def test_result_health_passes_when_ablation_varies(tmp_path):
    ws = _ws(tmp_path)
    _write(
        ws / "experiment" / "results_ablation.jsonl",
        "\n".join(json.dumps({"setting": s, "primary_metric": "score", "score": v})
                  for s, v in zip((0, 1, 2), (0.40, 0.55, 0.61))) + "\n",
    )
    findings = lsm_gate.check_result_health(lsm_state.LSMStore(ws), {})
    assert [f.code for f in findings] == ["ablation_varies"]


def test_result_health_inert_without_ablation(tmp_path):
    ws = _ws(tmp_path)
    _results(ws, [{"score": 0.5}])
    assert lsm_gate.check_result_health(lsm_state.LSMStore(ws), {}) == []


# ── opt-in safety: everything skips cleanly when no LSM state exists ──────


def test_gate_cli_all_skips_without_state(tmp_path):
    results, skipped = lsm_gate.run_checks(str(tmp_path), list(lsm_gate.TRANSITIONS), None)
    assert skipped is True


# ── shared time-awareness path ───────────────────────────────────────────


def test_init_shared_checkpoint_is_used_verbatim(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    st = _init_store(store, total_seconds=5400)
    assert st["budget"]["total_seconds"] == 5400.0
    assert st["budget"]["source"] == "shared_time_awareness"
    assert st["budget"]["active"] is True


def test_init_uses_checkpoint_revision_as_authority(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    st = _init_store(store, total_seconds=600)
    assert st["budget"]["total_seconds"] == 600.0


def test_init_is_unbudgeted_without_shared_checkpoint(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    st = store.init()
    assert st["budget"]["total_seconds"] is None
    assert st["budget"]["remaining_seconds"] is None
    assert st["budget"]["source"] == "unbudgeted"
    assert st["budget"]["active"] is False


def test_invalid_shared_checkpoint_degrades_without_fabricating_time(tmp_path):
    payload = json.loads(_time_snapshot(total_seconds=3600))
    payload["ledger"]["total_seconds"] = -1
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = json.dumps(payload)
    store = lsm_state.LSMStore(tmp_path)

    state = store.init()

    assert state["budget"]["active"] is False
    assert state["budget"]["remaining_seconds"] is None
    assert state["budget"]["persistence_degraded"] is True
    findings = lsm_gate.check_attempt_start(store, state, cost_class="pilot")
    assert [finding.code for finding in findings] == ["shared_time_unavailable"]
    assert findings[0].severity == "warn"


def test_legacy_default_budget_is_migrated_to_unbudgeted(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    state = store.init()
    state["schema_version"] = 1
    state["budget"] = {
        "source": "default",
        "total_seconds": 48 * 3600,
        "start_ts": time.time(),
        "elapsed_seconds": 0,
        "remaining_seconds": 48 * 3600,
        "m3_reserve_seconds": 6 * 3600,
    }

    migrated = store.recompute_budget(state)

    assert migrated["schema_version"] == 3
    assert migrated["budget"]["source"] == "unbudgeted"
    assert migrated["budget"]["migrated_from_source"] == "default"
    assert migrated["budget"]["total_seconds"] is None


def test_legacy_explicit_user_budget_becomes_unavailable_not_unbudgeted(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    state = store.init()
    state["schema_version"] = 1
    state["budget"] = {
        "source": "user",
        "total_seconds": 3600,
        "start_ts": time.time() - 600,
        "elapsed_seconds": 600,
        "remaining_seconds": 3000,
        "m3_reserve_seconds": 720,
    }

    migrated = store.recompute_budget(state)["budget"]

    assert migrated["source"] == "shared_time_awareness"
    assert migrated["active"] is False
    assert migrated["persistence_degraded"] is True
    assert migrated["total_seconds"] == 3600
    assert 2995 <= migrated["remaining_seconds"] <= 3000


def test_unbudgeted_lsm_attaches_shared_snapshot_later(tmp_path, monkeypatch):
    store = lsm_state.LSMStore(tmp_path)
    store.init()
    monkeypatch.setenv(
        "COPANION_TIME_AWARENESS_SNAPSHOT",
        _time_snapshot(total_seconds=1800),
    )

    budget = store.recompute_budget(store.load())["budget"]

    assert budget["active"] is True
    assert budget["total_seconds"] == 1800.0


def test_missing_snapshot_cannot_downgrade_shared_time_to_unbudgeted(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv(
        "COPANION_TIME_AWARENESS_SNAPSHOT",
        _time_snapshot(total_seconds=1800),
    )
    store = lsm_state.LSMStore(tmp_path)
    store.init()
    monkeypatch.delenv("COPANION_TIME_AWARENESS_SNAPSHOT")

    budget = store.recompute_budget(store.load())["budget"]

    assert budget["source"] == "shared_time_awareness"
    assert budget["active"] is False
    assert budget["persistence_degraded"] is True
    assert budget["total_seconds"] == 1800.0
    assert budget["remaining_seconds"] is not None


def test_completed_or_removed_shared_snapshot_becomes_unbudgeted(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "COPANION_TIME_AWARENESS_SNAPSHOT",
        _time_snapshot(total_seconds=1800),
    )
    store = lsm_state.LSMStore(tmp_path)
    store.init()
    payload = json.loads(_time_snapshot(total_seconds=1800))
    payload["status"] = "completed"
    monkeypatch.setenv("COPANION_TIME_AWARENESS_SNAPSHOT", json.dumps(payload))

    state = store.recompute_budget(store.load())
    store.save(state)
    completed = state["budget"]
    assert completed["active"] is False
    assert completed["source"] == "unbudgeted"

    monkeypatch.delenv("COPANION_TIME_AWARENESS_SNAPSHOT")
    removed = store.recompute_budget(store.load())["budget"]
    assert removed["active"] is False
    assert removed["persistence_degraded"] is False


def test_disabled_snapshot_stays_detached(tmp_path):
    payload = json.loads(_time_snapshot(total_seconds=1800))
    payload["status"] = "disabled"
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = json.dumps(payload)
    store = lsm_state.LSMStore(tmp_path)

    state = store.init()

    assert state["budget"]["active"] is False
    assert state["budget"]["source"] == "unbudgeted"


# ── LSM state dir rename + per-attempt history ───────────────────────────


def test_init_creates_LSM_dir(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    assert (tmp_path / "LSM" / "state.json").is_file()
    assert not (tmp_path / "auto_research").exists()


def test_attempt_history_records_and_index(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    store.add_attempt("hypothesis one", substages=["6", "7"], cost_class="pilot")
    store.append_result({"attempt_id": "A001", "metric": 0.81})
    store.add_lesson("bf16 not fp16")
    store.set_attempt_status("A001", "accepted", decision="ACCEPT",
                             reason="best", key_metrics={"acc": 0.81}, make_best=True)
    adir = tmp_path / "LSM" / "attempts" / "A001"
    assert (adir / "attempt.json").is_file()
    md = (adir / "attempt.md").read_text(encoding="utf-8")
    assert "hypothesis one" in md and "ACCEPT" in md and "bf16 not fp16" in md
    assert (adir / "results.jsonl").is_file()  # per-attempt result mirror
    index = (tmp_path / "LSM" / "attempts" / "INDEX.md").read_text(encoding="utf-8")
    assert "A001" in index and "accepted" in index


def test_legacy_auto_research_dir_is_ignored(tmp_path):
    legacy = tmp_path / "auto_research"
    legacy.mkdir()
    (legacy / "state.json").write_text("{}", encoding="utf-8")

    store = lsm_state.LSMStore(tmp_path)

    assert store.root == tmp_path / "LSM"
    assert not store.exists()


def test_rebuild_attempts_backfills_empty_dir(tmp_path):
    import shutil
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    store.add_attempt("h1")
    shutil.rmtree(tmp_path / "LSM" / "attempts")  # simulate empty attempts/
    n = store.rebuild_attempt_records()
    assert n == 1
    assert (tmp_path / "LSM" / "attempts" / "A001" / "attempt.md").is_file()
    assert (tmp_path / "LSM" / "attempts" / "INDEX.md").is_file()


def test_rebuild_attempts_archives_orphan_side_records(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    store.add_attempt("h1")
    orphan = tmp_path / "LSM" / "attempts" / "A999"
    _write(orphan / "attempt.json", '{"id": "A999"}')
    _write(orphan / "evidence" / "result.json", '{"score": 0.9}')

    store.rebuild_attempt_records()

    assert not orphan.exists()
    archived = list((tmp_path / "LSM" / "orphaned_attempts").glob("A999-*"))
    assert len(archived) == 1
    assert (archived[0] / "evidence" / "result.json").is_file()


def test_save_synchronizes_attempt_side_record(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    store.add_attempt("h1")
    state = store.load()
    state["attempts"][0]["hypothesis"] = "updated hypothesis"

    store.save(state)

    derived = json.loads(
        (store.attempt_dir("A001") / "attempt.json").read_text(encoding="utf-8")
    )
    assert derived == state["attempts"][0]


def test_attempt_side_record_tampering_blocks_completion(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    store.add_attempt("h1")
    record = store.attempt_dir("A001") / "attempt.json"
    payload = json.loads(record.read_text(encoding="utf-8"))
    payload["status"] = "accepted"
    record.write_text(json.dumps(payload), encoding="utf-8")

    findings = lsm_gate.check_attempt_record_consistency(store, store.load())

    assert [finding.code for finding in findings] == ["attempt_record_diverged"]


def test_orphan_attempt_side_record_blocks_until_rebuild(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    store.add_attempt("h1")
    orphan = store.attempt_dir("A999")
    _write(orphan / "attempt.json", '{"id": "A999"}')

    findings = lsm_gate.check_attempt_record_consistency(store, store.load())
    assert [finding.code for finding in findings] == ["attempt_record_orphaned"]

    store.rebuild_attempt_records()

    assert [finding.code for finding in lsm_gate.check_attempt_record_consistency(
        store, store.load()
    )] == ["attempt_records_consistent"]


def test_schema_v3_rejects_unsafe_attempt_id(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    state = store.load()
    state["attempts"] = [{
        "id": "../outside",
        "attempt_type": "empirical",
        "status": "running",
    }]

    with pytest.raises(ValueError, match="attempt id"):
        store.save(state)


def _accepted_interval_attempt(tmp_path, *, estimate, include_manifest=True):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    _write(
        tmp_path / "experiment" / "canonical.json",
        json.dumps({"methods": {"candidate": {"score": 0.5}}}),
    )
    _write(
        tmp_path / "experiment" / "bootstrap.json",
        json.dumps({
            "bootstrap_stats": {
                "candidate": {
                    "score": estimate,
                    "score_ci": {"low": 0.4, "high": 0.6},
                },
            },
        }),
    )
    evidence = ["experiment/canonical.json", "experiment/bootstrap.json"]
    if include_manifest:
        _write(
            tmp_path / "experiment" / "statistical_validation.json",
            json.dumps({
                "schema_version": 1,
                "checks": [{
                    "artifact": "experiment/bootstrap.json",
                    "estimate_pointer": "/bootstrap_stats/candidate/score",
                    "source": "experiment/canonical.json",
                    "source_pointer": "/methods/candidate/score",
                    "tolerance": 1e-12,
                }],
            }),
        )
        evidence.append("experiment/statistical_validation.json")
    store.add_attempt("interval analysis")
    store.set_attempt_status(
        "A001",
        "accepted",
        decision="ACCEPT",
        evidence_refs=evidence,
        make_best=True,
    )
    return store


def test_interval_evidence_requires_point_estimate_manifest(tmp_path):
    store = _accepted_interval_attempt(
        tmp_path,
        estimate=0.5,
        include_manifest=False,
    )

    findings = lsm_gate.check_statistical_point_estimates(store, store.load())

    assert [finding.code for finding in findings] == [
        "statistical_verification_missing"
    ]
    assert findings[0].severity == "block"


def test_interval_evidence_blocks_mismatched_point_estimate(tmp_path):
    store = _accepted_interval_attempt(tmp_path, estimate=-0.1)

    findings = lsm_gate.check_statistical_point_estimates(store, store.load())

    assert [finding.code for finding in findings] == [
        "statistical_point_estimate_mismatch"
    ]
    assert "candidate/score" in findings[0].message


def test_interval_evidence_rejects_byte_identical_source_alias(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    payload = json.dumps({
        "score": 0.5,
        "score_ci": {"low": 0.4, "high": 0.6},
    })
    _write(tmp_path / "experiment" / "bootstrap.json", payload)
    _write(tmp_path / "experiment" / "source-alias.json", payload)
    _write(
        tmp_path / "experiment" / "statistical_validation.json",
        json.dumps({
            "schema_version": 1,
            "checks": [{
                "artifact": "experiment/bootstrap.json",
                "estimate_pointer": "/score",
                "source": "experiment/source-alias.json",
                "source_pointer": "/score",
            }],
        }),
    )
    store.add_attempt("interval analysis")
    store.set_attempt_status(
        "A001",
        "accepted",
        decision="ACCEPT",
        evidence_refs=[
            "experiment/bootstrap.json",
            "experiment/source-alias.json",
            "experiment/statistical_validation.json",
        ],
        make_best=True,
    )

    findings = lsm_gate.check_statistical_point_estimates(store, store.load())

    assert [finding.code for finding in findings] == [
        "statistical_verification_invalid"
    ]
    assert "byte-identical copy" in findings[0].message


def test_interval_evidence_passes_complete_point_estimate_verification(tmp_path):
    store = _accepted_interval_attempt(tmp_path, estimate=0.5)

    findings = lsm_gate.check_statistical_point_estimates(store, store.load())

    assert [finding.code for finding in findings] == [
        "statistical_point_estimates_verified"
    ]
    assert findings[0].severity == "pass"


def test_generic_estimate_with_nested_interval_requires_verification(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    _write(
        tmp_path / "experiment" / "bootstrap.json",
        json.dumps({
            "effect": {
                "estimate": 0.5,
                "confidence_interval": {"low": 0.4, "high": 0.6},
            },
        }),
    )
    store.add_attempt("interval analysis")
    store.set_attempt_status(
        "A001",
        "accepted",
        decision="ACCEPT",
        evidence_refs=["experiment/bootstrap.json"],
        make_best=True,
    )

    findings = lsm_gate.check_statistical_point_estimates(store, store.load())

    assert [finding.code for finding in findings] == [
        "statistical_verification_missing"
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"mean": 0.5, "ci95": [0.4, 0.6]},
        {"score": 0.5, "score_ci_95": [0.4, 0.6]},
        {"estimate": 0.5, "lower": 0.4, "upper": 0.6},
    ],
)
def test_common_interval_schemas_require_verification(tmp_path, payload):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    _write(tmp_path / "experiment" / "interval.json", json.dumps(payload))
    store.add_attempt("interval analysis")
    store.set_attempt_status(
        "A001",
        "accepted",
        decision="ACCEPT",
        evidence_refs=["experiment/interval.json"],
        make_best=True,
    )

    findings = lsm_gate.check_statistical_point_estimates(store, store.load())

    assert [finding.code for finding in findings] == [
        "statistical_verification_missing"
    ]


def test_each_accepted_interval_attempt_uses_its_own_manifest(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    store.register_hypothesis("H1", "interval estimate remains reproducible")
    for index in (1, 2):
        source = f"experiment/canonical-{index}.json"
        bootstrap = f"experiment/bootstrap-{index}.json"
        manifest = f"experiment/attempt-{index}/statistical_validation.json"
        _write(tmp_path / source, json.dumps({"score": index / 10}))
        _write(
            tmp_path / bootstrap,
            json.dumps({
                "score": index / 10,
                "score_ci": {"low": 0.0, "high": 1.0},
            }),
        )
        _write(
            tmp_path / manifest,
            json.dumps({
                "schema_version": 1,
                "checks": [{
                    "artifact": bootstrap,
                    "estimate_pointer": "/score",
                    "source": source,
                    "source_pointer": "/score",
                }],
            }),
        )
        store.add_attempt(
            f"interval analysis {index}",
            parent_attempt_id="A001" if index == 2 else None,
            target_hypothesis_ids=["H1"] if index == 2 else None,
            evidence_kind="fresh interval check" if index == 2 else None,
        )
        store.set_attempt_status(
            f"A{index:03d}",
            "accepted",
            decision="ACCEPT",
            evidence_refs=[source, bootstrap, manifest],
            make_best=True,
        )

    findings = lsm_gate.check_statistical_point_estimates(store, store.load())

    assert [finding.code for finding in findings] == [
        "statistical_point_estimates_verified"
    ]
    assert "2 interval point estimate" in findings[0].message


def _start_revision_transaction(tmp_path, *, compiled_paper=False):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    _write(tmp_path / "paper" / "main.tex", "canonical paper")
    if compiled_paper:
        _write(tmp_path / "paper" / "paper.pdf", "canonical pdf")
        _write(tmp_path / "deliverables" / "paper.pdf", "canonical pdf")
    _write(tmp_path / "reproducibility" / "report.md", "canonical report")
    _write(tmp_path / "experiment" / "a1.json", '{"score": 0.5}')
    store.add_attempt("initial result")
    store.set_attempt_status(
        "A001",
        "accepted",
        decision="ACCEPT",
        evidence_refs=["experiment/a1.json"],
        make_best=True,
    )
    store.register_hypothesis("H1", "revision preserves verified evidence")
    attempt = store.add_attempt(
        "revision result",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H1"],
        evidence_kind="fresh revision evidence",
    )
    return store, attempt


def test_revision_artifact_transaction_rolls_back_canonical_files(tmp_path):
    store, attempt = _start_revision_transaction(tmp_path)
    transaction = attempt.get("artifact_transaction")
    assert transaction and transaction["status"] == "open"
    _write(tmp_path / "paper" / "main.tex", "invalid revision")
    _write(tmp_path / "paper" / "paper.tex", "new invalid artifact")
    _write(tmp_path / "paper" / "figures" / "new-result.png", "invalid figure")
    _write(tmp_path / "experiment" / "a2.json", '{"score": 0.1}')
    store.set_attempt_status(
        "A002",
        "rejected",
        decision="REJECT",
        evidence_refs=["experiment/a2.json"],
    )

    resolution = store.resolve_artifact_transaction("A002", "rollback")

    assert resolution["action"] == "rollback"
    assert (tmp_path / "paper" / "main.tex").read_text() == "canonical paper"
    assert not (tmp_path / "paper" / "paper.tex").exists()
    assert not (tmp_path / "paper" / "figures" / "new-result.png").exists()
    discarded = list(
        (store.attempt_dir("A002") / "artifact_transaction" / "discarded").glob("*")
    )
    assert len(discarded) == 1
    assert (discarded[0] / "paper" / "main.tex").read_text() == "invalid revision"
    assert (discarded[0] / "paper" / "paper.tex").read_text() == (
        "new invalid artifact"
    )
    assert (discarded[0] / "paper" / "figures" / "new-result.png").read_text() == (
        "invalid figure"
    )


def test_revision_artifact_transaction_preserves_preexisting_auxiliary_files(
    tmp_path,
):
    _write(tmp_path / "paper" / "figures" / "result.png", "canonical figure")
    store, _ = _start_revision_transaction(tmp_path)
    _write(tmp_path / "paper" / "figures" / "result.png", "invalid figure")
    _write(tmp_path / "experiment" / "a2.json", '{"score": 0.1}')
    store.set_attempt_status(
        "A002",
        "rejected",
        decision="REJECT",
        evidence_refs=["experiment/a2.json"],
    )

    store.resolve_artifact_transaction("A002", "rollback")

    assert (tmp_path / "paper" / "figures" / "result.png").read_text() == (
        "canonical figure"
    )


def test_revision_artifact_rollback_failure_restores_working_set(
    tmp_path,
    monkeypatch,
):
    store, _ = _start_revision_transaction(tmp_path)
    _write(tmp_path / "paper" / "main.tex", "invalid revision")
    _write(tmp_path / "reproducibility" / "report.md", "invalid report")
    _write(tmp_path / "experiment" / "a2.json", '{"score": 0.1}')
    store.set_attempt_status(
        "A002",
        "rejected",
        decision="REJECT",
        evidence_refs=["experiment/a2.json"],
    )
    original_copy2 = lsm_state.shutil.copy2

    def fail_on_report_baseline(source, destination, *args, **kwargs):
        if "baseline/reproducibility/report.md" in str(source):
            raise OSError("injected rollback failure")
        return original_copy2(source, destination, *args, **kwargs)

    monkeypatch.setattr(lsm_state.shutil, "copy2", fail_on_report_baseline)

    with pytest.raises(OSError, match="injected rollback failure"):
        store.resolve_artifact_transaction("A002", "rollback")

    assert (tmp_path / "paper" / "main.tex").read_text() == "invalid revision"
    assert (tmp_path / "reproducibility" / "report.md").read_text() == (
        "invalid report"
    )
    transaction = store.attempt_dir("A002") / "artifact_transaction"
    assert not (transaction / "resolution.json").exists()
    assert store.load()["attempts"][1]["artifact_transaction"]["status"] == "open"


def test_revision_artifact_transaction_commits_verified_files(tmp_path):
    store, _ = _start_revision_transaction(tmp_path)
    _write(tmp_path / "paper" / "main.tex", "verified revision")
    _write(tmp_path / "experiment" / "a2.json", '{"score": 0.6}')
    store.set_attempt_status(
        "A002",
        "accepted",
        decision="ACCEPT",
        evidence_refs=["experiment/a2.json"],
        make_best=True,
    )

    resolution = store.resolve_artifact_transaction("A002", "commit")

    assert resolution["action"] == "commit"
    assert (tmp_path / "paper" / "main.tex").read_text() == "verified revision"
    assert store.load()["attempts"][1]["artifact_transaction"]["status"] == (
        "commit"
    )


def test_compiled_revision_commit_requires_presentation_readback(
    tmp_path,
    monkeypatch,
):
    store, _ = _start_revision_transaction(tmp_path, compiled_paper=True)
    _write(tmp_path / "experiment" / "a2.json", '{"score": 0.6}')
    store.set_attempt_status(
        "A002",
        "accepted",
        decision="ACCEPT",
        evidence_refs=["experiment/a2.json"],
        make_best=True,
    )
    monkeypatch.setattr(lsm_gate, "check_build_freshness", lambda store, state: [])
    monkeypatch.setattr(
        lsm_gate,
        "check_m3_readback",
        lambda store, state: [
            lsm_gate.Finding("warn", "readback_incomplete", "review missing")
        ],
    )

    with pytest.raises(ValueError, match="presentation review"):
        store.resolve_artifact_transaction("A002", "commit")

    transaction = store.attempt_dir("A002") / "artifact_transaction"
    assert not (transaction / "resolution.json").exists()
    assert store.load()["attempts"][1]["artifact_transaction"]["status"] == "open"


def test_open_revision_artifact_transaction_blocks_finalization(tmp_path):
    store, _ = _start_revision_transaction(tmp_path)

    findings = lsm_gate.check_artifact_transactions(store, store.load())

    assert [finding.code for finding in findings] == [
        "artifact_transaction_open"
    ]
    assert findings[0].severity == "block"
    assert "resolve-artifacts" in findings[0].message


def test_transaction_on_disk_cannot_be_hidden_by_state_edit(tmp_path):
    store, _ = _start_revision_transaction(tmp_path)
    state = store.load()
    state["attempts"][1].pop("artifact_transaction")
    store.save(state)

    findings = lsm_gate.check_artifact_transactions(store, store.load())

    assert [finding.code for finding in findings] == [
        "artifact_transaction_state_diverged"
    ]


def test_open_transaction_prevents_nested_revision_attempt(tmp_path):
    store, _ = _start_revision_transaction(tmp_path)
    store.set_attempt_status("A002", "partial", decision="REFINE")

    with pytest.raises(ValueError, match="resolve the open artifact transaction"):
        store.add_attempt(
            "nested revision",
            parent_attempt_id="A002",
            target_hypothesis_ids=["H1"],
            evidence_kind="nested revision evidence",
        )

    assert [attempt["id"] for attempt in store.load()["attempts"]] == [
        "A001",
        "A002",
    ]
    assert not store.attempt_dir("A003").exists()


def test_failed_transaction_setup_leaves_no_orphan_attempt(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    _write(tmp_path / "paper" / "main.tex", "canonical paper")
    _write(tmp_path / "experiment" / "a1.json", '{"score": 0.5}')
    store.add_attempt("initial result")
    store.set_attempt_status(
        "A001",
        "accepted",
        decision="ACCEPT",
        evidence_refs=["experiment/a1.json"],
        make_best=True,
    )
    hardlink = tmp_path / "paper" / "linked-main.tex"
    os.link(tmp_path / "paper" / "main.tex", hardlink)
    store.register_hypothesis("H1", "revision preserves verified evidence")

    with pytest.raises(ValueError, match="hardlink"):
        store.add_attempt(
            "unsafe revision",
            parent_attempt_id="A001",
            target_hypothesis_ids=["H1"],
            evidence_kind="unsafe revision evidence",
        )

    assert [attempt["id"] for attempt in store.load()["attempts"]] == ["A001"]
    assert not store.attempt_dir("A002").exists()


def test_transaction_rejects_symlinked_parent_outside_workspace(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "main.tex").write_text("outside paper", encoding="utf-8")
    (tmp_path / "paper").symlink_to(outside, target_is_directory=True)
    _write(tmp_path / "experiment" / "a1.json", '{"score": 0.5}')
    store.add_attempt("initial result")
    store.set_attempt_status(
        "A001",
        "accepted",
        decision="ACCEPT",
        evidence_refs=["experiment/a1.json"],
        make_best=True,
    )
    store.register_hypothesis("H1", "revision preserves verified evidence")

    with pytest.raises(ValueError, match="outside workspace"):
        store.add_attempt(
            "unsafe revision",
            parent_attempt_id="A001",
            target_hypothesis_ids=["H1"],
            evidence_kind="unsafe revision evidence",
        )

    assert not store.attempt_dir("A002").exists()


def test_transaction_rejects_nested_document_symlink(tmp_path):
    store = lsm_state.LSMStore(tmp_path)
    _init_store(store)
    outside = tmp_path.parent / f"{tmp_path.name}-outside-file"
    outside.write_text("outside figure", encoding="utf-8")
    (tmp_path / "paper").mkdir()
    (tmp_path / "paper" / "main.tex").write_text("paper", encoding="utf-8")
    (tmp_path / "paper" / "linked.png").symlink_to(outside)
    _write(tmp_path / "experiment" / "a1.json", '{"score": 0.5}')
    store.add_attempt("initial result")
    store.set_attempt_status(
        "A001",
        "accepted",
        decision="ACCEPT",
        evidence_refs=["experiment/a1.json"],
        make_best=True,
    )
    store.register_hypothesis("H1", "revision preserves verified evidence")

    with pytest.raises(ValueError, match="symlink"):
        store.add_attempt(
            "unsafe revision",
            parent_attempt_id="A001",
            target_hypothesis_ids=["H1"],
            evidence_kind="unsafe revision evidence",
        )

    assert not store.attempt_dir("A002").exists()


def test_transaction_manifest_tampering_blocks_resolution(tmp_path):
    store, _ = _start_revision_transaction(tmp_path)
    manifest = store.attempt_dir("A002") / "artifact_transaction" / "manifest.json"
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    payload["artifacts"] = []
    manifest.write_text(json.dumps(payload), encoding="utf-8")
    _write(tmp_path / "experiment" / "a2.json", '{"score": 0.6}')
    store.set_attempt_status(
        "A002",
        "accepted",
        decision="ACCEPT",
        evidence_refs=["experiment/a2.json"],
        make_best=True,
    )

    with pytest.raises(ValueError, match="manifest changed"):
        store.resolve_artifact_transaction("A002", "commit")

    findings = lsm_gate.check_artifact_transactions(store, store.load())
    assert [finding.code for finding in findings] == [
        "artifact_transaction_invalid"
    ]


