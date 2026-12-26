"""Restart a stopped root task at a model boundary, without replaying tools."""

from __future__ import annotations

import copy
import json
import time
from dataclasses import asdict
from pathlib import Path

from loguru import logger

from copanion.core.context import Context, MessageRole
from copanion.core.context_store import ContextSnapshotStore

_KEY = "_execution_checkpoint"
_VERSION = 1


class CheckpointRestoreError(RuntimeError):
    """The caller should use workspace recovery instead of this checkpoint."""


class ExecutionCheckpointStore(ContextSnapshotStore):
    """Atomic conversation + execution state; latest and previous generation.

    Separate from interactive context persistence so terminal error messages and
    final summaries cannot replace the last usable execution boundary.
    """

    def __init__(self, base, session_id):
        super().__init__(base, session_id)
        self.path = self.root / "execution.json"
        self.backup = self.root / "execution.previous.json"
        self.media = self.root / "execution_media"

    def save_execution(self, context, payload):
        snapshot = copy.copy(context)
        snapshot.state = copy.copy(context.state)
        snapshot.state.metadata = dict(context.state.metadata, **{_KEY: payload})
        self.save(snapshot)

    def load_execution(self):
        for path in (self.path, self.backup):
            try:
                envelope = json.loads(path.read_text(encoding="utf-8"))
                if envelope["schema_version"] != 1 or envelope["session_id"] != self.session_id:
                    raise ValueError("Checkpoint schema/session mismatch")
                context = Context.from_snapshot(self._unpack(envelope["context"], {}))
                payload = context.state.metadata.pop(_KEY, None)
                if not isinstance(payload, dict) or payload.get("version") != _VERSION:
                    raise ValueError("Incompatible execution checkpoint")
                required = {
                    "workspace", "system_prompt", "task_id", "task_slug", "plan", "workflow",
                    "budget", "agent", "metadata", "initial_step", "initial_tool_call_count",
                    "initial_reflection_count", "max_steps", "max_reflections",
                }
                if not required.issubset(payload):
                    raise ValueError("Incomplete execution checkpoint")
                self._last_good_path = path
                return context, payload
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                continue
        raise CheckpointRestoreError("No compatible readable execution checkpoint")


_AGENT_FIELDS = (
    "_research_initial_instruction", "_research_followup_instructions",
    "_research_instruction_enabled", "_task_memory_context",
    "_last_deep_think_step", "_last_deep_think_anchor",
    "_recent_tool_calls", "_completion_rejection_history",
    "_pending_steers", "_first_step_was_direct",
)
_METADATA_FIELDS = (
    "_usage_run_id", "_pending_usage_receipts", "time_ledger_id",
    "task_cost_budget_override", "time_reference_allowed",
    "gpu_policy", "gpu_policy_hint", "gpu_policy_source",
    "write_extra_whitelist", "write_grant_history",
    "_planner_time_constraint_current_request", "_planner_cost_constraint_current_request",
    "_execution_deadline_source",
)


def _recent_action_evidence(context):
    rows = []
    for action in context.action_history[-50:]:
        row = action.to_dict()
        output = row.get("tool_output")
        if isinstance(output, str) and len(output) > 4000:
            row["tool_output"] = "[Earlier output omitted; see saved tool results]\n" + output[-4000:]
        rows.append(row)
    return rows


def save_execution_checkpoint(agent, *, system_prompt, step, tool_calls, reflections):
    execution = agent._exec_ctx
    if execution.subagent_depth or not getattr(agent, "_persist_context", False):
        return
    if not execution.workspace_root or not agent.context.state.current_task:
        return
    executor = agent.skill_executor
    plan = agent._current_plan
    payload = {
        "version": _VERSION,
        "system_prompt": system_prompt,
        "profile_name": getattr(agent, "_active_profile_name", None),
        "tool_names": sorted(agent.tools),
        "workspace": execution.workspace_root,
        "task_id": execution.task_id,
        "task_slug": execution.task_slug,
        # The saved model request itself did not complete; retry its step.
        "initial_step": max(0, step - 1),
        "initial_tool_call_count": tool_calls,
        "initial_reflection_count": reflections,
        "max_steps": agent.max_steps,
        "max_reflections": agent.max_reflections,
        "plan": plan.to_dict() if plan else None,
        "workflow": executor.export_execution_state() if executor else None,
        "budget": asdict(execution.budget) if execution.budget else None,
        "deadline": asdict(execution.deadline.snapshot())
        if execution.deadline and execution.deadline.active else None,
        "deadline_disabled": bool(execution.deadline and not execution.deadline.active),
        "time_snapshot": asdict(execution.time_awareness.snapshot())
        if execution.time_awareness and execution.time_awareness.active else None,
        "file_state": execution.file_state.snapshot() if execution.file_state else {},
        "recent_actions": _recent_action_evidence(agent.context),
        "agent": {key: getattr(agent, key) for key in _AGENT_FIELDS if hasattr(agent, key)},
        "metadata": {key: execution.metadata[key] for key in _METADATA_FIELDS
                     if key in execution.metadata},
    }
    if isinstance(payload["agent"].get("_last_deep_think_anchor"), int):
        payload["agent"]["_last_deep_think_anchor"] = max(
            0, payload["agent"]["_last_deep_think_anchor"] - max(
                0, len(agent.context.action_history) - 50,
            ),
        )
    store = getattr(agent, "_execution_checkpoint_store", None)
    if store is None or store.session_id != agent._session_id:
        store = ExecutionCheckpointStore(agent._context_file_base, agent._session_id)
        # Keep the existing previous generation across writer restarts.
        store.load()
        agent._execution_checkpoint_store = store
    try:
        store.save_execution(agent.context, payload)
    except Exception:
        # A storage fault must leave the preceding generation available and
        # must not turn a successful research step into a task failure.
        logger.warning("Execution checkpoint save failed", exc_info=True)


