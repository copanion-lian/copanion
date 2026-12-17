from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from copanion.core.context import MessageRole
from copanion.core.execution_context import ExecutionContext
from copanion.core.time_awareness import TimeAwarenessService
from copanion.tools.budget_tool import SetTimeBudgetTool


def test_time_awareness_is_fully_dormant_before_activation(tmp_path):
    checkpoint = tmp_path / "time.json"
    service = TimeAwarenessService(checkpoint)

    assert not service.active
    assert service.snapshot() is None
    assert service.render_hint() is None
    assert service.completion_summary() == ""
    assert not checkpoint.exists()


@pytest.mark.asyncio
async def test_set_time_budget_rejects_boolean_minutes_without_mutation(tmp_path):
    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(minutes=30, source="current_user_request")
    tool = SetTimeBudgetTool(
        get_or_create_service=lambda: service,
        get_service=lambda: service,
    )

    out = json.loads(await tool.execute(
        operation="set_total",
        minutes=True,
        anchor="task_start",
    ))

    assert out["status"] == "error"
    assert service.snapshot().total_seconds == 1_800


def test_execution_context_shares_only_an_explicit_service(tmp_path):
    dormant = ExecutionContext(session_id="parent", cwd=str(tmp_path))
    assert dormant.child(session_id="child").time_awareness is None

    service = TimeAwarenessService(tmp_path / "time.json")
    parent = ExecutionContext(
        session_id="parent",
        cwd=str(tmp_path),
        time_awareness=service,
    )

    assert parent.child(session_id="child").time_awareness is service


@pytest.mark.asyncio
async def test_typed_time_configures_shared_effective_deadline(tmp_path):
    from copanion.core.agent import Agent

    agent = Agent(llm_client=object(), tools=[])
    agent.timeout = 0
    service = TimeAwarenessService(tmp_path / "time.json")
    started = datetime.now(timezone.utc) - timedelta(seconds=800)
    await service.activate(
        minutes=15,
        source="current_user_request",
        started_at_utc=started,
    )
    agent._exec_ctx.time_awareness = service
    agent._publish_time_awareness_snapshot()
    child = agent._exec_ctx.child(session_id="child")

    assert agent._exec_ctx.deadline is not None
    assert 98 < agent._exec_ctx.deadline.snapshot().remaining_seconds <= 100
    agent._exec_ctx.metadata["_deadline_finalization_hint_sent"] = True

    await service.activate(
        minutes=20,
        source="current_user_request",
        started_at_utc=started,
    )
    agent._publish_time_awareness_snapshot()

    assert child.deadline is agent._exec_ctx.deadline
    assert 398 < child.deadline.snapshot().remaining_seconds <= 400
    assert agent._exec_ctx.metadata["_deadline_finalization_hint_sent"] is True


@pytest.mark.asyncio
async def test_only_root_context_can_reconfigure_shared_deadline(tmp_path):
    from copanion.core.agent import Agent

    agent = Agent(llm_client=object(), tools=[])
    agent.timeout = 0
    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(minutes=10, source="current_user_request")
    agent._exec_ctx.time_awareness = service
    agent._sync_execution_deadline()
    root = agent._exec_ctx
    child = root.child(session_id="child")
    before = root.deadline.snapshot().remaining_seconds

    agent._exec_ctx = child
    agent.timeout = 3_600
    await service.activate(minutes=30, source="current_user_request")
    agent._sync_execution_deadline()

    assert child.deadline is root.deadline
    assert child.deadline.snapshot().remaining_seconds == pytest.approx(
        before,
        abs=0.1,
    )

    await service.activate(minutes=0, source="current_user_request")
    agent._sync_execution_deadline()
    assert root.deadline.active

    agent._exec_ctx = root
    agent.timeout = 0
    agent._sync_execution_deadline()
    assert child.deadline is root.deadline
    assert not child.deadline.active


@pytest.mark.asyncio
async def test_effective_deadline_uses_earliest_limit_and_restores_timeout(
    tmp_path,
):
    import time

    from copanion.core.agent import Agent

    agent = Agent(llm_client=object(), tools=[])
    agent.timeout = 1_800
    agent._exec_ctx.metadata[
        "_execution_deadline_started_at_monotonic"
    ] = time.monotonic() - 100
    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(
        minutes=15,
        source="current_user_request",
        started_at_utc=datetime.now(timezone.utc) - timedelta(seconds=800),
    )
    agent._exec_ctx.time_awareness = service
    agent._publish_time_awareness_snapshot()

    deadline = agent._exec_ctx.deadline
    assert deadline is not None
    assert deadline.total_seconds == 900
    assert 98 < deadline.snapshot().remaining_seconds <= 100

    await service.activate(minutes=0, source="current_user_request")
    agent._publish_time_awareness_snapshot()

    assert agent._exec_ctx.deadline is deadline
    assert deadline.total_seconds == 1_800
    assert 1_698 < deadline.snapshot().remaining_seconds <= 1_700


@pytest.mark.asyncio
async def test_explicit_activation_creates_snapshot_hint_and_checkpoint(tmp_path):
    checkpoint = tmp_path / "time.json"
    service = TimeAwarenessService(checkpoint)

    snapshot = await service.activate(minutes=240, source="planner_decision")

    assert service.active
    assert snapshot.total_seconds == 14_400
    assert 0 <= snapshot.elapsed_seconds < 2
    assert 14_398 < snapshot.remaining_seconds <= 14_400
    assert "ceiling, not a quota" in (service.render_hint() or "")
    assert "quality envelope" in (service.render_hint() or "")
    assert "Never pad elapsed time" in (service.render_hint() or "")
    assert "without expected quality gain" in (service.render_hint() or "")
    payload = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert payload["ledger"]["total_seconds"] == 14_400
    assert payload["ledger"]["source"] == "planner_decision"


