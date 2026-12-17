"""Regression tests for the LSM *progress* gates that make the iterative-science
contract enforceable (not merely advisory):

* ``check_accepted_attempt_verified`` — an accepted attempt must carry recorded
  evidence (key_metrics OR result_ledger rows).
* ``check_hypotheses_resolved`` — a falsified pre-registered hypothesis must be
  iterated on (a later attempt) OR justified (a verdict note / lesson).
* shared time checkpoints keep their original wall-clock anchor on resume.

All fixtures are SYNTHETIC and content-agnostic (no task/dataset/method words) to
prove the gates check structural LSM invariants, not any specific paper.
"""

import json
import os
import subprocess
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


@pytest.fixture(autouse=True)
def _clean_time_snapshot(monkeypatch):
    monkeypatch.delenv("COPANION_TIME_AWARENESS_SNAPSHOT", raising=False)


def _time_snapshot(total_seconds=3600, started_at=None, *, status="active"):
    started = started_at if started_at is not None else time.time()
    return json.dumps({
        "schema_version": 1,
        "status": status,
        "ledger": {
            "total_seconds": float(total_seconds),
            "started_at_utc": datetime.fromtimestamp(
                started, timezone.utc
            ).isoformat(),
            "source": "current_user_request",
            "revision": 1,
        },
    })


def _store(tmp_path, **kw):
    store = lsm_state.LSMStore(tmp_path)
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = _time_snapshot(
        total_seconds=kw.pop("budget_seconds", 3600),
    )
    store.init(**kw)
    return store


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _add_linked_empirical(
    store,
    hypothesis="linked evaluation",
    *,
    target="H1",
    parent="A001",
):
    state = store.load()
    parent_attempt = store._find_attempt(state, parent)
    assert parent_attempt is not None
    if parent_attempt.get("status") == "running":
        store.set_attempt_status(parent, "partial", decision="REFINE")
    store.register_hypothesis(target, f"registered {target}")
    return store.add_attempt(
        hypothesis,
        parent_attempt_id=parent,
        target_hypothesis_ids=[target],
        evidence_kind="fresh controlled evidence",
    )


# ── (a) verified-accept gate ─────────────────────────────────────────────


