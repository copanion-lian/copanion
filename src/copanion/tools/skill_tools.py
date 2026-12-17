"""Skill tools for LLM-driven skill activation.

Following Anthropic's approach, the LLM reads skill descriptions and
decides which skill to activate based on semantic understanding.
These tools allow the LLM to interact with the skills system.
"""

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from loguru import logger

from .base import BaseTool, create_json_schema


_NEXT_STAGE_OVERRIDE_RE = re.compile(
    r"(?m)^\[NEXT_STAGE_OVERRIDE:([a-z0-9-]+)\]\s*$"
)


def _extract_next_stage_override(text: str) -> tuple[Optional[str], str]:
    """Extract an orchestrator route override and remove its internal marker."""
    match = _NEXT_STAGE_OVERRIDE_RE.search(text or "")
    if not match:
        return None, text
    stage = match.group(1)
    cleaned = _NEXT_STAGE_OVERRIDE_RE.sub("", text).strip()
    return stage, cleaned


def _is_blocking_validation(executor: Any, message: str) -> bool:
    classifier = getattr(executor, "is_blocking_validation_message", None)
    if callable(classifier):
        try:
            return bool(classifier(message))
        except Exception:
            logger.exception("Validator classifier failed; using fail-closed marker")
    return "HARD BLOCK:" in message