@pytest.mark.asyncio
async def test_time_awareness_exposes_advisory_finalization_window(tmp_path):
    service = TimeAwarenessService(tmp_path / "time.json")
    started = datetime.now(timezone.utc) - timedelta(minutes=9)
    await service.activate(
        minutes=10,
        source="current_user_request",
        started_at_utc=started,
    )

    assert service.in_finalization_window()
    assert "MODEL-OWNED TIME CHECKPOINT" in (service.render_hint() or "")


@pytest.mark.asyncio
async def test_short_time_budget_reserves_minimum_advisory_finishing_time(
    tmp_path,
):
    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(
        minutes=3,
        source="current_user_request",
        started_at_utc=datetime.now(timezone.utc) - timedelta(seconds=120),
    )

    assert service.in_finalization_window()
    assert service._finalization_window_seconds(180) == 60
    assert service._finalization_window_seconds(60) == 24
    assert service._finalization_window_seconds(600) == 120


@pytest.mark.asyncio
async def test_checkpoint_round_trip_and_disable(tmp_path):
    checkpoint = tmp_path / "time.json"
    first = TimeAwarenessService(checkpoint)
    await first.activate(minutes=30, source="set_time_budget")

    restored = TimeAwarenessService(checkpoint)
    assert await restored.load()
    assert restored.snapshot() is not None
    assert restored.snapshot().total_seconds == 1_800

    await restored.activate(minutes=0, source="set_time_budget")
    assert not restored.active
    assert not checkpoint.exists()


@pytest.mark.asyncio
async def test_interrupted_checkpoint_restores_but_completed_does_not(tmp_path):
    checkpoint = tmp_path / "time.json"
    service = TimeAwarenessService(checkpoint)
    await service.activate(minutes=30, source="planner_decision")
    await service.interrupt()
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["status"] == "interrupted"

    restored = TimeAwarenessService(checkpoint)
    assert await restored.load() is True
    await restored.finish()
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["status"] == "completed"

    completed = TimeAwarenessService(checkpoint)
    assert await completed.load() is False
    assert not completed.active


@pytest.mark.asyncio
async def test_invalid_minutes_are_rejected_without_activation(tmp_path):
    service = TimeAwarenessService(tmp_path / "time.json")

    with pytest.raises(ValueError):
        await service.activate(minutes=float("nan"), source="planner_decision")

    assert not service.active


@pytest.mark.asyncio
async def test_failed_revision_rolls_back_in_memory(tmp_path, monkeypatch):
    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(minutes=30, source="planner_decision")

    def fail_write(*args, **kwargs):
        raise OSError("disk unavailable")

    monkeypatch.setattr(
        TimeAwarenessService,
        "_write_atomic",
        staticmethod(fail_write),
    )
    with pytest.raises(OSError, match="disk unavailable"):
        await service.revise(
            operation="extend_by",
            source="set_time_budget",
            minutes=10,
        )

    assert service.snapshot().total_seconds == 1_800


@pytest.mark.asyncio
async def test_failed_active_revision_preserves_provenance_for_retry_and_resume(
    tmp_path,
    monkeypatch,
):
    checkpoint = tmp_path / "time.json"
    service = TimeAwarenessService(checkpoint)
    activation = {
        "operation": "activate",
        "kind": "max_duration",
        "duration_seconds": 1_800,
        "source": "current_user_request",
    }
    expected_hash = service.set_provenance(activation)
    await service.activate(minutes=30, source="planner_decision")
    attached = service
    tool = SetTimeBudgetTool(
        get_or_create_service=lambda: service,
        get_service=lambda: attached,
    )
    original_write = TimeAwarenessService._write_atomic

    def fail_write(*args, **kwargs):
        raise OSError("disk unavailable")

    monkeypatch.setattr(
        TimeAwarenessService,
        "_write_atomic",
        staticmethod(fail_write),
    )
    failed = json.loads(
        await tool.execute(operation="extend_by", minutes=5)
    )
    monkeypatch.setattr(
        TimeAwarenessService,
        "_write_atomic",
        staticmethod(original_write),
    )
    retried = json.loads(
        await tool.execute(operation="extend_by", minutes=5)
    )

    assert failed["status"] == "error"
    assert retried["status"] == "ok"
    assert service.provenance_hash == expected_hash
    assert json.loads(checkpoint.read_text(encoding="utf-8"))[
        "activation_payload_hash"
    ] == expected_hash

    restored = TimeAwarenessService(
        checkpoint,
        expected_provenance_hash=expected_hash,
    )
    assert await restored.load() is True


@pytest.mark.asyncio
async def test_stale_checkpoint_writer_is_rejected_and_rolled_back(tmp_path):
    checkpoint = tmp_path / "time.json"
    first = TimeAwarenessService(checkpoint)
    await first.activate(minutes=30, source="planner_decision")
    second = TimeAwarenessService(checkpoint)
    assert await second.load()

    await first.revise(
        operation="extend_by",
        source="set_time_budget",
        minutes=10,
    )
    with pytest.raises(RuntimeError, match="another writer"):
        await second.revise(
            operation="extend_by",
            source="set_time_budget",
            minutes=5,
        )

    assert second.snapshot().total_seconds == 1_800