def cleanup_interrupted_session(base, session_id):
    """Reap registered ordinary jobs, including detached subagent workers."""
    from copanion.core.jobs import reap_session_bg_jobs

    report = reap_session_bg_jobs(
        base, session_id, include_subagent_sessions=True,
        grace_seconds=0.0, preserve_persistent_jobs=True,
    )
    if report["errors"]:
        raise RuntimeError("Interrupted-session job cleanup failed")
    return report


def prepare_execution_resume(agent, source_session_id):
    """Validate before altering live state; never execute saved tool calls."""
    context, payload = ExecutionCheckpointStore(
        agent._context_file_base, source_session_id
    ).load_execution()
    try:
        workspace = Path(payload["workspace"])
        if not workspace.is_dir() or not context.state.current_task:
            raise ValueError("Missing checkpoint workspace/task")
        if not isinstance(payload["system_prompt"], str):
            raise ValueError("Invalid checkpoint prompt")
        from copanion.core.plan import TaskPlan
        from copanion.core.budget import BudgetMeter

        plan = TaskPlan.from_dict(payload["plan"]) if payload["plan"] else None
        budget = BudgetMeter(**payload["budget"]) if payload["budget"] else None
        workflow = payload["workflow"]
        if workflow and not agent.skill_executor:
            raise ValueError("Checkpoint requires skills")
        if workflow:
            agent.skill_executor.validate_execution_state(workflow)
        if set(payload.get("tool_names", [])) - set(agent.tools):
            raise ValueError("Checkpoint requires unavailable tools")
        for key in ("initial_step", "initial_tool_call_count", "initial_reflection_count",
                    "max_steps", "max_reflections"):
            if not isinstance(payload[key], int) or payload[key] < 0:
                raise ValueError("Invalid checkpoint counters")
    except Exception as exc:
        raise CheckpointRestoreError("Execution checkpoint validation failed") from exc

    # Cleanup failure is not a reason to run a second copy via workspace
    # fallback. Let the supervisor retry cleanup before launching anything.
    cleanup = cleanup_interrupted_session(agent._context_file_base, source_session_id)
    try:
        agent.context = context
        agent._session_contexts[agent._session_id] = context
        store = agent._context_stores.get(agent._session_id)
        if store:
            store.attach(context)
        execution = agent._exec_ctx
        execution.task_id = payload["task_id"]
        execution.task_slug = payload["task_slug"]
        agent._current_plan = None
        agent._bind_active_workspace(str(workspace), source="execution_checkpoint")
        # Do not project an older plan back onto newer workspace artifacts.
        agent._current_plan = plan
        agent._plan_before_run = None  # the same run goes on: all of it is its own
        if workflow:
            agent.skill_executor.restore_execution_state(workflow)
        execution.budget = budget
        controller = getattr(agent, "_budget_controller", None)
        if controller is not None:
            controller._meter = budget
        execution.metadata.update(payload["metadata"])
        if "write_extra_whitelist" in execution.metadata:
            execution.metadata["write_extra_whitelist"] = set(execution.metadata["write_extra_whitelist"])
        agent._flush_pending_usage_receipts()
        if budget and execution.usage_ledger_binding:
            from copanion.core.usage_ledger import read_usage_events

            # Failure-summary or subagent calls can incur cost after the saved
            # model boundary; the durable usage ledger remains authoritative.
            rows = read_usage_events(execution.usage_ledger_binding.path)
            budget.spent_usd = max(budget.spent_usd, sum(
                float(row.get("estimated_cost") or 0) for row in rows
            ))
        from copanion.tools.file.state_cache import FileFingerprint, FileStateCache
        execution.file_state = FileStateCache.from_snapshot({
            path: FileFingerprint(**fingerprint)
            for path, fingerprint in payload.get("file_state", {}).items()
        })
        from datetime import datetime
        from copanion.core.context import ToolCall
        context.action_history = [ToolCall(**{
            **row, "timestamp": datetime.fromisoformat(row["timestamp"]),
        }) for row in payload.get("recent_actions", [])]
        execution.metadata["workspace_continuation_scope"] = "pipeline_resume"
        for key, value in payload["agent"].items():
            if key in _AGENT_FIELDS:
                setattr(agent, key, value)
        agent._recent_tool_calls = [tuple(item) for item in agent._recent_tool_calls]
        if agent._last_deep_think_anchor is not None:
            # Action evidence is bounded; its index must use the restored list.
            agent._last_deep_think_anchor = min(
                agent._last_deep_think_anchor, len(context.action_history),
            )
        if payload.get("profile_name"):
            agent._active_profile_name = payload["profile_name"]
        agent.max_steps = payload["max_steps"]
        agent.max_reflections = payload["max_reflections"]
        context.state.is_running = False
        context.state.is_completed = False
        context.state.error = None
        context.add_message(MessageRole.USER, (
            "Runtime interruption: execution resumed from a saved checkpoint. "
            "Workspace files have not been rolled back. Saved tool calls are not replayed. "
            f"Ordinary background-job cleanup completed; {len(cleanup['reaped'])} jobs stopped, "
            f"{len(cleanup['skipped'])} job records skipped (including preserved services). "
            "Processes and open browser pages are not restored. Continue the task "
            "using the restored context and current artifacts."
        ), metadata={"source": "execution_resume"})
        agent._execution_resume = payload
    except Exception as exc:
        raise CheckpointRestoreError("Execution checkpoint restoration failed") from exc
    return {"source_session_id": source_session_id, "workspace": str(workspace),
            "cleanup": cleanup}