class ActivateSkillTool(BaseTool):
    """Tool for activating a skill by name.

    The LLM uses this tool when it determines a skill matches the user's request.
    Once activated, the skill's instructions guide the LLM's behavior.
    """

    # mutates agent state (active skill, stage tracking); serialize.
    # Successful results carry authoritative instructions in chronological history.
    preserve_full_result = True

    def __init__(
        self,
        executor,
        reset_plan=None,
        on_master_skill_activated=None,
        on_completion_reflection: Optional["SkillCompletionReflection"] = None,
    ):
        """Initialize with a SkillExecutor instance.

        Args:
            executor: SkillExecutor instance for skill management
            reset_plan: Optional callback to clear the current plan when a
                        multi-stage skill is activated. Signature: () -> None.
            on_master_skill_activated: Optional callback invoked when a master
                        skill (not a stage sub-skill) is activated.
                        Signature: (skill_name: str) -> None.
            on_completion_reflection: Optional async callback owned by the
                        main agent. Invoked for soft validator feedback during
                        forward transitions. Deterministic hard gates remain
                        fail-closed.
        """
        self._executor = executor
        self._reset_plan = reset_plan
        self._on_master_skill_activated = on_master_skill_activated
        self._on_completion_reflection = on_completion_reflection

    @property
    def name(self) -> str:
        return "activate_skill"

    @property
    def description(self) -> str:
        available = sorted(self._executor.registry.list_skills()) if self._executor else []
        skill_list = ", ".join(available) if available else "(none loaded)"
        return (
            f"Activate a workflow skill. Valid skill names: {skill_list}. "
            "After a workflow requests a handoff, generate it following the skill's guidance and activate the next stage; "
            "use null to finish. "
            "Browser tools (navigate, click, screenshot, etc.) are regular tools — call them directly, NOT via this tool."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        available = sorted(self._executor.registry.list_skills()) if self._executor else []
        skill_name_schema: Dict[str, Any] = {"type": ["string", "null"]}
        if available:
            skill_name_schema["enum"] = [*available, None]
            skill_name_schema["description"] = "Exact skill name, or null to finish after completion checks permit transition."
        else:
            skill_name_schema["description"] = "Exact skill name (none currently loaded), or null to finish a transition-ready workflow."
        return create_json_schema(
            properties={
                "skill_name": skill_name_schema,
            },
            required=["skill_name"],
            description="Activate a skill by name",
        )

    def _workflow_retry_limits(self) -> tuple[int, int, int]:
        """Return explicit orchestrator retry budgets with strict defaults."""
        defaults = (2, 2, 5)
        try:
            orchestrator_name = self._executor._workflow_state.get("orchestrator")
            orchestrator = (
                self._executor.registry.get(orchestrator_name)
                if orchestrator_name else None
            )
            if orchestrator is None:
                return defaults
            metadata = orchestrator.metadata
            values = (
                getattr(metadata, "max_stage_revisits", None),
                getattr(metadata, "max_backward_jumps_per_stage", None),
                getattr(metadata, "max_backward_jumps", None),
            )
            resolved = tuple(
                default if value is None else max(0, int(value))
                for value, default in zip(values, defaults)
            )
            return resolved  # type: ignore[return-value]
        except (TypeError, ValueError, AttributeError):
            return defaults

    async def execute(self, skill_name: Optional[str]) -> str:
        """Activate a skill.

        Args:
            skill_name: Name of the skill to activate

        Returns:
            Skill instructions or error message
        """
        # Validate completion of current skill before allowing transition.
        # Validator severity is evidence for the completion judge. When the
        # judge callback is available, activate_skill and deactivate_skill use
        # the same final-decision path instead of treating validator wording as
        # a separate authority layer.
        current = self._executor.get_active_skill()
        workspace_getter = getattr(self._executor, "get_active_workspace_path", None)
        workspace_value = workspace_getter() if callable(workspace_getter) else None
        ready = getattr(self._executor, "_transition_ready", None)
        transition_ready = (
            current is not None
            and isinstance(ready, dict)
            and workspace_value is not None
            and ready.get("workspace") == str(Path(workspace_value).resolve())
            and ready.get("skill_name") == current.name
        )
        if transition_ready and "decision" in ready:
            if skill_name != ready["next_stage"] and not ready.get("target_mismatch_warned"):
                ready["target_mismatch_warned"] = True
                return (
                    f"Activation target {skill_name!r} differs from the submitted handoff "
                    f"next_stage {ready['next_stage']!r}. Check the target and call "
                    "activate_skill again. A second submission may use a different target, "
                    "subject to the existing routing, plan, and activation checks."
                )
            route_error = DeactivateSkillTool(self._executor)._validate_handoff_route(
                current, Path(workspace_value), ready["decision"], skill_name, ready["reason"]
            )
            if route_error:
                self._executor._transition_ready = None
                return route_error + " Resubmit the handoff with deactivate_skill."
        if skill_name is None:
            if not transition_ready:
                return "Cannot finish: call deactivate_skill() for the current stage and wait for permission to transition."
            self._executor.finish_ready_transition()
            return "The current stage has ended. Complete the research workflow with your final summary."
        if not isinstance(skill_name, str) or not skill_name.strip():
            return "skill_name must be an exact skill name, or null to finish."
        can_overlay = getattr(self._executor, "can_overlay_atomic_helper", None)
        helper_overlay = bool(
            callable(can_overlay) and can_overlay(skill_name) is True
        )
        has_active_helper = getattr(self._executor, "has_active_helper", None)
        if (
            current is not None
            and callable(has_active_helper)
            and has_active_helper() is True
            and not helper_overlay
        ):
            return (
                f"Cannot activate '{skill_name}' while temporary helper "
                f"'{current.name}' is active. Deactivate the helper first to "
                "restore its suspended parent skill."
            )
        stage_id_fn = getattr(self._executor, "_tracking_name_for_input", None)
        requested_stage_id = (
            stage_id_fn(skill_name) if callable(stage_id_fn) else skill_name
        )
        if not isinstance(requested_stage_id, str):
            requested_stage_id = skill_name

        current_stage_id = (
            self._executor.workflow_stage_id(current)
            if current is not None
            else None
        )

        if (
            current is not None
            and not helper_overlay
            and requested_stage_id == current_stage_id
            and not transition_ready
        ):
            return (
                f"Skill '{current.name}' is already active. Continue the "
                "current stage; do not reactivate it."
            )

        # Stage checks must finish before activation can replace the old stage.
        # Helpers still suspend and restore their parent without completing it.
        current_is_workflow_stage = False
        if current is not None:
            try:
                current_is_workflow_stage = bool(
                    self._executor.is_legacy_stage_alias(current)
                    or self._executor.is_workflow_step_skill(current.name)
                    or (getattr(current.metadata, "handoff_protocol", False) is True
                        and getattr(current.metadata, "kind", None) != "orchestrator")
                )
            except Exception:
                current_is_workflow_stage = False
        orchestrator_name = self._executor._workflow_state.get("orchestrator")
        requires_explicit_stage_exit = (
            orchestrator_name == "auto-research"
            or (current_is_workflow_stage and DeactivateSkillTool(self._executor)._uses_handoff_protocol(current))
        )
        if (
            requires_explicit_stage_exit
            and current_is_workflow_stage
            and not helper_overlay
            and not transition_ready
        ):
            return (
                f"Cannot activate '{skill_name}' while workflow stage "
                f"'{current.name}' is still active. Stage transitions require "
                "an approved handoff before switching. Call deactivate_skill(decision, next_stage, reason) by itself. "
                "When it permits transition, generate the handoff following the skill's guidance and "
                "call activate_skill with your chosen target in a later turn."
            )

        requested_skill = self._executor.registry.get(skill_name)
        revisiting_ready_target = False
        if transition_ready and not helper_overlay:
            if requested_skill is None:
                return (
                    f"Skill '{skill_name}' not found. Submit the corrected target through deactivate_skill before retrying activation. "
                    "The current skill remains active; completion checks need not be repeated."
                )
            planned = DeactivateSkillTool(self._executor)._planned_stage_names(Path(workspace_value))
            if planned is None:
                return "Cannot activate: workflow_plan.json is missing or invalid. Repair the plan and retry activate_skill."
            planned = [self._executor.workflow_stage_id(name) for name in planned]
            if requested_stage_id not in planned:
                return (
                    f"Cannot activate '{skill_name}': it is not selected in workflow_plan.json. "
                    "Reconsider the next step and resubmit decision, next_stage, and reason through "
                    "deactivate_skill. The current skill remains active; "
                    "completion checks need not be repeated."
                )
            counts = getattr(self._executor, "_stage_revisit_counts", {})
            limit, _, _ = self._workflow_retry_limits()
            revisiting_ready_target = (
                requested_stage_id in counts
                or requested_stage_id in self._executor._activated_stages
            )
            if revisiting_ready_target and counts.get(requested_stage_id, 0) >= limit:
                return (
                    f"Cannot activate '{skill_name}': the system's maximum optimization "
                    f"iterations for this stage ({limit}) have been reached. Consider "
                    "consolidating current results, lessons learned, and unresolved limitations. "
                    "Submit a revised handoff through deactivate_skill before retrying activation. "
                    "The current skill remains active; "
                    "completion checks need not be repeated."
                )
        guard = getattr(self._executor, "run_step_transition_guard", None)
        guard_prechecked = False
        pre_activation_advisory = ""
        if requested_skill is not None and callable(guard):
            guard_message = await asyncio.to_thread(
                guard,
                requested_skill,
                stage_name=requested_stage_id,
            )
            if guard_message:
                return (
                    f"Cannot activate '{skill_name}' because the workflow's "
                    "pre-activation guard blocked new work before state mutation:\n\n"
                    f"{guard_message}"
                )
            consume_advisory = getattr(
                self._executor,
                "consume_pre_activation_advisory",
                None,
            )
            if callable(consume_advisory):
                pre_activation_advisory = consume_advisory()
            guard_prechecked = True

        # ── Re-activation guard (applies even with no active skill) ──
        # After deactivating a skill, the agent might try to re-activate
        # an already-completed workflow step. Block
        # revisiting stages beyond the workflow's bounded retry budget.
        requested_order = self._executor.workflow_stage_order(requested_stage_id)
        if requested_order is not None and not transition_ready:
            activated = self._executor._activated_stages
            current_name = current_stage_id

            if requested_stage_id in activated and requested_stage_id != current_name:
                counts = self._executor._stage_revisit_counts
                counts[requested_stage_id] = (
                    counts.get(requested_stage_id, 0) + 1
                )
                revisit_n = counts[requested_stage_id]
                revisit_limit, _, _ = self._workflow_retry_limits()
                if revisit_n > revisit_limit:
                    return (
                        f"Stage '{skill_name}' has already been visited and "
                        f"completed {revisit_n} times. You are oscillating. "
                        f"STOP re-visiting completed stages. Move FORWARD "
                        f"to the next unvisited stage instead. Use your "
                        f"current results and proceed with deactivate_skill "
                        f"to advance the pipeline."
                    )

        if current is not None and not helper_overlay and not transition_ready:
            current_name = current.name
            current_stage_id = self._executor.workflow_stage_id(current)
            target_stage_id = self._executor._tracking_name_for_input(skill_name)
            current_is_legacy_alias = self._executor.is_legacy_stage_alias(current)
            current_is_workflow_step = False
            try:
                current_is_workflow_step = (
                    self._executor.is_workflow_step_skill(current_name) is True
                )
            except Exception:
                current_is_workflow_step = False

            # Validate workflow-step transitions. Legacy aliases retain the
            # backward-transition escape hatch; canonical ordinary step skills
            # validate whenever the agent tries to leave the step.
            if current_is_legacy_alias or current_is_workflow_step:

                # Allow backward transitions (going to an earlier workflow step)
                # even when the current stage has a HARD BLOCK. This enables
                # the agent to retreat and fix fundamental design issues
                # (e.g., go back to experiment design when experiment run is
                # HARD BLOCKED).
                current_order = self._executor.workflow_stage_order(current_stage_id)
                target_order = self._executor.workflow_stage_order(target_stage_id)
                is_backward = (
                    current_order is not None
                    and target_order is not None
                    and target_order < current_order
                )

                if not is_backward:
                    validation_msg = await asyncio.to_thread(
                        self._executor.validate_completion
                    )
                    if validation_msg:
                        is_hard_block = _is_blocking_validation(
                            self._executor, validation_msg
                        )
                        if self._on_completion_reflection:
                            try:
                                reflected_complete, next_action = await self._on_completion_reflection(
                                    skill_name=current_name,
                                    tracking_name=current_stage_id,
                                    validation_already_passed=False,
                                )
                            except Exception:
                                logger.exception(
                                    "Skill completion reflection failed during "
                                    "forward activation; keeping validator guidance"
                                )
                                reflected_complete, next_action = False, None
                            if reflected_complete:
                                logger.warning(
                                    "Skill completion judge accepted transition "
                                    f"from '{current_name}' to '{skill_name}' "
                                    "despite validator message: "
                                    f"{validation_msg[:300]}"
                                )
                                if hasattr(self, '_forward_activate_fail_count'):
                                    self._forward_activate_fail_count = 0
                                try:
                                    self._executor.clear_completion_contract_block(
                                        reason="skill completion judge accepted"
                                    )
                                except Exception:
                                    pass
                            else:
                                msg = (next_action or "").strip() or validation_msg
                                return (
                                    "⚠️ Skill-specific completion reflection rejected "
                                    f"transition from '{current_name}' to '{skill_name}' "
                                    "after reviewing the validator output.\n\n"
                                    f"Next action: {msg}\n\n"
                                    "Do the requested work, then retry the transition."
                                )
                        else:
                            reflected_complete = False

                        if not reflected_complete:
                            # Track repeated forward-activation failures to detect
                            # activate/deactivate loops and escalate messaging.
                            if not hasattr(self, '_forward_activate_fail_count'):
                                self._forward_activate_fail_count = 0
                            self._forward_activate_fail_count += 1
                            fail_count = self._forward_activate_fail_count

                            if fail_count >= 3:
                                return (
                                    f"⛔ STUCK LOOP DETECTED (attempt {fail_count}): You keep trying to move "
                                    f"from '{current_name}' to '{skill_name}' but validation keeps failing. "
                                    f"STOP calling activate_skill and deactivate_skill. You are wasting steps.\n\n"
                                    f"VALIDATION ERROR: {validation_msg}\n\n"
                                    f"ACTION REQUIRED: Use concrete tools (academic_search, web_search, "
                                    f"write_file, execute_command) to fix the issue described above. "
                                    f"Do NOT call activate_skill or deactivate_skill until you have made "
                                    f"real progress on the validation requirement."
                                )
                            return (
                                f"Cannot transition from '{current_name}' to '{skill_name}' — "
                                f"completion validation failed for '{current_name}': {validation_msg}\n\n"
                                f"You MUST do the work described above FIRST (e.g., write_file, "
                                f"academic_search, execute_command). Do NOT call activate_skill or "
                                f"deactivate_skill again until you have actually fixed the issue. "
                                f"Then call deactivate_skill to proceed.\n\n"
                                f"TIP: If the current approach is fundamentally flawed, you CAN go "
                                f"back to an earlier stage (e.g., activate_skill('research-experiment-design')) "
                                f"to redesign your approach."
                            )
                    else:
                        # Validation passed — reset the counter
                        if hasattr(self, '_forward_activate_fail_count'):
                            self._forward_activate_fail_count = 0
                else:
                    # Reject backward transitions into stages that were
                    # explicitly skipped via ``skip_stages``. Without
                    # this gate, a HARD BLOCK on a later stage causes
                    # the agent to walk every previously-skipped stage
                    # with vacuous on_complete passes. The check runs
                    # *before* counter increments so a rejection
                    # doesn't poison the loop-detection counters.
                    if target_stage_id in self._executor._skipped_stages:
                        skip_reason = (
                            self._executor.get_skip_reason(target_stage_id) or "n/a"
                        )
                        return (
                            f"Cannot transition backward into '{skill_name}' — "
                            f"that stage was explicitly skipped via skip_stages() "
                            f"(reason: {skip_reason}).\n\n"
                            f"⚠️ A HARD BLOCK on '{current_name}' means a "
                            f"missing artifact in the *current* stage, not in "
                            f"a previously-skipped stage. Re-read the block "
                            f"message — it names the file/path you must "
                            f"create or fix. Use write_file / execute_command / "
                            f"academic_search to address it directly.\n\n"
                            f"If you have determined the skipped stage is "
                            f"genuinely required after all, call "
                            f"unskip_stages(['{skill_name}'], reason='…') "
                            f"first, then retry activate_skill."
                        )

                    # Track repeated backward jumps to detect bouncing loops.
                    # We track BOTH per-target and total backward jumps.
                    # Per-target: strict for ordinary workflows, wider for an
                    # orchestrator whose transition hook owns explicit caps.
                    # Total: blocks excessive backward movement overall (the
                    #   agent shouldn't spend more than a bounded fraction of
                    #   its steps moving backward, while hook-managed research
                    #   loops retain their declared refine/review budgets).
                    jump_distance = (current_order or 0) - (target_order or 0)

                    if not hasattr(self, '_backward_jump_counts'):
                        self._backward_jump_counts: dict = {}
                    if not hasattr(self, '_total_backward_jumps'):
                        self._total_backward_jumps = 0

                    target_key = target_stage_id
                    self._backward_jump_counts[target_key] = (
                        self._backward_jump_counts.get(target_key, 0) + 1
                    )
                    repeat_count = self._backward_jump_counts[target_key]
                    self._total_backward_jumps += 1

                    _, backward_repeat_limit, total_backward_limit = (
                        self._workflow_retry_limits()
                    )

                    if repeat_count > backward_repeat_limit:
                        return (
                            f"You have already jumped back to '{skill_name}' "
                            f"{repeat_count} times — this is a loop. STOP "
                            f"going backward. Instead, fix the issue in "
                            f"'{current_name}' using concrete tool calls "
                            f"(write_file, execute_command, academic_search), "
                            f"then call deactivate_skill to proceed forward."
                        )
                    if self._total_backward_jumps > total_backward_limit:
                        return (
                            f"You have made {self._total_backward_jumps} total "
                            f"backward jumps across all stages — this is excessive "
                            f"and wastes steps. STOP going backward. Work with "
                            f"what you have in '{current_name}' and move FORWARD. "
                            f"Use write_file/execute_command to make the best "
                            f"of your current results, then deactivate_skill "
                            f"to proceed to the next stage."
                        )
                    logger.info(
                        f"Allowing backward transition from '{current_name}' to "
                        f"'{skill_name}' ({jump_distance} stage(s) back, "
                        f"attempt {repeat_count}, total backward: {self._total_backward_jumps})"
                    )

        # ── Stage ordering enforcement ──
        # Prevent the agent from skipping critical stages — even when
        # no skill is currently active (e.g. after bypass-deactivation).
        target_order_for_gate = self._executor.workflow_stage_order(requested_stage_id)
        if not transition_ready and target_order_for_gate is not None and self._executor._workflow_state.get("orchestrator"):
            try:
                in_scope = self._executor.is_stage_in_current_scope(requested_stage_id)
                if not in_scope:
                    next_step_fn = getattr(self._executor, "next_workflow_step", None)
                    next_step = next_step_fn() if callable(next_step_fn) else None
                    next_skill = next_step.get("skill") if next_step else None
                    next_msg = (
                        f" The next required workflow step is "
                        f"activate_skill('{next_skill}')."
                        if next_skill else
                        " No further in-scope workflow step is currently pending."
                    )
                    return (
                        f"Cannot activate '{skill_name}' — it is outside the "
                        f"current task scope for orchestrator "
                        f"'{self._executor._workflow_state.get('orchestrator')}'."
                        f"{next_msg} If this step is genuinely required, first "
                        "call update_workflow_steps with a reason to adapt the "
                        "workflow instead of jumping into an out-of-scope step."
                    )
            except Exception as e:
                logger.debug(f"Workflow scope check failed: {e}")

        should_enforce_stage_order = target_order_for_gate is not None and not transition_ready
        if (
            should_enforce_stage_order
            and self._executor._workflow_state.get("orchestrator")
        ):
            try:
                critical_resolver = getattr(self._executor, "_resolve_critical_stage_ids", None)
                should_enforce_stage_order = (
                    callable(critical_resolver)
                    and await asyncio.to_thread(critical_resolver) is not None
                )
            except Exception:
                should_enforce_stage_order = False

        if should_enforce_stage_order:
            try:
                critical_unvisited = await asyncio.to_thread(
                    self._executor.get_critical_unvisited_stages
                )
                # Find the earliest critical unvisited stage
                earliest_order = None
                earliest_name = None
                for cuv in critical_unvisited:
                    cuv_order = self._executor.workflow_stage_order(cuv)
                    if cuv_order is not None and (
                        earliest_order is None or cuv_order < earliest_order
                    ):
                        earliest_order = cuv_order
                        earliest_name = cuv
                # If the agent tries to skip ahead past the earliest
                # critical unvisited stage, redirect to that stage.
                if earliest_order is not None and target_order_for_gate > earliest_order:
                    active = self._executor.get_active_skill()
                    active_name = getattr(active, "name", "") if active else ""
                    active_stage_id = (
                        self._executor.workflow_stage_id(active_name)
                        if active_name
                        else ""
                    )
                    active_is_earliest = (
                        active_stage_id
                        == self._executor.workflow_stage_id(earliest_name)
                    )
                    if active_is_earliest and requires_explicit_stage_exit:
                        logger.warning(
                            f"Stage ordering: blocking '{skill_name}' because "
                            f"auto-research stage '{earliest_name}' is still active"
                        )
                        return (
                            f"Cannot activate '{skill_name}' — stage transition "
                            f"requested in the wrong order. The current skill "
                            f"'{active_name}' is still active and has not been "
                            "completed. First call deactivate_skill() and wait "
                            "for it to succeed; deactivation runs the current "
                            "stage's completion validation. If deactivation is "
                            "blocked, fix the reported issues and retry it. Only "
                            f"after deactivation succeeds, call "
                            f"activate_skill('{skill_name}') in a later tool "
                            "call. Do not put deactivation and activation in the "
                            "same parallel tool batch, reactivate the current "
                            "skill, or edit workflow state files to simulate a "
                            "transition."
                        )
                    # Other orchestrators retain the legacy direct-transition
                    # path: activating the next stage validates and completes
                    # the currently active earliest stage. A genuinely skipped
                    # earlier stage is still blocked below.
                    if not active_is_earliest:
                        logger.warning(
                            f"Stage ordering: blocking '{skill_name}' "
                            f"because critical stage '{earliest_name}' "
                            f"has not been visited yet"
                        )
                        return (
                            f"Cannot activate '{skill_name}' — critical stage "
                            f"'{earliest_name}' has not been completed yet. "
                            f"You MUST follow the stage order. Call "
                            f"activate_skill('{earliest_name}') to proceed to the "
                            f"next required stage."
                        )
            except Exception as e:
                logger.debug(f"Stage ordering check failed: {e}")

        if guard_prechecked:
            self._executor._prechecked_activation_guard = requested_stage_id
        # Skill activation may install dependencies or run a setup script.
        # Those operations are synchronous and can take minutes, so keep them
        # off the API/agent event loop.
        result = await asyncio.to_thread(
            self._executor.activate_skill, skill_name
        )
        if result is None:
            # Distinguish "skipped" from "not found" — both return None
            # from the executor, but the recovery path is different.
            if requested_stage_id in self._executor._skipped_stages:
                skip_reason = (
                    self._executor.get_skip_reason(requested_stage_id) or "n/a"
                )
                return (
                    f"Cannot activate '{skill_name}' — that stage was "
                    f"previously skipped (reason: {skip_reason}).\n"
                    f"Two recovery paths:\n"
                    f"  1. **If the stage was already done in a prior run** "
                    f"(workspace contains its outputs), call "
                    f"`mark_stages_completed(['{skill_name}'], evidence='...')` "
                    f"— that will unskip and mark it done in one step.\n"
                    f"  2. **If you genuinely need to (re-)execute this stage now**, "
                    f"call `unskip_stages(['{skill_name}'], reason='…')` first, "
                    f"then retry `activate_skill`.\n"
                    f"Otherwise, fix the missing artifact in the *current* "
                    f"stage instead of going back."
                )
            available = self._executor.registry.list_skills()
            return (
                f"Skill '{skill_name}' not found. Available skills: {', '.join(available)}\n"
                f"NOTE: Browser tools (navigate, click, screenshot, fill, get_text, "
                f"get_page_markdown, fetch_pdf) are BUILT-IN tools — call them directly, "
                f"do not try to activate them as skills."
            )

        # Every activation/transition guard above has passed, and the executor
        # has successfully switched state. Failed activations never render or
        # expose the target instructions.
        from copanion.skills.instructions import activated_instruction_block

        instructions = activated_instruction_block(self._executor, result)

        if transition_ready and not helper_overlay and revisiting_ready_target:
            counts = getattr(self._executor, "_stage_revisit_counts", {})
            counts[requested_stage_id] = counts.get(requested_stage_id, 0) + 1

        if helper_overlay:
            suspended_name = current.name if current is not None else "workflow"
            return (
                f"Temporary helper skill '{skill_name}' activated. "
                f"Skill '{suspended_name}' and its workflow state are suspended, "
                "not completed or replaced. Call deactivate_skill when the helper "
                "work is done to restore it."
                f"\n\n{instructions}"
            )

        # Warn when the agent activates a research-only stage for a survey paper.

        # Legacy/non-workflow callers can still replace an active ordinary
        # skill directly. Workflow stages cannot reach this path: they must use
        # the explicit deactivate→activate protocol enforced above.
        if current is not None and not transition_ready:
            try:
                previous_stage_id = self._executor.workflow_stage_id(current)
                previous_order = self._executor.workflow_stage_order(
                    previous_stage_id
                )
                target_order = self._executor.workflow_stage_order(
                    requested_stage_id
                )
                if (
                    previous_order is not None
                    and target_order is not None
                    and target_order > previous_order
                    and self._executor.is_workflow_step_skill(current.name)
                ):
                    self._executor.complete_workflow_step(
                        previous_stage_id, result="completed"
                    )
            except Exception:
                logger.debug(
                    "Failed to complete prior stage after forward activation",
                    exc_info=True,
                )
        # Use workflow order rather than legacy ordinal aliases so the guard
        # continues to work after stage IDs become semantic.
        _survey_skip_warning = ""
        if isinstance(requested_order, int):
            if 6 <= requested_order <= 10:
                import os as _os
                _fbp = _os.environ.get("FILE_BASE_PATH", "")
                if _fbp:
                    import glob as _glob
                    # Prefer the agent-resolved workspace from the
                    # executor (via ``_current_workspace_key``) over the
                    # mtime heuristic, which under concurrent runs would
                    # pick another task's ``.paper_type``.
                    _pt_files: list[str] = []
                    try:
                        _exec = getattr(self, "skill_executor", None) or getattr(
                            getattr(self, "agent", None), "skill_executor", None
                        )
                        _explicit_ws = None
                        if _exec is not None:
                            from copanion.skills.executor import (
                                _SESSION_WORKSPACE_KEY as _SWS,
                            )
                            _key = getattr(_exec, "_current_workspace_key", _SWS)
                            if _key and _key != _SWS and _os.path.isdir(_key):
                                _explicit_ws = _key
                        if _explicit_ws:
                            _candidate = _os.path.join(_explicit_ws, ".paper_type")
                            if _os.path.exists(_candidate):
                                _pt_files = [_candidate]
                    except Exception:
                        pass
                    if not _pt_files:
                        # Fall back to most-recently modified .paper_type.
                        _pt_files = _glob.glob(
                            _os.path.join(_fbp, "research", "*", "workspace", ".paper_type"))
                        if _pt_files:
                            # Sort by mtime descending — most recent first
                            _pt_files.sort(
                                key=lambda p: _os.path.getmtime(p), reverse=True)
                    if _pt_files:
                        try:
                            with open(_pt_files[0]) as _f:
                                _pt = _f.read().strip().lower()
                            if _pt in ("survey", "review", "literature_review", "综述"):
                                _survey_skip_warning = (
                                    "\n\n⚠️ WARNING: This is a SURVEY/REVIEW paper but you "
                                    "are activating a research-only workflow step. Survey "
                                    "papers should skip method implementation, experiment "
                                    "execution, and result-analysis workflow steps when they "
                                    "are out of scope. Deactivate this step and activate the "
                                    "paper-drafting step instead."
                                )
                        except Exception:
                            pass

        # Only reset the plan for master/top-level skills (e.g., "auto-research",
        # "web-crawl"), NOT for workflow step skills. During the migration from
        # legacy stage aliases, both old names ("01-topic-init") and canonical
        # ordinary skill names ("topic-init") must preserve the current plan.
        is_stage_subskill = bool(re.match(r'^\d{2}-', skill_name))
        is_workflow_step = False
        try:
            is_workflow_step = (
                self._executor.is_workflow_step_skill(skill_name) is True
            )
        except Exception:
            is_workflow_step = False

        if self._reset_plan is not None and not is_stage_subskill and not is_workflow_step:
            self._reset_plan()
            logger.info(f"Plan reset after activating master skill '{skill_name}'")
            if self._on_master_skill_activated:
                self._on_master_skill_activated(skill_name)
            return (
                f"Skill '{skill_name}' activated. The instructions below supersede "
                "earlier skill instructions until a successful activation, restoration, "
                "or deactivation.\n\n"
                "⚠️ CRITICAL: Your previous plan has been RESET. You MUST now call "
                "`plan_task` to create a NEW plan that follows ALL phases/stages from "
                "the skill instructions below. Your very next tool call "
                "MUST be `plan_task`. Do NOT call any other tool until you have created "
                "the skill-aligned plan."
                f"\n\n{instructions}"
            )

        transition_advisory = await self._step_transition_advisory("activate")
        pre_activation_block = (
            "\n\n[Pre-activation checkpoint — advisory]\n"
            + pre_activation_advisory
            if pre_activation_advisory
            else ""
        )
        return (
            f"Skill '{skill_name}' activated. The instructions below supersede "
            "earlier skill instructions until a successful activation, restoration, "
            "or deactivation."
            f"{_survey_skip_warning}"
            f"{pre_activation_block}"
            f"{transition_advisory}"
            f"\n\n{instructions}"
        )

    async def _step_transition_advisory(self, event: str) -> str:
        """Run the orchestrator's on_step_transition hook for the active step.

        Returns a formatted advisory block to append to the tool result, or an
        empty string. Non-blocking and never raises.
        """
        try:
            hook = getattr(self._executor, "run_step_transition_hook", None)
            if not callable(hook):
                return ""
            active = self._executor.get_active_skill()
            if active is None:
                return ""
            out = await asyncio.to_thread(hook, active, event)
            if not out:
                return ""
            return f"\n\n[Step transition gate — advisory]\n{out}"
        except Exception:
            return ""


SkillCompletionReflection = Callable[..., Awaitable[tuple[bool, Optional[str]]]]


class DeactivateSkillTool(BaseTool):
    """Tool for deactivating the current skill."""

    # Helper deactivation can restore the full parent instructions.
    preserve_full_result = True

    def __init__(
        self,
        executor,
        on_completion_reflection: Optional[SkillCompletionReflection] = None,
    ):
        """Initialize with a SkillExecutor instance.

        Args:
            executor: SkillExecutor instance for skill management
            on_completion_reflection: Optional async callback owned by the
                main agent. Invoked after deterministic validation passes and
                before the skill is deactivated, while active-skill context is
                still available.
        """
        self._executor = executor
        self._on_completion_reflection = on_completion_reflection
        self._completion_check_attempts = 0

    _MAX_COMPLETION_CHECK_ATTEMPTS = 7

    def reset_task_state(self) -> None:
        """Clear retry counters that must not carry into another root task."""
        self._deactivate_fail_count = 0
        self._deactivate_total_attempts = 0
        self._last_deactivate_msg = ""
        self._last_was_hard_block = False
        self._completion_check_attempts = 0

        self._executor._transition_ready = None

    def _uses_handoff_protocol(self, active: Any) -> bool:
        """Return whether this stage uses prose handoff before activation."""
        if getattr(
            getattr(active, "metadata", None), "handoff_protocol", False
        ) is True:
            return True
        parent_name = getattr(getattr(active, "metadata", None), "parent_skill", None)
        parent = self._executor.registry.get(parent_name) if parent_name else None
        if getattr(
            getattr(parent, "metadata", None), "handoff_protocol", False
        ) is True:
            return True
        get_orchestrator = getattr(self._executor, "get_active_orchestrator", None)
        orchestrator = get_orchestrator() if callable(get_orchestrator) else None
        return (
            getattr(
                getattr(orchestrator, "metadata", None),
                "handoff_protocol",
                False,
            )
            is True
        )

    def _handoff_workspace(self) -> Optional[Path]:
        getter = getattr(self._executor, "get_active_workspace_path", None)
        workspace = getter() if callable(getter) else None
        if not workspace:
            return None
        path = Path(str(workspace)).resolve()
        return path if path.is_dir() else None

    def _planned_stage_names(self, workspace: Path) -> Optional[list[str]]:
        path = workspace / "workflow_plan.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        stages = data.get("planned_stages") if isinstance(data, dict) else None
        if not isinstance(stages, list) or not all(
            isinstance(item, str) for item in stages
        ):
            return None
        return [str(item).strip() for item in stages if str(item).strip()]

    def _completion_failure_message(
        self,
        *,
        skill_name: str,
        python_status: str,
        reviewer_status: str,
        feedback: str,
    ) -> str:
        attempt = self._completion_check_attempts
        return (
            f"Completion checks rejected deactivation of skill '{skill_name}'. "
            "The skill remains active.\n\n"
            "Check results:\n"
            f"- Python completion validator: {python_status}\n"
            f"- Agent completion reviewer: {reviewer_status}\n\n"
            "Completion feedback:\n\n"
            f"{feedback}\n\n"
            "Revise the current stage artifacts from this feedback, then call "
            "deactivate_skill with decision=ACCEPT and the target and reason again, "
            "or submit an allowed REFINE/PIVOT handoff for an upstream issue. "
            f"Completion-check attempt {attempt}/"
            f"{self._MAX_COMPLETION_CHECK_ATTEMPTS}."
        )

    def _handoff_request_message(
        self,
        *,
        skill_name: str,
        outcome: str,
        python_status: str,
        reviewer_status: str,
        feedback: str = "",
    ) -> str:
        if outcome == "passed":
            opening = f"Completion checks passed for skill '{skill_name}'."
        elif outcome == "not_configured":
            opening = f"No completion checks are configured for skill '{skill_name}'."
        else:
            opening = (
                f"The completion-check retry limit was reached for skill "
                f"'{skill_name}'. This ends the review loop but does not choose "
                "the routing decision."
            )
        unresolved = ""
        if feedback:
            unresolved = (
                ("\n\nCompletion review:\n\n" if outcome == "passed"
                 else "\n\nUnresolved completion feedback:\n\n")
                + feedback
                + ("" if outcome == "passed" else
                   "\n\nInclude this unresolved feedback in your handoff.")
            )
        return (
            f"{opening} The skill remains active until you activate the next stage or finish.\n\n"
            "Check results:\n"
            f"- Python completion validator: {python_status}\n"
            f"- Agent completion reviewer: {reviewer_status}"
            f"{unresolved}\n\n"
            "Call activate_skill directly with the "
            "approved next_stage, or skill_name=null for approved terminal ACCEPT."
        )

    def _validate_handoff_route(self, active, workspace, decision, next_stage, reason) -> Optional[str]:
        if decision not in ("ACCEPT", "REFINE", "PIVOT"):
            return "decision must be ACCEPT, REFINE, or PIVOT."
        if not isinstance(reason, str) or not reason.strip():
            return "A non-empty handoff reason is required."
        if next_stage is not None and (not isinstance(next_stage, str) or not next_stage.strip()):
            return "next_stage must be an exact skill name or null."
        planned = self._planned_stage_names(workspace)
        if planned is None:
            return "workflow_plan.json is missing or invalid."
        # Stage Routing is the existing source of allowed decisions and targets.
        instructions = getattr(active, "instructions", "")
        section = re.search(r"(?ms)^## Stage Routing\s*\n(.*?)(?=^## |\Z)", instructions)
        rows = re.findall(r"(?m)^\|\s*`?" + decision + r"`?\s*\|(.+)$", section[1] if section else "")
        if not rows:
            return f"{decision} is not allowed by this stage's Stage Routing table."
        if next_stage is not None:
            if self._executor.registry.get(next_stage) is None:
                return f"Skill '{next_stage}' not found."
            if next_stage not in planned:
                return f"Target '{next_stage}' is not selected in workflow_plan.json."
        if decision == "ACCEPT":
            completed = self._executor._completed_stages | self._executor._skipped_stages
            target = next((name for name in planned if name != active.name and name not in completed), None)
            if next_stage != target:
                return f"ACCEPT must target the next uncompleted selected stage: {target!r}."
        else:
            allowed = re.findall(r"next_stage:\s*([a-z0-9][a-z0-9_-]*)", " ".join(rows))
            if next_stage is None or next_stage not in allowed:
                return f"{decision} target must be one of the stage's allowed routes: {allowed}."
            if decision == "PIVOT" and (active.name not in ("research-novelty-check", "research-result-analysis") or next_stage != "research-direction-formulation"):
                return "PIVOT is restricted to novelty/result analysis returning to Direction Formulation."
        return None

    async def _execute_handoff_deactivation(
        self,
        *,
        active: Any,
        skill_name: str,
        tracking_name: str,
        decision: str,
        next_stage: Optional[str],
        reason: str,
    ) -> str:
        """Validate the route; only ACCEPT requests stage completion checks."""
        workspace = self._handoff_workspace()
        if workspace is None:
            return (
                f"Cannot deactivate '{skill_name}' because the active workspace "
                "could not be resolved. The skill remains active. Bind the "
                "correct workspace, then call deactivate_skill() again."
            )
        previous_ready = getattr(self._executor, "_transition_ready", None)
        self._executor._transition_ready = None
        route_error = self._validate_handoff_route(active, workspace, decision, next_stage, reason)
        if route_error:
            return route_error + " The skill remains active."
        ready = {"workspace": str(workspace), "skill_name": skill_name,
                 "decision": decision, "next_stage": next_stage, "reason": reason}
        if isinstance(previous_ready, dict) and all(previous_ready.get(key) == value for key, value in ready.items()):
            self._executor._transition_ready = ready
            return "Handoff already approved. Call activate_skill directly with the submitted next_stage."
        if decision != "ACCEPT":
            self._executor._transition_ready = ready
            self._completion_check_attempts = 0
            return (
                f"{decision} handoff approved. Python and Agent completion checks were skipped. "
                "The stage is not marked completed. Call activate_skill directly with the submitted next_stage."
            )

        # Phase 1: Python validation runs before the Agent reviewer. A Python
        # failure does not invoke the reviewer because its prerequisite has
        # not passed.
        try:
            has_validator = bool(self._executor.has_completion_validator())
        except Exception:
            has_validator = False
        try:
            has_criteria = bool(self._executor.has_completion_criteria())
        except Exception:
            has_criteria = False

        python_status = "not configured"
        reviewer_status = "not configured"
        review_text = ""
        feedback = ""

        if has_validator:
            validation_msg = await asyncio.to_thread(
                self._executor.validate_completion
            )
            if validation_msg:
                python_status = "failed"
                reviewer_status = "not run because the Python validator failed"
                feedback = str(validation_msg).strip()
            else:
                python_status = "passed"

        if not feedback and has_criteria:
            if self._on_completion_reflection is None:
                reviewer_status = "could not run"
                feedback = "The registered Agent completion reviewer is unavailable."
            else:
                try:
                    reflected_complete, next_action = await self._on_completion_reflection(
                        skill_name=skill_name,
                        tracking_name=tracking_name,
                        validation_already_passed=(python_status != "failed"),
                    )
                except Exception as exc:
                    logger.exception("Skill completion reflection failed")
                    reflected_complete, next_action = False, (
                        "The Agent completion reviewer could not complete: "
                        f"{type(exc).__name__}: {exc}"
                    )
                if reflected_complete:
                    reviewer_status = "passed"
                    review_text = next_action or ""
                else:
                    reviewer_status = "failed"
                    feedback = (next_action or "").strip() or (
                        "Improve the current stage artifacts according to the "
                        "registered completion criteria."
                    )

        if feedback:
            self._completion_check_attempts += 1
            try:
                self._executor._last_stage_block = {
                    "stage": skill_name,
                    "message": feedback,
                    "hard": _is_blocking_validation(self._executor, feedback),
                }
            except Exception:
                pass
            if self._completion_check_attempts < self._MAX_COMPLETION_CHECK_ATTEMPTS:
                return self._completion_failure_message(
                    skill_name=skill_name,
                    python_status=python_status,
                    reviewer_status=reviewer_status,
                    feedback=feedback,
                )
            self._completion_check_attempts = 0
            return (
                "Completion-check retry limit was reached; ACCEPT is not approved. "
                "Repair the artifacts and retry ACCEPT, or submit an allowed REFINE/PIVOT "
                "handoff with a reason. The skill remains active.\n" + feedback
            )

        any_check = has_validator or has_criteria
        outcome = "passed" if any_check else "not_configured"
        self._executor._transition_ready = ready
        self._completion_check_attempts = 0
        return self._handoff_request_message(
            skill_name=skill_name,
            outcome=outcome,
            python_status=python_status,
            reviewer_status=reviewer_status,
            feedback=review_text,
        )

    @property
    def name(self) -> str:
        return "deactivate_skill"

    @property
    def description(self) -> str:
        return (
            "Submit decision, next_stage, and reason for the active workflow stage. Only ACCEPT runs completion checks; REFINE/PIVOT validate routing only. "
            "The skill remains active until activation: after approval, call activate_skill directly with the next stage, or null to finish. "
            "Other skills deactivate normally."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(properties={
            "decision": {"type": "string", "enum": ["ACCEPT", "REFINE", "PIVOT"], "description": "Required for handoff-enabled stages."},
            "next_stage": {"type": ["string", "null"], "description": "Required for handoff-enabled stages; null only for ACCEPT at workflow end."},
            "reason": {"type": "string", "description": "Required handoff rationale for workflow stages."},
        }, required=[], description="Submit a workflow handoff; ordinary skills can deactivate without arguments")

    async def execute(self, **kwargs) -> str:
        """Check completion; handoff-enabled stages remain active until transition."""
        active = self._executor.get_active_skill()
        if active is None:
            return "No skill is currently active."

        has_active_helper = getattr(self._executor, "has_active_helper", None)
        was_helper = bool(
            callable(has_active_helper) and has_active_helper() is True
        )

        skill_name = active.name
        stage_tracking_name = getattr(self._executor, "stage_tracking_name", None)
        tracking_name = (
            stage_tracking_name(active)
            if callable(stage_tracking_name)
            else skill_name
        )

        try:
            active_is_handoff_stage = bool(
                not was_helper
                and (self._executor.is_workflow_step_skill(skill_name)
                     or (getattr(active.metadata, "handoff_protocol", False) is True
                         and getattr(active.metadata, "kind", None) != "orchestrator"))
                and self._uses_handoff_protocol(active)
            )
        except Exception:
            active_is_handoff_stage = False
        if active_is_handoff_stage:
            if not all(key in kwargs for key in ("decision", "next_stage", "reason")):
                self._executor._transition_ready = None
                return "Handoff stages require deactivate_skill(decision, next_stage, reason). Choose the route before requesting checks."
            return await self._execute_handoff_deactivation(
                active=active,
                skill_name=skill_name,
                tracking_name=tracking_name,
                decision=kwargs["decision"],
                next_stage=kwargs["next_stage"],
                reason=kwargs["reason"],
            )

        # Run on_complete validation for workflow-step skills before
        # deactivation. Numbered stages remain a compatibility path, but
        # promoted ordinary steps such as research-literature-search need the
        # same quality gates without legacy aliases.
        is_legacy_stage_alias = getattr(self._executor, "is_legacy_stage_alias", None)
        active_is_legacy_step = (
            is_legacy_stage_alias(active)
            if callable(is_legacy_stage_alias)
            else bool(re.match(r"^\d{2}-", tracking_name))
        )
        try:
            active_is_workflow_step = (
                self._executor.is_workflow_step_skill(skill_name) is True
            )
        except Exception:
            active_is_workflow_step = False

        has_completion_validator = False
        try:
            has_completion_validator = self._executor.has_completion_validator()
        except Exception:
            has_completion_validator = False

        should_run_completion = (
            active_is_legacy_step
            or active_is_workflow_step
            or has_completion_validator
        )

        has_completion_criteria = False
        try:
            has_completion_criteria = self._executor.has_completion_criteria()
        except Exception:
            has_completion_criteria = False

        if should_run_completion:
            validation_msg = await asyncio.to_thread(
                self._executor.validate_completion
            )
            if validation_msg:
                try:
                    self._executor._last_stage_block = {
                        "stage": skill_name,
                        "message": validation_msg,
                        "hard": _is_blocking_validation(
                            self._executor, validation_msg
                        ),
                    }
                except Exception:
                    pass
                # Track repeated failures to avoid infinite loops.
                # We use TWO counters:
                #   _deactivate_fail_count: consecutive same-message attempts
                #   _deactivate_total_attempts: cumulative attempts across all messages
                # The total counter enables SOFT BLOCK bypass even when the agent
                # adds papers one-at-a-time (causing message changes that reset the
                # consecutive counter).
                if not hasattr(self, '_deactivate_fail_count'):
                    self._deactivate_fail_count = 0
                    self._deactivate_total_attempts = 0
                    self._last_deactivate_msg = ""
                self._deactivate_total_attempts += 1
                # Never bypass HARD BLOCK validations — these are critical
                # quality gates that must be satisfied.
                is_hard_block = _is_blocking_validation(
                    self._executor, validation_msg
                )
                same_message = (validation_msg == self._last_deactivate_msg)
                if same_message:
                    self._deactivate_fail_count += 1
                else:
                    self._last_deactivate_msg = validation_msg
                    self._deactivate_fail_count = 1

                # Reset the total counter when transitioning from HARD to SOFT.
                # Prior HARD BLOCK attempts should not inflate the total count
                # for subsequent SOFT blocks — otherwise the first SOFT attempt
                # immediately bypasses.
                _was_hard = getattr(self, '_last_was_hard_block', False)
                if not is_hard_block and _was_hard:
                    self._deactivate_total_attempts = 1
                    self._deactivate_fail_count = 1
                self._last_was_hard_block = is_hard_block

                if is_hard_block and self._deactivate_fail_count >= 5:
                    return (
                        f"⛔ HARD BLOCK retry budget exhausted for '{skill_name}' "
                        f"after {self._deactivate_fail_count} unchanged failures. "
                        "Do not retry the unchanged operation. Keep the stage "
                        "incomplete and use `escalate_blocked` to record the "
                        "diagnostic, then semantically replan: repair upstream, "
                        "narrow or remove unsupported material, pivot, continue "
                        "another viable step, or ask the user. The run remains "
                        "active.\n\n"
                        f"VALIDATION ERROR: {validation_msg}"
                    )

                # SOFT BLOCK bypass: trigger on 5 consecutive same-message attempts
                # OR 8 total cumulative attempts (handles incremental-add pattern)
                can_bypass = (
                    not is_hard_block
                    and (self._deactivate_fail_count >= 5
                         or self._deactivate_total_attempts >= 8)
                )
                judge_accepted_despite_validator = False
                if self._on_completion_reflection:
                    try:
                        reflected_complete, next_action = await self._on_completion_reflection(
                            skill_name=skill_name,
                            tracking_name=tracking_name,
                            validation_already_passed=False,
                        )
                    except Exception:
                        logger.exception(
                            "Skill completion reflection failed after "
                            "validator rejection; keeping validator guidance"
                        )
                        reflected_complete, next_action = False, None
                    if reflected_complete:
                        logger.warning(
                            "Skill completion judge accepted deactivation of "
                            f"'{skill_name}' despite validator message: "
                            f"{validation_msg[:300]}"
                        )
                        self._deactivate_fail_count = 0
                        self._deactivate_total_attempts = 0
                        self._last_deactivate_msg = ""
                        if not was_helper:
                            try:
                                self._executor.clear_completion_contract_block(
                                    reason="skill completion judge accepted"
                                )
                            except Exception:
                                pass
                        try:
                            self._executor._last_stage_block = None
                        except Exception:
                            pass
                        # Fall through to deactivation below. The semantic
                        # judge saw the same validator output and is final.
                        judge_accepted_despite_validator = True
                        can_bypass = True
                    else:
                        msg = (next_action or "").strip() or validation_msg
                        return (
                            "⚠️ Skill-specific completion reflection rejected "
                            f"deactivation of '{skill_name}' after reviewing "
                            "the validator output.\n\n"
                            f"Next action: {msg}\n\n"
                            "Do the requested work, then call deactivate_skill "
                            "again."
                        )
                if can_bypass:
                    if not judge_accepted_despite_validator:
                        logger.warning(
                            f"Deactivation validation for '{skill_name}' failed "
                            f"{self._deactivate_total_attempts} total times "
                            f"({self._deactivate_fail_count} consecutive) — bypassing"
                        )
                    self._deactivate_fail_count = 0
                    self._deactivate_total_attempts = 0
                    self._last_deactivate_msg = ""
                    # Fall through to deactivation below
                else:
                    suffix = ""
                    total = self._deactivate_total_attempts
                    if is_hard_block:
                        if total >= 12:
                            suffix = (
                                f"\n\n⛔ HARD BLOCK (attempt {total}). You have retried "
                                f"{total} times with ZERO progress — the validation "
                                f"message is UNCHANGED. STOP calling deactivate_skill. "
                                f"You MUST do actual work to fix the issue:\n"
                                f"1. Re-read the error message above carefully\n"
                                f"2. Use the SPECIFIC tools mentioned (e.g., "
                                f"academic_search, write_file, execute_command)\n"
                                f"3. Verify your work changed the situation\n"
                                f"4. ONLY THEN try deactivate_skill again"
                            )
                        elif total >= 6:
                            suffix = (
                                f"\n\n⚠️ HARD BLOCK (attempt {total}/~12). You are "
                                f"in a retry loop. The error message above tells you "
                                f"EXACTLY what is missing. Do NOT call deactivate_skill "
                                f"again until you have done the work to fix it. "
                                f"Read the error, do the work, then retry."
                            )
                        else:
                            suffix = (
                                " This is a HARD BLOCK — do not retry this transition. "
                                "STOP calling deactivate_skill. Read the error message above, "
                                "then do the required work (e.g., academic_search, write_file, "
                                "execute_command) BEFORE trying deactivate_skill again. "
                                "If the current approach is fundamentally flawed, you CAN "
                                "go back to an earlier stage by calling activate_skill with "
                                "an earlier workflow stage (e.g., 'research-experiment-design')."
                            )
                    else:
                        if self._deactivate_fail_count >= 3 or total >= 5:
                            suffix = (
                                f"\n\n⚠️ Attempt {total} (bypass at 8 total) — "
                                f"STOP calling deactivate_skill repeatedly. "
                                f"You MUST use write_file or "
                                f"execute_command to fix the issues BEFORE trying again."
                            )
                        else:
                            suffix = f" (Attempt {total}, bypass after 8 total attempts)"
                    # Prepend a short framing line so the LLM cannot
                    # mistake the validator's text for an informational
                    # note. Pure framing — no enforcement.
                    if is_hard_block:
                        preamble = (
                            "⛔ HARD BLOCK from completion validator. "
                            "The validator's text below is the specific "
                            "instruction you must act on next; do exactly "
                            "what it asks (or revise scope) before "
                            "calling deactivate_skill again.\n\n"
                        )
                    else:
                        preamble = (
                            "⚠️ SOFT BLOCK from completion validator. "
                            "Address the issues described below before "
                            "retrying deactivate_skill.\n\n"
                        )
                    return (
                        f"{preamble}"
                        f"Cannot deactivate '{skill_name}' — completion validation failed: "
                        f"{validation_msg}\n\nFix the issues above, then try deactivating again."
                        f"{suffix}"
                    )

            if (
                self._on_completion_reflection
                and has_completion_validator
                and has_completion_criteria
            ):
                try:
                    reflected_complete, next_action = await self._on_completion_reflection(
                        skill_name=skill_name,
                        tracking_name=tracking_name,
                        validation_already_passed=True,
                    )
                except Exception:
                    logger.exception(
                        "Skill completion reflection failed; allowing "
                        "deterministic validation result to stand"
                    )
                    reflected_complete, next_action = True, None
                if not reflected_complete:
                    if not hasattr(self, "_deactivate_reflection_fail_count"):
                        self._deactivate_reflection_fail_count = 0
                        self._last_deactivate_reflection_msg = ""
                    msg = (next_action or "").strip() or (
                        "Improve the current skill deliverables according "
                        "to the skill-specific completion criteria."
                    )
                    if msg == self._last_deactivate_reflection_msg:
                        self._deactivate_reflection_fail_count += 1
                    else:
                        self._last_deactivate_reflection_msg = msg
                        self._deactivate_reflection_fail_count = 1
                    return (
                        "⚠️ Skill-specific completion reflection rejected "
                        f"deactivation of '{skill_name}'. The deterministic "
                        "validator passed, but the semantic criteria are not "
                        "yet satisfied.\n\n"
                        f"Next action: {msg}\n\n"
                        "Do the requested work, then call deactivate_skill "
                        "again."
                    )
                if hasattr(self, "_deactivate_reflection_fail_count"):
                    self._deactivate_reflection_fail_count = 0
                    self._last_deactivate_reflection_msg = ""

        # Capture the deactivated stage's master-skill path BEFORE
        # ``deactivate_skill`` clears the active skill — we need it to
        # filter the next-stage hint to siblings of the same pipeline.
        deactivated_master_path = None
        try:
            current = self._executor._active_skill
            if current is not None:
                resource_skill_for = getattr(self._executor, "_resource_skill_for", None)
                deactivated = (
                    resource_skill_for(current)
                    if callable(resource_skill_for)
                    else current
                )
                deactivated_master_path = deactivated.path
        except Exception:
            deactivated_master_path = None

        try:
            if not was_helper and self._executor.is_workflow_step_skill(skill_name):
                self._executor.complete_workflow_step(skill_name, result="completed")
        except Exception:
            logger.debug("Failed to mark workflow step complete", exc_info=True)

        restored = self._executor.deactivate_skill()
        try:
            self._executor._last_stage_block = None
        except Exception:
            pass

        if was_helper and restored is not None:
            from copanion.skills.instructions import activated_instruction_block

            instructions = activated_instruction_block(self._executor)
            return (
                f"Temporary helper skill '{skill_name}' deactivated. "
                f"Restored suspended skill '{restored.name}' with its workflow "
                "and plan state unchanged. These instructions supersede the helper."
                f"\n\n{instructions}"
            )

        next_stage_hint = ""
        try:
            stage_order_fn = getattr(self._executor, "workflow_stage_order", None)
            current_order = (
                stage_order_fn(active) if callable(stage_order_fn) else None
            )
            if current_order is None:
                match = re.match(r"^(\d{2})-", tracking_name)
                current_order = int(match.group(1)) if match else None
            if current_order is not None:
                next_order = current_order + 1
                next_stage = None
                for cand in self._executor.registry.list_skills():
                    cand_obj = self._executor.registry.get(cand)
                    if cand_obj is None or cand_obj.name == skill_name:
                        continue
                    cand_order = (
                        stage_order_fn(cand_obj) if callable(stage_order_fn) else None
                    )
                    if cand_order is None:
                        cand_tracking = cand
                        stage_tracking_name = getattr(
                            self._executor, "stage_tracking_name", None
                        )
                        if callable(stage_tracking_name):
                            cand_tracking = stage_tracking_name(cand_obj)
                        match = re.match(r"^(\d{2})-", str(cand_tracking))
                        cand_order = int(match.group(1)) if match else None
                    if cand_order != next_order:
                        continue
                    if (
                        deactivated_master_path is not None
                        and getattr(cand_obj, "path", None) != deactivated_master_path
                    ):
                        continue
                    next_stage = cand_obj.name
                    break
                if next_stage:
                    next_stage_hint = (
                        f"\n\nNext workflow step: activate_skill('{next_stage}'). "
                        "Activate it before doing that step's work so its "
                        "instructions and validation rules are loaded."
                    )
        except Exception:
            next_stage_hint = ""

        next_workflow_hint = ""
        try:
            next_step_fn = getattr(self._executor, "next_workflow_step", None)
            next_step = next_step_fn() if callable(next_step_fn) else None
            if next_step:
                next_workflow_hint = (
                    f"\n\nNext workflow step: activate_skill('{next_step.get('skill')}'). "
                    "If it is not needed for the user's current request, call "
                    "update_workflow_steps to skip it with a reason."
                )
        except Exception:
            next_workflow_hint = ""

        transition_advisory = ""
        try:
            hook = getattr(self._executor, "run_step_transition_hook", None)
            if callable(hook) and active is not None:
                _out = await asyncio.to_thread(hook, active, "deactivate")
                if _out:
                    route_override, _out = _extract_next_stage_override(_out)
                    if route_override == "none":
                        next_stage_hint = ""
                        next_workflow_hint = ""
                    elif route_override:
                        route_skill = self._executor.registry.get(route_override)
                        if route_skill is not None:
                            next_stage_hint = ""
                            next_workflow_hint = (
                                f"\n\nNext workflow step: "
                                f"activate_skill('{route_override}'). "
                                "This route comes from the completed stage's "
                                "validated transition decision."
                            )
                    transition_advisory = (
                        f"\n\n[Step transition gate — advisory]\n{_out}"
                    )
        except Exception:
            transition_advisory = ""

        return (
            f"Skill '{skill_name}' deactivated. Its instructions are no longer active."
            f"{next_workflow_hint or next_stage_hint}{transition_advisory}"
        )


class ListSkillsTool(BaseTool):
    """Tool for listing available skills."""

    # pure read of the skill registry.
    is_read_only = True
    max_result_chars = 40_000

    def __init__(self, executor):
        """Initialize with a SkillExecutor instance.

        Args:
            executor: SkillExecutor instance for skill management
        """
        self._executor = executor

    @property
    def name(self) -> str:
        return "list_skills"

    @property
    def description(self) -> str:
        return "List all available skills with their descriptions."

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={},
            required=[],
            description="List available skills",
        )

    async def execute(self) -> str:
        """List available skills.

        Returns:
            Formatted list of skills
        """
        skills = self._executor.registry.get_all()
        if not skills:
            return "No skills are currently available."

        lines = ["Available skills:\n"]
        for skill in sorted(skills.values(), key=lambda s: s.name):
            lines.append(f"- **{skill.name}**: {skill.description}")

        return "\n".join(lines)


class RunSkillScriptTool(BaseTool):
    """Tool for running a script from the active skill."""

    # script execution mutates filesystem / shell; serialize.
    max_result_chars = 40_000

    def __init__(self, executor):
        """Initialize with a SkillExecutor instance.

        Args:
            executor: SkillExecutor instance for skill management
        """
        self._executor = executor

    @property
    def name(self) -> str:
        return "run_skill_script"

    @property
    def description(self) -> str:
        return (
            "Run a script from the currently active skill. "
            "Scripts can automate common tasks defined by the skill."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "script_name": {
                    "type": "string",
                    "description": "Name of the script to run (without extension)",
                },
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Arguments to pass to the script (optional)",
                },
                "timeout": {
                    "type": "integer",
                    "description": (
                        "Override the default script timeout (60s). "
                        "Max 600s (10 minutes). Use for scripts that process "
                        "large datasets or perform heavy computation."
                    ),
                    "minimum": 1,
                    "maximum": 600,
                },
            },
            required=["script_name"],
            description="Run a script from the active skill",
        )

    async def execute(self, script_name: str, args: Optional[List[str]] = None, timeout: Optional[int] = None) -> str:
        """Run a skill script.

        Args:
            script_name: Name of the script
            args: Optional arguments
            timeout: Optional timeout override in seconds (max 600)

        Returns:
            Script output or error message
        """
        kwargs = {"args": args}
        if timeout is not None:
            kwargs["timeout"] = min(int(timeout), 600)
        result = await asyncio.to_thread(
            self._executor.run_script, script_name, **kwargs
        )

        if not result["success"]:
            return f"Script failed: {result.get('error', result['stderr'])}"

        output = result["stdout"]
        if result["stderr"]:
            output += f"\n\nStderr:\n{result['stderr']}"

        return output or "Script completed successfully (no output)."