@pytest.mark.asyncio
async def test_terminal_checkpoint_failure_is_non_throwing(tmp_path, monkeypatch):
    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(minutes=30, source="planner_decision")

    def fail_write(*args, **kwargs):
        raise OSError("disk unavailable")

    monkeypatch.setattr(
        TimeAwarenessService,
        "_write_atomic",
        staticmethod(fail_write),
    )
    assert await service.finish() is False
    assert await service.interrupt() is False
    assert service.active


@pytest.mark.asyncio
async def test_typed_planner_decision_supports_duration_and_deadline(tmp_path):
    started = datetime.now(timezone.utc) - timedelta(hours=1)
    service = TimeAwarenessService(tmp_path / "time.json")

    duration = await service.activate_from_decision(
        {
            "operation": "activate",
            "kind": "max_duration",
            "duration_seconds": 7_200,
            "source": "current_user_request",
        },
        started_at_utc=started,
    )
    assert duration.total_seconds == 7_200
    assert 3_598 < duration.elapsed_seconds < 3_602
    assert 3_598 < duration.remaining_seconds < 3_602

    deadline = await service.activate_from_decision(
        {
            "operation": "activate",
            "kind": "absolute_deadline",
            "deadline_utc": (started + timedelta(hours=3)).isoformat(),
            "source": "current_user_request",
        },
        started_at_utc=started,
    )
    assert deadline.total_seconds == 10_800


@pytest.mark.asyncio
async def test_invalid_typed_decision_does_not_activate(tmp_path):
    service = TimeAwarenessService(tmp_path / "time.json")

    with pytest.raises(ValueError):
        await service.activate_from_decision(
            {
                "operation": "activate",
                "kind": "max_duration",
                "duration_seconds": "later",
                "source": "current_user_request",
            },
            started_at_utc=datetime.now(timezone.utc),
        )

    assert not service.active

    with pytest.raises(ValueError, match="timezone"):
        await service.activate_from_decision(
            {
                "operation": "activate",
                "kind": "absolute_deadline",
                "deadline_utc": "2027-01-01T12:00:00",
                "source": "current_user_request",
            },
            started_at_utc=datetime.now(timezone.utc),
        )


@pytest.mark.asyncio
async def test_time_tool_revises_the_shared_service(tmp_path):
    service = TimeAwarenessService(tmp_path / "time.json")
    attached = service

    def clear_service():
        nonlocal attached
        attached = None

    tool = SetTimeBudgetTool(
        get_or_create_service=lambda: service,
        get_service=lambda: attached,
        clear_service=clear_service,
    )

    set_result = json.loads(
        await tool.execute(operation="set_total", minutes=60, anchor="now")
    )
    assert set_result["status"] == "ok"
    assert service.snapshot().total_seconds == 3_600

    extend_result = json.loads(await tool.execute(operation="extend_by", minutes=30))
    assert extend_result["status"] == "ok"
    assert service.snapshot().total_seconds == 5_400

    disable_result = json.loads(await tool.execute(operation="disable"))
    assert disable_result["status"] == "ok"
    assert not service.active
    assert attached is None


@pytest.mark.asyncio
async def test_time_tool_does_not_reanchor_duplicate_planner_decision(tmp_path):
    started = datetime.now(timezone.utc) - timedelta(seconds=90)
    decision = {
        "operation": "activate",
        "kind": "max_duration",
        "duration_seconds": 7_200,
        "deadline_utc": None,
        "source": "current_user_request",
    }
    current_decision = decision
    service = TimeAwarenessService(tmp_path / "time.json")
    service.set_provenance(decision)
    await service.activate_from_decision(decision, started_at_utc=started)
    original_state = service.export_state()
    tool = SetTimeBudgetTool(
        get_or_create_service=lambda: service,
        get_service=lambda: service,
        get_planner_time_constraint=lambda: current_decision,
    )

    duplicate = json.loads(await tool.execute(
        operation="set_total",
        minutes=120,
        anchor="now",
    ))

    assert duplicate["status"] == "ok"
    assert duplicate["duplicate"] is True
    assert service.export_state()["ledger"] == original_state["ledger"]

    current_decision = None
    revised = json.loads(await tool.execute(
        operation="set_total",
        minutes=120,
        anchor="now",
    ))

    assert revised["status"] == "ok"
    assert "duplicate" not in revised
    assert service.export_state()["ledger"]["revision"] == 2
    assert revised["elapsed_minutes"] == 0.0


@pytest.mark.asyncio
async def test_set_total_task_start_preserves_existing_anchor(tmp_path):
    started = datetime.now(timezone.utc) - timedelta(minutes=20)
    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(
        minutes=60,
        source="planner_decision",
        started_at_utc=started,
    )
    tool = SetTimeBudgetTool(
        get_or_create_service=lambda: service,
        get_service=lambda: service,
        get_started_at_utc=lambda: datetime.now(timezone.utc),
    )

    result = json.loads(await tool.execute(
        operation="set_total",
        minutes=90,
        anchor="task_start",
    ))

    assert result["status"] == "ok"
    assert 19.9 <= result["elapsed_minutes"] <= 20.1


@pytest.mark.asyncio
async def test_invalid_time_tool_input_does_not_create_service():
    calls = 0

    def create_service():
        nonlocal calls
        calls += 1
        return TimeAwarenessService()

    tool = SetTimeBudgetTool(
        get_or_create_service=create_service,
        get_service=lambda: None,
    )
    result = json.loads(await tool.execute(operation="set_total", minutes="later"))

    assert result["status"] == "error"
    assert calls == 0

    nan_result = json.loads(
        await tool.execute(operation="set_total", minutes=float("nan"))
    )
    deadline_result = json.loads(
        await tool.execute(operation="set_deadline", deadline_utc="yesterday")
    )
    assert nan_result["status"] == "error"
    assert deadline_result["status"] == "error"
    assert calls == 0

    disable_result = json.loads(await tool.execute(operation="disable"))
    extend_result = json.loads(
        await tool.execute(operation="extend_by", minutes=10)
    )
    assert disable_result["status"] == "ok"
    assert extend_result["status"] == "error"
    assert calls == 0