def test_accepted_attempt_without_metrics_blocks(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("H1-H4 bundled")
    store.set_attempt_status("A001", "accepted", decision="ACCEPT", make_best=True)
    msg = lsm_gate.blocking_unverified_attempt_message(str(tmp_path))
    assert msg is not None
    assert "A001" in msg and "NO durable evidence" in msg


def test_accepted_attempt_with_only_key_metrics_blocks(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("h")
    store.set_attempt_status("A001", "accepted", decision="ACCEPT",
                             key_metrics={"acc": 0.81},
                             make_best=True)
    message = lsm_gate.blocking_unverified_attempt_message(str(tmp_path))
    assert message is not None
    assert "Key metrics alone" in message


def test_accepted_attempt_with_evidence_reference_passes(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("h")
    _write(tmp_path / "experiment" / "results.jsonl", '{"score": 0.81}\n')
    store.set_attempt_status(
        "A001",
        "accepted",
        decision="ACCEPT",
        key_metrics={"acc": 0.81},
        evidence_refs=["experiment/results.jsonl"],
        make_best=True,
    )
    assert lsm_gate.blocking_unverified_attempt_message(str(tmp_path)) is None


def test_accepted_attempt_with_result_rows_passes(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("h")
    store.append_result({"attempt_id": "A001", "cell": "c1", "score": 0.7})
    store.set_attempt_status("A001", "accepted", decision="ACCEPT", make_best=True)
    assert lsm_gate.blocking_unverified_attempt_message(str(tmp_path)) is None


def test_attempt_records_generalized_exploration_provenance(tmp_path):
    store = _store(tmp_path)
    store.register_hypothesis("H1", "first claim")
    store.register_hypothesis("H2", "second claim")
    first = store.add_attempt(
        "initial comparison",
        substages=["7", "8", "9", "10"],
        target_hypothesis_ids=["H1"],
        evidence_kind="held-out comparison",
    )
    evidence = tmp_path / "experiment" / "results.jsonl"
    _write(evidence, '{"score": 0.7}\n')
    store.set_attempt_status(
        first["id"],
        "partial",
        decision="REFINE",
        evidence_refs=["experiment/results.jsonl"],
    )
    second = store.add_attempt(
        "refined comparison",
        parent_attempt_id=first["id"],
        target_hypothesis_ids=["H1", "H2", "H1"],
        evidence_kind="fresh control",
    )

    state = store.load()
    recorded_first, recorded_second = state["attempts"]
    assert recorded_first["attempt_type"] == "empirical"
    assert recorded_first["evidence"][0]["path"] == "experiment/results.jsonl"
    assert recorded_first["evidence"][0]["sha1"]
    snapshot = tmp_path / recorded_first["evidence"][0]["snapshot_path"]
    assert snapshot.read_text(encoding="utf-8") == '{"score": 0.7}\n'
    assert recorded_second["parent_attempt_id"] == first["id"]
    assert recorded_second["target_hypothesis_ids"] == ["H1", "H2"]
    assert second["evidence_kind"] == "fresh control"


def test_attempt_evidence_must_be_workspace_relative_and_exist(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("comparison")

    with pytest.raises(FileNotFoundError):
        store.set_attempt_status(
            "A001", "partial", evidence_refs=["experiment/missing.jsonl"]
        )
    with pytest.raises(ValueError):
        store.set_attempt_status("A001", "partial", evidence_refs=["/tmp/outside"])


def test_attempt_status_and_decision_are_validated(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("comparison")

    with pytest.raises(ValueError, match="attempt status"):
        store.set_attempt_status("A001", "completed")
    with pytest.raises(ValueError, match="attempt decision"):
        store.set_attempt_status("A001", "partial", decision="DONE")
    with pytest.raises(ValueError, match="can be best"):
        store.set_attempt_status("A001", "rejected", make_best=True)


def test_second_empirical_attempt_requires_closed_registered_lineage(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("first")
    with pytest.raises(ValueError, match="close the current empirical attempt"):
        store.add_attempt("concurrent sibling")

    store.set_attempt_status("A001", "partial", decision="REFINE")
    with pytest.raises(ValueError, match="parent_attempt_id"):
        store.add_attempt("orphan child")
    with pytest.raises(ValueError, match="registered"):
        store.add_attempt(
            "unknown target",
            parent_attempt_id="A001",
            target_hypothesis_ids=["H1"],
            evidence_kind="fresh split",
        )

    store.register_hypothesis("H1", "registered claim")
    child = store.add_attempt(
        "linked child",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H1"],
        evidence_kind="fresh split",
    )
    assert child["parent_attempt_id"] == "A001"


def test_master_state_reconciliation_binds_logical_task_identity(tmp_path):
    _write(tmp_path / "task.json", json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "a" * 32,
        "initial_request": "original task",
        "time_awareness": {"ledger_id": "b" * 32},
    }))
    store = _store(tmp_path)
    assert lsm_gate.blocking_state_reconciliation_message(str(tmp_path)) is None

    task = json.loads((tmp_path / "task.json").read_text(encoding="utf-8"))
    task["logical_task_uuid"] = "c" * 32
    _write(tmp_path / "task.json", json.dumps(task))

    message = lsm_gate.blocking_state_reconciliation_message(str(tmp_path))
    assert message is not None
    assert "logical_task_uuid" in message


def test_master_state_reconciliation_rejects_doing_plan(tmp_path):
    store = _store(tmp_path)
    _write(tmp_path / "plan.json", json.dumps({
        "kind": "copanion_task_plan",
        "plan": {
            "steps": [{"id": 1, "description": "unfinished", "status": "doing"}],
        },
    }))

    message = lsm_gate.blocking_state_reconciliation_message(str(tmp_path))
    assert message is not None
    assert "plan state still has incomplete steps" in message


def test_master_state_reconciliation_reads_canonical_workflow_steps(tmp_path):
    _write(tmp_path / "task.json", json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "a" * 32,
        "initial_request": "task",
    }))
    store = _store(tmp_path)
    _write(tmp_path / ".workflow_state.json", json.dumps({
        "schema_version": 2,
        "workflow": {
            "orchestrator": "auto-research",
            "steps": [{"skill": "research-paper-draft", "status": "todo"}],
        },
    }))

    message = lsm_gate.blocking_state_reconciliation_message(str(tmp_path))

    assert message is not None
    assert "research-paper-draft" in message


def test_master_state_reconciliation_requires_task_identity(tmp_path):
    store = _store(tmp_path)

    message = lsm_gate.blocking_state_reconciliation_message(str(tmp_path))

    assert message is not None
    assert "task.json does not provide" in message


def test_legacy_task_identity_can_be_bound_once_but_not_reassigned(tmp_path):
    store = _store(tmp_path)
    _write(tmp_path / "task.json", json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "a" * 32,
        "initial_request": "original task",
    }))

    identity = store.bind_task_identity("migrate pre-identity state")

    assert identity["logical_task_uuid"] == "a" * 32
    task = json.loads((tmp_path / "task.json").read_text(encoding="utf-8"))
    task["logical_task_uuid"] = "b" * 32
    _write(tmp_path / "task.json", json.dumps(task))
    with pytest.raises(ValueError, match="different logical task"):
        store.bind_task_identity("unsafe reassignment")


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("attempt_type", "custom_experiment", "attempt type"),
        ("status", "completed", "attempt status"),
        ("decision", "DONE", "attempt decision"),
    ],
)
def test_schema_v3_load_rejects_invalid_direct_attempt_fields(
    tmp_path,
    field,
    value,
    message,
):
    store = _store(tmp_path)
    store.add_attempt("comparison")
    state = json.loads(store.state_path.read_text(encoding="utf-8"))
    state["attempts"][0][field] = value
    store.state_path.write_text(json.dumps(state), encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        store.load()


def test_empirical_finalization_requires_a_valid_best_attempt(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("comparison")
    _write(tmp_path / "experiment" / "results.jsonl", '{"score": 0.81}\n')
    store.set_attempt_status(
        "A001",
        "partial",
        decision="REFINE",
        evidence_refs=["experiment/results.jsonl"],
    )

    message = lsm_gate.blocking_unverified_attempt_message(str(tmp_path))

    assert message is not None
    assert "best_attempt_id" in message
    assert "accepted" in message


def test_noncanonical_best_attempt_status_blocks(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("comparison")
    state = store.load()
    state["attempts"][0]["status"] = "completed"
    state["best_attempt_id"] = "A001"

    with pytest.raises(ValueError, match="attempt status"):
        store.save(state)


def test_cyclic_attempt_lineage_is_rejected_on_save(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("first")
    store.set_attempt_status("A001", "partial", decision="REFINE")
    store.register_hypothesis("H1", "claim")
    store.add_attempt(
        "second",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H1"],
        evidence_kind="fresh comparison",
    )
    state = store.load()
    state["attempts"][0]["parent_attempt_id"] = "A002"

    with pytest.raises(ValueError, match="lineage contains a cycle"):
        store.save(state)


def test_next_attempt_id_uses_maximum_existing_number(tmp_path):
    store = _store(tmp_path)
    state = store.load()
    state["attempts"] = [
        {
            "id": "A001",
            "attempt_type": "empirical",
            "status": "rejected",
            "hypothesis": "first",
        },
        {
            "id": "A003",
            "attempt_type": "empirical",
            "status": "rejected",
            "hypothesis": "third",
        },
    ]
    state["current_attempt_id"] = "A003"
    store.save(state)

    attempt = store.add_attempt("next", attempt_type="analysis")

    assert attempt["id"] == "A004"


def test_missing_best_attempt_reference_blocks(tmp_path):
    store = _store(tmp_path)
    state = store.load()
    state["best_attempt_id"] = "A999"

    with pytest.raises(ValueError, match="best_attempt_id"):
        store.save(state)



def test_lsm_hard_gate_messages_remain_judge_evidence(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("comparison")
    state = store.load()
    state["attempts"][0]["status"] = "completed"
    state["best_attempt_id"] = "A001"
    store.state_path.write_text(json.dumps(state), encoding="utf-8")

    message = lsm_gate.blocking_unverified_attempt_message(str(tmp_path))

    assert message is not None
    assert "unreadable or invalid" in message
    assert "attempt status" in message


def test_legacy_attempt_without_substages_remains_empirical():
    assert lsm_gate.attempt_type({"id": "A001", "substages": []}) == "empirical"


def test_typed_child_does_not_retroactively_invalidate_legacy_note(tmp_path):
    store = _store(tmp_path)
    state = store.load()
    state["attempts"] = [{
        "id": "A001",
        "status": "partial",
        "hypothesis": "legacy comparison",
        "substages": [],
        "start_time": "2026-01-01T00:00:00+00:00",
        "end_time": "2026-01-01T00:10:00+00:00",
        "key_metrics": {"score": 0.4},
    }]
    state["current_attempt_id"] = "A001"
    store.save(state)
    store.set_hypothesis_verdict(
        "H1", "unsupported", note="negative result retained from legacy run",
        attempt_id="A001",
    )
    store.add_attempt(
        "typed follow-up",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H1"],
        evidence_kind="fresh control",
    )

    assert lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path)) is None


def test_effective_iteration_requires_a_fresh_evidence_fingerprint(tmp_path):
    store = _store(tmp_path)
    evidence = tmp_path / "experiment" / "results.jsonl"
    _write(evidence, '{"score": 0.5}\n')
    store.add_attempt("initial comparison")
    store.set_attempt_status(
        "A001", "partial", decision="REFINE",
        evidence_refs=["experiment/results.jsonl"]
    )
    store.register_hypothesis("H1", "claim")
    store.add_attempt(
        "linked comparison",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H1"],
        evidence_kind="fresh held-out comparison",
    )
    store.set_attempt_status(
        "A002", "partial", decision="REFINE",
        evidence_refs=["experiment/results.jsonl"]
    )
    assert lsm_gate.effective_iteration_attempts(store, store.load()) == []

    _write(evidence, '{"score": 0.7, "split": "held-out"}\n')
    store.set_attempt_status(
        "A002", "partial", decision="REFINE",
        evidence_refs=["experiment/results.jsonl"]
    )
    assert [
        attempt["id"]
        for attempt in lsm_gate.effective_iteration_attempts(store, store.load())
    ] == ["A002"]


def test_persisted_snapshot_must_stay_in_attempt_evidence_directory(tmp_path):
    store = _store(tmp_path)
    external = tmp_path / "external.jsonl"
    _write(external, '{"score": 0.9}\n')
    store.add_attempt("comparison")
    state = store.load()
    state["attempts"][0]["evidence"] = [{
        "path": "external.jsonl",
        "snapshot_path": str(external),
        "sha1": lsm_state._sha1_file(external),
        "size": external.stat().st_size,
    }]
    store.save(state)

    assert lsm_gate.attempt_evidence_hashes(store, store.load()["attempts"][0]) == set()


def test_typed_attempt_cannot_claim_digest_without_snapshot(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("comparison")
    state = store.load()
    state["attempts"][0]["evidence"] = [{
        "path": "missing.jsonl",
        "sha1": "a" * 40,
        "size": 1,
    }]
    store.save(state)

    assert lsm_gate.attempt_evidence_hashes(store, store.load()["attempts"][0]) == set()


def test_hypothesis_disposition_is_structured_and_requires_reason(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("comparison")

    with pytest.raises(ValueError):
        store.set_hypothesis_verdict(
            "H1", "unsupported", disposition="ACCEPT_NEGATIVE_RESULT"
        )
    row = store.set_hypothesis_verdict(
        "H1",
        "unsupported",
        disposition="ACCEPT_NEGATIVE_RESULT",
        disposition_reason="the negative result directly answers the claim",
    )

    assert row["disposition"] == "ACCEPT_NEGATIVE_RESULT"
    assert row["disposition_reason"] == (
        "the negative result directly answers the claim"
    )


def test_hypothesis_status_and_verdict_are_validated(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("comparison")

    with pytest.raises(ValueError, match="hypothesis status"):
        store.register_hypothesis("H1", status="unsuported")
    with pytest.raises(ValueError, match="hypothesis verdict"):
        store.set_hypothesis_verdict("H1", "unsuported")


def test_reregister_hypothesis_preserves_existing_verdict(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("comparison")
    store.set_attempt_status("A001", "partial", decision="ACCEPT")
    store.set_hypothesis_verdict("H1", "supported", attempt_id="A001")

    row = store.register_hypothesis("H1", statement="refined wording")

    assert row["status"] == "supported"
    assert row["statement"] == "refined wording"


def test_typed_hypothesis_verdict_from_running_attempt_blocks_finalize(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("comparison")
    store.set_hypothesis_verdict("H1", "supported", attempt_id="A001")

    message = lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path))

    assert message is not None
    assert "non-terminal attempt A001" in message


def test_unknown_persisted_hypothesis_status_blocks(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("comparison")
    state = store.load()
    state["hypotheses"] = [{
        "id": "H1",
        "status": "unsuported",
        "attempt_id": "A001",
    }]
    store.save(state)

    message = lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path))

    assert message is not None
    assert "unknown hypothesis status" in message


def test_later_rejected_attempt_cannot_hide_unverified_accepted_attempt(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("first")
    store.set_attempt_status("A001", "accepted", decision="ACCEPT")
    _add_linked_empirical(store, "second")
    store.set_attempt_status("A002", "rejected", decision="REJECT")

    message = lsm_gate.blocking_unverified_attempt_message(str(tmp_path))

    assert message is not None
    assert "A001" in message


def test_corrupt_existing_lsm_state_hard_blocks_state_dependent_gates(tmp_path):
    store = _store(tmp_path)
    store.state_path.write_text("{", encoding="utf-8")

    messages = [
        lsm_gate.blocking_evidence_message(str(tmp_path)),
        lsm_gate.blocking_unverified_attempt_message(str(tmp_path)),
        lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path)),
    ]

    assert all(message is not None for message in messages)
    assert all("unreadable or invalid" in message for message in messages)


def test_partial_attempt_selected_as_best_requires_evidence(tmp_path):
    # A partial attempt is otherwise inert, but selecting it as best makes it the
    # final evidence basis and therefore subject to evidence ownership checks.
    store = _store(tmp_path)
    store.add_attempt("h")
    store.set_attempt_status("A001", "partial", decision="ACCEPT")
    st = store.load()
    st["best_attempt_id"] = "A001"
    store.save(st)
    message = lsm_gate.blocking_unverified_attempt_message(str(tmp_path))
    assert message is not None
    assert "owns NO durable evidence" in message


def test_verified_gate_inert_for_survey(tmp_path):
    store = _store(tmp_path, paper_type="survey")
    store.add_attempt("h")
    store.set_attempt_status("A001", "accepted", make_best=True)
    assert lsm_gate.blocking_unverified_attempt_message(str(tmp_path)) is None


# ── (b) iterate-or-justify on a falsified hypothesis ─────────────────────


def test_falsified_hypothesis_without_resolution_blocks(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("h")
    store.set_attempt_status("A001", "accepted", key_metrics={"acc": 0.5},
                             make_best=True)
    store.set_hypothesis_verdict("H3", "unsupported")
    msg = lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path))
    assert msg is not None
    assert "H3" in msg


def test_falsified_hypothesis_with_note_passes(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("h")
    store.set_attempt_status("A001", "partial", decision="ACCEPT")
    store.set_hypothesis_verdict("H3", "unsupported",
                                 note="kept as negative result; budget exhausted")
    assert lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path)) is None


def test_lesson_alone_does_not_replace_structured_disposition(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("h")
    store.set_attempt_status("A001", "partial", decision="REFINE")
    store.set_hypothesis_verdict("H3", "unsupported")
    store.add_lesson("H3 predictor underperformed the mean baseline; do not retry")
    message = lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path))
    assert message is not None
    assert "structured disposition" in message


def test_falsified_hypothesis_with_later_attempt_passes(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("h")
    store.append_result({"attempt_id": "A001", "score": 0.4})
    store.set_attempt_status("A001", "partial", decision="REFINE")
    store.set_hypothesis_verdict(
        "H3",
        "unsupported",
        disposition="RETEST",
        disposition_reason="a fresh control can distinguish the failure mode",
    )
    store.add_attempt(
        "h refined",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H3"],
        evidence_kind="fresh control",
    )
    store.append_result({"attempt_id": "A002", "score": 0.6})
    store.set_attempt_status("A002", "partial", decision="REFINE")
    assert lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path)) is None