class GetSkillReferenceTool(BaseTool):
    """Tool for retrieving a reference document from the active skill."""

    # pure filesystem read of skill reference docs.
    is_read_only = True
    max_result_chars = 40_000

    def __init__(self, executor):
        """Initialize with a SkillExecutor instance.

        Args:
            executor: SkillExecutor instance for skill management
        """
        self._executor = executor

    @property
    def name(self) -> str:
        return "get_skill_reference"

    @property
    def description(self) -> str:
        return (
            "Get a reference document from the currently active skill. "
            "References contain helpful context like examples, templates, or documentation."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "reference_name": {
                    "type": "string",
                    "description": "Name of the reference document (without extension)",
                },
            },
            required=["reference_name"],
            description="Get a reference from the active skill",
        )

    async def execute(self, reference_name: str) -> str:
        """Get a skill reference.

        Args:
            reference_name: Name of the reference

        Returns:
            Reference content or error message
        """
        content = self._executor.get_reference(reference_name)
        if content is None:
            active = self._executor.get_active_skill()
            if active is None:
                return "No skill is currently active."
            refs = list(active.references.keys()) if active.references else []
            return f"Reference '{reference_name}' not found. Available: {', '.join(refs) or 'None'}"

        return content


class UpdateWorkflowStepsTool(BaseTool):
    """Tool for adapting an active orchestrator workflow."""

    def __init__(self, executor):
        self._executor = executor

    @property
    def name(self) -> str:
        return "update_workflow_steps"

    @property
    def description(self) -> str:
        return (
            "Adapt the active orchestrator workflow by marking ordinary skill "
            "steps done, skipping irrelevant steps, or inserting missing skill "
            "steps. Use this instead of legacy stage-control tools for orchestrator "
            "skills and follow-up revision tasks. Always provide a reason."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "done": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordinary skill names to mark done.",
                },
                "skipped": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordinary skill names to skip for this request.",
                },
                "inserted": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "skill": {"type": "string"},
                            "id": {"type": "string"},
                            "description": {"type": "string"},
                            "status": {
                                "type": "string",
                                "enum": ["todo", "doing", "done", "skipped"],
                            },
                        },
                        "required": ["skill"],
                    },
                    "description": "New ordinary skill steps to add to the workflow.",
                },
                "reason": {
                    "type": "string",
                    "description": "Why this workflow change fits the user's current request.",
                },
            },
            required=["reason"],
            description="Update active orchestrator workflow steps.",
        )

    async def execute(
        self,
        reason: str,
        done: Optional[List[str]] = None,
        skipped: Optional[List[str]] = None,
        inserted: Optional[List[Dict[str, Any]]] = None,
    ) -> str:
        if not reason.strip():
            return "A reason is required to update workflow steps."

        result = self._executor.update_workflow(
            done=done or [],
            skipped=skipped or [],
            inserted=inserted or [],
            reason=reason,
        )
        if not result.get("ok"):
            return result.get("message", "No orchestrator workflow is active.")

        changed = result.get("changed") or []
        if not changed:
            return f"Workflow unchanged. Reason: {reason}"

        advisory = ""
        try:
            hook = getattr(self._executor, "run_step_transition_hook", None)
            get_active = getattr(self._executor, "get_active_skill", None)
            active = get_active() if callable(get_active) else None
            done_steps = [d for d in (done or []) if isinstance(d, str) and d.strip()]
            if callable(hook) and active is not None and done_steps:
                out = await asyncio.to_thread(
                    hook, active, "workflow_update", ",".join(done_steps)
                )
                if out:
                    advisory = f"\n\n[Step transition gate — advisory]\n{out}"
        except Exception:
            advisory = ""

        return (
            f"Workflow updated: {', '.join(changed)}. Reason: {reason}\n\n"
            f"{self._executor.get_active_workflow_context()}"
            f"{advisory}"
        )