@pytest.mark.asyncio
async def test_agent_time_tool_uses_context_service_and_children_cannot_revise(tmp_path):
    from copanion.core.agent import Agent

    agent = Agent(llm_client=object(), tools=[])
    service = TimeAwarenessService(tmp_path / "time.json")
    agent._exec_ctx.time_awareness = service

    result = json.loads(
        await agent.tools["set_time_budget"].execute(
            operation="set_total",
            minutes=45,
            anchor="task_start",
        )
    )
    assert result["status"] == "ok"
    assert agent._exec_ctx.time_awareness is service

    agent._exec_ctx.subagent_depth = 1
    tool_names = {tool["function"]["name"] for tool in agent.get_tools()}
    assert "set_time_budget" not in tool_names
    replayed = json.loads(await agent.tools["set_time_budget"].execute(
        operation="set_total",
        minutes=90,
        anchor="now",
    ))
    assert replayed["status"] == "error"
    assert "subagents cannot" in replayed["message"]
    assert service.snapshot().total_seconds == 2_700


@pytest.mark.asyncio
async def test_agent_disable_detaches_service_and_subprocess_reference(tmp_path):
    from copanion.core.agent import Agent

    agent = Agent(llm_client=object(), tools=[])
    set_result = json.loads(await agent.tools["set_time_budget"].execute(
        operation="set_total",
        minutes=10,
        anchor="now",
    ))
    assert set_result["status"] == "ok"
    assert agent._exec_ctx.time_awareness is not None
    snapshot = json.loads(
        agent._exec_ctx.subprocess_env["COPANION_TIME_AWARENESS_SNAPSHOT"]
    )
    assert snapshot["ledger"]["total_seconds"] == 600.0
    assert "COPANION_TIME_AWARENESS_CHECKPOINT" not in agent._exec_ctx.subprocess_env

    disable_result = json.loads(
        await agent.tools["set_time_budget"].execute(operation="disable")
    )
    assert disable_result["status"] == "ok"
    assert agent._exec_ctx.time_awareness is None
    assert "COPANION_TIME_AWARENESS_SNAPSHOT" not in agent._exec_ctx.subprocess_env
    assert "COPANION_TIME_AWARENESS_CHECKPOINT" not in agent._exec_ctx.subprocess_env


def test_agent_ledger_ids_are_unique():
    from copanion.core.agent import Agent

    first = Agent(llm_client=object(), tools=[])
    second = Agent(llm_client=object(), tools=[])
    first_path = first._get_or_create_time_awareness().checkpoint_path
    second_path = second._get_or_create_time_awareness().checkpoint_path

    assert first_path != second_path


@pytest.mark.asyncio
async def test_restore_does_not_probe_without_trusted_metadata(tmp_path, monkeypatch):
    from copanion.core.agent import Agent

    agent = Agent(llm_client=object(), tools=[])
    agent._exec_ctx.workspace_root = str(tmp_path)
    agent._exec_ctx.metadata["workspace_continuation_scope"] = "pipeline_resume"

    async def fail_load(self):
        raise AssertionError("checkpoint must not be probed")

    monkeypatch.setattr(TimeAwarenessService, "load", fail_load)
    assert await agent._restore_time_awareness() is False
    assert agent._exec_ctx.time_awareness is None


@pytest.mark.asyncio
async def test_restore_requires_valid_task_provenance(tmp_path, monkeypatch):
    import copanion.core.agent as agent_module
    from copanion.core.agent import Agent
    from copanion.core.session_runtime import (
        reserve_task_workspace,
        set_task_time_ledger_reference,
    )

    task = reserve_task_workspace(tmp_path, "session_test", "continue research")
    ledger_id = "a" * 32
    checkpoint = tmp_path / "time_ledgers" / f"{ledger_id}.json"
    original = TimeAwarenessService(checkpoint)
    activation_payload = {"operation": "activate", "duration_seconds": 1800}
    original.set_provenance(activation_payload)
    await original.activate(minutes=30, source="planner_decision")
    await original.interrupt()
    set_task_time_ledger_reference(
        task.workspace_root,
        ledger_id=ledger_id,
        activation_payload=activation_payload,
    )
    agent = Agent(llm_client=object(), tools=[])
    monkeypatch.setattr(
        agent_module,
        "get_settings",
        lambda: SimpleNamespace(file_base_path=str(tmp_path)),
    )
    agent._exec_ctx.workspace_root = task.workspace_root
    agent._exec_ctx.metadata["workspace_source"] = "active_task_reuse"
    agent._exec_ctx.metadata["workspace_continuation_scope"] = "workspace_edit"

    assert await agent._restore_time_awareness() is True
    assert agent._exec_ctx.time_awareness.snapshot().total_seconds == 1_800


