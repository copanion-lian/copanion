"""Usage bookkeeping must not change an otherwise valid task outcome."""

import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from copanion.core.agent import Agent
from copanion.core.execution_context import ExecutionContext
from copanion.core.runtime.lifecycle import AgentRunLifecycle, FinalOutcome
from copanion.core.runtime.services import AgentCompletionService
from copanion.core.session_runtime import (
    rebind_active_task_workspace,
    record_task_workspace_turn,
    set_task_time_ledger_reference,
)
from copanion.core.usage_ledger import read_usage_events


def _usage_agent(tmp_path):
    agent = Agent.__new__(Agent)
    agent._exec_ctx = ExecutionContext(
        session_id="usage-test", cwd=str(tmp_path),
        metadata={"_usage_run_id": "run-1"},
    )
    agent.llm_client = SimpleNamespace(model="gpt-4o")
    return agent


@pytest.mark.parametrize("existing", [False, True])
def test_rebind_establishes_usage_identity_before_time_activation(tmp_path, existing):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if existing:
        (workspace / "task.json").write_text(json.dumps({"task_id": "T001"}))
    agent = _usage_agent(workspace)
    agent._account_llm_cost({"id": "setup", "usage": {"input_tokens": 3}})

    record = rebind_active_task_workspace(
        tmp_path / "runtime", "usage-test", workspace, task_text="Review code",
    )
    agent._sync_usage_ledger_binding(str(workspace), record.task_id)
    binding = agent._exec_ctx.usage_ledger_binding
    assert binding is not None
    events = read_usage_events(binding.path)
    assert [event["provider_request_id"] for event in events] == ["setup"]

    # Time activation must use the existing identity, not create a new one.
    reference = set_task_time_ledger_reference(
        workspace, ledger_id="b" * 32, activation_payload={"total_seconds": 300},
    )
    assert reference["logical_task_uuid"] == binding.logical_task_uuid
    rebind_active_task_workspace(tmp_path / "runtime", "usage-test", workspace)
    assert json.loads((workspace / "task.json").read_text())["time_awareness"] == reference

    child = _usage_agent(tmp_path)
    child._exec_ctx = agent._exec_ctx.child(session_id="usage-test")
    child._exec_ctx.workspace_root = str(workspace / "subagents" / "review")
    child._account_llm_cost({"id": "review", "usage": {"input_tokens": 7}})
    events = read_usage_events(binding.path)
    assert [event["provider_request_id"] for event in events] == ["setup", "review"]
    assert {event["logical_task_uuid"] for event in events} == {binding.logical_task_uuid}


def test_resume_old_workspace_adds_usage_identity_once(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = workspace / "task.json"
    path.write_text(json.dumps({"task_id": "T001"}))
    for _ in range(2):
        record_task_workspace_turn(tmp_path / "runtime", "s", workspace, "continue")
        current = json.loads(path.read_text())
        assert current.get("logical_task_uuid")
        if _ == 0:
            identity = current["logical_task_uuid"]
        assert current["logical_task_uuid"] == identity


def test_rebind_preserves_concurrently_created_time_identity(tmp_path, monkeypatch):
    from copanion.core import session_runtime

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = workspace / "task.json"
    path.write_text(json.dumps({"task_id": "T001"}))
    lock_path = session_runtime._task_metadata_lock_path(workspace)
    original_lock = session_runtime._file_lock
    entries = 0
    reference = None

    @contextmanager
    def lock_with_time_activation(path):
        nonlocal entries, reference
        if path == lock_path:
            entries += 1
            if entries == 2:
                # Time activation lands after the first read, before final write.
                reference = set_task_time_ledger_reference(
                    workspace, ledger_id="c" * 32, activation_payload={"total_seconds": 300},
                )
        with original_lock(path):
            yield

    monkeypatch.setattr(session_runtime, "_file_lock", lock_with_time_activation)
    rebind_active_task_workspace(tmp_path / "runtime", "s", workspace)
    current = json.loads(path.read_text())
    assert reference is not None
    assert current["logical_task_uuid"] == reference["logical_task_uuid"]
    assert current["time_awareness"] == reference


@pytest.mark.parametrize("flush_failure", [False, OSError("write unavailable")])
@pytest.mark.parametrize("terminal_issue", [None, "required evidence missing"])
def test_usage_failure_does_not_bypass_or_block_terminal_checks(flush_failure, terminal_issue):
    flush = Mock(return_value=flush_failure)
    if isinstance(flush_failure, Exception):
        flush.side_effect = flush_failure
    executor = SimpleNamespace(
        reconcile_successful_final_stage=Mock(return_value=True),
        run_terminal_hook=Mock(return_value=terminal_issue),
    )
    agent = SimpleNamespace(
        _flush_pending_usage_receipts=flush,
        _finalize_task=AsyncMock(),
        skill_executor=executor,
    )
    request = SimpleNamespace(task="review")
    state = SimpleNamespace(
        execution=ExecutionContext(session_id="s", cwd="/tmp"), metadata={},
    )
    issue = asyncio.run(AgentCompletionService(agent).resolve_terminal_contract(request, state))
    assert issue == terminal_issue
    executor.run_terminal_hook.assert_called_once()

    asyncio.run(AgentRunLifecycle(agent).finalize(
        request, state, FinalOutcome(success=True, content='{"verdict":"PASS"}'),
    ))
    assert agent._finalize_task.call_args.kwargs["success"] is (terminal_issue is None)
    assert agent._finalize_task.call_args.args[1] == '{"verdict":"PASS"}'


def test_usage_write_failure_is_retryable_without_changing_task_result(tmp_path, monkeypatch):
    from copanion.core import usage_ledger

    agent = _usage_agent(tmp_path)
    agent._exec_ctx.metadata["_pending_usage_receipts"] = [{
        "path": str(tmp_path / "events.jsonl"), "run_id": "run-1",
        "event": {"event_id": "call-1", "recorded_at": "2026-09-28T00:00:00Z"},
    }]
    agent._finalize_task = AsyncMock()
    request = SimpleNamespace(task="review")
    state = SimpleNamespace(execution=agent._exec_ctx, metadata={})
    with monkeypatch.context() as patch:
        patch.setattr(usage_ledger, "append_usage_event", Mock(side_effect=OSError("temporary")))
        asyncio.run(AgentRunLifecycle(agent).finalize(
            request, state, FinalOutcome(success=True, content="PASS"),
        ))
        assert agent._finalize_task.call_args.kwargs["success"] is True
        assert agent._exec_ctx.metadata["_pending_usage_receipts"]
    assert agent._flush_pending_usage_receipts() is True
    assert agent._flush_pending_usage_receipts() is True
    assert len(read_usage_events(tmp_path / "events.jsonl")) == 1


def test_usage_failure_never_promotes_failed_task():
    agent = SimpleNamespace(
        _flush_pending_usage_receipts=Mock(return_value=False),
        _finalize_task=AsyncMock(),
    )
    state = SimpleNamespace(execution=ExecutionContext(session_id="s", cwd="/tmp"))
    asyncio.run(AgentRunLifecycle(agent).finalize(
        SimpleNamespace(task="review"), state,
        FinalOutcome(success=False, content="review interrupted"),
    ))
    assert agent._finalize_task.call_args.kwargs["success"] is False