class SkipStagesTool(BaseTool):
    """Tool for marking pipeline stages as skipped (partial execution).

    When the user's request is narrow and does not require the full pipeline,
    the agent can skip remaining stages so the unvisited-stage completion
    checker no longer blocks the response.
    """

    def __init__(self, executor):
        self._executor = executor

    @property
    def name(self) -> str:
        return "skip_stages"

    @property
    def description(self) -> str:
        return (
            "Mark one or more pipeline stages as skipped. Use this when the "
            "user's request is narrow and does not require the full pipeline "
            "(partial execution). Skipped stages are treated as visited by "
            "the completion checker. You MUST provide a reason. NOTE: stages "
            "that the master skill marks as critical for the current task "
            "type (through workflow_plan.json or its critical-stage policy) "
            "cannot be skipped — those "
            "stages must actually be executed. If you believe a stage should "
            "not be critical, the task type itself must change first (e.g., "
            "the upstream classification stage must record the correct type)."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "stage_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "List of workflow stage skill names to skip, e.g. "
                        "['research-experiment-run', 'research-result-analysis']."
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "Why these stages are being skipped. Must reference "
                        "the user's request and explain why the skipped "
                        "stages are not needed."
                    ),
                },
            },
            required=["stage_names", "reason"],
            description="Skip pipeline stages for partial execution",
        )

    async def execute(self, stage_names: List[str], reason: str) -> str:
        if not stage_names:
            return "No stage names provided."
        if not reason.strip():
            return "A reason is required to skip stages."

        newly_skipped = self._executor.skip_stages(stage_names, reason)
        blocked = list(getattr(self._executor, "_last_skip_blocked", []))
        pending_type = list(
            getattr(self._executor, "_last_skip_paper_type_pending", [])
        )
        # Clear so a subsequent unrelated tool call doesn't re-surface stale rejections.
        self._executor._last_skip_blocked = []
        self._executor._last_skip_paper_type_pending = []

        skipped_or_already = (
            set(newly_skipped) | {b[0] for b in blocked} | set(pending_type)
        )
        already = [
            s for s in stage_names if s not in skipped_or_already
        ]

        parts = []
        if newly_skipped:
            parts.append(f"Skipped {len(newly_skipped)} stage(s): {', '.join(newly_skipped)}.")
        if blocked:
            blocked_names = [b[0] for b in blocked]
            parts.append(
                f"REJECTED {len(blocked)} stage(s) as critical: "
                f"{', '.join(blocked_names)}. These stages are listed as "
                f"required by workflow_plan.json or the master skill's "
                f"critical-stage policy and CANNOT be skipped — you must "
                f"execute them. If the task is genuinely simpler than the "
                f"skill expects, fix the upstream workflow selection so the "
                f"stage is no longer required, then "
                f"retry skip_stages."
            )
        if pending_type:
            parts.append(
                "DEFERRED paper-type-sensitive skip decision for "
                f"{len(pending_type)} stage(s): {', '.join(pending_type)}. "
                "The active workspace does not have `.paper_type` yet, so "
                "Copanion cannot know whether these stages are empirical "
                "requirements or survey/position stages to skip. Run "
                "`activate_skill('research-topic-init')` first and let that "
                "LLM-judged stage write `.paper_type`; then retry "
                "`skip_stages` if the judged type is survey or position."
            )
        if already:
            parts.append(f"Already visited/skipped: {', '.join(already)}.")
        parts.append(f"Reason: {reason}")

        remaining = self._executor.get_unvisited_stages()
        if remaining:
            parts.append(f"Still unvisited: {', '.join(remaining)}.")
        else:
            parts.append("All stages are now visited or skipped — you may finish the task.")

        return " ".join(parts)