@pytest.mark.asyncio
async def test_malformed_provenance_checkpoint_does_not_abort_restore(
    tmp_path,
    monkeypatch,
):
    import copanion.core.agent as agent_module
    from copanion.core.agent import Agent
    from copanion.core.session_runtime import (
        reserve_task_workspace,
        set_task_time_ledger_reference,
    )

    task = reserve_task_workspace(tmp_path, "session_test", "continue research")
    ledger_id = "c" * 32
    checkpoint = tmp_path / "time_ledgers" / f"{ledger_id}.json"
    checkpoint.parent.mkdir(parents=True)
    checkpoint.write_text(
        json.dumps({"schema_version": 1, "status": "interrupted", "ledger": None}),
        encoding="utf-8",
    )
    set_task_time_ledger_reference(
        task.workspace_root,
        ledger_id=ledger_id,
        activation_payload={"operation": "activate", "duration_seconds": 1800},
    )
    agent = Agent(llm_client=object(), tools=[])
    monkeypatch.setattr(
        agent_module,
        "get_settings",
        lambda: SimpleNamespace(file_base_path=str(tmp_path)),
    )
    agent._exec_ctx.workspace_root = task.workspace_root
    agent._exec_ctx.metadata["workspace_continuation_scope"] = "pipeline_resume"

    assert await agent._restore_time_awareness() is False
    assert agent._exec_ctx.time_awareness is None


def test_task_reference_cleanup_failure_is_best_effort(tmp_path, monkeypatch):
    import copanion.core.agent as agent_module
    from copanion.core.agent import Agent

    agent = Agent(llm_client=object(), tools=[])
    agent._exec_ctx.workspace_root = str(tmp_path)
    agent._exec_ctx.metadata["time_reference_allowed"] = True

    def fail_cleanup(*args, **kwargs):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(
        agent_module,
        "clear_task_time_ledger_reference",
        fail_cleanup,
    )
    agent._remove_time_awareness_reference()


def test_non_workspace_profile_cannot_mutate_stale_task_reference(tmp_path):
    from copanion.core.agent import Agent

    task_json = tmp_path / "task.json"
    original = {"time_awareness": {"ledger_id": "prior"}}
    task_json.write_text(json.dumps(original), encoding="utf-8")
    agent = Agent(llm_client=object(), tools=[])
    agent._exec_ctx.workspace_root = str(tmp_path)
    agent._exec_ctx.metadata["time_reference_allowed"] = False
    agent._exec_ctx.metadata["time_ledger_id"] = "d" * 32

    agent._record_time_awareness_reference({"operation": "activate"})
    agent._remove_time_awareness_reference()

    assert json.loads(task_json.read_text(encoding="utf-8")) == original


def test_tampered_task_activation_payload_is_rejected(tmp_path):
    from copanion.core.session_runtime import (
        get_task_time_ledger_reference,
        reserve_task_workspace,
        set_task_time_ledger_reference,
    )

    task = reserve_task_workspace(tmp_path, "session_test", "research")
    set_task_time_ledger_reference(
        task.workspace_root,
        ledger_id="b" * 32,
        activation_payload={"operation": "activate", "duration_seconds": 1800},
    )
    task_json = Path(task.workspace_root) / "task.json"
    payload = json.loads(task_json.read_text(encoding="utf-8"))
    payload["time_awareness"]["typed_time_activation"]["duration_seconds"] = 3600
    task_json.write_text(json.dumps(payload), encoding="utf-8")

    assert get_task_time_ledger_reference(task.workspace_root) is None


@pytest.mark.asyncio
async def test_checkpoint_provenance_mismatch_is_rejected(tmp_path):
    checkpoint = tmp_path / "time.json"
    service = TimeAwarenessService(checkpoint)
    service.set_provenance({"operation": "activate", "duration_seconds": 1800})
    await service.activate(minutes=30, source="planner_decision")

    mismatched = TimeAwarenessService(
        checkpoint,
        expected_provenance_hash="f" * 64,
    )
    with pytest.raises(ValueError, match="provenance mismatch"):
        await mismatched.load()


class _PlannerLLM:
    _INJECTED_MSG_PREFIXES = ()

    def __init__(self, content):
        self.content = content
        self.calls = []

    async def call(self, **kwargs):
        self.calls.append(kwargs)
        return {"content": self.content, "usage": {}}


@pytest.mark.asyncio
async def test_planner_activates_only_from_typed_time_decision(tmp_path):
    from copanion.core.agent import Agent

    response = json.dumps({
        "mode": "direct",
        "goal": "Answer directly",
        "steps": [],
        "temporal_intent": "current_task_budget",
        "time_constraint": {
            "operation": "activate",
            "kind": "max_duration",
            "duration_seconds": 3_600,
            "deadline_utc": None,
            "source": "current_user_request",
        },
    })
    agent = Agent(llm_client=_PlannerLLM(response), tools=[])
    service = TimeAwarenessService(tmp_path / "time.json")
    agent._exec_ctx.time_awareness = service

    planned = await agent._maybe_plan_first("semantic input", "")

    assert planned is False
    assert agent._first_step_was_direct is True
    assert service.active
    assert service.snapshot().total_seconds == 3_600


@pytest.mark.asyncio
async def test_planner_does_not_label_typed_time_as_hard_operational_runtime(tmp_path):
    from copanion.core.agent import Agent
    from copanion.core.deadline import ExecutionDeadline

    llm = _PlannerLLM("DIRECT")
    agent = Agent(llm_client=llm, tools=[])
    agent._exec_ctx.deadline = ExecutionDeadline(
        total_seconds=3_600,
        closure_reserve_seconds=120,
    )
    agent._exec_ctx.metadata["_execution_deadline_source"] = "typed_time"

    await agent._maybe_plan_first("Continue the existing task.", "")

    assert "## Framework Runtime Boundary" not in llm.calls[0]["system_prompt"]


