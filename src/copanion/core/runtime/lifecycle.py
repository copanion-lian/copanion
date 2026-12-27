"""Run lifecycle contracts and compatibility adapters."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Protocol

from loguru import logger

from copanion.core.context import MessageRole
from copanion.utils.config import get_settings


@dataclass(frozen=True)
class SetupResult:
    """Data produced by lifecycle setup and consumed by the loop.

    The loop should not recompute setup details such as prompts, restored
    limits, start time, or initial counters. Lifecycle implementations can place
    those values here as metadata while keeping the loop body generic.
    """

    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FinalOutcome:
    """Terminal run summary passed from a loop to lifecycle finalization.

    It carries enough metadata for the lifecycle adapter to store memory,
    restore state, and report success/failure without the loop knowing those
    storage details.
    """

    success: bool
    reason: str = ""
    content: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)


class RunLifecycle(Protocol):
    """Setup/finalize/cleanup hooks for one agent run.

    A loop strategy owns control flow, but it should not know how an Agent
    resolves workspaces, retrieves memory, activates skills, stores episodes,
    or restores temporary limits. Those one-run side effects live behind this
    protocol.
    """

    async def setup(self, request: Any, state: Any) -> SetupResult: ...

    async def finalize(self, request: Any, state: Any, outcome: FinalOutcome) -> None: ...

    async def cleanup(
        self,
        request: Any,
        state: Any,
        setup: Optional[SetupResult] = None,
    ) -> None: ...


class DefaultRunLifecycle:
    """Compatibility lifecycle shell.

    Used by fake services and future loops that do not need agent-specific
    setup or teardown.
    """

    async def setup(self, request: Any, state: Any) -> SetupResult:
        return SetupResult()

    async def finalize(self, request: Any, state: Any, outcome: FinalOutcome) -> None:
        return None

    async def cleanup(
        self,
        request: Any,
        state: Any,
        setup: Optional[SetupResult] = None,
    ) -> None:
        return None


@dataclass
class RunRuntime:
    """Per-run lifecycle owner.

    ``RunRuntime`` makes setup/finalize/cleanup idempotent for a single run and
    gives loops a small lifecycle surface instead of direct Agent calls.
    """

    request: Any
    state: Any
    services: Any
    setup_result: Optional[SetupResult] = None
    final_outcome: Optional[FinalOutcome] = None
    _setup_started: bool = False
    _finalized: bool = False
    _cleaned_up: bool = False

    async def setup(self) -> SetupResult:
        if self.setup_result is not None:
            return self.setup_result
        if self._setup_started:
            raise RuntimeError("run lifecycle setup is already in progress")
        self._setup_started = True
        self.setup_result = await self.services.lifecycle.setup(
            self.request,
            self.state,
        )
        return self.setup_result

    async def finalize(self, outcome: FinalOutcome) -> None:
        if self._finalized:
            return
        self._finalized = True
        self.final_outcome = outcome
        await self.services.lifecycle.finalize(self.request, self.state, outcome)

    async def cleanup(self) -> None:
        if self._cleaned_up:
            return
        self._cleaned_up = True
        cleanup = getattr(self.services.lifecycle, "cleanup", None)
        if callable(cleanup):
            await cleanup(self.request, self.state, self.setup_result)


class AgentRunLifecycle:
    """Compatibility lifecycle adapter over today's ``Agent`` internals.

    This class preserves the historical run-start ordering while moving it out
    of ``ReActLoop``: context/session binding, browser reset, user turn
    insertion, GPU policy, workspace resolution, memory/soul retrieval, prompt
    construction, skill activation, skill limits, first-step planning, and
    budget initialization. Future runtimes can replace this lifecycle without
    rewriting loop strategies.

    Setup never clears a pending Stop: ``Agent._run_scope`` does that when the
    run starts. A Stop that arrives while setup is running (or that was sent
    for this run before it began) stays pending, the remaining setup phases
    are skipped, and the loop ends the run as aborted.
    """

    def __init__(self, agent: Any) -> None:
        self.agent = agent

    def _stop_requested(self) -> bool:
        """True once the user pressed Stop for this run (``Agent.abort()``)."""
        return bool(getattr(self.agent, "_abort_flag", False))

    def _stopped_setup(self) -> SetupResult:
        """Result for a run the user stopped while it was still being set up.

        Returned in place of the remaining setup phases (workspace judge,
        memory retrieval, first-step planner) so that no further model call
        starts once the Stop has been seen. The loop finds the pending Stop
        right after setup and ends the run as ``aborted`` without ever using
        the prompt. Only used before skill limits are applied, so the current
        limits are the ones ``cleanup`` has to restore.
        """
        return SetupResult(
            metadata={
                "system_prompt": "",
                "base_system_prompt": "",
                "original_max_steps": self.agent.max_steps,
                "original_max_reflections": self.agent.max_reflections,
                "start_time": time.time(),
                "initial_step": 0,
                "initial_tool_call_count": 0,
                "initial_reflection_count": 0,
            }
        )

    async def setup(self, request: Any, state: Any) -> SetupResult:
        task = request.task
        resume = getattr(self.agent, "_execution_resume", None)
        if resume is not None:
            from copanion.core.execution_checkpoint import (
                CheckpointRestoreError, setup_execution_resume,
            )

            if task != self.agent.context.state.current_task:
                raise CheckpointRestoreError("Execution checkpoint task mismatch")
            try:
                result = await setup_execution_resume(self.agent, resume)
            except Exception as exc:
                raise CheckpointRestoreError("Execution checkpoint setup failed") from exc
            self.agent._execution_resume = None
            return result
        images = request.images
        context = request.context
        external_context = bool(
            getattr(request, "metadata", {}).get("external_context")
        )

        if external_context and context is not None:
            self.agent.context = context
        else:
            # No external context provided (web portal / CLI) - clear stale
            # channel_info left by previous channel sessions.
            if hasattr(self.agent.context, "channel_info"):
                self.agent.context.channel_info = None

        # Reset browser state from previous tasks to avoid stale pages.
        await self.agent._reset_browser_state()

        self.agent.context.mark_task_start()
        self.agent.context.update_state(
            current_task=task,
            is_running=True,
            is_completed=False,
            current_step=0,
            error=None,
        )
        self.agent._last_deep_think_step = None
        self.agent._last_deep_think_anchor = getattr(
            self.agent.context,
            "_task_action_start_index",
            0,
        )

        turn_id, self.agent._turn_id = getattr(self.agent, "_turn_id", None), None
        named = {"turn_id": turn_id} if turn_id else {}
        if images:
            from copanion.core.multimodal import build_user_content

            user_content = build_user_content(task, images)
            self.agent.context.add_message(
                MessageRole.USER,
                user_content,
                metadata={"has_images": True, "image_count": len(images), **named},
            )
        else:
            self.agent.context.add_message(MessageRole.USER, task, metadata=named)

        self.agent._apply_gpu_policy_from_text(task, source="task")
        self.agent._pending_steers = []
        self.agent.context.state.metadata.pop("runtime_human_inputs", None)
        self.agent.context.state.metadata.pop("steering_updates", None)
        execution = getattr(self.agent, "_exec_ctx", state.execution)
        if getattr(execution, "subagent_depth", 0) == 0:
            self.agent._clear_current_plan(delete_disk=False)
        else:
            self.agent._clear_current_plan(
                delete_disk=False,
                clear_status=False,
            )
        self.agent._recent_tool_calls = []
        self.agent._completion_reflection_agent.reset_task_state()
        self.agent._completion_rejection_history = []

        # Resolve task-scoped workspace before prompt construction.
        if getattr(execution, "subagent_depth", 0) == 0:
            # A new root task mints a new sink; child runs inherit the old one.
            flush_usage = getattr(
                self.agent, "_flush_pending_usage_receipts", None
            )
            if callable(flush_usage):
                flush_usage()
            archive_usage = getattr(
                self.agent, "_archive_unbound_usage_receipts", None
            )
            if callable(archive_usage):
                archive_usage()
            execution.usage_ledger_binding = None
            execution.metadata.setdefault("_pending_usage_receipts", [])
            execution.metadata["_usage_run_id"] = uuid.uuid4().hex
            for key in (
                "usage_ledger_path",
                "usage_logical_task_uuid",
                "usage_task_id",
                "usage_workspace_id",
            ):
                execution.metadata.pop(key, None)
            self.agent._init_task_budget(task)
        self.agent._research_initial_instruction = task
        self.agent._research_followup_instructions = []
        self.agent._research_instruction_enabled = False
        # The user turn is recorded and per-task state is reset by now, so an
        # aborted run leaves the same history as one stopped at step 0. From
        # here on every phase can wait on a model or on I/O; stop between
        # phases instead of starting the next one after a Stop.
        if self._stop_requested():
            return self._stopped_setup()
        await self.agent._resolve_and_apply_workspace(task)
        if self._stop_requested():
            return self._stopped_setup()
        execution = getattr(self.agent, "_exec_ctx", state.execution)
        if getattr(execution, "subagent_depth", 0) == 0:
            execution.metadata["time_reference_allowed"] = True
            if execution.metadata.get("workspace_continuation_scope") == "pipeline_resume":
                restore_time = getattr(self.agent, "_restore_time_awareness", None)
                if callable(restore_time):
                    await restore_time()
        self.agent._load_current_plan_from_disk()

        memory_context = ""
        if self.agent.memory_manager:
            try:
                settings = get_settings()
                skill_hint = self.agent._get_active_skill_name() or ""
                memory_context = await self.agent.memory_manager.retrieve_for_context(
                    task,
                    max_tokens=settings.memory_context_max_tokens,
                    skill_hint=skill_hint,
                )
                if memory_context:
                    logger.debug(
                        f"Retrieved memory context ({len(memory_context)} chars)"
                    )
            except Exception as e:
                logger.warning(f"Memory retrieval failed: {e}")

        soul_context = ""
        soul_mgr = getattr(self.agent, "_soul_manager", None)
        if soul_mgr is not None:
            try:
                if soul_mgr.is_companion_initialized():
                    soul_context = await soul_mgr.load_compact_summary()
                else:
                    parts = []
                    name = soul_mgr.get_companion_name()
                    if name and name != "Copanion":
                        parts.append(f"## Your Name\nYour name is {name}. Refer to yourself as {name}.")
                    if soul_mgr.is_user_understanding_active():
                        understanding = soul_mgr.load_user_understanding_summary()
                        if understanding:
                            parts.append(understanding)
                    soul_context = "\n\n".join(parts)
            except Exception as e:
                logger.warning(f"Soul context loading failed (non-fatal): {e}")

        constitution_context = ""
        constitution_mgr = getattr(self.agent, "_constitution_manager", None)
        if constitution_mgr is not None:
            try:
                constitution_context = constitution_mgr.load_block()
            except Exception as e:
                logger.warning(f"Constitution loading failed (non-fatal): {e}")

        # Memory/soul retrieval awaited above: a Stop may have arrived since.
        # Do not go on to activate a skill or start the first-step planner.
        if self._stop_requested():
            return self._stopped_setup()

        self.agent._task_memory_context = memory_context
        prompt_service = getattr(self.agent, "_prompt_composer", None)
        build_system_prompt = getattr(prompt_service, "build_system_prompt", None)
        if callable(build_system_prompt):
            system_prompt = build_system_prompt(
                request=request,
                state=state,
                soul_context=soul_context,
                constitution_context=constitution_context,
            )
        else:
            system_prompt = self.agent._build_system_prompt(
                soul_context=soul_context,
                constitution_context=constitution_context,
            )
        self.agent._active_system_prompt = system_prompt

        # Keep the historical activation/limit/planning order for now.
        self.agent._maybe_auto_activate_skill(task)
        original_max_steps = self.agent.max_steps
        original_max_reflections = self.agent.max_reflections
        self.agent._apply_skill_limits(task)
        self.agent._sync_budget_policy_limits()
        self.agent._maybe_auto_activate_skill(task)
        await self.agent._maybe_plan_first(task, system_prompt, images=images)
        record_instructions = getattr(self.agent, "_record_research_instructions", None)
        if callable(record_instructions):
            record_instructions()

        self.agent._schedule_created_this_run = False
        # No ``reset_abort()`` here: clearing the flag at the end of setup
        # discarded a Stop pressed while setup was running. The flag is reset
        # when the run starts (``Agent._run_scope``); a Stop still pending at
        # this point is picked up by the loop right after setup returns.
        self.agent._budget_breach_announced = False

        return SetupResult(
            metadata={
                "system_prompt": system_prompt,
                "base_system_prompt": system_prompt,
                "original_max_steps": original_max_steps,
                "original_max_reflections": original_max_reflections,
                "start_time": time.time(),
                "initial_step": 0,
                "initial_tool_call_count": 0,
                "initial_reflection_count": 0,
            }
        )

    async def finalize(self, request: Any, state: Any, outcome: FinalOutcome) -> None:
        state.execution.metadata.pop("lifecycle_effective_success", None)
        state.execution.metadata.pop("lifecycle_effective_reason", None)
        effective_success = outcome.success
        flush_usage = getattr(self.agent, "_flush_pending_usage_receipts", None)
        if callable(flush_usage):
            try:
                if flush_usage() is False:
                    logger.warning(
                        "Model usage remains pending; continuing task finalization "
                        "without changing its outcome"
                    )
            except Exception:
                logger.exception("Model usage flush failed; continuing task finalization")
        metadata = outcome.metadata
        if effective_success:
            executor = getattr(self.agent, "skill_executor", None)
            reconcile = getattr(executor, "reconcile_successful_final_stage", None)
            if callable(reconcile):
                try:
                    # Normally reconciled in the loop before success is emitted;
                    # retain this idempotent fallback for alternate loop strategies.
                    if reconcile() is False:
                        effective_success = False
                except Exception:
                    logger.exception(
                        "Failed to reconcile successful final workflow stage"
                    )
                    effective_success = False
            if effective_success:
                terminal_hook = getattr(executor, "run_terminal_hook", None)
                if callable(terminal_hook):
                    try:
                        terminal_issue = terminal_hook()
                        if terminal_issue:
                            logger.warning(
                                "Successful-run terminal hook failed: "
                                f"{terminal_issue[:300]}"
                            )
                            effective_success = False
                    except Exception:
                        logger.exception("Failed to run terminal skill hook")
                        effective_success = False
        state.execution.metadata["lifecycle_effective_success"] = effective_success
        if outcome.success and not effective_success:
            state.execution.metadata["lifecycle_effective_reason"] = (
                "terminal_validation_failed"
            )
        await self.agent._finalize_task(
            request.task,
            outcome.content,
            int(metadata.get("step") or 0),
            int(metadata.get("tool_call_count") or 0),
            float(metadata.get("start_time") or time.time()),
            success=effective_success,
        )

    async def cleanup(
        self,
        request: Any,
        state: Any,
        setup: Optional[SetupResult] = None,
    ) -> None:
        metadata = setup.metadata if setup is not None else {}
        if "original_max_steps" in metadata:
            self.agent.max_steps = metadata["original_max_steps"]
        if "original_max_reflections" in metadata:
            self.agent.max_reflections = metadata["original_max_reflections"]
        self.agent._sync_budget_policy_limits()