class UnskipStagesTool(BaseTool):
    """Tool for reversing a prior ``skip_stages`` call.

    Recovery path for the case where a stage was skipped (e.g. for a
    survey paper that does not need experiments) but the agent later
    determines it actually needs the stage after all. Without this
    tool the executor's skip-stage rejection in ``activate_skill``
    becomes a dead end.
    """

    def __init__(self, executor):
        self._executor = executor

    @property
    def name(self) -> str:
        return "unskip_stages"

    @property
    def description(self) -> str:
        return (
            "Reverse a prior skip_stages() call. Use this ONLY when you "
            "have determined that a previously-skipped stage is actually "
            "required to satisfy the user's request. Most stage HARD "
            "BLOCKs do NOT need this tool — they refer to a missing "
            "artifact in the *current* stage. You MUST provide a reason."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "stage_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "List of workflow stage names previously passed "
                        "to skip_stages, e.g. ['research-method-design']."
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": (
                        "Why these stages are now required after being "
                        "skipped. Must explain what changed in your "
                        "understanding of the user's request."
                    ),
                },
            },
            required=["stage_names", "reason"],
            description="Unskip pipeline stages so they can be activated",
        )

    async def execute(self, stage_names: List[str], reason: str) -> str:
        if not stage_names:
            return "No stage names provided."
        if not reason.strip():
            return "A reason is required to unskip stages."

        newly_unskipped = self._executor.unskip_stages(stage_names, reason)
        not_skipped = [s for s in stage_names if s not in newly_unskipped]

        parts = []
        if newly_unskipped:
            parts.append(
                f"Unskipped {len(newly_unskipped)} stage(s): "
                f"{', '.join(newly_unskipped)}. You may now call "
                f"activate_skill on them."
            )
        if not_skipped:
            parts.append(
                f"Not currently skipped (no-op): {', '.join(not_skipped)}."
            )
        parts.append(f"Reason: {reason}")
        return " ".join(parts)