@pytest.mark.asyncio
async def test_planner_rejects_time_decision_not_owned_by_current_request(tmp_path):
    from copanion.core.agent import Agent

    response = json.dumps({
        "mode": "direct",
        "goal": "Answer directly",
        "steps": [],
        "temporal_intent": "current_task_budget",
        "time_constraint": {
            "operation": "activate",
            "kind": "max_duration",
            "duration_seconds": 3_600,
            "source": "historical_context",
        },
    })
    agent = Agent(llm_client=_PlannerLLM(response), tools=[])
    service = TimeAwarenessService(tmp_path / "time.json")
    agent._exec_ctx.time_awareness = service

    await agent._maybe_plan_first("Discuss the prior one-hour limit.", "")

    assert not service.active


@pytest.mark.asyncio
async def test_planner_revises_restored_time_without_replacing_loaded_plan(tmp_path):
    from copanion.core.agent import Agent
    from copanion.core.plan import TaskPlan

    response = json.dumps({
        "mode": "direct",
        "goal": "Continue within the revised time budget",
        "steps": [],
        "temporal_intent": "current_task_budget",
        "time_constraint": {
            "operation": "activate",
            "kind": "max_duration",
            "duration_seconds": 7_200,
            "source": "current_user_request",
        },
    })
    agent = Agent(llm_client=_PlannerLLM(response), tools=[])
    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(minutes=30, source="current_user_request")
    agent._exec_ctx.time_awareness = service
    loaded_plan = TaskPlan(goal="Loaded durable plan")
    loaded_plan.add_step("Continue existing work", status="doing")
    agent._current_plan = loaded_plan

    planned = await agent._maybe_plan_first(
        "Continue this work with a new two-hour limit.", ""
    )

    assert planned is False
    assert agent._current_plan is loaded_plan
    assert service.snapshot().total_seconds == 7_200
    assert service.snapshot().revision == 2


@pytest.mark.asyncio
async def test_deferred_planner_time_control_leaves_restored_ledger_unchanged(tmp_path):
    from copanion.core.agent import Agent
    from copanion.core.session_runtime import (
        get_task_time_ledger_reference,
        set_task_time_ledger_reference,
    )

    response = json.dumps({
        "mode": "direct",
        "goal": "Continue within the revised time budget",
        "steps": [],
        "temporal_intent": "current_task_budget",
        "time_constraint": {
            "operation": "activate",
            "kind": "max_duration",
            "duration_seconds": 7_200,
            "source": "current_user_request",
        },
    })
    (tmp_path / "task.json").write_text(json.dumps({
        "task_id": "T001",
        "logical_task_uuid": "a" * 32,
        "initial_request": "start research",
    }), encoding="utf-8")
    original_decision = {
        "operation": "activate",
        "kind": "max_duration",
        "duration_seconds": 1_800,
        "source": "current_user_request",
    }
    set_task_time_ledger_reference(
        tmp_path,
        ledger_id="b" * 32,
        activation_payload=original_decision,
    )
    original_reference = get_task_time_ledger_reference(tmp_path)
    service = TimeAwarenessService(tmp_path / "time.json")
    service.set_provenance(original_decision)
    await service.activate(minutes=30, source="current_user_request")
    agent = Agent(llm_client=_PlannerLLM(response), tools=[])
    agent._exec_ctx.workspace_root = str(tmp_path)
    agent._exec_ctx.time_awareness = service
    agent._exec_ctx.metadata["time_ledger_id"] = "b" * 32
    agent._exec_ctx.metadata["time_reference_allowed"] = True
    agent._exec_ctx.metadata["_defer_planner_controls"] = True

    await agent._maybe_plan_first(
        "Continue this work with a new two-hour limit.",
        "",
    )

    assert service.snapshot().total_seconds == 1_800
    assert service.snapshot().revision == 1
    assert get_task_time_ledger_reference(tmp_path) == original_reference
    assert agent._exec_ctx.metadata["_deferred_planner_time_constraint"] == (
        json.loads(response)["time_constraint"]
    )


@pytest.mark.asyncio
async def test_planner_persists_model_owned_time_strategy_in_live_hint(tmp_path):
    from copanion.core.agent import Agent

    response = json.dumps({
        "goal": "Build and verify a report",
        "steps": [
            {"id": 1, "description": "Gather decisive evidence", "status": "todo"},
            {"id": 2, "description": "Write and verify the report", "status": "todo"},
        ],
        "temporal_intent": "current_task_budget",
        "time_constraint": {
            "operation": "activate",
            "kind": "max_duration",
            "duration_seconds": 3_600,
            "source": "current_user_request",
        },
        "time_strategy": (
            "Use the first half for evidence, then reserve the rest for writing, "
            "verification, and a concise final response; drop optional comparisons if late."
        ),
    })
    llm = _PlannerLLM(response)
    agent = Agent(llm_client=llm, tools=[])
    service = TimeAwarenessService(tmp_path / "time.json")
    agent._exec_ctx.time_awareness = service

    assert await agent._maybe_plan_first("finish this report within one hour", "")

    assert "time_strategy" in llm.calls[0]["system_prompt"]
    assert "verification/final-response reserve" in llm.calls[0]["system_prompt"]
    assert agent._current_plan.time_strategy.startswith("Use the first half")
    hint = agent._build_dynamic_context_hint()["content"]
    assert "Your current plan's time strategy" in hint
    assert "drop optional comparisons if late" in hint


@pytest.mark.asyncio
async def test_planner_direct_output_keeps_time_awareness_dormant():
    from copanion.core.agent import Agent

    agent = Agent(llm_client=_PlannerLLM("DIRECT"), tools=[])
    assert agent._exec_ctx.time_awareness is None

    planned = await agent._maybe_plan_first("ordinary direct task", "")

    assert planned is False
    assert agent._first_step_was_direct is True
    assert agent._exec_ctx.time_awareness is None