async def setup_execution_resume(agent, payload):
    """Resume lifecycle without new-task planning, retrieval or workspace audit."""
    from copanion.core.runtime.lifecycle import SetupResult

    await agent._reset_browser_state()
    agent._exec_ctx.metadata["time_reference_allowed"] = payload["metadata"].get(
        "time_reference_allowed", True,
    )
    await agent._restore_time_awareness()
    remaining = payload.get("remaining_time_sec")
    service = agent._exec_ctx.time_awareness
    saved_time = payload.get("time_snapshot")
    if saved_time and not (service and service.active):
        raise CheckpointRestoreError("Required task time ledger is unavailable")
    if remaining is not None and service and service.active and saved_time:
        from datetime import datetime, timedelta, timezone

        # Harness active-runtime accounting excludes retry cooldowns. Keep
        # the logical budget ceiling and charge already consumed active time.
        total = saved_time["total_seconds"]
        remaining = min(remaining, saved_time["remaining_seconds"])
        await service.revise(
            operation="set_total", source=saved_time["source"], minutes=total / 60,
            started_at_utc=datetime.now(timezone.utc) - timedelta(seconds=total - remaining),
        )
        agent._publish_time_awareness_snapshot()
    saved_deadline = payload.get("deadline")
    if saved_deadline:
        from copanion.core.deadline import ExecutionDeadline

        agent._exec_ctx.deadline = ExecutionDeadline(
            total_seconds=saved_deadline["total_seconds"],
            closure_reserve_seconds=saved_deadline["closure_reserve_seconds"],
            initial_elapsed_seconds=saved_deadline["elapsed_seconds"],
        )
    elif payload.get("deadline_disabled") and agent._exec_ctx.deadline:
        agent._exec_ctx.deadline.disable()
    agent.context.update_state(is_running=True, is_completed=False, error=None)
    agent._active_system_prompt = payload["system_prompt"]
    agent._completion_reflection_agent.reset_task_state()
    agent._schedule_created_this_run = False
    # The abort flag is reset when the run starts (``Agent._run_scope``), not
    # here: a Stop pressed during the awaits above must stay pending for the loop.
    agent._budget_breach_announced = False
    agent._sync_budget_policy_limits()
    return SetupResult(metadata={
        "system_prompt": payload["system_prompt"],
        "base_system_prompt": payload["system_prompt"],
        "original_max_steps": agent.max_steps,
        "original_max_reflections": agent.max_reflections,
        "start_time": time.time(),
        **{key: payload[key] for key in (
            "initial_step", "initial_tool_call_count", "initial_reflection_count")},
    })