class MarkStagesCompletedTool(BaseTool):
    """Tool for marking pipeline stages as already-completed by a prior session.

    Used during resume: the agent inspects the workspace (typically by
    spawning a sub-agent), judges which workflow stages were already
    finished by an earlier process, and calls this tool to seed the
    executor's activated-stages set. Without this, the stage-ordering
    gate blocks activation of later stages because the in-memory
    activation set starts empty in a fresh process.

    Distinct from ``skip_stages`` (which marks stages as deliberately
    NOT going to be done for a narrow request). This tool says "these
    were ALREADY done in a prior session — please treat them as
    visited."
    """

    def __init__(self, executor):
        self._executor = executor

    @property
    def name(self) -> str:
        return "mark_stages_completed"

    @property
    def description(self) -> str:
        return (
            "Mark workflow stages as already-completed by a prior "
            "session. Use ONLY when resuming a previous task whose "
            "workspace already contains finished deliverables. Inspect "
            "the workspace first (e.g., via spawn_subagent) and pass the "
            "stages whose deliverables look real and substantive. You "
            "MUST provide evidence describing what you saw in the "
            "workspace that justifies marking each stage as done."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "stage_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "List of workflow stage skill names already "
                        "completed in a prior session "
                        "(e.g., ['research-topic-init', "
                        "'research-problem-decompose'])."
                    ),
                },
                "evidence": {
                    "type": "string",
                    "description": (
                        "What you observed in the workspace that justifies "
                        "marking these stages as done. Reference specific "
                        "files / contents. Logged for audit."
                    ),
                },
            },
            required=["stage_names", "evidence"],
            description="Mark stages as completed by a prior session (resume support).",
        )

    async def execute(self, stage_names: List[str], evidence: str) -> str:
        if not stage_names:
            return "No stage names provided."
        if not evidence.strip():
            return "Evidence is required when marking stages as completed."

        newly_marked = self._executor.mark_stages_completed(stage_names, evidence)
        policy_failure = getattr(
            self._executor, "_last_mark_stages_policy_failure", ""
        )
        if policy_failure:
            return f"Cannot restore workflow stages: {policy_failure}"
        validation_failures = getattr(
            self._executor, "_last_mark_stages_validation_failures", {}
        )
        failed = set(validation_failures)
        ignored = [
            name for name in stage_names
            if name not in newly_marked
            and self._executor.workflow_stage_id(name) not in failed
        ]

        parts = []
        if newly_marked:
            parts.append(
                f"Marked {len(newly_marked)} stage(s) as completed: "
                f"{', '.join(newly_marked)}."
            )
        if ignored:
            parts.append(
                f"Ignored (unknown, not a workflow step, already activated, or "
                f"currently skipped, or outside current task scope): "
                f"{', '.join(ignored)}."
            )
        if validation_failures:
            details = " ".join(
                f"{name}: {message}" for name, message in validation_failures.items()
            )
            parts.append(
                "Completion validation rejected these prior-work claims; they "
                f"remain pending. {details}"
            )
        parts.append(f"Evidence: {evidence}")

        remaining = self._executor.get_unvisited_stages()
        if remaining:
            parts.append(f"Still unvisited: {', '.join(remaining)}.")
        else:
            parts.append("All stages are now visited or skipped.")

        return " ".join(parts)