@pytest.mark.asyncio
async def test_subagent_planner_cannot_replace_parent_time_constraint(tmp_path):
    from copanion.core.agent import Agent

    response = json.dumps({
        "mode": "direct",
        "goal": "Child work",
        "steps": [],
        "temporal_intent": "current_task_budget",
        "time_constraint": {
            "operation": "activate",
            "kind": "max_duration",
            "duration_seconds": 7_200,
            "source": "current_user_request",
        },
    })
    agent = Agent(llm_client=_PlannerLLM(response), tools=[])
    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(minutes=30, source="parent")
    agent._exec_ctx.time_awareness = service
    agent._exec_ctx.subagent_depth = 1

    await agent._maybe_plan_first("child task", "")

    assert service.snapshot().total_seconds == 1_800


@pytest.mark.asyncio
async def test_deferred_schedule_does_not_activate_time_awareness():
    from copanion.core.agent import Agent

    response = json.dumps({
        "goal": "Schedule weather delivery",
        "steps": [
            {"id": 1, "description": "Create the one-shot schedule", "status": "todo"},
            {"id": 2, "description": "Confirm it to the user", "status": "todo"},
        ],
        "temporal_intent": "deferred_execution",
        "time_strategy": "Spend ten minutes fetching weather now.",
        "time_constraint": {
            "operation": "activate",
            "kind": "max_duration",
            "duration_seconds": 600,
            "source": "current_user_request",
        },
    })
    agent = Agent(llm_client=_PlannerLLM(response), tools=[])

    planned = await agent._maybe_plan_first(
        "tell me the weather of Wuping in 10 minutes", ""
    )

    assert planned is True
    assert agent._exec_ctx.time_awareness is None
    assert agent._current_plan.time_strategy is None


@pytest.mark.asyncio
async def test_prompt_and_completion_use_only_an_active_context_service(tmp_path):
    from copanion.core.agent import Agent

    agent = Agent(llm_client=object(), tools=[])
    inactive_hint = agent._build_dynamic_context_hint()
    assert "Time Awareness" not in inactive_hint["content"]
    assert agent._completion_budget_summary() == (
        "No explicit time budget is set. Determine the next steps based on "
        "the task objectives, evidence quality, and expected benefit."
    )

    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(minutes=20, source="set_time_budget")
    agent._exec_ctx.time_awareness = service

    active_hint = agent._build_dynamic_context_hint()
    assert active_hint["content"].count("## Time Awareness") == 1
    assert "ceiling, not a quota" in active_hint["content"]
    assert "## Time Awareness" in agent._completion_budget_summary()
    completion = agent._completion_runtime.build_context(task="task", response="done")
    assert completion.time_snapshot["total_seconds"] == 1_200

    from copanion.core.completion.reflection import EnvFeedback

    reflection_input = agent._completion_reflection_agent._build_input(
        task="task",
        response="done",
        reflection_count=0,
        max_reflections=2,
        completion_scope="task",
        env_feedback=EnvFeedback(),
        reflection_context=completion,
    )
    assert reflection_input.time_snapshot["remaining_seconds"] <= 1_200


@pytest.mark.asyncio
@pytest.mark.parametrize("time_kind", ["none", "dormant", "operational", "explicit", "both"])
async def test_stage_reviewer_gets_the_same_live_time_hints_as_worker(
    tmp_path, monkeypatch, time_kind,
):
    from copanion.core.agent import Agent
    from copanion.core.completion.reflection import EnvFeedback, SelfReflection
    from copanion.core.deadline import ExecutionDeadline
    from copanion.core.time_awareness import TimeSnapshot

    agent = Agent(llm_client=object(), tools=[])
    clock = [120.0]
    expected_hints = []
    no_budget_hint = (
        "No explicit time budget is set. Determine the next steps based on "
        "the task objectives, evidence quality, and expected benefit."
    )
    if time_kind == "dormant":
        agent._exec_ctx.time_awareness = TimeAwarenessService(tmp_path / "time.json")
    if time_kind in {"none", "dormant", "operational"}:
        expected_hints.append(no_budget_hint)
    if time_kind in {"explicit", "both"}:
        service = TimeAwarenessService(tmp_path / "time.json")
        await service.activate(minutes=60, source="current_user_request")
        monkeypatch.setattr(service, "snapshot", lambda: TimeSnapshot(
            total_seconds=3_600, elapsed_seconds=600, remaining_seconds=3_000,
            source="current_user_request", revision=1,
        ))
        agent._exec_ctx.time_awareness = service
        expected_hints.append(service.render_hint())
    if time_kind in {"operational", "both"}:
        deadline = ExecutionDeadline(
            total_seconds=360_000, closure_reserve_seconds=120,
            initial_elapsed_seconds=600, clock=lambda: clock[0],
        )
        agent._exec_ctx.deadline = deadline
        expected_hints.append(deadline.render_hint())

    reviewer = SelfReflection(
        llm_client_provider=lambda: None, temperature_provider=lambda: 0.0,
    )

    def review_prompt():
        inp = agent._completion_reflection_agent._build_input(
            task="task", response="done", reflection_count=0, max_reflections=2,
            completion_scope="skill", env_feedback=EnvFeedback(),
            reflection_context=None,
        )
        return reviewer._build_user_content(inp)

    worker_prompt = agent._build_dynamic_context_hint()["content"]
    stage_prompt = review_prompt()
    for hint in expected_hints:
        assert hint in worker_prompt
        assert hint in stage_prompt
    if time_kind in {"none", "dormant"}:
        assert "Time Awareness" not in worker_prompt
        assert "Operational Deadline" not in worker_prompt
        assert agent._completion_budget_summary() == no_budget_hint
    if time_kind in {"explicit", "both"}:
        assert no_budget_hint not in worker_prompt
        assert no_budget_hint not in stage_prompt
    if time_kind in {"operational", "both"}:
        assert "Hard runtime remaining: 359400s" in stage_prompt
        clock[0] += 60
        refreshed = review_prompt()
        assert "Hard runtime remaining: 359340s" in refreshed
        assert "Hard runtime remaining: 359400s" not in refreshed


