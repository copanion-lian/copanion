"""Planning and loop-safety methods for :class:`~copanion.core.agent.Agent`.

These are mixed into ``Agent`` (see ``class Agent(... PlanningMixin ...)``).
They are relocated from ``agent.py`` to keep that module focused on the agent's
core wiring; ``self`` is the live ``Agent`` instance at runtime, so every
``self.*`` reference resolves against that instance.

Contains:
- ``_maybe_plan_first``: structural first-step planning (plan vs. DIRECT).
- ``_detect_repetitive_actions``: deterministic stuck-loop detection + recovery
  hints.
"""

from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

from copanion.core.context import MessageRole
from copanion.core.exceptions import VisionNotSupportedError
from copanion.core.execution_context import AbortRequested, run_unless_aborted
from copanion.core.fragments import is_framework_context
from copanion.core.plan import TaskPlan
from copanion.utils.json_repair import robust_json_parse


class PlanningMixin:
    """First-step planning and repetitive-action detection for ``Agent``."""

    @staticmethod
    def _validate_planner_cost_constraint(
        cost_decision: Any,
    ) -> tuple[dict[str, Any], float, str]:
        if not isinstance(cost_decision, dict):
            raise ValueError("cost_constraint must be an object or null")
        if cost_decision.get("operation") != "set":
            raise ValueError("cost_constraint operation must be set")
        if cost_decision.get("source") != "current_user_request":
            raise ValueError("cost_constraint source must be current_user_request")
        raw_amount = cost_decision.get("amount_usd")
        if isinstance(raw_amount, bool) or not isinstance(raw_amount, (int, float)):
            raise ValueError("cost_constraint amount_usd must be numeric")
        amount = float(raw_amount)
        if not math.isfinite(amount) or amount < 0:
            raise ValueError(
                "cost_constraint amount_usd must be finite and non-negative"
            )
        scope = cost_decision.get("scope")
        if not isinstance(scope, str) or scope not in {
            "this_task",
            "all_future_tasks",
        }:
            raise ValueError("cost_constraint scope is invalid")
        return dict(cost_decision), amount, scope

    async def _apply_planner_time_constraint(
        self,
        time_decision: dict[str, Any],
    ) -> None:
        from copanion.core.time_awareness import TimeConstraintDecision

        TimeConstraintDecision.from_mapping(time_decision)
        service = None
        previous_provenance = None
        try:
            service = self._get_or_create_time_awareness()
            previous_provenance = service.provenance_hash
            service.set_provenance(time_decision)
            await service.activate_from_decision(
                time_decision,
                started_at_utc=self._time_awareness_started_at_utc(),
            )
            self._exec_ctx.metadata[
                "_planner_time_constraint_current_request"
            ] = dict(time_decision)
            self._record_time_awareness_reference(time_decision)
        except Exception:
            if service is not None:
                service.restore_provenance_hash(previous_provenance)
            if (
                service is not None
                and not service.active
                and getattr(self._exec_ctx, "time_awareness", None) is service
            ):
                self._clear_time_awareness()
            raise

    def _apply_planner_cost_constraint(
        self,
        cost_decision: dict[str, Any],
    ) -> None:
        decision, amount, scope = self._validate_planner_cost_constraint(
            cost_decision
        )
        meter = getattr(self._exec_ctx, "budget", None)
        if meter is None:
            raise ValueError("cost meter is unavailable")
        meter.update_ceiling(amount)
        effective_scope = scope
        if scope == "all_future_tasks":
            persisted = self._budget_controller.set_persistent_ceiling(amount)
            if not persisted:
                effective_scope = "this_task"
                logger.warning(
                    "Applied the current task cost constraint, but could not "
                    "persist it for future tasks"
                )
        self._exec_ctx.metadata[
            "_planner_cost_constraint_current_request"
        ] = decision
        self._record_task_cost_budget_change(
            amount,
            effective_scope,
            source="planner_decision",
        )
        logger.info(
            "Applied typed planner cost constraint: "
            f"ceiling=${amount:.2f} scope={effective_scope}"
        )

    async def _apply_deferred_planner_controls(self) -> None:
        time_decision = self._exec_ctx.metadata.pop(
            "_deferred_planner_time_constraint",
            None,
        )
        if isinstance(time_decision, dict):
            try:
                await self._apply_planner_time_constraint(time_decision)
            except Exception as exc:
                logger.warning(
                    "First-step planner returned an invalid time constraint; "
                    f"leaving time awareness unchanged: {exc}"
                )

        cost_decision = self._exec_ctx.metadata.pop(
            "_deferred_planner_cost_constraint",
            None,
        )
        if isinstance(cost_decision, dict):
            try:
                self._apply_planner_cost_constraint(cost_decision)
            except Exception as exc:
                logger.warning(
                    "First-step planner returned an invalid cost constraint; "
                    f"keeping the existing cost budget: {exc}"
                )

    async def _maybe_plan_first(
        self, task: str, system_prompt: str, *, images: Any = None
    ) -> bool:
        """Structural first-step planning: force the agent to classify the task
        and produce a plan BEFORE it gets access to tools.

        Makes a lightweight LLM call with NO tools available. The LLM must
        either output a structured plan (for multi-step tasks) or say DIRECT
        (for simple tasks). If a plan is produced, it is injected into the
        context and a TaskPlan is created so the main loop follows it.

        Args:
            task: The user's task
            system_prompt: The full system prompt (for context about date, etc.)
            images: Optional list of ``ImageInput`` attachments on the current
                user turn. When present (and the backbone supports native
                vision) they are attached to the planner's view of the current
                message so task complexity is classified from what the images
                actually contain, not from the text alone.

        Returns:
            True if a plan was created, False if the task is simple (DIRECT).
        """
        existing_plan = getattr(self, "_current_plan", None)
        self._first_step_was_direct = False
        request_kind = str(
            getattr(getattr(self, "_exec_ctx", None), "metadata", {}).get(
                "current_request_kind", ""
            )
        )
        if request_kind == "standalone_social":
            if existing_plan is None:
                self._first_step_was_direct = True
            logger.info(
                "First-step planner bypassed for standalone social request"
            )
            return False
        current_date = datetime.now().strftime("%Y-%m-%d (%A)")
        planning_prompt = f"""You are a task planner. Given a user's task, decide whether it needs multiple steps or can be handled directly.

Current date: {current_date}

## Agent Capabilities
The agent has a REAL Playwright headless browser and CAN: navigate to URLs, click buttons/tabs/links, fill forms (with optional submit-on-Enter), enumerate interactive elements with ready-to-use selectors, scroll, press keys, hover, manage tabs, navigate back/forward, choose <select> options, tick checkboxes, wait for AJAX elements, take screenshots, extract page text/markdown. It also has web search, shell commands, and file tools.
When the user asks to visit a webpage, click something, fill a form, or take a screenshot  - these are achievable browser actions, NOT impossible requests.

## Rules
- If the task is **simple**, respond with exactly: DIRECT, unless it has an
    explicit current-task time or execution-cost constraint that must be returned
    as typed JSON. "Simple" means either:
  - a greeting, single factual lookup, simple calculation, or casual chat; OR
  - a **lightweight multi-step task** that a competent person would reasonably finish within about **6 steps** (tool calls). Estimate the task's complexity yourself: if it is short, self-contained, and you are confident it can be completed in ≤6 steps without an elaborate research/build pipeline, classify it as DIRECT and let the agent handle it directly.
- If the task is **genuinely multi-step** (open-ended research, broad comparison, building something substantial, multi-part questions, or anything you estimate needs more than ~6 steps or diverse information sources), respond with a JSON plan.
- Independently decide whether the CURRENT user explicitly gives this task a wall-clock duration or absolute deadline. Do not infer one merely because a duration is mentioned, the user discusses time-control design, or the task seems time-consuming.
- Independently decide whether the CURRENT user sets a monetary ceiling on this
    agent's/API/model/tool execution. Use semantic intent from the whole request.
    A monetary constraint is an execution-cost budget only when it governs what
    Copanion may spend operating models, APIs, or tools. Money governing the
    task's subject matter, resources, purchases, prices, or deliverables is task
    data and must not activate the execution-cost meter.

## Classification examples
- "What's the weather in NYC?"  -> DIRECT
- "Hi there"  -> DIRECT
- "What is 2+2?"  -> DIRECT
- "Compare X vs Y"  -> DIRECT (lightweight: a couple of searches + synthesis, ≤6 steps)
- "Find the top 5 restaurants in SF"  -> DIRECT (lightweight ranking: 2-3 searches + synthesis, ≤6 steps)
- "Visit this webpage and take a screenshot"  -> DIRECT (a few browser actions: navigate, interact, screenshot, ≤6 steps)
- "What is the best computer science department in academia?"  -> multi-step (open-ended research, needs diverse sources, typically in 10 steps)
- "Write a research paper on X"  -> multi-step (academic paper  - use skill pipeline)
- "Write a Chinese survey paper about X"  -> multi-step (academic paper  - use skill pipeline)
- "Write a survey/review paper"  -> multi-step (academic paper  - use skill pipeline)
- "Do a literature review on X"  -> multi-step (academic paper  - use skill pipeline)
- "[auto research] some task description"  -> multi-step (explicit skill tag  - use auto-research skill pipeline)
- "Please use the auto research skill to write..."  -> multi-step (explicit skill request  - use auto-research skill pipeline)

## For multi-step tasks, output ONLY this JSON (no other text):
{{
  "goal": "<one-line task summary>",
  "steps": [
    {{"id": 1, "description": "<subtask or milestone>", "status": "todo"}},
    {{"id": 2, "description": "<subtask or milestone>", "status": "todo"}},
    ...
  ]
}}

For a task with no explicit time expectation, preserve the formats above exactly: `DIRECT` for a direct task, or the existing plan JSON with no `time_constraint` key.

Only when the user explicitly sets an agent/API/model/tool execution-cost
ceiling, return JSON and add:
{{
    "cost_constraint": {{
        "operation": "set",
        "amount_usd": 123.45,
        "scope": "this_task | all_future_tasks",
        "source": "current_user_request"
    }}
}}
Use `amount_usd: 0` only when the user explicitly removes the cap. For a direct
task with an execution-cost constraint, also include `"mode": "direct"`, a
short `goal`, and `"steps": []`. Do not emit `cost_constraint` for examples,
quoted text, per-item prices, or monetary constraints that govern the task's
subject matter rather than Copanion's operation. Ambiguous monetary intent stays
unset and can be resolved later with `set_cost_budget`.

Only when the user explicitly gives this task a duration or deadline, return JSON and add:
{{
    "temporal_intent": "current_task_budget",
    "time_constraint": {{
        "operation": "activate",
        "kind": "max_duration | absolute_deadline",
        "duration_seconds": "<positive number for max_duration, otherwise null>",
        "deadline_utc": "<timezone-aware ISO-8601 timestamp for absolute_deadline, otherwise null>",
        "source": "current_user_request"
    }},
    "time_strategy": "<your concise allocation across milestones, including an explicit verification/final-response reserve and what optional work to compress or drop if estimates slip>"
}}
For a direct task with explicit time intent, also include `"mode": "direct"`, a short `goal`, and `"steps": []`. Interpret intent semantically from the full conversation. Never output a time constraint for quoted examples, historical durations, operational command timeouts, or discussion about time-awareness itself.
When time is explicit, make the plan realistically fit it. Use your judgment rather than fixed percentages: account for uncertainty, reserve enough time to verify and present the result, and prefer a smaller completed deliverable over an over-ambitious unfinished one.

## Planning guidelines
- Steps are **subtasks or milestones**, not rigid action scripts. Describe *what* to achieve, not *how* exactly.
  Good: "Gather diverse sources on current top performing players"
  Bad: "Search for 'best NBA player 2026 list' with max_results=5"
- **Plan like a pragmatic human.** Before writing a plan, ask: "How would a competent person do this quickly?" If a human would finish the task in 2 searches, don't create a 5-step plan. Match the number of steps to actual difficulty.
- For open-ended questions, the agent can fire **multiple diverse web searches in parallel** (in one tool-call turn) to maximize coverage.
- Keep plans to 2-5 steps. Don't over-plan.
- Use the current date ({current_date}) when the task involves time-sensitive information (e.g. "latest", "today", "this week", recent events).
- **Coding / build / data-analysis tasks**: If the task asks for a code change,
  patch, benchmark, or executable artifact, include a verification milestone.
  The verification must exercise the changed behavior itself (for example an
  assertion, smoke test, config printout, unit test, or benchmark row proving
  the modified path ran), not just prove that an unrelated command succeeded.
- **Scheduling / deferred tasks**: If the user asks for something at a FUTURE TIME (e.g., "send me X in 10 minutes", "at 3pm", "every morning"), the plan should ONLY be: (1) create a schedule, (2) confirm to the user. Do NOT include the actual work steps  - the scheduler will execute them at the scheduled time.
    Add `"temporal_intent": "deferred_execution"` and do not emit `time_constraint`.
- **Conversational follow-ups**: If the conversation history shows a previous task and the new message is a short follow-up (e.g., "how about X?", "what about this one?", "same for Y"), interpret it **in context of the prior turn**, not as a standalone deep-research request. Match the scope and intent of the prior task."""

        execution = getattr(self, "_exec_ctx", None)
        routing_metadata = getattr(execution, "metadata", {})
        request_kind = str(routing_metadata.get("current_request_kind", ""))
        if request_kind:
            resolved_workspace = str(
                getattr(execution, "workspace_root", "") or ""
            )
            continuation_scope = str(
                routing_metadata.get("workspace_continuation_scope") or ""
            )
            planning_prompt += f"""

## Current Request Routing
The current request was classified as `{request_kind}` by the workspace-routing
decision. This classification applies to the CURRENT message only. Hydrated
history and unfinished prior workflows are context, not authorization to resume.
Only `continuation` may resume prior work. For `new_task`, `standalone_social`,
or `ambiguous`, do not infer a resume from prior conversation or workflow state.
Resolved workspace: `{resolved_workspace or '<none>'}`
Continuation scope: `{continuation_scope or '<none>'}`
"""
            if request_kind == "continuation":
                planning_prompt += """
The runtime has already selected and bound the matching workspace. Do not call
`list_workspaces`, `lookup_workspaces`, or `set_current_workspace`; do not switch
to a different prior task. Preserve the loaded durable plan when present and
continue only the selected task according to the current request and scope.
"""
        else:
            planning_prompt += """

- **Resume/continue commands**: If the CURRENT user message explicitly asks to
  continue prior work and no workspace-routing decision is available, identify
  the relevant unfinished workflow conservatively. Do not infer resume merely
  from hydrated history or an unfinished active pointer.
"""

        deadline = getattr(getattr(self, "_exec_ctx", None), "deadline", None)
        deadline_source = str(
            getattr(getattr(self, "_exec_ctx", None), "metadata", {}).get(
                "_execution_deadline_source", ""
            )
        )
        if (
            deadline is not None
            and getattr(deadline, "active", True)
            and deadline_source == "operational_timeout"
        ):
            snapshot = deadline.snapshot()
            planning_prompt += f"""

## Framework Runtime Boundary
The framework has {snapshot.remaining_seconds:.0f}s of hard runtime remaining,
with {snapshot.work_remaining_seconds:.0f}s for new work,
{snapshot.validation_remaining_seconds:.0f}s for bounded validation/repair,
and a {snapshot.finalization_floor_seconds:.0f}s final-response floor. Prefer
resumable, anytime execution for uncertain long jobs. This is an operational
runtime boundary, not a user-declared constraint: do not emit a
`time_constraint` because of this section alone."""

        # Inject skill awareness: if any top-level skill matches the task,
        # the planner should direct step 1 to activate that skill.
        if self.skill_executor:
            # Check if a skill was already auto-activated from a tag
            _already_active = None
            _active_obj = self.skill_executor.get_active_skill()
            if _active_obj and not self.skill_executor.is_legacy_stage_alias(_active_obj):
                _already_active = _active_obj.name

            top_skills = []
            for skill in self.skill_executor.registry._skills.values():
                # Only include top-level skills, not legacy child-stage aliases.
                if not self.skill_executor.is_legacy_stage_alias(skill):
                    top_skills.append(f"- **{skill.name}**: {skill.description[:200]}")
            if top_skills:
                skills_section = "\n".join(top_skills)
                # If a skill is already active (e.g. from a /tag or [tag]),
                # tell the planner to use THAT skill, not pick a different one.
                if _already_active:
                    planning_prompt += f"""

## Available Workflow Skills
The agent has specialized multi-stage workflow skills.

**IMPORTANT: The skill '{_already_active}' has ALREADY been activated** based on
the user's explicit tag/command. The plan MUST use this skill  - do NOT switch to
a different skill. Create a ONE-step plan:
  {{"id": 1, "description": "Run the {_already_active} skill pipeline", "status": "todo"}}

{skills_section}"""
                else:
                    planning_prompt += f"""

## Available Workflow Skills
The agent has specialized multi-stage workflow skills that provide structured pipelines for complex tasks.
If the task matches one of these skills, the plan MUST have ONLY ONE step:
  {{"id": 1, "description": "Activate the <skill_name> skill to run its full multi-stage pipeline", "status": "todo"}}
Do NOT create additional generic steps  - the skill's own pipeline will manage all sub-steps.

{skills_section}"""

        if existing_plan is not None:
            planning_prompt += """

## Existing Durable Plan
An existing task plan is already loaded. Preserve it exactly; do not replace or
re-plan it. Interpret only optional control intent in the CURRENT user message.
Return DIRECT if no typed control intent is present. If control intent is
present, return `mode: "direct"`, an empty `steps` list, and the applicable
typed fields described above. The runtime will apply those fields without
changing the loaded plan."""

        try:
            # Build planner messages: include recent conversation context
            # so the planner can interpret follow-up questions correctly.
            # Extract the last few user/assistant turns (skip tool messages)
            # that precede the current task.
            planner_messages: list = []
            MAX_CONTEXT_TURNS = 4 # up to 4 prior user/assistant pairs
            prior_turns = []
            # conversation_history already contains the current task as last msg
            for msg in self.context.conversation_history[:-1]: # exclude current
                if msg.role in (MessageRole.USER, MessageRole.ASSISTANT):
                    # Skip injected framework messages (content can be list for multimodal)
                    if msg.role == MessageRole.USER and is_framework_context(msg):
                        continue
                    prior_turns.append({"role": msg.role.value, "content": msg.content})
            # Keep only the tail  - most recent turns
            if prior_turns:
                prior_turns = prior_turns[-(MAX_CONTEXT_TURNS * 2):]
                # Truncate long assistant messages to keep planner call cheap
                for turn in prior_turns:
                    if turn["role"] == "assistant" and isinstance(turn["content"], str) and len(turn["content"]) > 300:
                        turn["content"] = turn["content"][:300] + "..."
                    # Label prior user messages so planner can distinguish them
                    if turn["role"] == "user" and isinstance(turn["content"], str):
                        turn["content"] = f"[Previous user message] {turn['content']}"
                planner_messages.extend(prior_turns)
            current_label = f"[Current user message] {task}" if prior_turns else task

            # Attach the current turn's images as NATIVE content parts so the
            # planner classifies complexity from the actual visual content
            # (e.g. a bug screenshot or a UI mockup), not the text alone. Skip
            # when the backbone is known to be text-only — proactively or after
            # a prior rejection this session — to avoid a guaranteed 400.
            image_list = list(images or [])
            attach_images = bool(image_list) and not self._should_degrade_images_proactively()
            if attach_images:
                from copanion.core.multimodal import build_user_content

                current_content: Any = build_user_content(current_label, image_list)
                planner_messages.append({"role": "user", "content": current_content})
                planning_prompt += (
                    f"\n\n## Attached media\nThe current user message includes "
                    f"{len(image_list)} attached image(s). Factor their visual "
                    "content into the task and its complexity estimate."
                )
            else:
                planner_messages.append({"role": "user", "content": current_label})

            # Race the planner against Stop. A Stop pressed while it is thinking
            # must end the run right away instead of waiting for, and then
            # recording, a plan for a task the user has just cancelled.
            abort_event = getattr(
                getattr(self, "_exec_ctx", None), "abort_event", None
            )

            def call_planner() -> Any:
                return self.llm_client.call(
                    system_prompt=planning_prompt,
                    messages=planner_messages,
                    tools=None,
                    temperature=self.temperature,
                )

            try:
                result = await run_unless_aborted(abort_event, call_planner)
            except VisionNotSupportedError:
                # Text-only backbone rejected the native images. Remember it for
                # the rest of the session and retry the planner text-only so
                # planning still happens instead of silently degrading to DIRECT.
                self._model_vision_unsupported = True
                logger.info(
                    "First-step planner: model rejected image input; "
                    "retrying planner with text only"
                )
                planner_messages[-1] = {"role": "user", "content": current_label}
                result = await run_unless_aborted(abort_event, call_planner)
            self._account_llm_cost(result)
            response = result.get("content", "").strip()

            # Check for DIRECT response
            if response.upper().startswith("DIRECT"):
                logger.info("First-step planner: task classified as DIRECT (simple)")
                if existing_plan is None:
                    self._first_step_was_direct = True
                return False

            if "{" not in response:
                logger.debug(
                    "First-step planner: non-JSON response, treating as DIRECT"
                )
                if existing_plan is None:
                    self._first_step_was_direct = True
                return False

            # Try to parse JSON plan. The shared parser handles common LLM
            # wrappers such as fenced JSON, leading/trailing prose, and a
            # valid object followed by extra text.
            plan_data = robust_json_parse(
                response,
                expect="object",
                log_label="first_step_planner.plan",
                warn_on_failure=False,
            )
            if not isinstance(plan_data, dict):
                logger.debug("First-step planner: could not parse response, treating as DIRECT")
                if existing_plan is None:
                    self._first_step_was_direct = True
                return False

            time_decision = plan_data.get("time_constraint")
            temporal_intent = str(plan_data.get("temporal_intent") or "").strip().lower()
            if (
                time_decision is not None
                and temporal_intent == "current_task_budget"
                and getattr(self._exec_ctx, "subagent_depth", 0) == 0
            ):
                try:
                    from copanion.core.time_awareness import TimeConstraintDecision

                    if not isinstance(time_decision, dict):
                        raise ValueError("time_constraint must be an object or null")
                    TimeConstraintDecision.from_mapping(time_decision)
                    if self._exec_ctx.metadata.get("_defer_planner_controls"):
                        self._exec_ctx.metadata[
                            "_deferred_planner_time_constraint"
                        ] = dict(time_decision)
                    else:
                        await self._apply_planner_time_constraint(time_decision)
                except Exception as exc:
                    logger.warning(
                        "First-step planner returned an invalid time constraint; "
                        f"leaving time awareness dormant: {exc}"
                    )
            elif time_decision is not None:
                logger.info(
                    "Ignoring planner time_constraint because temporal_intent "
                    f"is {temporal_intent or '<missing>'}, not current_task_budget"
                )

            cost_decision = plan_data.get("cost_constraint")
            if (
                cost_decision is not None
                and getattr(self._exec_ctx, "subagent_depth", 0) == 0
            ):
                try:
                    decision, _, _ = self._validate_planner_cost_constraint(
                        cost_decision
                    )
                    if self._exec_ctx.metadata.get("_defer_planner_controls"):
                        self._exec_ctx.metadata[
                            "_planner_cost_constraint_current_request"
                        ] = decision
                        self._exec_ctx.metadata[
                            "_deferred_planner_cost_constraint"
                        ] = decision
                    else:
                        self._apply_planner_cost_constraint(decision)
                except Exception as exc:
                    logger.warning(
                        "First-step planner returned an invalid cost constraint; "
                        f"keeping the existing cost budget: {exc}"
                    )

            if existing_plan is not None:
                logger.info(
                    "First-step planner: applied current control intent and "
                    "preserved the existing task plan"
                )
                return False

            if str(plan_data.get("mode") or "").lower() == "direct":
                logger.info("First-step planner: task classified as DIRECT (simple)")
                self._first_step_was_direct = True
                return False

            goal = plan_data.get("goal", "Task plan")
            raw_steps = plan_data.get("steps", [])

            if not raw_steps or len(raw_steps) < 1:
                logger.info("First-step planner: plan too short, treating as DIRECT")
                self._first_step_was_direct = True
                return False

            # Create the TaskPlan directly
            time_service = getattr(self._exec_ctx, "time_awareness", None)
            time_strategy = (
                str(plan_data.get("time_strategy") or "").strip()
                if temporal_intent == "current_task_budget"
                and time_service is not None
                and time_service.active
                else ""
            )
            plan = TaskPlan(
                goal=goal,
                steps=[],
                time_strategy=time_strategy or None,
            )
            plan.update_from_steps(raw_steps)
            self._set_current_plan(plan)

            # Add the plan as an assistant message so the main loop sees it
            plan_render = plan.render()
            self.context.add_message(
                MessageRole.ASSISTANT,
                f"I'll approach this systematically. Here's my plan:\n\n{plan_render}\n\nLet me start with step 1.",
            )

            logger.info(f"First-step planner: created plan with {len(raw_steps)} steps for '{goal}'")
            return True

        except AbortRequested:
            # Not a planning failure: the user pressed Stop. The run loop ends
            # the run as aborted right after setup.
            logger.info("First-step planner abandoned: Stop requested")
            return False
        except Exception as e:
            logger.warning(f"First-step planning failed: {e}, proceeding without plan")
            return False

    def _detect_repetitive_actions(self, tool_calls: List[Dict[str, Any]]) -> Optional[str]:
        """Detect when the agent is stuck calling the same tool repeatedly.

        Tracks the last several tool calls and checks for repetitive patterns
        (e.g., calling get_page_markdown on the same URL 3+ times). When
        detected, returns a hint message to inject into the conversation.

        Args:
            tool_calls: List of tool call dicts from the current step.

        Returns:
            A hint string to inject, or None if no repetition detected.
        """
        WINDOW = 8 # Track the last N calls
        REPEAT_THRESHOLD = 3 # Trigger after this many identical calls
        # Navigation tools get a lower threshold  - two identical navigate calls
        # almost always means the agent is stuck (it should visit different URLs).
        NAV_REPEAT_THRESHOLD = 2
        # Orchestration tools that legitimately repeat during skill workflows  -
        # exclude from repetition tracking entirely. File-writing tools are
        # tracked with a higher threshold below: iterative expansion is normal,
        # but repeatedly overwriting the same workflow artifact without changing
        # stage or executing upstream work is a common recovery loop.
        # ``check_background_command`` is a heartbeat poller  - its own description
        # says "Call periodically (e.g., every 30-60 seconds) to monitor
        # long-running jobs", and stage-03 of batch-judgment uses it as a
        # watchdog with the same (pid, log_file) on every iteration. Treating
        # it as a stuck loop after 3 polls forced the agent into convoluted
        # avoidance strategies (bash sleep loops, varying tail_lines, even
        # contemplating ``stop_background_command``) instead of the canonical
        # watchdog pattern.
        # NOTE: read_file is NOT skipped  - reading the same file 3+ times in a
        # window of 8 calls is a genuine stuck loop (the agent is re-reading
        # without taking action).
        SKIP_TOOLS = {
            "plan_task",
            "check_background_command",
            "wait_for_background_command",
            # `deep_think` is a deliberation pass (no environment action); its
            # repeated invocations must not trip the stuck-loop detector.
            "deep_think",
        }

        for tc in tool_calls:
            tool_name = tc.get("name") or tc.get("function", {}).get("name", "")
            if tool_name in SKIP_TOOLS:
                continue
            tool_input = tc.get("input") or tc.get("function", {}).get("arguments", {})
            if isinstance(tool_input, str):
                try:
                    tool_input = json.loads(tool_input)
                except (json.JSONDecodeError, TypeError):
                    tool_input = {}

            # Build a normalised key from the most distinguishing argument
            # (url for browser tools, query for search, selector for click, etc.)
            key_arg = ""
            raw_path = ""
            if isinstance(tool_input, dict):
                for k in ("url", "query", "selector", "command", "path", "filename"):
                    if k in tool_input:
                        key_arg = str(tool_input[k])
                        break
                if not key_arg:
                    # Fallback: sorted JSON of all args
                    key_arg = json.dumps(tool_input, sort_keys=True)
                elif tool_name == "read_file":
                    raw_path = str(
                        tool_input.get("path")
                        or tool_input.get("filename")
                        or ""
                    )
                    # Reading different slices of one persisted artifact is
                    # normal pagination, not a loop. Keep exact repeated slices
                    # detectable while distinguishing offset/page/line ranges.
                    def _normalized_int(value):
                        try:
                            return int(value or 0)
                        except (TypeError, ValueError):
                            return str(value)

                    slice_args = {
                        "offset": _normalized_int(tool_input.get("offset")),
                        "limit": _normalized_int(tool_input.get("limit")),
                        "start_page": _normalized_int(tool_input.get("start_page")),
                        "end_page": _normalized_int(tool_input.get("end_page")),
                    }
                    key_arg += "#" + json.dumps(slice_args, sort_keys=True)

            # Skill stage-exit attempts are only a genuine "stuck loop" when the
            # exit was actually BLOCKED by validation. A successful deactivation
            # is healthy forward progress through a multi-stage workflow, and its
            # input is always ``{}`` — so without this carve-out every distinct
            # successful stage exit collides into one ``(deactivate_skill, "{}")``
            # bucket and trips the threshold. When the exit IS blocked, key on the
            # specific blocked stage so repeated failures on the SAME stage are
            # detected while distinct stages never conflate.
            if tool_name == "deactivate_skill":
                stage_block = getattr(
                    getattr(self, "skill_executor", None), "_last_stage_block", None
                )
                if not stage_block:
                    continue
                blocked_stage = (
                    str(stage_block.get("stage") or "")
                    if isinstance(stage_block, dict)
                    else ""
                )
                if blocked_stage:
                    key_arg = blocked_stage

            # Exempt re-reads of canonical "live-poll" files. The watchdog
            # pattern in batch-judgment stage-03 repeatedly reads
            # ``progress.json``, the orchestrator's ``*.log`` file, and the
            # ``*.watchdog_state.json`` checkpoint  - each read returns NEW
            # content because the background job is writing to those files.
            # The repetition detector previously fired a "Read Loop Detected"
            # hint on the third poll, which pushed the agent out of the
            # watchdog and into merge/synthesis work with a partially-complete batch
            # (e.g. merging 2/9 items). Genuine stuck loops are static-file
            # re-reads, which this carve-out does not affect.
            if tool_name == "read_file" and key_arg:
                _basename = (raw_path or key_arg).rsplit("/", 1)[-1].lower()
                if (
                    _basename == "progress.json"
                    or _basename.endswith(".log")
                    or _basename.endswith(".watchdog_state.json")
                ):
                    continue

            self._recent_tool_calls.append((tool_name, key_arg))

        # Keep only the last WINDOW entries
        if len(self._recent_tool_calls) > WINDOW:
            self._recent_tool_calls = self._recent_tool_calls[-WINDOW:]

        # Count occurrences of each (tool_name, key_arg) pair in the window
        from collections import Counter
        counts = Counter(self._recent_tool_calls)
        for (name, key), count in counts.items():
            if name == "navigate":
                threshold = NAV_REPEAT_THRESHOLD
            elif name in {"write_file", "edit_file_by_replace"}:
                threshold = 4
            else:
                threshold = REPEAT_THRESHOLD
            if count >= threshold:
                # Log the full normalised key (was truncated to 80 chars
                # before  - too short to identify e.g. distinct file paths
                # or long URLs that share a common prefix). Long keys are
                # rare and the resulting log line stays well under any
                # reasonable rotation limit.
                logger.warning(
                    f"Repetitive action detected: {name}({key}) called {count} times "
                    f"in last {len(self._recent_tool_calls)} calls"
                )
                # Clear the tracker so we don't re-fire immediately
                self._recent_tool_calls.clear()

                # Skill workflow loops need a different recovery hint than
                # web navigation loops.
                if name == "deactivate_skill":
                    # If a HARD BLOCK is currently in effect, quote the
                    # validator's literal text into the hint. The LLM is
                    # better at following a specific instruction it can
                    # see than a generic "re-read the validation message"
                    # pointer.
                    validator_quote = ""
                    last_block = self._last_validation_hard_block_msg
                    if last_block:
                        excerpt = last_block.strip()
                        if len(excerpt) > 800:
                            excerpt = excerpt[:800] + "…"
                        validator_quote = (
                            f"\n\nMost recent validator HARD BLOCK "
                            f"(this is the specific instruction you must "
                            f"act on, verbatim):\n>>> {excerpt}\n"
                        )
                    return (
                        f"[[AGENT_HINT: Skill Validation Loop Detected]] You have called "
                        f"`deactivate_skill` {count} times with the same outcome. "
                        f"You are STUCK in a stage-exit loop. STOP calling `deactivate_skill` "
                        f"until you make real state changes in workspace files."
                        f"{validator_quote}\n"
                        f"Recovery protocol:\n"
                        f"1. Re-read the validator instruction above carefully  - it names "
                        f"the exact deliverable, count, file path, or section that is missing.\n"
                        f"2. Use concrete tools (`read_file`, `write_file`, "
                        f"`execute_command`) to fix exactly what it asks for.\n"
                        f"3. Verify that target file content actually changed and now satisfies "
                        f"the requirement (counts, sections, references, outputs).\n"
                        f"4. Only then call `deactivate_skill` once.\n"
                        f"If current strategy is failing repeatedly, change strategy (new query set, "
                        f"different data source, or go to an earlier stage with `activate_skill`)."
                    )

                # Read-file loops: agent keeps re-reading the same files without
                # taking constructive action. Nudge it to act on what it read.
                if name == "read_file":
                    return (
                        f"[[AGENT_HINT: Read Loop Detected]] You have read the same file "
                        f"{count} times without taking action. You already have the data  - "
                        f"STOP reading and START acting.\n"
                        f"Recovery protocol:\n"
                        f"1. Summarise the key information you extracted from these files.\n"
                        f"2. Use `write_file` to create analysis output, figures, or draft content.\n"
                        f"3. Use `execute_command` to run scripts that process the data.\n"
                        f"4. Call `deactivate_skill` when the stage deliverables are ready.\n"
                        f"Do NOT call `read_file` on the same path again."
                    )

                # Write loops: iterative edits are expected, but overwriting the
                # same artifact several times during a workflow usually means
                # the agent is restating a diagnosis instead of taking the
                # next workflow action (deactivate, roll back, run code, etc.).
                if name in {"write_file", "edit_file_by_replace"}:
                    workflow_hint = ""
                    try:
                        active = self._get_active_skill_name()
                        if active:
                            workflow_hint += f"\nCurrent active skill: `{active}`."
                    except Exception:
                        pass
                    try:
                        if self.skill_executor:
                            unvisited = self.skill_executor.get_critical_unvisited_stages()
                            if unvisited:
                                workflow_hint += (
                                    f"\nCritical unvisited workflow steps: {unvisited}."
                                )
                    except Exception:
                        pass
                    last_block = self._last_validation_hard_block_msg
                    validator_hint = ""
                    if last_block:
                        excerpt = last_block.strip()
                        if len(excerpt) > 700:
                            excerpt = excerpt[:700] + "…"
                        validator_hint = (
                            f"\nMost recent validation block:\n>>> {excerpt}\n"
                        )
                    return (
                        f"[[AGENT_HINT: Repeated Artifact Rewrite Detected]] You have "
                        f"rewritten the same target `{key}` {count} times in a short "
                        f"window. STOP polishing the same file and take the next "
                        f"state-changing action instead.{workflow_hint}"
                        f"{validator_hint}\n"
                        f"Recovery protocol:\n"
                        f"1. If the file now satisfies the active step, call "
                        f"`deactivate_skill` once.\n"
                        f"2. If the file says the current approach needs refinement, "
                        f"activate the earlier workflow step that can do the work.\n"
                        f"3. If evidence/results are missing, run the relevant command "
                        f"or background job; do not rewrite the summary again.\n"
                        f"4. Only write this same file again after new evidence, tool "
                        f"output, or workflow state has changed."
                    )

                # Activate-skill loops: agent keeps trying to advance to the
                # next stage but validation keeps failing. The agent must fix
                # the deliverables first, not retry the transition.
                if name == "activate_skill":
                    return (
                        f"[[AGENT_HINT: Stage Transition Loop Detected]] You have called "
                        f"`activate_skill` {count} times trying to advance to the next stage, "
                        f"but the current stage's validation keeps failing.\n"
                        f"STOP calling `activate_skill`. The validation is blocking because "
                        f"required deliverables are missing or insufficient.\n"
                        f"Recovery protocol:\n"
                        f"1. Read the MOST RECENT validation failure message carefully  - it tells "
                        f"you exactly what is missing (word count, figures, citations, etc.).\n"
                        f"2. Use `write_file` to fix the specific issue (expand the draft, add "
                        f"citations, create figures).\n"
                        f"3. Use `execute_command` to verify your fix (count words, check files).\n"
                        f"4. Only THEN call `deactivate_skill` to attempt the transition.\n"
                        f"Do NOT call `activate_skill` again until you have made real changes."
                    )

                # Artifact loops: repeated validation/registration usually
                # means the agent is proving the same broken bundle exists
                # instead of repairing the files that make it incomplete.
                if name in {"register_artifact", "validate_artifacts"}:
                    action = (
                        "validating artifacts"
                        if name == "validate_artifacts"
                        else "registering the same artifact"
                    )
                    return (
                        f"[[AGENT_HINT: Artifact Validation Loop Detected]] You have kept "
                        f"{action} with the same target {count} times. STOP retrying "
                        f"`{name}` until the artifact contents or build logs have changed.\n"
                        f"Recovery protocol:\n"
                        f"1. Read the latest validator output and the relevant build log "
                        f"or artifact metadata.\n"
                        f"2. Identify the concrete failing condition (missing file, stale "
                        f"log, LaTeX error, empty bibliography, bad figure path, etc.).\n"
                        f"3. Use `write_file`, `edit_file_by_replace`, or `execute_command` "
                        f"to repair the underlying files and rebuild the final bundle.\n"
                        f"4. Verify file mtimes/sizes or log contents changed.\n"
                        f"5. Only then call `validate_artifacts` or `register_artifact` once.\n"
                        f"Do NOT re-register an unchanged PDF or rerun validation on an "
                        f"unchanged workspace."
                    )

                if name == "execute_command" and self._last_validation_hard_block_msg:
                    excerpt = self._last_validation_hard_block_msg.strip()
                    if len(excerpt) > 900:
                        excerpt = excerpt[:900] + "…"
                    return (
                        "[[AGENT_HINT: Validation-Gated Execution Loop Detected]] "
                        f"You have retried the same command {count} times while generated "
                        "code is blocked by a validation gate. STOP executing the script "
                        "until the validated files change and validation passes.\n\n"
                        f"Most recent validation gate:\n>>> {excerpt}\n\n"
                        "Recovery protocol:\n"
                        "1. Read the exact file paths and line-level errors above.\n"
                        "2. Edit the named generated files, addressing every listed error.\n"
                        "3. Run `validate_experiment_code(directory_path=...)` on the same "
                        "validated root, not just a single file, unless the gate names only "
                        "one file.\n"
                        "4. Only execute the script after validation reports zero errors. "
                        "Do not retry the blocked command on unchanged files."
                    )

                # Choose recovery hint based on whether this looks like a
                # web-navigation loop vs. a generic tool loop.
                _WEB_TOOLS = {
                    "navigate", "click", "get_page_content", "web_search",
                    "fill", "get_text", "get_page_markdown",
                    "scroll", "press_key", "go_back", "go_forward",
                    "hover", "manage_tabs", "list_interactive_elements",
                    "select_option", "set_checkbox", "wait_for_element",
                }
                if name in _WEB_TOOLS:
                    return (
                        f"[[AGENT_HINT: Stuck Loop Detected]] You have called `{name}` with the same "
                        f"arguments {count} times and keep getting the same results. You are STUCK. "
                        f"STOP repeating this action and try a DIFFERENT approach:\n"
                        f"- **Use the site's API** if one exists. Look for 'API' links on the page. "
                        f"Navigate to API endpoints (e.g., `/api/posts`, `/api/papers`) to get structured data "
                        f"with ratings/scores in bulk  - this is far more efficient than scraping the UI.\n"
                        f"- **Navigate directly to detail page URLs** using `navigate`. Extract paper/item IDs "
                        f"from the listing page you already read, then visit each detail page via URL pattern "
                        f"(e.g., `/abs/<id>`, `/paper/<id>`, `/product/<id>`). Do NOT click links  - "
                        f"clicking navigates away from the listing and you lose context.\n"
                        f"- If a listing page lacks the info you need (no ratings, no scores), "
                        f"the data is almost certainly on **individual detail pages**. "
                        f"You MUST navigate to at least a few detail pages before concluding data is unavailable.\n"
                        f"- Try a web search if the site UI isn't helping.\n"
                        f"Do NOT call `{name}` on the same page again."
                    )

                return (
                    f"[[AGENT_HINT: Stuck Loop Detected]] You have called `{name}` with the same "
                    f"arguments {count} times and keep getting the same results. You are STUCK. "
                    f"STOP repeating this action and try a DIFFERENT approach:\n"
                    f"- Re-read the most recent error or feedback message carefully.\n"
                    f"- Identify what specifically changed (or failed to change) between attempts.\n"
                    f"- Try a fundamentally different strategy rather than repeating the same action.\n"
                    f"- If a command keeps failing, check whether prerequisites are missing, "
                    f"paths are wrong, or you need a different tool entirely.\n"
                    f"Do NOT call `{name}` with the same arguments again."
                )

        return None