# Canonical set of tool names produced by create_skill_tools().
# Used by clone_for_subagent to exclude parent skill tools before
# re-registering with the child's own executor.
# **IMPORTANT**: keep in sync with the return list of create_skill_tools().
SKILL_TOOL_NAMES: frozenset = frozenset({
    "activate_skill", "deactivate_skill", "list_skills",
    "run_skill_script", "get_skill_reference",
    "update_workflow_steps",
    "skip_stages", "unskip_stages", "mark_stages_completed",
})


def create_skill_tools(
    executor,
    reset_plan=None,
    on_master_skill_activated=None,
    on_completion_reflection: Optional[SkillCompletionReflection] = None,
) -> List[BaseTool]:
    """Create all skill-related tools.

    Args:
        executor: SkillExecutor instance
        reset_plan: Optional callback to clear the agent's current plan
                    when a multi-stage skill is activated.
        on_master_skill_activated: Optional callback invoked when a master
                    skill is activated. Signature: (skill_name: str) -> None.
        on_completion_reflection: Optional async callback invoked by skill
                    transition tools so the LLM completion judge can review
                    deterministic validator evidence.
    Returns:
        List of skill tools (names must match SKILL_TOOL_NAMES)
    """
    return [
        ActivateSkillTool(
            executor,
            reset_plan=reset_plan,
            on_master_skill_activated=on_master_skill_activated,
            on_completion_reflection=on_completion_reflection,
        ),
        DeactivateSkillTool(
            executor,
            on_completion_reflection=on_completion_reflection,
        ),
        UpdateWorkflowStepsTool(executor),
        SkipStagesTool(executor),
        UnskipStagesTool(executor),
        MarkStagesCompletedTool(executor),
        ListSkillsTool(executor),
        RunSkillScriptTool(executor),
        GetSkillReferenceTool(executor),
    ]