@pytest.mark.asyncio
async def test_shell_subprocess_env_is_task_scoped(tmp_path):
    from copanion.tools.shell import tools as shell_tools

    context = ExecutionContext(
        session_id="parent",
        cwd=str(tmp_path),
        subprocess_env={"COPANION_TEST_SCOPED_VALUE": "present"},
    )
    tool = shell_tools.ExecuteCommandTool()
    captured = {}

    async def capture_env(**kwargs):
        captured.update(shell_tools._build_subprocess_env())
        return "ok"

    tool.execute = capture_env
    assert await tool.execute_with_context(context, command="printf ok") == "ok"
    assert captured["COPANION_TEST_SCOPED_VALUE"] == "present"
    assert "COPANION_TEST_SCOPED_VALUE" not in shell_tools._build_subprocess_env()


@pytest.mark.asyncio
async def test_provider_rebuild_includes_exactly_one_current_time_hint(tmp_path):
    from copanion.core.agent import Agent

    agent = Agent(llm_client=object(), tools=[])
    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(minutes=15, source="set_time_budget")
    agent._exec_ctx.time_awareness = service
    agent.context.add_message(MessageRole.USER, "task")

    _, messages = agent._rebuild_provider_input("system")

    hints = [
        message for message in messages
        if "## Time Awareness" in str(message.get("content") or "")
    ]
    assert len(hints) == 1


@pytest.mark.asyncio
async def test_context_retry_rebuilds_exactly_one_current_time_hint(tmp_path):
    from copanion.core.agent import Agent
    from copanion.core.exceptions import ContextLengthExceededError
    from copanion.llm.cache_fingerprint import compute_cacheable_fingerprint

    class RetryingLLM:
        _INJECTED_MSG_PREFIXES = ()
        model = "test-model"

        def __init__(self):
            self.calls = []

        async def call(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                raise ContextLengthExceededError("too long")
            return {"content": "done", "tool_calls": [], "usage": {}}

    llm = RetryingLLM()
    agent = Agent(llm_client=llm, tools=[])
    agent.context.add_message(MessageRole.USER, "task")
    service = TimeAwarenessService(tmp_path / "time.json")
    await service.activate(minutes=15, source="set_time_budget")
    agent._exec_ctx.time_awareness = service

    async def compact():
        return None

    agent._emergency_compact_and_retry_setup = compact
    text, _ = await agent._call_llm(
        "system",
        [{"role": "user", "content": "initial provider input"}],
    )

    assert text == "done"
    retry_hints = [
        message
        for message in llm.calls[1]["messages"]
        if "## Time Awareness" in str(message.get("content") or "")
    ]
    assert len(retry_hints) == 1
    expected_fingerprint = compute_cacheable_fingerprint(
        "system",
        llm.calls[1]["tools"],
        llm.calls[1]["messages"][:-1],
    )
    assert agent._cache_tracker._last_fp == expected_fingerprint

def _ledger_service(total_seconds: float, elapsed_seconds: float):
    """Build a service whose ledger reports a given elapsed/total split."""
    import datetime as _dt
    from types import SimpleNamespace

    from copanion.core.time_awareness import TimeAwarenessService

    service = TimeAwarenessService.__new__(TimeAwarenessService)
    started = (
        _dt.datetime.now(_dt.timezone.utc)
        - _dt.timedelta(seconds=elapsed_seconds)
    ).isoformat()
    service._ledger = SimpleNamespace(
        total_seconds=total_seconds,
        started_at_utc=started,
        source="set_time_budget",
        revision=1,
    )
    return service


def test_large_unused_budget_is_surfaced_to_the_completion_judge():
    """Converging at 6% of a budget silently discards allocated quality."""
    service = _ledger_service(total_seconds=129_600, elapsed_seconds=8_400)

    summary = service.completion_summary()

    assert "Most of the budget is unused" in summary
    assert "deepening the work" in summary


def test_ample_budget_hint_asks_for_more_depth():
    service = _ledger_service(total_seconds=129_600, elapsed_seconds=8_400)

    hint = service.render_hint()

    assert "Most of this budget is still unspent" in hint
    # The advice must stay quality-conditioned, never time-filling.
    assert "Never pad elapsed time" in hint


def test_mostly_spent_budget_adds_no_headroom_nudge():
    service = _ledger_service(total_seconds=129_600, elapsed_seconds=103_680)

    summary = service.completion_summary()

    assert "Most of the budget is unused" not in summary
    assert "exhausted" not in summary


def test_finalization_window_prioritizes_required_closure_work():
    service = _ledger_service(total_seconds=43_200, elapsed_seconds=36_720)

    hint = service.render_hint()

    assert "MODEL-OWNED TIME CHECKPOINT" in hint
    assert "inside its finalization window" in hint
    assert "shift the focus to completing the task" in hint
    assert "Do not compromise writing quality due to time pressure" in hint


def test_exhausted_budget_still_asks_for_convergence():
    service = _ledger_service(total_seconds=129_600, elapsed_seconds=130_000)

    summary = service.completion_summary()

    assert "exhausted" in summary
    assert "Most of the budget is unused" not in summary