def test_supported_hypothesis_never_blocks(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("h")
    store.set_attempt_status("A001", "partial", decision="ACCEPT")
    store.set_hypothesis_verdict("H1", "supported")
    assert lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path)) is None


def test_hypothesis_verdict_defaults_to_current_attempt(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("shared evaluation")
    row = store.set_hypothesis_verdict("H2", "supported")
    assert row["attempt_id"] == "A001"


def test_hypothesis_verdict_defaults_new_event_to_current_attempt(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("first evaluation")
    store.set_hypothesis_verdict("H2", "inconclusive")
    _add_linked_empirical(store, "second evaluation", target="H2")
    row = store.set_hypothesis_verdict("H2", "unsupported", note="reviewed later")
    assert row["attempt_id"] == "A002"
    rows = [json.loads(line) for line in
            store.hypothesis_ledger.read_text(encoding="utf-8").splitlines()]
    events = [row for row in rows if row.get("event") == "verdict"]
    assert [row["attempt_id"] for row in events] == ["A001", "A002"]


def test_hypothesis_verdict_explicit_attempt_updates_provenance(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("first evaluation")
    store.set_hypothesis_verdict("H2", "inconclusive")
    _add_linked_empirical(store, "second evaluation", target="H2")
    row = store.set_hypothesis_verdict("H2", "supported", attempt_id="A002")
    assert row["attempt_id"] == "A002"


def test_new_verdict_clears_stale_note_from_prior_attempt(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("first evaluation")
    store.set_hypothesis_verdict(
        "H2", "unsupported", note="A001 negative result retained"
    )
    _add_linked_empirical(store, "second evaluation", target="H2")
    row = store.set_hypothesis_verdict(
        "H2", "unsupported", attempt_id="A002"
    )
    assert row["note"] == ""
    assert lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path)) is not None


def test_hypothesis_verdict_rejects_unknown_attempt(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("evaluation")
    with pytest.raises(KeyError, match="A999"):
        store.set_hypothesis_verdict(
            "H2", "supported", attempt_id="A999"
        )


def test_result_and_hypothesis_registration_reject_unknown_attempt(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(KeyError, match="A999"):
        store.append_result({"attempt_id": "A999", "score": 0.7})
    with pytest.raises(KeyError, match="A999"):
        store.register_hypothesis("H2", "claim", attempt_id="A999")
    assert store.result_ledger.read_text(encoding="utf-8") == ""


def test_lesson_rejects_unknown_attempt_before_global_append(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(KeyError, match="A999"):
        store.add_lesson("orphan lesson", attempt_id="A999")
    assert store.lessons_path.read_text(encoding="utf-8") == (
        "# LSM lessons (what worked / failed / do-not-retry)\n"
    )


def test_hypothesis_verdicts_append_history_events(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("first evaluation")
    store.set_hypothesis_verdict("H2", "inconclusive", attempt_id="A001")
    _add_linked_empirical(store, "second evaluation", target="H2")
    store.set_hypothesis_verdict(
        "H2", "supported", note="replicated", attempt_id="A002"
    )
    rows = [json.loads(line) for line in
            store.hypothesis_ledger.read_text(encoding="utf-8").splitlines()]
    events = [row for row in rows if row.get("event") == "verdict"]
    assert [(row["attempt_id"], row["verdict"]) for row in events] == [
        ("A001", "inconclusive"), ("A002", "supported"),
    ]


def test_no_verdicts_warns_when_hypotheses_enumerated(tmp_path):
    _write(tmp_path / "hypotheses.md", "## H1 — a\n## H2 — b\n## H3 — c\n")
    store = _store(tmp_path)
    store.add_attempt("h")
    store.set_attempt_status("A001", "accepted", key_metrics={"acc": 0.5},
                             make_best=True)
    findings = lsm_gate.check_hypotheses_resolved(store, store.load())
    assert [f.code for f in findings] == ["no_hypothesis_verdicts"]
    assert findings[0].severity == "block"
    assert lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path)) is not None


def test_hypotheses_gate_inert_for_survey(tmp_path):
    store = _store(tmp_path, paper_type="survey")
    store.add_attempt("h")
    store.set_hypothesis_verdict("H3", "unsupported")
    assert lsm_gate.blocking_falsified_hypothesis_message(str(tmp_path)) is None


# ── (c) shared wall-clock anchor and revisions ──────────────────────────


def test_resume_cannot_rebaseline_expired_shared_clock(tmp_path):
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = _time_snapshot(
        total_seconds=3600,
        started_at=time.time() - 100_000,
    )
    store = lsm_state.LSMStore(tmp_path)
    store.init()

    before = store.recompute_budget(store.load())["budget"]
    after = store.recompute_budget(store.load())["budget"]

    assert before["remaining_seconds"] == 0.0
    assert after["elapsed_seconds"] >= before["elapsed_seconds"]
    assert not hasattr(store, "rebaseline_budget")


def test_shared_snapshot_revision_updates_total_without_reset(tmp_path):
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = _time_snapshot(3600)
    store = lsm_state.LSMStore(tmp_path)
    store.init()
    payload = json.loads(_time_snapshot(3600))
    payload["ledger"]["total_seconds"] = 7200.0
    payload["ledger"]["revision"] = 2
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = json.dumps(payload)

    budget = store.recompute_budget(store.load())["budget"]

    assert budget["total_seconds"] == 7200.0
    assert budget["elapsed_seconds"] < 2.0
    assert budget["source"] == "shared_time_awareness"


# ── (d) CLI smoke for the new subcommands ────────────────────────────────


def test_cli_register_and_verdict_with_shared_time(tmp_path):
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = _time_snapshot()
    assert lsm_state.main(["--workspace", str(tmp_path), "init"]) == 0
    assert lsm_state.main(["--workspace", str(tmp_path),
                           "register-hypothesis", "--id", "H1",
                           "--statement", "x beats y"]) == 0
    assert lsm_state.main(["--workspace", str(tmp_path),
                           "set-hypothesis-verdict", "--id", "H1",
                           "--verdict", "supported"]) == 0
    state = json.loads((tmp_path / "LSM" / "state.json").read_text())
    assert state["hypotheses"][0]["id"] == "H1"
    assert state["hypotheses"][0]["status"] == "supported"
    assert state["budget"]["total_seconds"] == 3600.0


def test_cli_records_structured_iteration_decision(tmp_path):
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = _time_snapshot()
    assert lsm_state.main(["--workspace", str(tmp_path), "init"]) == 0
    assert lsm_state.main(["--workspace", str(tmp_path), "add-attempt",
                           "--hypothesis", "shared evaluation"]) == 0
    payload = {
        "paper_viable": True,
        "best_next_attempt": "held-out check",
        "target_hypotheses": "H1",
        "new_independent_evidence": "fresh split",
        "estimated_cost_hours": 0.5,
        "estimate_inputs": {
            "measured_seconds_per_unit": 60.0,
            "remaining_units": 30,
            "source_receipts": [],
        },
        "fits_budget": True,
        "expected_information_gain": "high",
        "should_iterate": True,
        "reason": "cheap decisive test",
        "workflow_decision": "REFINE",
    }
    assert lsm_state.main([
        "--workspace", str(tmp_path), "set-iteration-decision",
        "--attempt", "A001", "--json", json.dumps(payload),
    ]) == 0
    state = lsm_state.LSMStore(tmp_path).load()
    recorded = state["attempts"][0]["iteration_decision"]
    assert {key: recorded[key] for key in payload} == payload
    assert recorded["recorded_at"]


def test_iteration_decision_rejects_unknown_attempt(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(KeyError, match="A999"):
        store.set_iteration_decision("A999", {
            "estimate_inputs": {
                "measured_seconds_per_unit": 0,
                "remaining_units": 0,
                "source_receipts": [],
            }
        })


def test_iteration_decision_rejects_missing_estimate_shape_immediately(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("shared evaluation")

    with pytest.raises(ValueError, match="estimate_inputs must be an object"):
        store.set_iteration_decision("A001", {"estimate_inputs": []})


# ── (e) the new gates are registered as transitions ──────────────────────


def test_new_gates_registered_in_transitions():
    assert "attempt_verified" in lsm_gate.TRANSITIONS
    assert "hypotheses_resolved" in lsm_gate.TRANSITIONS
    assert "iteration_decision" in lsm_gate.TRANSITIONS
    assert "iteration_headroom" in lsm_gate.TRANSITIONS


# ── (e2) iteration headroom: nudge a 2nd attempt after a single failure ──


def _seed_single_failed_attempt(tmp_path, **kw):
    store = _store(tmp_path, **kw)
    store.add_attempt("H1 single")
    store.append_result({"attempt_id": "A001", "acc": 0.5})
    store.set_attempt_status("A001", "accepted", key_metrics={"acc": 0.5},
                             make_best=True)
    store.set_hypothesis_verdict("H1", "unsupported")  # falsified
    return store


def test_iteration_headroom_warns_on_single_attempt_after_failure(tmp_path):
    _seed_single_failed_attempt(tmp_path)
    msg = lsm_gate.blocking_iteration_headroom_note(str(tmp_path))
    assert msg is not None
    assert "SECOND attempt" in msg
    assert "H1" in msg


def test_iteration_headroom_info_when_budget_stopped(tmp_path):
    store = _seed_single_failed_attempt(tmp_path)
    st = store.load()
    st["stop_reason"] = "STOP_BUDGET"
    store.save(st)
    # An explicit budget stop downgrades warn → info: no advisory note surfaced.
    assert lsm_gate.blocking_iteration_headroom_note(str(tmp_path)) is None
    findings = lsm_gate.check_iteration_headroom(store, store.load())
    assert findings and findings[0].severity == "info"


def test_iteration_headroom_inert_with_effective_second_attempt(tmp_path):
    store = _seed_single_failed_attempt(tmp_path)
    store.add_attempt(
        "H1 refined",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H1"],
        evidence_kind="fresh held-out comparison",
    )
    store.append_result({"attempt_id": "A002", "acc": 0.7})
    assert lsm_gate.blocking_iteration_headroom_note(str(tmp_path)) is None


def test_iteration_headroom_inert_without_failure(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("H1 single")
    store.set_attempt_status("A001", "accepted", key_metrics={"acc": 0.9},
                             make_best=True)
    store.set_hypothesis_verdict("H1", "supported")  # not falsified
    assert lsm_gate.blocking_iteration_headroom_note(str(tmp_path)) is None


def test_iteration_headroom_inert_for_survey(tmp_path):
    _seed_single_failed_attempt(tmp_path, paper_type="survey")
    assert lsm_gate.blocking_iteration_headroom_note(str(tmp_path)) is None


def test_iteration_headroom_silent_on_revision_after_finalize(tmp_path):
    # A follow-up/revision of an ALREADY-FINALIZED run (a compiled PDF exists)
    # must NOT nudge a brand-new experiment attempt — the user has returned to a
    # completed paper to do something specific, and that instruction governs.
    store = _seed_single_failed_attempt(tmp_path)
    # same state would WARN without a deliverable (see the warn test above)
    assert lsm_gate.blocking_iteration_headroom_note(str(tmp_path)) is not None
    pdf = tmp_path / "deliverables" / "paper.pdf"
    pdf.parent.mkdir(parents=True, exist_ok=True)
    pdf.write_bytes(b"%PDF-1.5\n%%EOF\n")
    assert lsm_gate.blocking_iteration_headroom_note(str(tmp_path)) is None
    assert lsm_gate.check_iteration_headroom(store, store.load()) == []


def test_iteration_headroom_never_hard_blocks(tmp_path):
    # Advisory only: even the worst single-attempt case must not HARD-block the
    # master completion validator (a single attempt is sometimes legitimate).
    _seed_single_failed_attempt(tmp_path)
    findings = lsm_gate.check_iteration_headroom(
        lsm_state.LSMStore(tmp_path), lsm_state.LSMStore(tmp_path).load()
    )
    assert findings and all(f.severity != "block" for f in findings)


# ── (e3) model-owned iteration-value decision ───────────────────────────


def _record_iteration_decision(store, *, should_iterate, decision,
                               attempt="A001", **overrides):
    next_stage = {
        "PROCEED": "research-paper-draft",
        "REFINE": "research-experiment-run",
        "PIVOT": "research-novelty-check",
    }[decision]
    pilot = store.workspace / "experiment/receipts/pilot.json"
    _write(pilot, json.dumps({"seconds_per_unit": 60.0}))
    payload = {
        "paper_viable": True,
        "success_criteria_status": "met",
        "unmet_success_criteria": [],
        "research_payoff": "substantial",
        "ambition_gap": [],
        "further_bet_evidence": "robustness" if should_iterate else "none",
        "blocking_constraints": [],
        "best_next_attempt": "a narrow held-out validation",
        "target_hypotheses": "H1",
        "new_independent_evidence": "a fresh split not used for selection",
        "estimated_cost_hours": 0.5,
        "estimate_inputs": {
            "measured_seconds_per_unit": 60.0,
            "remaining_units": 30,
            "source_receipts": [{
                "path": "experiment/receipts/pilot.json",
                "sha1": lsm_state._sha1_file(pilot),
            }],
        },
        "fits_budget": True,
        "expected_information_gain": "high" if should_iterate else "low",
        "should_iterate": should_iterate,
        "next_stage": next_stage,
        "handoff_brief": "preserve valid evidence; repair the owning layer",
        "reason": "the follow-up can change the claim at low cost",
        "workflow_decision": decision,
    }
    payload.update(overrides)
    return store.set_iteration_decision(attempt, payload)


def test_iteration_decision_missing_is_advisory(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_missing"]
    assert findings[0].severity == "warn"


def test_iteration_decision_complete_passes(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(store, should_iterate=True, decision="REFINE")
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_recorded"]
    assert findings[0].severity == "pass"


def test_pre_route_schema_decision_infers_historical_route(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("legacy structured decision")
    _record_iteration_decision(store, should_iterate=True, decision="REFINE")
    state = store.load()
    decision = state["attempts"][0]["iteration_decision"]
    decision.pop("schema_version")
    decision.pop("next_stage")
    decision.pop("handoff_brief")
    store.save(state)

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == [
        "iteration_decision_recorded"
    ]


def test_pre_route_schema_unbudgeted_boolean_fit_remains_compatible(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("legacy structured decision")
    _record_iteration_decision(store, should_iterate=True, decision="REFINE")
    state = store.load()
    state["budget"] = {"active": False}
    decision = state["attempts"][0]["iteration_decision"]
    decision.pop("schema_version")
    decision.pop("next_stage")
    decision.pop("handoff_brief")
    decision["fits_budget"] = True
    store.save(state)

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == [
        "iteration_decision_recorded"
    ]


def test_completed_shared_clock_preserves_historical_budget_decision(
    tmp_path, monkeypatch
):
    store = _store(tmp_path)
    store.add_attempt("budgeted evaluation")
    _record_iteration_decision(
        store, should_iterate=True, decision="REFINE", fits_budget=True
    )
    monkeypatch.delenv("COPANION_TIME_AWARENESS_SNAPSHOT")

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == [
        "iteration_decision_recorded"
    ]


def test_new_decision_cannot_claim_fit_after_shared_clock_is_inactive(
    tmp_path, monkeypatch
):
    store = _store(tmp_path)
    store.add_attempt("budgeted evaluation")
    monkeypatch.delenv("COPANION_TIME_AWARENESS_SNAPSHOT")
    _record_iteration_decision(
        store, should_iterate=True, decision="REFINE", fits_budget=True
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == [
        "iteration_decision_time_unknown"
    ]


def test_refine_can_route_to_each_owning_m2_stage(tmp_path):
    for next_stage in (
        "research-method-design",
        "research-experiment-design",
        "research-code-generation",
        "research-experiment-run",
    ):
        workspace = tmp_path / next_stage
        store = _store(workspace)
        store.add_attempt("bundled evaluation")
        _record_iteration_decision(
            store,
            should_iterate=True,
            decision="REFINE",
            next_stage=next_stage,
        )
        findings = lsm_gate.check_iteration_decision(store, store.load())
        assert [finding.code for finding in findings] == [
            "iteration_decision_recorded"
        ]


def test_iteration_decision_rejects_route_inconsistent_with_decision(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(
        store,
        should_iterate=True,
        decision="REFINE",
        next_stage="research-paper-draft",
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == [
        "iteration_decision_inconsistent"
    ]


def test_iteration_decision_rejects_prose_route_disagreement(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("implementation repair")
    _record_iteration_decision(
        store,
        should_iterate=True,
        decision="REFINE",
        next_stage="research-code-generation",
    )
    _write(
        tmp_path / "analysis.md",
        "Decision: REFINE\n\n"
        "## Next Attempt Handoff\n"
        "- Route to: research-experiment-run\n",
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == [
        "iteration_decision_inconsistent"
    ]


def test_iteration_decision_uses_latest_prose_route_and_handoff(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("implementation repair")
    brief = "method valid; preserve design; repair implementation; rerun tests"
    _record_iteration_decision(
        store,
        should_iterate=True,
        decision="REFINE",
        next_stage="research-code-generation",
        handoff_brief=brief,
    )
    _write(
        tmp_path / "analysis.md",
        "## Old Attempt Handoff\n"
        "- Route to: research-experiment-run\n"
        "- Handoff brief: old route\n\n"
        "Decision: REFINE\n\n"
        "## Next Attempt Handoff\n"
        "- Route to: research-code-generation\n"
        f"- Handoff brief: {brief}\n",
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == [
        "iteration_decision_recorded"
    ]


def test_iteration_decision_rejects_prose_handoff_disagreement(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("implementation repair")
    _record_iteration_decision(
        store,
        should_iterate=True,
        decision="REFINE",
        next_stage="research-code-generation",
        handoff_brief="repair implementation",
    )
    _write(
        tmp_path / "analysis.md",
        "Decision: REFINE\n\n"
        "## Next Attempt Handoff\n"
        "- Route to: research-code-generation\n"
        "- Handoff brief: rerun unchanged code\n",
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == [
        "iteration_decision_inconsistent"
    ]


def test_iteration_decision_can_stop_after_one_attempt(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(store, should_iterate=False, decision="PROCEED")
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_recorded"]
    assert findings[0].severity == "pass"


def test_iteration_decision_cannot_stop_with_unmet_criteria_and_no_blocker(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(
        store,
        should_iterate=False,
        decision="PROCEED",
        success_criteria_status="partially_met",
        unmet_success_criteria=["quality non-inferiority is not established"],
        blocking_constraints=[],
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == ["iteration_decision_inconsistent"]


def test_iteration_decision_can_stop_when_unmet_work_is_concretely_blocked(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(
        store,
        should_iterate=False,
        decision="PROCEED",
        success_criteria_status="partially_met",
        unmet_success_criteria=["external validation remains"],
        blocking_constraints=["the required private dataset is unavailable"],
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == ["iteration_decision_recorded"]


def test_iteration_decision_continues_when_minimum_is_met_but_payoff_is_incremental(
    tmp_path,
):
    store = _store(tmp_path)
    store.add_attempt("minimum result")
    _record_iteration_decision(
        store,
        should_iterate=False,
        decision="PROCEED",
        research_payoff="incremental",
        ambition_gap=["external validity rests on one task family"],
        further_bet_evidence="external_validity",
        blocking_constraints=[],
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == ["iteration_decision_inconsistent"]


def test_iteration_decision_accepts_a_feasible_evidence_seeking_bet(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("minimum result")
    _record_iteration_decision(
        store,
        should_iterate=True,
        decision="REFINE",
        research_payoff="incremental",
        ambition_gap=["mechanism evidence is missing"],
        further_bet_evidence="mechanism",
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == ["iteration_decision_recorded"]


def test_iteration_decision_rejects_ambiguous_bet_without_evidence_goal(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("minimum result")
    _record_iteration_decision(
        store,
        should_iterate=True,
        decision="REFINE",
        research_payoff="incremental",
        ambition_gap=["the headline gain is small"],
        further_bet_evidence="none",
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == ["iteration_decision_invalid"]


def test_iteration_decision_rejects_iterating_with_no_concrete_bet(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("minimum result")
    _record_iteration_decision(
        store,
        should_iterate=True,
        decision="REFINE",
        best_next_attempt="none",
        new_independent_evidence="none",
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == ["iteration_decision_invalid"]


def test_iteration_decision_rejects_stopping_before_feasible_high_value_bet(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("substantial result")
    _record_iteration_decision(
        store,
        should_iterate=False,
        decision="PROCEED",
        expected_information_gain="high",
        blocking_constraints=[],
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == ["iteration_decision_inconsistent"]


@pytest.mark.parametrize("field", [
    "unmet_success_criteria",
    "ambition_gap",
    "blocking_constraints",
])
def test_iteration_decision_rejects_placeholder_list_values(tmp_path, field):
    store = _store(tmp_path)
    store.add_attempt("minimum result")
    overrides = {
        "success_criteria_status": "partially_met",
        "unmet_success_criteria": ["quality evidence remains"],
        "research_payoff": "incremental",
        "ambition_gap": ["external validity is narrow"],
        "blocking_constraints": ["required dataset is unavailable"],
    }
    overrides[field] = ["none"]
    _record_iteration_decision(
        store, should_iterate=False, decision="PROCEED", **overrides
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == ["iteration_decision_invalid"]


def test_model_owned_stop_cannot_override_deterministic_headroom_gate(tmp_path):
    store = _seed_single_failed_attempt(tmp_path)
    store.set_hypothesis_verdict(
        "H1", "unsupported", note="best follow-up has low information value"
    )
    _record_iteration_decision(store, should_iterate=False, decision="PROCEED")
    findings = lsm_gate.check_m2_to_m3(store, store.load())
    by_code = {finding.code: finding for finding in findings}
    assert by_code["iteration_decision_recorded"].severity == "pass"
    assert by_code["single_attempt_model_stopped"].severity == "info"
    assert by_code["first_evidence_followup_required"].severity == "block"
    assert "single_attempt_after_failure" not in by_code


def test_model_owned_one_attempt_stop_fails_strict_transition_with_headroom(tmp_path):
    store = _seed_single_failed_attempt(tmp_path)
    store.set_hypothesis_verdict(
        "H1", "unsupported", note="best follow-up has low information value"
    )
    _record_iteration_decision(store, should_iterate=False, decision="PROCEED")
    assert lsm_gate.main([
        "--workspace", str(tmp_path), "check",
        "--transition", "m2_to_m3", "--strict",
    ]) == 1


def test_iteration_decision_must_match_current_attempt(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("first evaluation")
    _record_iteration_decision(store, should_iterate=False, decision="PROCEED")
    _add_linked_empirical(store, "second evaluation")
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_missing"]
    assert "A002" in findings[0].message


def test_reopened_attempt_after_pdf_requires_fresh_iteration_decision(tmp_path):
    pdf = tmp_path / "deliverables" / "paper.pdf"
    _write(pdf, "%PDF-1.4\n%%EOF\n")
    os.utime(pdf, (time.time() - 10, time.time() - 10))
    store = _store(tmp_path)
    store.add_attempt("new evidence after publication")
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_missing"]


def test_legacy_attempt_without_decision_field_remains_compatible(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("completed evaluation")
    store.set_attempt_status(
        "A001", "accepted", decision="ACCEPT", key_metrics={"score": 0.8}
    )
    state = store.load()
    state["attempts"][0].pop("iteration_decision")
    store.save(state)
    assert lsm_gate.check_iteration_decision(store, store.load()) == []


def test_iteration_decision_rejects_invalid_enum(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(
        store, should_iterate=True, decision="REFINE",
        expected_information_gain="uncertain",
    )
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_invalid"]


def test_unbudgeted_iteration_decision_rejects_container_fit_value(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    state = store.load()
    state["budget"].update({"active": False, "source": "unbudgeted"})
    store.save(state)
    _record_iteration_decision(
        store,
        should_iterate=False,
        decision="PROCEED",
        fits_budget=["not", "a", "boolean"],
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == ["iteration_decision_invalid"]


@pytest.mark.parametrize(
    "cost", [float("nan"), float("inf"), float("-inf"), 10**400]
)
def test_iteration_decision_rejects_nonfinite_cost(tmp_path, cost):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(
        store, should_iterate=True, decision="REFINE",
        estimated_cost_hours=cost,
    )
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_invalid"]


def test_iteration_decision_rejects_zero_cost_for_feasible_unmet_work(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(
        store,
        should_iterate=False,
        decision="PROCEED",
        success_criteria_status="partially_met",
        unmet_success_criteria=["required baseline missing"],
        estimated_cost_hours=0,
        blocking_constraints=[],
    )
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_invalid"]


def test_iteration_decision_allows_zero_cost_after_all_work_is_complete(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("completed evaluation")
    _record_iteration_decision(
        store,
        should_iterate=False,
        decision="PROCEED",
        estimated_cost_hours=0.0,
        estimate_inputs={
            "measured_seconds_per_unit": 0.0,
            "remaining_units": 0,
            "source_receipts": [],
        },
    )

    findings = lsm_gate.check_iteration_decision(store, store.load())

    assert [finding.code for finding in findings] == ["iteration_decision_recorded"]


def test_documented_close_sequence_keeps_iteration_decision_fresh(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    store.append_result({"attempt_id": "A001", "score": 0.7})
    store.set_attempt_status(
        "A001", "accepted", decision="ACCEPT",
        key_metrics={"score": 0.7}, make_best=True,
    )
    store.set_hypothesis_verdict(
        "H1", "supported", note="held-out result", attempt_id="A001"
    )
    _write(tmp_path / "analysis.md", "## Decision\nDecision: PROCEED\n")
    _record_iteration_decision(store, should_iterate=False, decision="PROCEED")

    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_recorded"]


def test_nonviable_paper_cannot_proceed(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(
        store, should_iterate=False, decision="PROCEED", paper_viable=False,
    )
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_inconsistent"]


def test_iteration_decision_cannot_iterate_when_candidate_does_not_fit(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(
        store, should_iterate=True, decision="REFINE", fits_budget=False,
    )
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_time_stale"]


def test_iteration_decision_inconsistency_warns_but_never_blocks(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(store, should_iterate=True, decision="PROCEED")
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_inconsistent"]
    assert all(finding.severity != "block" for finding in findings)


def test_iteration_decision_becomes_stale_after_new_verdict(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(store, should_iterate=False, decision="PROCEED")
    store.set_hypothesis_verdict("H1", "unsupported", note="new result")
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_stale"]


def test_iteration_decision_becomes_stale_after_new_result(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(store, should_iterate=False, decision="PROCEED")
    store.append_result({"attempt_id": "A001", "score": 0.7})
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_stale"]


def test_iteration_decision_becomes_stale_after_new_lesson(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(store, should_iterate=False, decision="PROCEED")
    store.add_lesson("new interpretation", attempt_id="A001")
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_stale"]


def test_iteration_decision_becomes_stale_after_attempt_closes(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(store, should_iterate=False, decision="PROCEED")
    store.set_attempt_status(
        "A001", "accepted", decision="ACCEPT", key_metrics={"score": 0.7}
    )
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_stale"]


def test_iteration_decision_warns_when_analysis_disagrees(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    _record_iteration_decision(store, should_iterate=True, decision="REFINE")
    _write(tmp_path / "analysis.md", "## Decision\nDecision: PROCEED\n")
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_inconsistent"]


def test_iteration_decision_warns_when_attempt_status_decision_conflicts(tmp_path):
    store = _store(tmp_path)
    store.add_attempt("bundled evaluation")
    store.set_attempt_status(
        "A001", "accepted", decision="ACCEPT", key_metrics={"score": 0.7}
    )
    _record_iteration_decision(store, should_iterate=True, decision="REFINE")
    findings = lsm_gate.check_iteration_decision(store, store.load())
    assert [finding.code for finding in findings] == ["iteration_decision_inconsistent"]


def test_result_analysis_activation_prompts_decision_before_analysis(tmp_path):
    store = _store(tmp_path, budget_seconds=21600)
    store.add_attempt("shared evaluation")
    transition = os.path.join(_SCRIPTS, "step_transition.py")
    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "activate",
         "research-result-analysis"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "Iteration-value checkpoint" in result.stdout
    assert "Attempt: A001" in result.stdout
    assert "Paper viable now" in result.stdout
    assert "Should iterate" in result.stdout
    assert "set-iteration-decision" in result.stdout
    assert "agent decides" in result.stdout


def test_result_analysis_activation_reuses_closed_empirical_attempt(tmp_path):
    store = _store(tmp_path, budget_seconds=21600)
    store.add_attempt("completed evaluation")
    store.append_result({"attempt_id": "A001", "score": 0.8})
    store.set_attempt_status("A001", "accepted", key_metrics={"score": 0.8})
    transition = os.path.join(_SCRIPTS, "step_transition.py")
    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "activate",
         "research-result-analysis"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert "Analyze empirical attempt A001" in result.stdout
    assert "do NOT create an analysis-only attempt" in result.stdout
    assert "Attempt: A001" in result.stdout
    assert "set-iteration-decision --attempt A001" in result.stdout


def test_result_analysis_activation_selects_running_attempt_over_closed_pointer(tmp_path):
    store = _store(tmp_path, budget_seconds=21600)
    store.add_attempt("still-running evidence")
    store.add_attempt("closed newer attempt", attempt_type="analysis")
    store.set_attempt_status("A002", "accepted", key_metrics={"score": 0.8})
    transition = os.path.join(_SCRIPTS, "step_transition.py")
    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "activate",
         "research-result-analysis"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert store.load()["current_attempt_id"] == "A001"
    assert "Attempt: A001" in result.stdout


def test_result_analysis_deactivation_surfaces_recorded_direct_route(tmp_path):
    store = _store(tmp_path, budget_seconds=21600)
    store.add_attempt("implementation diagnosis")
    _record_iteration_decision(
        store,
        should_iterate=True,
        decision="REFINE",
        next_stage="research-code-generation",
        handoff_brief="method is valid; repair the inert implementation path",
    )
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "deactivate",
         "research-result-analysis"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "activate `research-code-generation` next" in result.stdout
    assert "repair the inert implementation path" in result.stdout


def test_result_analysis_deactivation_does_not_route_stale_decision(tmp_path):
    store = _store(tmp_path, budget_seconds=21600)
    store.add_attempt("implementation diagnosis")
    _record_iteration_decision(
        store,
        should_iterate=True,
        decision="REFINE",
        next_stage="research-code-generation",
    )
    store.append_result({"attempt_id": "A001", "score": 0.7})
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "deactivate",
         "research-result-analysis"],
        capture_output=True,
        text=True,
    )

    assert "NEXT_STAGE_OVERRIDE" not in result.stdout
    assert "not actionable yet" in result.stdout


def test_m1_candidate_revision_routes_to_recorded_owning_stage(tmp_path):
    _store(tmp_path)
    _write(
        tmp_path / "tmp/m1/branch_state.json",
        json.dumps({
            "mode": "m1_candidate",
            "current_round": 2,
            "max_rounds": 3,
        }),
    )
    _write(
        tmp_path / "tmp/m1/branch_decision.json",
        json.dumps({
            "decision": "REVISE_CANDIDATE",
            "next_stage": "research-literature-search",
            "reason": "closest prior work is still unresolved",
        }),
    )
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "deactivate",
         "research-novelty-check"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "[NEXT_STAGE_OVERRIDE:research-literature-search]" in result.stdout
    assert "round 2/3" in result.stdout
    assert "closest prior work is still unresolved" in result.stdout


def test_m1_revision_target_activation_consumes_prior_decision(tmp_path):
    parent = tmp_path / "parent"
    workspace = parent / "subagents/V1"
    workspace.mkdir(parents=True)
    _store(workspace)
    _write(
        workspace / "tmp/m1/branch_state.json",
        json.dumps({
            "mode": "m1_candidate",
            "candidate_id": "V1",
            "workspace": str(workspace),
            "parent_workspace": str(parent),
            "status": "revising",
            "current_round": 2,
            "max_rounds": 3,
        }),
    )
    _write(
        workspace / "tmp/m1/branch_decision.json",
        json.dumps({
            "decision": "REVISE_CANDIDATE",
            "next_stage": "research-literature-search",
            "round": 1,
        }),
    )
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    result = subprocess.run(
        [sys.executable, transition, str(workspace), "activate",
         "research-literature-search"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    branch = json.loads((workspace / "tmp/m1/branch_state.json").read_text())
    assert branch["status"] == "active"
    assert branch["active_stage"] == "research-literature-search"
    assert not (workspace / "tmp/m1/branch_decision.json").exists()
    assert "now requires a fresh decision" in result.stdout


def test_m1_candidate_terminal_decision_suppresses_stage_six_route(tmp_path):
    _store(tmp_path)
    _write(
        tmp_path / "tmp/m1/branch_state.json",
        json.dumps({"mode": "m1_candidate", "current_round": 3, "max_rounds": 3}),
    )
    _write(
        tmp_path / "tmp/m1/branch_decision.json",
        json.dumps({"decision": "ACCEPT_CANDIDATE", "next_stage": None}),
    )
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "deactivate",
         "research-novelty-check"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "[NEXT_STAGE_OVERRIDE:none]" in result.stdout
    assert "Activate no further skill" in result.stdout


def test_m1_candidate_missing_decision_still_suppresses_stage_six_route(tmp_path):
    _store(tmp_path)
    _write(
        tmp_path / "tmp/m1/branch_state.json",
        json.dumps({"mode": "m1_candidate", "current_round": 1, "max_rounds": 3}),
    )
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "deactivate",
         "research-novelty-check"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "[NEXT_STAGE_OVERRIDE:none]" in result.stdout
    assert "Stage 6 is suppressed" in result.stdout


def test_m1_candidate_malformed_state_does_not_emit_stage_six_override(tmp_path):
    _store(tmp_path)
    _write(tmp_path / "tmp/m1/branch_state.json", "{")
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "deactivate",
         "research-novelty-check"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "[NEXT_STAGE_OVERRIDE:none]" in result.stdout
    assert "branch state is malformed" in result.stdout


def test_m1_only_parent_deactivation_suppresses_stage_six_route(tmp_path):
    _store(tmp_path)
    _write(tmp_path / "LSM/m1_portfolio.json", json.dumps({"m1_only": True}))
    _write(tmp_path / "LSM/m1_selection.json", json.dumps({"selected_candidate_id": "V1"}))
    _write(tmp_path / "LSM/goal_contract.json", json.dumps({"approved": True}))
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "deactivate",
         "research-topic-init"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "[NEXT_STAGE_OVERRIDE:none]" in result.stdout
    assert "activate no Stage-6+ skill" in result.stdout


def test_resume_preserves_reopened_attempt_even_when_pdf_exists(tmp_path):
    store = _store(tmp_path, budget_seconds=21600)
    _write(tmp_path / "paper" / "main.tex", "# Existing draft\n")
    _write(tmp_path / "deliverables" / "paper.pdf", "%PDF-1.4\n%%EOF\n")
    store.add_attempt("new post-publication evidence")
    state = store.load()
    state["current_milestone"] = 3
    store.save(state)
    transition = os.path.join(_SCRIPTS, "step_transition.py")
    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "resume", "auto-research"],
        capture_output=True,
        text=True,
    )
    state = store.load()
    assert result.returncode == 0
    assert state["current_milestone"] == 2
    assert state["attempts"][0]["status"] == "running"
    assert "Open experiment attempt A001 preserved" in result.stdout


def test_resume_recovers_running_attempt_when_current_pointer_is_closed(tmp_path):
    store = _store(tmp_path, budget_seconds=21600)
    _write(tmp_path / "paper" / "main.tex", "# Existing draft\n")
    _write(tmp_path / "deliverables" / "paper.pdf", "%PDF-1.4\n%%EOF\n")
    store.add_attempt("still-running evidence")
    store.add_attempt("closed newer attempt", attempt_type="analysis")
    store.set_attempt_status(
        "A002", "accepted", decision="ACCEPT", key_metrics={"score": 0.8}
    )
    transition = os.path.join(_SCRIPTS, "step_transition.py")
    result = subprocess.run(
        [sys.executable, transition, str(tmp_path), "resume", "auto-research"],
        capture_output=True,
        text=True,
    )
    state = store.load()
    assert result.returncode == 0
    assert state["current_milestone"] == 2
    assert state["current_attempt_id"] == "A001"
    assert state["attempts"][0]["status"] == "running"
    assert "Open experiment attempt A001 preserved" in result.stdout


# ── (e4) budget sizing for >=2 attempts ──────────────────────────────────


def test_budget_remaining_reports_per_attempt_target(tmp_path):
    store = _store(tmp_path, budget_seconds=21600)  # 6h
    info = store.budget_remaining(target_attempts=2)
    assert info["target_attempts"] == 2
    usable = info["usable_for_m2_seconds"]
    # per-attempt budget is the usable M2 window divided across target attempts.
    assert abs(info["per_attempt_seconds"] - usable / 2) < 1.0


def test_pre_activation_guard_blocks_new_m2_work_inside_m3_reserve(tmp_path):
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = _time_snapshot(
        total_seconds=3600,
        started_at=time.time() - 3300,
    )
    store = lsm_state.LSMStore(tmp_path)
    store.init()
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    blocked = subprocess.run(
        [sys.executable, transition, str(tmp_path), "pre_activate",
         "research-experiment-run"],
        capture_output=True,
        text=True,
    )

    assert blocked.returncode == 2
    assert "M3 RESERVE ACTIVE" in blocked.stdout
    assert "research-experiment-run" in blocked.stdout


def test_pre_activation_guard_uses_persisted_clock_when_snapshot_is_missing(tmp_path):
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = _time_snapshot(
        total_seconds=3600,
        started_at=time.time() - 3300,
    )
    store = lsm_state.LSMStore(tmp_path)
    store.init()
    os.environ.pop("COPANION_TIME_AWARENESS_SNAPSHOT", None)
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    blocked = subprocess.run(
        [sys.executable, transition, str(tmp_path), "pre_activate",
         "research-code-generation"],
        capture_output=True,
        text=True,
    )

    assert blocked.returncode == 2
    assert "M3 RESERVE ACTIVE" in blocked.stdout


def test_pre_activation_guard_fails_closed_on_malformed_snapshot(tmp_path):
    store = _store(tmp_path, budget_seconds=3600)
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = "{"
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    blocked = subprocess.run(
        [sys.executable, transition, str(tmp_path), "pre_activate",
         "research-experiment-run"],
        capture_output=True,
        text=True,
    )

    assert blocked.returncode == 2
    assert "malformed shared-time snapshot" in blocked.stdout


def test_pre_activation_guard_blocks_stage10_without_open_attempt(tmp_path):
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = _time_snapshot(
        total_seconds=3600,
        started_at=time.time() - 3300,
    )
    store = lsm_state.LSMStore(tmp_path)
    store.init()
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    blocked = subprocess.run(
        [sys.executable, transition, str(tmp_path), "pre_activate",
         "research-result-analysis"],
        capture_output=True,
        text=True,
    )

    assert blocked.returncode == 2
    assert "no open attempt" in blocked.stdout


@pytest.mark.parametrize(
    "stage",
    ["research-result-analysis", "research-paper-draft", "research-latex-export"],
)
def test_pre_activation_guard_allows_closure_stages_inside_reserve(tmp_path, stage):
    os.environ["COPANION_TIME_AWARENESS_SNAPSHOT"] = _time_snapshot(
        total_seconds=3600,
        started_at=time.time() - 3300,
    )
    store = lsm_state.LSMStore(tmp_path)
    store.init()
    if stage == "research-result-analysis":
        store.add_attempt("close existing attempt")
    transition = os.path.join(_SCRIPTS, "step_transition.py")

    allowed = subprocess.run(
        [sys.executable, transition, str(tmp_path), "pre_activate", stage],
        capture_output=True,
        text=True,
    )

    assert allowed.returncode == 0
    assert "M3 RESERVE ACTIVE" not in allowed.stdout


def test_attempt_start_first_advises_two_attempt_sizing(tmp_path):
    store = _store(tmp_path, budget_seconds=21600)
    findings = lsm_gate.check_attempt_start(store, store.load(), cost_class="focused")
    blob = " ".join(f.message for f in findings)
    assert "2 ATTEMPTS" in blob or "two attempts" in blob.lower()


# ── (f) end-to-end: the REAL on_complete validator forces exploration ────


def _seed_finalizing_ws(tmp_path):
    """A workspace at the paper-draft stage with a rubber-stamp accept and an
    unresolved falsified hypothesis (the diagnosed non-exploring pattern)."""
    (tmp_path / "paper").mkdir(parents=True, exist_ok=True)
    (tmp_path / "paper" / "main.tex").write_text(
        "# Draft\n\n"
        "## Abstract\n"
        "We study whether a routing policy can lower the cost of an agentic "
        "system without degrading answer quality, and report a paired "
        "comparison against a strong single-model baseline.\n\n"
        "## Introduction\n"
        "Cost in agentic pipelines is dominated by repeated context growth and "
        "verification loops rather than by any single expensive call, so a "
        "policy that reallocates effort should be measurable end to end.\n\n"
        "## Method\n"
        "Each task is executed under matched conditions with the same inputs, "
        "and every condition is repeated across seeds so that variance is "
        "estimated rather than assumed.\n\n"
        "## Results\n"
        "The optimized condition reduced mean cost while remaining within the "
        "declared non-inferiority margin on quality for the task families we "
        "measured.\n\n"
        "## Limitations\n"
        "The benchmark is small and the conclusions are scoped to the measured "
        "task families rather than to general agentic workloads.\n",
        encoding="utf-8",
    )
    # Stage 11 also requires a reproducibility draft; without it the validator
    # blocks on the missing deliverable before reaching the exploration gate.
    (tmp_path / "reproducibility").mkdir(parents=True, exist_ok=True)
    (tmp_path / "reproducibility" / "report.md").write_text(
        "# Reproducibility\n\n"
        "## Environment and Models\n"
        "Experiments ran on a pinned Python environment with the model versions "
        "and decoding settings recorded alongside the run configuration so the "
        "same software stack can be rebuilt from scratch by a third party.\n\n"
        "## Data and Inputs\n"
        "Every task instance came from the benchmark manifest committed with the "
        "study, and each input record carries a stable identifier used by all "
        "downstream tables.\n\n"
        "## Procedure\n"
        "Conditions were executed in a paired design over identical task inputs, "
        "repeating each condition across seeds before any aggregate was computed.\n\n"
        "## Artifacts and Ledgers\n"
        "The artifact index below points at the files a reviewer needs to "
        "re-derive every reported number.\n\n"
        "- `paper/main.tex`\n"
        "- `reproducibility/report.md`\n\n"
        "## Validation and Checks\n"
        "Each result was recomputed from the raw ledger and compared against the "
        "reported aggregate before publication.\n\n"
        "## Limitations and Deviations\n"
        "The benchmark is small, so conclusions are scoped to the task families "
        "actually measured rather than claimed universally.\n",
        encoding="utf-8",
    )
    (tmp_path / ".paper_type").write_text("research", encoding="utf-8")
    (tmp_path / "topic.md").write_text("topic\n", encoding="utf-8")
    store = _store(tmp_path)
    store.add_attempt("H1-H3 bundled")
    store.set_attempt_status("A001", "accepted", decision="ACCEPT", make_best=True)
    store.set_hypothesis_verdict("H3", "unsupported")  # falsified, unresolved
    return store


def test_real_on_complete_validator_blocks_then_clears(tmp_path):
    # Drive the ACTUAL framework completion gate (validate_completion.py) the way
    # the agent framework calls it on stage completion. It must HARD-BLOCK a
    # non-exploring finalize, then pass once metrics + iterate/justify exist.
    store = _seed_finalizing_ws(tmp_path)
    validator = os.path.join(_SCRIPTS, "validate_completion.py")

    r = subprocess.run([sys.executable, validator, str(tmp_path),
                        "research-paper-draft"], capture_output=True, text=True)
    assert r.returncode == 1, f"expected HARD BLOCK; got {r.returncode}\n{r.stdout}"
    assert "HARD BLOCK" in r.stdout
    assert "A001" in r.stdout            # unverified accept named
    assert "H3" in r.stdout              # falsified hypothesis named

    # Remediate exactly as the block instructs: own evidence, then run a linked
    # child with a named target and fresh result.
    store.append_result({"attempt_id": "A001", "acc": 0.71})
    store.set_attempt_status(
        "A001", "partial", decision="REFINE", key_metrics={"acc": 0.71}
    )
    store.set_hypothesis_verdict(
        "H3",
        "unsupported",
        disposition="RETEST",
        disposition_reason="a fresh held-out control can test the failure mode",
    )
    store.add_attempt(
        "H3 held-out control",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H3"],
        evidence_kind="fresh held-out control",
    )
    store.append_result({"attempt_id": "A002", "acc": 0.76})
    store.set_attempt_status(
        "A002", "accepted", decision="ACCEPT",
        key_metrics={"acc": 0.76}, make_best=True
    )
    store.set_hypothesis_verdict("H3", "supported", attempt_id="A002")
    _record_iteration_decision(
        store, should_iterate=False, decision="PROCEED", attempt="A002"
    )
    assert store.load()["attempts"][1]["artifact_transaction"]["status"] == "open"
    r2 = subprocess.run([sys.executable, validator, str(tmp_path),
                         "research-paper-draft"], capture_output=True, text=True)
    assert r2.returncode == 0, f"expected pass after remediation; got {r2.stdout}"
    final_block = lsm_gate.blocking_artifact_transaction_message(str(tmp_path))
    assert final_block is not None
    assert "resolve-artifacts" in final_block


# --- budget headroom -------------------------------------------------------
# ``check_iteration_headroom`` only nudges a run that made exactly one attempt,
# so a run that iterated three times and still stopped with most of its budget
# unspent passed every gate. These cover the complementary invariant.


def _headroom_state(remaining_seconds, hypotheses, **extra):
    state = {
        "budget": {
            "active": True,
            "total_seconds": 36 * 3600.0,
            "remaining_seconds": remaining_seconds,
            "m3_reserve_seconds": 6 * 3600.0,
        },
        "hypotheses": hypotheses,
        "attempts": [{"id": "A001"}, {"id": "A002"}, {"id": "A003"}],
    }
    state.update(extra)
    return state


@pytest.fixture
def _headroom_gate(monkeypatch):
    monkeypatch.setattr(lsm_gate, "_paper_is_empirical", lambda ws, st: True)
    monkeypatch.setattr(lsm_gate, "_pdf_paths", lambda p: [])

    class _Store:
        workspace = "/nonexistent"

    def run(state):
        return lsm_gate.check_budget_headroom(_Store(), state)

    return run


def test_budget_headroom_blocks_writeup_with_undecided_hypotheses(_headroom_gate):
    findings = _headroom_gate(_headroom_state(
        26 * 3600.0,
        [{"id": "H1", "status": "inconclusive"},
         {"id": "H2", "status": "unsupported"},
         {"id": "H4", "status": "inconclusive"}],
    ))
    assert [f.severity for f in findings] == ["block"]
    assert "H1" in findings[0].message and "H4" in findings[0].message
    assert "H2" not in findings[0].message  # a negative result is decided


def test_budget_headroom_silent_when_every_hypothesis_is_decided(_headroom_gate):
    assert _headroom_gate(_headroom_state(
        26 * 3600.0,
        [{"id": "H1", "status": "supported"}, {"id": "H2", "status": "unsupported"}],
    )) == []


def test_budget_headroom_silent_when_budget_is_nearly_spent(_headroom_gate):
    assert _headroom_gate(_headroom_state(
        7 * 3600.0, [{"id": "H1", "status": "inconclusive"}],
    )) == []


def test_budget_headroom_is_inert_without_a_tracked_budget(_headroom_gate):
    state = _headroom_state(26 * 3600.0, [{"id": "H1", "status": "inconclusive"}])
    state["budget"] = {"active": False}
    assert _headroom_gate(state) == []


def test_budget_headroom_accepts_an_explicit_stop(_headroom_gate):
    findings = _headroom_gate(_headroom_state(
        26 * 3600.0, [{"id": "H1", "status": "inconclusive"}],
        stop_reason="STOP_BUDGET",
    ))
    assert [f.severity for f in findings] == ["info"]


def test_budget_headroom_accepts_concrete_blocked_dispositions(_headroom_gate):
    """A stop is legitimate when each open hypothesis has a concrete blocker."""
    state = _headroom_state(26 * 3600.0, [
        {
            "id": "H1",
            "status": "inconclusive",
            "disposition": "BLOCKED",
            "disposition_reason": "the required runtime cannot be built in budget",
        },
        {
            "id": "H4",
            "status": "inconclusive",
            "disposition": "BLOCKED",
            "disposition_reason": "the required evaluation harness does not exist",
        },
    ])
    findings = _headroom_gate(state)
    assert [f.severity for f in findings] == ["info"]


def test_budget_headroom_requires_first_fresh_followup_after_negative(tmp_path):
    store = _store(tmp_path, budget_seconds=36 * 3600)
    store.add_attempt("initial comparison")
    store.append_result({"attempt_id": "A001", "score": 0.4})
    store.set_attempt_status("A001", "accepted", make_best=True)
    store.set_hypothesis_verdict(
        "H1",
        "unsupported",
        disposition="ACCEPT_NEGATIVE_RESULT",
        disposition_reason="the observed effect is negative on the primary test",
    )

    findings = lsm_gate.check_budget_headroom(store, store.load())

    assert [finding.code for finding in findings] == [
        "first_evidence_followup_required"
    ]
    assert findings[0].severity == "block"


def test_budget_headroom_rejects_running_ineffective_second_attempt(tmp_path):
    store = _store(tmp_path, budget_seconds=36 * 3600)
    store.add_attempt("initial comparison")
    store.append_result({"attempt_id": "A001", "score": 0.4})
    store.set_attempt_status("A001", "partial", decision="REFINE")
    store.set_hypothesis_verdict(
        "H1",
        "unsupported",
        disposition="RETEST",
        disposition_reason="a fresh held-out control can test the failure mode",
    )
    store.add_attempt(
        "unfinished comparison",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H1"],
        evidence_kind="fresh held-out control",
    )
    store.append_result({"attempt_id": "A002", "score": 0.6})

    findings = lsm_gate.check_budget_headroom(store, store.load())

    assert [finding.code for finding in findings] == [
        "first_evidence_followup_required"
    ]


def test_budget_headroom_clears_after_linked_fresh_followup(tmp_path):
    store = _store(tmp_path, budget_seconds=36 * 3600)
    store.add_attempt("initial comparison")
    store.append_result({"attempt_id": "A001", "score": 0.4})
    store.set_attempt_status("A001", "partial", decision="REFINE")
    store.set_hypothesis_verdict(
        "H1",
        "unsupported",
        disposition="RETEST",
        disposition_reason="a held-out control can distinguish the failure mode",
    )
    store.add_attempt(
        "held-out comparison",
        parent_attempt_id="A001",
        target_hypothesis_ids=["H1"],
        evidence_kind="fresh held-out control",
    )
    store.append_result({"attempt_id": "A002", "score": 0.6})
    store.set_attempt_status("A002", "accepted", decision="ACCEPT")
    store.set_hypothesis_verdict("H1", "supported", attempt_id="A002")

    assert lsm_gate.check_budget_headroom(store, store.load()) == []


def test_budget_headroom_accepts_concretely_blocked_first_followup(tmp_path):
    store = _store(tmp_path, budget_seconds=36 * 3600)
    store.add_attempt("initial comparison")
    store.append_result({"attempt_id": "A001", "score": 0.4})
    store.set_attempt_status("A001", "accepted", make_best=True)
    store.set_hypothesis_verdict(
        "H1",
        "unsupported",
        disposition="BLOCKED",
        disposition_reason="the required private validation set is unavailable",
    )

    assert lsm_gate.check_budget_headroom(store, store.load()) == []


def test_budget_headroom_rejects_a_generic_self_assessment(_headroom_gate):
    """"Information gain looks low" is what an agent concludes whenever it would
    rather start writing, so it cannot discharge a measurable gap."""
    state = _headroom_state(26 * 3600.0, [{"id": "H1", "status": "inconclusive"},
                                          {"id": "H4", "status": "inconclusive"}])
    state["current_attempt_id"] = "A003"
    state["attempts"][-1] = {
        "id": "A003",
        "iteration_decision": {
            "target_hypotheses": "none",
            "should_iterate": False,
            "expected_information_gain": "low",
            "reason": "the last attempt resolved the main remaining uncertainty",
        },
    }
    findings = _headroom_gate(state)
    assert [f.severity for f in findings] == ["block"]
    assert "H1" in findings[0].message and "H4" in findings[0].message


def test_budget_headroom_survives_a_subprocess_without_the_time_snapshot(_headroom_gate):
    """``budget.active`` is false in any process that did not inherit the shared
    time snapshot; the gate must key on the recorded numbers instead."""
    state = _headroom_state(26 * 3600.0, [{"id": "H1", "status": "inconclusive"}])
    state["budget"]["active"] = False
    assert [f.severity for f in _headroom_gate(state)] == ["block"]


def test_m2_to_m3_transition_includes_budget_headroom(monkeypatch):
    """Stage 10 must enforce headroom before drafting, not first at Stage 11."""
    monkeypatch.setattr(lsm_gate, "check_evidence", lambda store, state: [])
    monkeypatch.setattr(
        lsm_gate, "check_accepted_attempt_verified", lambda store, state: []
    )
    monkeypatch.setattr(lsm_gate, "check_hypotheses_resolved", lambda store, state: [])
    monkeypatch.setattr(lsm_gate, "check_iteration_decision", lambda store, state: [])
    monkeypatch.setattr(lsm_gate, "check_iteration_headroom", lambda store, state: [])
    monkeypatch.setattr(
        lsm_gate,
        "check_budget_headroom",
        lambda store, state: [
            lsm_gate.Finding("block", "budget_headroom_unspent", "iterate deeper")
        ],
    )

    class Store:
        def budget_remaining(self):
            return {
                "active": True,
                "remaining_seconds": 20 * 3600,
                "m3_reserve_seconds": 4 * 3600,
            }

    findings = lsm_gate.check_m2_to_m3(
        Store(),
        {
            "attempts": [{"id": "A001", "status": "accepted"}],
            "best_attempt_id": "A001",
        },
    )

    assert "budget_headroom_unspent" in {finding.code for finding in findings}


def test_budget_headroom_is_not_bypassed_by_an_early_pdf(_headroom_gate, monkeypatch):
    """A local smoke compile does not prove this is a later user follow-up."""
    monkeypatch.setattr(lsm_gate, "_pdf_paths", lambda p: [p / "paper.pdf"])
    findings = _headroom_gate(_headroom_state(
        26 * 3600.0, [{"id": "H1", "status": "inconclusive"}],
    ))
    assert [finding.code for finding in findings] == ["budget_headroom_unspent"]


def test_budget_headroom_is_inert_for_an_explicitly_finalized_followup(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(lsm_gate, "_paper_is_empirical", lambda ws, st: True)
    marker = tmp_path / ".copanion/final-artifacts.json"
    marker.parent.mkdir()
    marker.write_text("{}", encoding="utf-8")

    class Store:
        workspace = tmp_path

    findings = lsm_gate.check_budget_headroom(Store(), _headroom_state(
        26 * 3600.0, [{"id": "H1", "status": "inconclusive"}],
    ))
    assert findings == []
