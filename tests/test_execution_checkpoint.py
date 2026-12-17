"""Offline failure injection for root execution recovery (no provider calls)."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from copanion.core.context import MessageRole
from copanion.core.execution_checkpoint import (
    CheckpointRestoreError, ExecutionCheckpointStore, save_execution_checkpoint,
)
from copanion.core.plan import PlanStep, TaskPlan


@pytest.fixture
def make_agent(tmp_path, monkeypatch):
    from copanion.core.agent import Agent

    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("PROGRESS_REPORTS_ENABLED", "false")

    def create(session):
        agent = Agent(llm_client=object(), tools=[], session_id=session, max_steps=100,
                      log_dir=str(tmp_path / "logs"))
        assert agent._context_file_base == str(tmp_path)
        # Any of these means recovery silently became new-task/workspace audit.
        agent._maybe_plan_first = AsyncMock(side_effect=AssertionError("new planner"))
        agent._resolve_and_apply_workspace = AsyncMock(side_effect=AssertionError("workspace audit"))
        agent._maybe_auto_activate_skill = Mock(side_effect=AssertionError("stage activation"))
        return agent
    return create


def seed(agent, tmp_path):
    from copanion.core.budget import BudgetMeter

    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    agent.context.update_state(current_task="Complete the original task", current_step=7)
    agent.context.add_message(MessageRole.USER, "Complete the original task")
    agent.context.add_message(MessageRole.ASSISTANT, "", metadata={"tool_calls": [
        {"id": "read1", "name": "read_file", "input": {"path": "evidence.txt"}},
    ]})
    agent.context.add_message(MessageRole.TOOL, "measured accuracy = 0.937", metadata={
        "tool_call_id": "read1", "tool_name": "read_file",
    })
    agent._exec_ctx.workspace_root = str(workspace)
    agent._exec_ctx.cwd = str(workspace)
    agent._exec_ctx.task_id = "T001"
    agent._exec_ctx.budget = BudgetMeter(ceiling_usd=100, spent_usd=12.3456)
    agent._recent_tool_calls = [("read_file", "evidence.txt")]
    agent._current_plan = TaskPlan("Finish experiments", [
        PlanStep(1, "baseline", "done"), PlanStep(2, "method", "doing"),
    ])
    save_execution_checkpoint(agent, system_prompt="original system instructions", step=7,
                              tool_calls=6, reflections=1)
    return workspace


def test_real_agent_resumes_next_model_input_without_planner_or_workspace_audit(make_agent, tmp_path):
    original = make_agent("original")
    workspace = seed(original, tmp_path)
    (workspace / "new-artifact.txt").write_text("created after checkpoint")
    # Graceful API failure can append a terminal summary to context.json.
    original.context.add_message(MessageRole.ASSISTANT, "API failed; partial result")
    original.save_context_snapshot()

    resumed = make_agent("retry")
    report = resumed.prepare_execution_resume("original")
    assert report["workspace"] == str(workspace)
    assert resumed._current_plan.steps[0].status == "done"
    assert resumed._current_plan.steps[1].status == "doing"
    assert resumed._exec_ctx.budget.spent_usd == 12.3456
    assert resumed._budget_controller._meter is resumed._exec_ctx.budget
    from collections import Counter
    assert Counter(resumed._recent_tool_calls)[("read_file", "evidence.txt")] == 1
    captured = []

    class ProbeReached(BaseException):
        pass

    async def probe(system_prompt, messages):
        captured.append((system_prompt, messages))
        raise ProbeReached

    resumed._call_llm = probe
    async def run():
        async for _ in resumed.run_stream(resumed.context.state.current_task):
            pass
    with pytest.raises(ProbeReached):
        asyncio.run(run())
    assert len(captured) == 1
    assert captured[0][0] == "original system instructions"
    text = json.dumps(captured[0][1], default=lambda value: value.to_dict())
    assert "measured accuracy = 0.937" in text
    assert "API failed; partial result" not in text
    assert "Inspect the existing files, code" not in text
    assert sum(m.content == "Complete the original task" for m in resumed.context.conversation_history) == 1
    assert (workspace / "new-artifact.txt").read_text() == "created after checkpoint"
    retry_context, payload = ExecutionCheckpointStore(tmp_path, "retry").load_execution()
    assert payload["initial_step"] == 6
    assert payload["initial_tool_call_count"] == 6
    assert payload["initial_reflection_count"] == 1


@pytest.mark.parametrize("corruption", ["json", "version", "session", "media"])
def test_bad_latest_uses_previous_complete_generation(make_agent, tmp_path, corruption):
    agent = make_agent("original")
    seed(agent, tmp_path)
    agent.context.add_message(MessageRole.USER, "second boundary")
    agent.context.add_message(MessageRole.USER, "data:image/png;base64,AAAA")
    save_execution_checkpoint(agent, system_prompt="system", step=8, tool_calls=7, reflections=1)
    store = ExecutionCheckpointStore(tmp_path, "original")
    if corruption == "json":
        store.path.write_text("{broken")
    elif corruption == "media":
        for path in store.media.iterdir():
            path.unlink()
    else:
        data = json.loads(store.path.read_text())
        if corruption == "version":
            data["context"]["state"]["metadata"]["_execution_checkpoint"]["version"] = 999
        else:
            data["session_id"] = "foreign"
        store.path.write_text(json.dumps(data))
    context, payload = store.load_execution()
    assert payload["initial_step"] == 6
    assert not any(m.content == "second boundary" for m in context.conversation_history)


def test_missing_checkpoint_and_missing_workspace_request_fallback(make_agent, tmp_path):
    agent = make_agent("retry")
    with pytest.raises(CheckpointRestoreError):
        agent.prepare_execution_resume("missing")
    source = make_agent("original")
    workspace = seed(source, tmp_path)
    workspace.rmdir()
    with pytest.raises(CheckpointRestoreError):
        agent.prepare_execution_resume("original")
    assert not agent.context.conversation_history


def test_unknown_tool_result_is_closed_without_replaying(make_agent, tmp_path):
    agent = make_agent("original")
    seed(agent, tmp_path)
    agent.context.add_message(MessageRole.ASSISTANT, "", metadata={"tool_calls": [
        {"id": "train1", "name": "execute_command", "input": {"command": "train"}},
    ]})
    save_execution_checkpoint(agent, system_prompt="system", step=8, tool_calls=6, reflections=1)
    resumed = make_agent("retry")
    resumed.prepare_execution_resume("original")
    result = next(m for m in resumed.context.conversation_history
                  if m.metadata.get("tool_call_id") == "train1")
    assert "unknown" in result.content
    assert not resumed.context._pending_tool_call_ids


def test_cleanup_failure_does_not_allow_workspace_fallback(make_agent, tmp_path, monkeypatch):
    original = make_agent("original")
    seed(original, tmp_path)
    monkeypatch.setattr("copanion.core.jobs.reap_session_bg_jobs",
                        lambda *a, **k: {"reaped": [], "skipped": [], "errors": ["permission"]})
    resumed = make_agent("retry")
    with pytest.raises(RuntimeError, match="cleanup failed") as exc:
        resumed.prepare_execution_resume("original")
    assert not isinstance(exc.value, CheckpointRestoreError)
    assert not resumed.context.conversation_history


def test_workflow_roundtrip_restores_active_stage_without_activation(tmp_path):
    from copanion.skills.executor import SkillExecutor
    from copanion.skills.loader import Skill, SkillMetadata

    skill = Skill(path=tmp_path, metadata=SkillMetadata(name="baseline", description="test"),
                  instructions="implement baseline")
    registry = Mock()
    registry.list_skills.return_value = ["baseline"]
    registry.get.side_effect = lambda name: skill if name == "baseline" else None
    source = SkillExecutor(agent=Mock(), registry=registry)
    source._active_skill = skill
    source._current_workspace_key = str(tmp_path)
    source._completed_stages_by_ws[str(tmp_path)] = {"evaluation"}
    source._workflow_states_by_ws[str(tmp_path)] = {"orchestrator": "research", "steps": []}
    source._transition_ready = {"stage": "evaluation"}
    source._last_skill_path = tmp_path
    payload = json.loads(json.dumps(source.export_execution_state()))
    # A resumed cluster job may unpack the same skills into a new directory.
    skill.path = tmp_path / "relocated-runtime"
    restored = SkillExecutor(agent=Mock(), registry=registry)
    restored._loader.load_skill_resources = Mock()
    restored.activate_skill = Mock(side_effect=AssertionError("must not reactivate stage"))
    restored.restore_execution_state(payload)
    assert restored.get_active_skill() is skill
    assert restored._completed_stages == {"evaluation"}
    assert restored._transition_ready == {"stage": "evaluation"}
    assert restored._current_workspace_key == str(tmp_path)
    assert restored._last_skill_path == skill.path


def test_cleanup_stops_detached_training_and_preserves_service(tmp_path):
    import subprocess
    import sys
    from copanion.core.execution_checkpoint import cleanup_interrupted_session
    from copanion.core.jobs import JobManager

    workers = []
    try:
        manager = JobManager(file_base_path=tmp_path, session_id="task")
        for name, retention in [("training", "task"), ("service", "persistent")]:
            process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                       start_new_session=True)
            workers.append(process)
            manager.register_start(pid=process.pid, command=name, working_dir=str(tmp_path),
                                   log_file=str(tmp_path / f"{name}.log"), retention=retention)
        report = cleanup_interrupted_session(tmp_path, "task")
        workers[0].wait(timeout=5)
        assert workers[0].returncode is not None
        assert workers[1].poll() is None
        assert len(report["reaped"]) == 1
        assert report["skipped"][0]["reason"] == "persistent job"
    finally:
        for process in workers:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def test_failed_atomic_execution_save_keeps_last_boundary(make_agent, tmp_path, monkeypatch):
    agent = make_agent("original")
    seed(agent, tmp_path)
    store = ExecutionCheckpointStore(tmp_path, "original")
    before = store.path.read_bytes()
    agent.context.add_message(MessageRole.USER, "new work")
    def fail(*args):
        raise OSError("storage interrupted")
    monkeypatch.setattr("copanion.core.context_store.os.replace", fail)
    save_execution_checkpoint(agent, system_prompt="system", step=8, tool_calls=7, reflections=1)
    assert store.path.read_bytes() == before
    _, payload = store.load_execution()
    assert payload["initial_step"] == 6


def test_resume_accounts_usage_after_checkpoint_and_restores_file_fingerprints(make_agent, tmp_path):
    from copanion.core.usage_ledger import append_usage_event

    agent = make_agent("original")
    workspace = seed(agent, tmp_path)
    # Give the fixture a real logical task identity/usage sink.
    (workspace / "task.json").write_text(json.dumps({
        "task_id": "T001", "logical_task_uuid": "logical-task",
    }))
    evidence = workspace / "evidence.txt"
    evidence.write_text("read before interruption")
    asyncio.run(agent._exec_ctx.file_state.record_read(str(evidence)))
    save_execution_checkpoint(agent, system_prompt="system", step=7, tool_calls=6, reflections=1)
    append_usage_event(workspace / ".copanion/usage/events.jsonl", {
        "logical_task_uuid": "logical-task", "estimated_cost": 19.5,
    })
    resumed = make_agent("retry")
    resumed.prepare_execution_resume("original")
    assert resumed._exec_ctx.budget.spent_usd == 19.5
    assert asyncio.run(resumed._exec_ctx.file_state.is_stale(str(evidence))) is False
    evidence.write_text("changed during interruption")
    assert asyncio.run(resumed._exec_ctx.file_state.is_stale(str(evidence))) is True


def test_missing_time_ledger_is_restore_failure_instead_of_unlimited_budget(make_agent, tmp_path):
    from copanion.core.time_awareness import TimeAwarenessService
    from copanion.core.runtime.lifecycle import AgentRunLifecycle
    from types import SimpleNamespace

    agent = make_agent("original")
    seed(agent, tmp_path)
    service = TimeAwarenessService()
    asyncio.run(service.activate(minutes=60, source="current_user_request"))
    agent._exec_ctx.time_awareness = service
    save_execution_checkpoint(agent, system_prompt="system", step=7, tool_calls=6, reflections=1)
    resumed = make_agent("retry")
    resumed.prepare_execution_resume("original")
    with pytest.raises(CheckpointRestoreError):
        asyncio.run(AgentRunLifecycle(resumed).setup(
            SimpleNamespace(task=resumed.context.state.current_task), None,
        ))


def test_time_budget_keeps_original_total_and_uses_harness_remaining_time(make_agent, tmp_path):
    from types import SimpleNamespace
    from copanion.core.runtime.lifecycle import AgentRunLifecycle

    agent = make_agent("original")
    workspace = seed(agent, tmp_path)
    (workspace / "task.json").write_text(json.dumps({"task_id": "T001"}))
    agent._exec_ctx.metadata["time_reference_allowed"] = True
    asyncio.run(agent._apply_planner_time_constraint({
        "operation": "activate", "source": "current_user_request",
        "kind": "max_duration", "duration_seconds": 3600,
    }))
    save_execution_checkpoint(agent, system_prompt="system", step=7, tool_calls=6, reflections=1)
    resumed = make_agent("retry")
    resumed.prepare_execution_resume("original", remaining_time_sec=600)
    asyncio.run(AgentRunLifecycle(resumed).setup(
        SimpleNamespace(task=resumed.context.state.current_task), None,
    ))
    snapshot = resumed._exec_ctx.time_awareness.snapshot()
    assert snapshot.total_seconds == 3600
    assert snapshot.remaining_seconds == pytest.approx(600, abs=1)
    assert resumed._exec_ctx.metadata["time_reference_allowed"] is True
