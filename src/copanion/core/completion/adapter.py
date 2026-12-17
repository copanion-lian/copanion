"""Adapter: gather a :class:`ReflectionInput` from live agent state.

The decision logic lives in :mod:`copanion.core.completion.reflection`
(:class:`~copanion.core.completion.reflection.SelfReflection`). This module is the thin
glue between that pure service and the running agent: it collects the bounded
snapshot the judge needs (recent turns, truncated action trace, deterministic
validator feedback, plan / skill state) and adapts the verdict back to the
``(is_complete, next_action)`` tuple the completion controller and skill tools
expect.

Fast paths (trivial Q&A, scoped follow-ups, already-passed skill validation) and
the max-reflections safety valve are handled here so the LLM judge is only
invoked when it can add value.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from loguru import logger

from copanion.core.completion.decision import CompletionContext
from copanion.core.context import MessageRole
from copanion.core.fragments import is_framework_context
from copanion.core.completion.reflection import (
    EnvFeedback,
    ReflectionInput,
    SelfReflection,
)


@dataclass(frozen=True)
class ReflectionRuntime:
    """Explicit runtime dependencies needed by the reflection adapter.

    Kept as a flat bag of providers so the adapter has no hard reference to the
    ``Agent`` class (avoids an import cycle and keeps it unit-testable).
    """

    get_llm_client: Callable[[], Any]
    get_context: Callable[[], Any]
    get_skill_executor: Callable[[], Any]
    get_memory_manager: Callable[[], Any]
    get_current_plan: Callable[[], Any]
    get_completion_controller: Callable[[], Any]
    get_max_reflections: Callable[[], int]
    get_temperature: Callable[[], float]
    completion_runtime_facts: Callable[[], Dict[str, Any]]
    get_budget_summary: Callable[[], str]
    is_scoped_followup_answer_task: Callable[[Optional[str]], bool]
    sanitize_final_response: Callable[[str], str]
    build_execution_summary: Callable[[], str]
    get_last_validation_hard_block: Callable[[], Optional[str]]
    set_last_validation_hard_block: Callable[[Optional[str]], None]
    get_continuation_memory_query: Callable[[], Optional[str]]
    set_continuation_memory_query: Callable[[Optional[str]], None]
    get_completion_judge_timeout: Callable[[], float] = lambda: 450.0
    get_log_dir: Callable[[], Optional[str]] = lambda: None


class CompletionReflectionAgent:
    """Build reflection inputs from agent state and run :class:`SelfReflection`."""

    def __init__(self, runtime: ReflectionRuntime):
        self._runtime = runtime
        self.reset_task_state()
        self._reflection = SelfReflection(
            llm_client_provider=runtime.get_llm_client,
            temperature_provider=runtime.get_temperature,
            timeout_provider=runtime.get_completion_judge_timeout,
            log_dir_provider=runtime.get_log_dir,
        )

    def reset_task_state(self) -> None:
        """Clear reflection-local counters at a task boundary."""
        self._skill_completion_reflection_counts: Dict[str, int] = {}

    # -- runtime accessors -------------------------------------------------

    @property
    def context(self) -> Any:
        return self._runtime.get_context()

    @property
    def llm_client(self) -> Any:
        return self._runtime.get_llm_client()

    @property
    def skill_executor(self) -> Any:
        return self._runtime.get_skill_executor()

    @property
    def memory_manager(self) -> Any:
        return self._runtime.get_memory_manager()

    @property
    def _current_plan(self) -> Any:
        return self._runtime.get_current_plan()

    @property
    def _completion_controller(self) -> Any:
        return self._runtime.get_completion_controller()

    @property
    def max_reflections(self) -> int:
        return self._runtime.get_max_reflections()

    @property
    def temperature(self) -> float:
        return self._runtime.get_temperature()

    @property
    def _last_validation_hard_block_msg(self) -> Optional[str]:
        return self._runtime.get_last_validation_hard_block()

    @_last_validation_hard_block_msg.setter
    def _last_validation_hard_block_msg(self, value: Optional[str]) -> None:
        self._runtime.set_last_validation_hard_block(value)

    @property
    def _continuation_memory_query(self) -> Optional[str]:
        return self._runtime.get_continuation_memory_query()

    @_continuation_memory_query.setter
    def _continuation_memory_query(self, value: Optional[str]) -> None:
        self._runtime.set_continuation_memory_query(value)

    def _is_scoped_followup_answer_task(self, task: Optional[str] = None) -> bool:
        return self._runtime.is_scoped_followup_answer_task(task)

    def _sanitize_final_response(self, text: str) -> str:
        return self._runtime.sanitize_final_response(text)

    # -- public entry points ----------------------------------------------

    async def reflect_on_completion(self, *args, **kwargs) -> Tuple[bool, Optional[str]]:
        """Judge whether the current task response is complete."""
        return await self._reflect_on_completion(*args, **kwargs)

    async def reflect_on_active_skill_completion(
        self,
        *,
        skill_name: str,
        tracking_name: Optional[str] = None,
        validation_already_passed: bool = False,
    ) -> Tuple[bool, Optional[str]]:
        """Judge whether the active skill/stage may be marked complete."""
        if not self.skill_executor:
            return True, None
        try:
            if not self.skill_executor.has_completion_criteria():
                return True, None
        except Exception:
            return True, None

        budget = self._skill_completion_reflection_limit()
        key = tracking_name or skill_name
        used = self._skill_completion_reflection_counts.get(key, 0)
        try:
            task_text = getattr(self.context.state, "current_task", "") or ""
        except Exception:
            task_text = ""
        if not task_text:
            task_text = "Current skill workflow task"

        response = (
            f"The agent is attempting to deactivate skill '{skill_name}'"
            f"{f' (stage id: {tracking_name})' if tracking_name else ''}. "
            "Judge only whether this skill's current deliverables satisfy the "
            "loaded skill-specific completion criteria well enough to mark this "
            "skill/stage complete. Do not require future workflow stages to be "
            "finished."
        )
        completion_facts = self._runtime.completion_runtime_facts()
        decision = await self._completion_controller.evaluate_completion(
            task=(
                "Skill completion checkpoint for the current user task.\n\n"
                f"Current user task:\n{task_text}\n\n"
                f"Skill being deactivated: {skill_name}"
            ),
            response=response,
            step=max(getattr(self.context.state, "current_step", 0) or 0, 1),
            reflection_count=used,
            max_reflections=budget,
            tool_call_count=len(getattr(self.context, "action_history", []) or []),
            force_llm_judge=True,
            completion_scope="skill",
            validation_already_passed=validation_already_passed,
            **completion_facts,
        )
        is_complete = decision.is_complete
        next_action = decision.feedback
        self._skill_completion_reflection_counts[key] = 0 if is_complete else used + 1
        return is_complete, next_action

    # -- core decision -----------------------------------------------------

    async def _reflect_on_completion(
        self,
        task: str,
        response: str,
        step: int,
        reflection_count: int = 0,
        max_reflections: Optional[int] = None,
        tool_call_count: int = 0,
        force_llm_judge: bool = False,
        completion_scope: str = "task",
        validation_already_passed: bool = False,
        reflection_context: Optional[CompletionContext] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Decide completion via the dedicated :class:`SelfReflection` service.

        Returns ``(is_complete, next_action)``. ``next_action`` is ``[PLAN]``-
        tagged when it is derived from a deterministic validator block so the
        agent loop does not charge it against the LLM reflection budget.
        """
        if max_reflections is None:
            max_reflections = self.max_reflections

        # -- Fast path: trivial Q&A (one LLM turn, no tools, no skill) --
        if (
            not force_llm_judge
            and step <= 1
            and tool_call_count == 0
            and (response or "").strip()
            and not self._skill_ever_active()
        ):
            logger.debug("Self-reflection skipped (trivial Q&A).")
            return True, None

        # -- Fast path: scoped workspace follow-up answer --
        if (
            not force_llm_judge
            and self._is_scoped_followup_answer_task(task)
            and (response or "").strip()
        ):
            cleaned = self._sanitize_final_response(response).strip()
            if len(cleaned.split()) >= 8:
                logger.info("Scoped workspace follow-up answered; accepting.")
                return True, None

        # -- Gather deterministic environment feedback (HARD / SOFT) --
        env_feedback, validation_passed_clean = await asyncio.to_thread(
            self._gather_env_feedback,
            task=task,
            response=response,
            step=step,
            reflection_count=reflection_count,
            tool_call_count=tool_call_count,
            completion_scope=completion_scope,
            validation_already_passed=validation_already_passed,
        )

        # -- Fast path: skill validation already clean, response present --
        if (
            not force_llm_judge
            and self._skill_ever_active()
            and validation_passed_clean
            and (response or "").strip()
        ):
            # A clean skill validation is only trustworthy as a completion
            # signal when the agent actually did work on THIS request. A
            # workspace reused across turns can carry a fully-completed plan /
            # workflow state whose validator passes trivially; without this
            # guard the agent could accept a brand-new request after doing
            # nothing (or only planning / workspace bookkeeping) this run and
            # then confabulate a change summary. Require at least one
            # substantive action this run; otherwise fall through to the LLM
            # judge (the final guard) instead of rubber-stamping completion.
            if self._substantive_actions_this_run() > 0:
                logger.info("Skill validation passed; accepting without an extra judge round.")
                return True, None
            logger.info(
                "Skill validation clean but no substantive action was taken "
                "this run (only planning/workspace bookkeeping); deferring the "
                "completion decision to the LLM judge instead of short-circuiting."
            )

        # -- Build the bounded input and delegate the decision --
        inp = self._build_input(
            task=task,
            response=response,
            reflection_count=reflection_count,
            max_reflections=max_reflections,
            completion_scope=completion_scope,
            env_feedback=env_feedback,
            reflection_context=reflection_context,
        )
        verdict = await self._reflection.judge(inp)
        self._continuation_memory_query = verdict.memory_query
        if completion_scope == "skill":
            return verdict.is_complete, verdict.review or verdict.next_action
        return verdict.is_complete, verdict.next_action

    # -- input gathering ---------------------------------------------------

    def _gather_env_feedback(
        self,
        *,
        task: str,
        response: str,
        step: int,
        reflection_count: int,
        tool_call_count: int,
        completion_scope: str,
        validation_already_passed: bool,
    ) -> Tuple[EnvFeedback, bool]:
        """Return ``(env_feedback, validation_passed_clean)``.

        ``validation_passed_clean`` is True when a skill workflow is active and
        its deterministic validator produced no blocking message. Also keeps the
        agent's ``_last_validation_hard_block_msg`` (read by the loop detector)
        in sync.
        """
        if completion_scope == "skill" and validation_already_passed:
            return EnvFeedback(), True

        skill_ever_active = self._skill_ever_active()
        validation_msg: Optional[str] = None
        try:
            signals = self._completion_controller.collect_policy_signals(
                task=task,
                response=response,
                step=step,
                reflection_count=reflection_count,
                tool_call_count=tool_call_count,
                state={
                    "check": "completion_reflection",
                    "completion_scope": completion_scope,
                },
            )
            hard_messages: list[str] = []
            soft_messages: list[str] = []
            for signal in signals:
                code = str(getattr(signal, "code", "") or "")
                source = str(getattr(signal, "source", "") or "")
                message = str(getattr(signal, "message", "") or "")
                legacy = {}
                to_legacy = getattr(signal, "to_legacy_dict", None)
                if callable(to_legacy):
                    try:
                        legacy = to_legacy() or {}
                    except Exception:
                        legacy = {}
                code = code or str(legacy.get("check") or "")
                message = message or str(legacy.get("message") or "")
                if (
                    source == "skill_validation"
                    or code == "skill_validation"
                    or code.startswith("skill_validation:")
                ):
                    if (
                        bool(getattr(signal, "blocks_completion", False))
                        or "HARD BLOCK:" in message
                    ):
                        hard_messages.append(message)
                    else:
                        soft_messages.append(message)
            if hard_messages or soft_messages:
                validation_msg = "\n".join([*hard_messages, *soft_messages])
        except Exception:
            logger.debug("collect_policy_signals failed during reflection", exc_info=True)

        if validation_msg and validation_msg.strip():
            feedback = EnvFeedback(
                hard_blocks=tuple(hard_messages),
                soft_blocks=tuple(soft_messages),
            )
            if feedback.has_hard_block:
                self._last_validation_hard_block_msg = validation_msg
            return feedback, False

        # No blocking message. If a skill workflow ran, validation is clean.
        if skill_ever_active:
            self._last_validation_hard_block_msg = None
            return EnvFeedback(), True
        return EnvFeedback(), False

    def _build_input(
        self,
        *,
        task: str,
        response: str,
        reflection_count: int,
        max_reflections: int,
        completion_scope: str,
        env_feedback: EnvFeedback,
        reflection_context: Optional[CompletionContext],
    ) -> ReflectionInput:
        execution_summary = (
            reflection_context.execution_summary
            if reflection_context and reflection_context.execution_summary
            else self._runtime.build_execution_summary()
        )

        plan_summary = ""
        if reflection_context and reflection_context.plan_state:
            plan_summary = reflection_context.plan_state
        elif self._current_plan:
            try:
                plan_summary = self._current_plan.render()
            except Exception:
                plan_summary = ""

        skill_state = ""
        skill_criteria = ""
        completion_evidence = ()
        skill_document = ""
        stage_name = ""
        workspace: Optional[str] = None
        if reflection_context and reflection_context.skill_state:
            skill_state = reflection_context.skill_state
        elif self.skill_executor:
            try:
                skill_state = self.skill_executor.render_reflection_pipeline_state(
                    scope=completion_scope
                )
            except Exception:
                skill_state = ""
        if self.skill_executor:
            try:
                skill_criteria = self.skill_executor.get_completion_criteria() or ""
                active_skill = self.skill_executor.get_active_skill()
                stage_name = active_skill.name if active_skill else ""
            except Exception:
                skill_criteria = ""
            try:
                active_skill = self.skill_executor.get_active_skill()
                if active_skill:
                    completion_evidence = tuple(
                        active_skill.metadata.completion_evidence or ()
                    )
                    skill_document = str((Path(active_skill.path) / "SKILL.md").resolve())
            except Exception:
                logger.debug("Could not collect active skill completion evidence paths")
            try:
                workspace = self.skill_executor.get_active_workspace_path()
            except Exception:
                workspace = None

        recent_turns = self._collect_recent_turns(reflection_context)
        actions = list(
            reflection_context.action_trajectory[-12:]
            if reflection_context and reflection_context.action_trajectory
            else []
        )
        steering_notes = self._extract_steering_notes(reflection_context)
        is_followup = bool(reflection_context.is_followup) if reflection_context else False
        time_snapshot = (
            reflection_context.time_snapshot
            if reflection_context is not None
            else None
        )

        budget_summary = ""
        try:
            budget_summary = str(self._runtime.get_budget_summary() or "")
        except Exception:
            budget_summary = ""

        return ReflectionInput(
            task=task,
            final_response=response,
            recent_turns=tuple(recent_turns),
            actions=tuple(actions),
            env_feedback=env_feedback,
            execution_summary=execution_summary,
            plan_summary=plan_summary,
            skill_state=skill_state,
            skill_criteria=skill_criteria,
            completion_evidence=completion_evidence,
            skill_document=skill_document,
            stage_name=stage_name,
            workspace=workspace,
            scope=completion_scope,
            reflection_attempt=reflection_count + 1,
            max_reflections=max_reflections,
            steering_notes=tuple(steering_notes),
            is_followup=is_followup,
            time_snapshot=time_snapshot,
            budget_summary=budget_summary,
        )

    def _collect_recent_turns(
        self, reflection_context: Optional[CompletionContext]
    ) -> List[Dict[str, str]]:
        """Return up to 12 clean user/assistant turns for the judge.

        Prefers the uncompacted ``interaction_history`` (genuine user turns +
        final assistant replies — no tool messages, no injected hints), falling
        back to the reflection context snapshot, then the working copy.
        """
        history: list = []
        interaction = getattr(getattr(self, "context", None), "interaction_history", None)
        if interaction:
            history = interaction[-12:]
        elif reflection_context and reflection_context.conversation_history:
            history = list(reflection_context.conversation_history[-12:])
        else:
            try:
                history = self.context.conversation_history[-12:]
            except Exception:
                history = []

        turns: List[Dict[str, str]] = []
        for msg in history:
            if isinstance(msg, dict):
                role = str(msg.get("role", ""))
                content = msg.get("content", "")
            else:
                role = getattr(
                    getattr(msg, "role", ""), "value", getattr(msg, "role", "")
                )
                content = getattr(msg, "content", "")
            if role not in (MessageRole.USER.value, MessageRole.ASSISTANT.value):
                continue
            if isinstance(content, str):
                if role == MessageRole.USER.value and is_framework_context(msg):
                    continue
                text = content
            else:
                text = str(content)
            text = re.sub(r"\s+", " ", text).strip()
            if not text:
                continue
            turns.append({"role": role, "content": text})
        return turns

    # -- skill helpers -----------------------------------------------------

    def _skill_ever_active(self) -> bool:
        if not self.skill_executor:
            return False
        try:
            return bool(
                self.skill_executor.get_active_skill() is not None
                or self.skill_executor.has_history()
            )
        except Exception:
            return False

    #: Tool calls that only manage planning / workspace / skill-workflow
    #: bookkeeping. They keep a run organised but do not, by themselves,
    #: constitute progress on the user's request, so they are excluded when
    #: deciding whether any real work happened this run. Names must match the
    #: canonical tool names (see plan_tool, workspace tools and
    #: SKILL_TOOL_NAMES in skill_tools).
    _NON_SUBSTANTIVE_TOOLS = frozenset({
        # planning / workspace bookkeeping
        "plan_task",
        "set_current_workspace",
        "list_workspaces",
        # skill / workflow-stage management (no user-facing deliverable on their own)
        "activate_skill",
        "deactivate_skill",
        "list_skills",
        "skip_stages",
        "unskip_stages",
        "mark_stages_completed",
        "update_workflow_steps",
    })

    def _substantive_actions_this_run(self) -> int:
        """Count tool calls made in the CURRENT run that represent real work.

        ``mark_task_start`` records ``_task_action_start_index`` at the start of
        every run, so ``action_history[start:]`` is exactly this run's activity.
        Planning / workspace / skill-management calls are bookkeeping and are
        excluded. Returns 0 when the run did nothing but bookkeeping — the
        signal used to stop a stale "completed" skill state from short-circuiting
        a fresh request.
        """
        ctx = self.context
        history = list(getattr(ctx, "action_history", None) or [])
        if not history:
            return 0
        start = getattr(ctx, "_task_action_start_index", 0) or 0
        if start < 0 or start > len(history):
            start = 0
        count = 0
        for call in history[start:]:
            name = getattr(call, "tool_name", None)
            if name is None and isinstance(call, dict):
                name = call.get("tool_name")
            if name and name not in self._NON_SUBSTANTIVE_TOOLS:
                count += 1
        return count

    def _skill_completion_reflection_limit(self) -> int:
        """Resolve the per-skill reflection budget for the active skill."""
        meta = None
        if self.skill_executor:
            active = self.skill_executor.get_active_skill()
            if active and active.metadata.max_reflections:
                meta = active.metadata
            if meta is None:
                meta = self.skill_executor.get_master_skill_metadata()
        if meta and meta.max_reflections:
            return max(int(meta.max_reflections), 0)
        return max(int(self.max_reflections), 0)

    # -- steering extraction (also exposed for tests) ----------------------

    @staticmethod
    def _extract_steering_notes(
        reflection_context: Optional[CompletionContext],
    ) -> List[str]:
        """Extract runtime human-input note texts from the reflection context."""
        if not reflection_context or not reflection_context.conversation_history:
            return []
        updates: List[str] = []
        for msg in reflection_context.conversation_history:
            if not isinstance(msg, dict):
                continue
            if str(msg.get("role", "")) != "user":
                continue
            content = msg.get("content", "")
            if not isinstance(content, str):
                content = str(content)
            if not (
                content.startswith("Live user steering update:")
                or content.startswith("Runtime human input during active task:")
            ):
                continue
            matches = re.findall(
                r"(?ms)^(?:Steer|Input)\s+\d+\s+\([^)]+\):\s*(.*?)(?=^(?:Steer|Input)\s+\d+\s+\([^)]+\):|\Z)",
                content,
            )
            candidates = matches or [content]
            for candidate in candidates:
                text = re.sub(r"\s+", " ", candidate).strip()
                if text and text not in updates:
                    updates.append(text[:1000])
        return updates

    @staticmethod
    def _format_live_steering_context(
        reflection_context: Optional[CompletionContext],
    ) -> str:
        """Render runtime human inputs as a markdown section (judge context)."""
        updates = CompletionReflectionAgent._extract_steering_notes(reflection_context)
        if not updates:
            return ""
        lines = [
            "\n\n## Runtime Human Inputs",
            "These are user messages received during execution. They may steer "
            "the primary task, ask for side work, or be conversational. Treat "
            "them as task requirements only when they clearly modify the "
            "primary objective. Do not reject a primary-task result merely "
            "because an unrelated side request was acknowledged or handled "
            "separately.",
        ]
        lines.extend(f"- {update}" for update in updates)
        return "\n".join(lines)
