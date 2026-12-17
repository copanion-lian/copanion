"""Completion helper runtime for Agent-compatible loops."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, Optional

from loguru import logger

from copanion.core.completion.artifact_audit import (
    completion_artifact_quality_notes,
    task_mentions_explicit_deliverable,
    task_mentions_explicit_output_constraints,
)
from copanion.core.completion.decision import CompletionContext
from copanion.core.time_awareness import render_time_hints


# How far the reflection allowance may stretch when an explicit time budget is
# mostly unspent. Bounded so deliberation still terminates.
_AMPLE_BUDGET_REFLECTION_MULTIPLIER = 3


def _relpath(path: Path, root: Path) -> str:
    """Return ``path`` relative to ``root`` when possible for compact reports.

    Absolute paths are preserved when the file is outside the active workspace.
    """

    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


class AgentCompletionRuntime:
    """Own completion-loop helper bodies outside ``Agent``.

    This runtime is the extraction point for completion evidence and recovery
    helpers that were previously scattered through ``Agent``. It does not make
    the completion decision itself; it builds facts/context for
    ``CompletionController`` and provides utility paths for anti-regression,
    deterministic contract checks, artifact fingerprints, and continuation
    memory hints.
    """

    def __init__(self, agent: Any) -> None:
        self.agent = agent

    def runtime_facts(self, task: Optional[str] = None) -> Dict[str, Any]:
        """Collect cheap boolean/count facts used by completion policy.

        These facts let the controller distinguish direct answers from tasks
        that have open plans, skill validators, explicit deliverable requests,
        or created schedules. ``deep_think`` is excluded from action count
        because it is deliberation, not substantive task progress.
        """

        agent = self.agent
        start_idx = getattr(agent.context, "_task_action_start_index", 0)
        try:
            action_count = sum(
                1
                for tc in agent.context.action_history[start_idx:]
                if getattr(tc, "tool_name", "") != "deep_think"
            )
        except Exception:
            action_count = 0

        has_skill_activity = False
        has_open_plan = False
        has_completion_criteria = False
        has_completion_validator = False
        if agent.skill_executor:
            try:
                workflow = agent.skill_executor.get_active_workflow_status()
                if workflow:
                    agent._sync_current_plan_from_workflow(workflow)
            except Exception:
                logger.debug(
                    "Failed to reconcile workflow before completion",
                    exc_info=True,
                )
        try:
            has_open_plan = bool(
                agent._current_plan and agent._current_plan.has_incomplete_steps()
            )
        except Exception:
            has_open_plan = False
        if task is not None:
            current_task_text = task
        else:
            try:
                current_task_text = getattr(agent.context.state, "current_task", "") or ""
            except Exception:
                current_task_text = ""
        if agent.skill_executor:
            try:
                has_skill_activity = bool(
                    agent.skill_executor.get_active_skill()
                    or agent.skill_executor.has_history()
                )
            except Exception:
                has_skill_activity = False
            try:
                has_completion_criteria = agent.skill_executor.has_completion_criteria()
            except Exception:
                has_completion_criteria = False
            try:
                has_completion_validator = agent.skill_executor.has_completion_validator()
            except Exception:
                has_completion_validator = False

        return {
            "action_count": action_count,
            "schedule_created": bool(
                getattr(agent, "_schedule_created_this_run", False)
            ),
            "has_skill_activity": has_skill_activity,
            "has_open_plan": has_open_plan,
            "has_completion_criteria": has_completion_criteria,
            "has_completion_validator": has_completion_validator,
            "has_explicit_deliverable_request": (
                task_mentions_explicit_deliverable(current_task_text)
            ),
            "has_explicit_output_constraints": (
                task_mentions_explicit_output_constraints(current_task_text)
            ),
        }

    def reflection_allowance(self) -> Optional[int]:
        """Reflection limit for this checkpoint, or ``None`` to use the default.

        Kept OUT of ``runtime_facts`` on purpose: that dict is spread as
        ``**kwargs`` at call sites which already pass ``max_reflections``
        explicitly, and a duplicate keyword is a TypeError.

        The limit bounds judge cost. When an explicit time budget was allocated
        and most of it is still unspent, stopping deliberation at the default
        count converges early on exactly the work that budget was meant to
        improve, so the allowance is widened by a bounded factor.
        """
        base = getattr(
            getattr(self.agent, "_budget_policy", None), "max_reflections", None
        )
        if not base:
            return None
        try:
            execution = getattr(self.agent, "_exec_ctx", None)
            service = getattr(execution, "time_awareness", None)
            if service is None or not service.has_ample_remaining():
                return None
        except Exception:
            return None
        return base * _AMPLE_BUDGET_REFLECTION_MULTIPLIER

    def budget_summary(self) -> str:
        """Compact remaining time/cost budget for the completion judge.

        Kept SEPARATE from ``runtime_facts`` on purpose: ``runtime_facts`` is
        spread as ``**kwargs`` into ``CompletionController.evaluate_completion``
        (which has an explicit keyword-only signature), so it must contain ONLY
        the keys that method accepts. Budget context is consumed only by the
        reflection judge, via a dedicated provider. Empty when no budget is
        active. Never raises — best-effort observability only.
        """
        lines: list = []
        execution = getattr(self.agent, "_exec_ctx", None)
        lines.extend(render_time_hints(
            execution,
            plan_time_strategy=getattr(
                getattr(self.agent, "_current_plan", None), "time_strategy", None,
            ),
        ))

        meter = getattr(execution, "budget", None)
        if meter is not None:
            try:
                if getattr(meter, "enabled", False):
                    snap = meter.snapshot()
                    rem = snap.get("remaining", -1.0)
                    if rem is not None and rem >= 0:
                        lines.append(
                            f"- Cost: ${rem:.2f} remaining of a "
                            f"${snap.get('ceiling', 0.0):.2f} budget."
                        )
            except Exception:
                pass
        return "\n".join(lines)

    def build_context(self, *, task: str, response: str) -> CompletionContext:
        """Assemble the bounded evidence packet for completion reflection.

        The reflection judge should see enough trajectory, plan, skill,
        workspace, artifact, approval, and error evidence to decide whether the
        candidate answer is complete, but not the entire raw conversation. This
        method owns that compression boundary.
        """

        agent = self.agent
        start_idx = getattr(agent.context, "_task_action_start_index", 0)
        task_actions = [
            tc
            for tc in agent.context.action_history[start_idx:]
            if getattr(tc, "tool_name", "") != "deep_think"
        ]
        recent_actions = task_actions[-40:]

        artifacts: list[str] = []
        tool_errors: list[Dict[str, Any]] = []
        approval_events: list[Dict[str, Any]] = []
        for tool_call in task_actions:
            for artifact in getattr(tool_call, "artifacts", []) or []:
                if artifact and artifact not in artifacts:
                    artifacts.append(str(artifact))
            compact = agent._compact_completion_tool_call(tool_call)
            tool_name = tool_call.tool_name.lower()
            if tool_call.error or not tool_call.success:
                tool_errors.append(compact)
            if "approval" in tool_name or "human" in tool_name:
                approval_events.append(
                    {
                        **compact,
                        "status": (
                            "error"
                            if tool_call.error
                            else ("success" if tool_call.success else "failed")
                        ),
                    }
                )

        plan_state = ""
        try:
            if agent._current_plan:
                plan_state = agent._current_plan.render()
        except Exception:
            plan_state = ""

        skill_state = ""
        try:
            if agent.skill_executor:
                skill_state = agent.skill_executor.render_reflection_pipeline_state()
        except Exception:
            skill_state = ""

        execution_summary = agent._build_execution_summary(max_entries=20)
        artifact_notes = completion_artifact_quality_notes(
            task=task,
            response=response,
            workspace=agent._completion_workspace_path(),
        )
        if artifact_notes:
            execution_summary = (
                f"{execution_summary}\n\n## Artifact/Constraint Audit\n"
                f"{artifact_notes}"
            ).strip()

        time_snapshot = None
        time_awareness = getattr(agent._exec_ctx, "time_awareness", None)
        if time_awareness is not None:
            try:
                snapshot = time_awareness.snapshot()
                if snapshot is not None:
                    time_snapshot = asdict(snapshot)
            except Exception:
                pass

        return CompletionContext(
            task_prompt=task,
            final_response=response,
            conversation_history=agent._completion_message_snapshot(),
            action_trajectory=tuple(
                agent._compact_completion_tool_call(tc) for tc in recent_actions
            ),
            execution_summary=execution_summary,
            plan_state=plan_state,
            skill_state=skill_state,
            workspace_summary=agent._completion_workspace_summary(),
            recent_artifacts=tuple(artifacts[-20:]),
            approval_events=tuple(approval_events[-10:]),
            tool_errors=tuple(tool_errors[-10:]),
            time_snapshot=time_snapshot,
            is_followup=agent._is_scoped_followup_answer_task(task),
        )

    async def judge_better_response(
        self,
        task: str,
        response_a: str,
        response_b: str,
    ) -> str:
        """Choose which draft to keep when reflection creates alternatives."""

        agent = self.agent
        judge_prompt = """You are judging which AI response better addresses a user's task.

Compare Response A and Response B. Pick the one that:
- Contains more specific, useful data (names, numbers, URLs, lists, facts)
- More directly and confidently answers the question
- Has less apologetic or deflective language
- Would be more satisfying to the user

Reply with ONLY the single letter "A" or "B"  - nothing else."""

        max_chars = 30000
        a_text = response_a[:max_chars] + "..." if len(response_a) > max_chars else response_a
        b_text = response_b[:max_chars] + "..." if len(response_b) > max_chars else response_b
        user_msg = f"## Task\n{task}\n\n## Response A\n{a_text}\n\n## Response B\n{b_text}"

        try:
            result = await agent.llm_client.call(
                system_prompt=judge_prompt,
                messages=[{"role": "user", "content": user_msg}],
                tools=None,
                temperature=agent.temperature,
            )
            agent._account_llm_cost(result)
            answer = result.get("content", "").strip().upper()
            if "A" in answer and "B" not in answer:
                logger.debug("LLM judge picked: A (earlier response)")
                return "A"
            if "B" in answer and "A" not in answer:
                logger.debug("LLM judge picked: B (newer response)")
                return "B"
            for char in answer:
                if char in ("A", "B"):
                    logger.debug(f"LLM judge picked: {char} (from ambiguous answer)")
                    return char
            logger.warning(
                f"LLM judge gave ambiguous answer: '{answer[:50]}', defaulting to A"
            )
            return "A"
        except Exception as exc:
            logger.warning(f"LLM judge failed: {exc}, defaulting to A")
            return "A"

    def contract_failure_reason(self, task: str) -> Optional[str]:
        """Return deterministic completion-contract blockers, if any."""

        agent = self.agent
        soft_time_closure = bool(
            getattr(getattr(agent, "_exec_ctx", None), "metadata", {}).get(
                "_soft_time_closure"
            )
        )
        if (
            getattr(agent._completion_controller, "reflection_disabled", False)
            and not soft_time_closure
        ):
            return None
        if agent._is_scoped_followup_answer_task(task) and not soft_time_closure:
            return None
        messages: list[str] = []
        plan = getattr(agent, "_current_plan", None)
        if soft_time_closure and plan is not None:
            try:
                incomplete = plan.get_incomplete_descriptions()
            except Exception:
                incomplete = []
            if incomplete:
                messages.append(
                    "Durable plan has unfinished required step(s): "
                    + "; ".join(incomplete[:5])
                )
        messages.extend(
            signal.message[:500]
            for signal in agent._completion_controller.collect_policy_signals(
                task=task,
                state={"check": "completion_contract"},
            )
            if signal.blocks_completion
        )
        if not messages:
            return None
        return "\n".join(
            f"- {message}" for message in dict.fromkeys(messages) if message
        )

    def artifact_fingerprint(self) -> str:
        """Hash producer artifacts while ignoring validator-owned churn."""

        agent = self.agent
        workspace = None
        try:
            workspace = agent.context.get_environment_state("active_workspace")
        except Exception:
            workspace = None
        if not workspace or not os.path.isdir(str(workspace)):
            return "no-workspace"

        root = Path(str(workspace))
        candidates = [path for path in root.rglob("*") if path.is_file()]
        ignored_parts = {".copanion", "LSM", "subagent_reports", "__pycache__"}
        candidates = [
            path
            for path in candidates
            if not ignored_parts.intersection(path.relative_to(root).parts)
            and not path.is_symlink()
        ]

        entries = []
        for path in sorted(
            set(candidates), key=lambda item: item.relative_to(root).as_posix()
        ):
            try:
                entries.append((path, path.stat()))
            except OSError:
                continue
        if len(entries) > 500:
            stable_count = 250
            stable = {
                entries[round(index * (len(entries) - 1) / (stable_count - 1))][0]
                for index in range(stable_count)
            }
            recent = {
                path
                for path, _ in sorted(
                    entries,
                    key=lambda item: max(
                        int(item[1].st_mtime_ns), int(item[1].st_ctime_ns)
                    ),
                    reverse=True,
                )[:250]
            }
            selected = stable | recent
            entries = [item for item in entries if item[0] in selected]

        digest = hashlib.sha256()
        for path, stat in entries:
            try:
                relative = _relpath(path, root)
                digest.update(relative.encode("utf-8", errors="surrogateescape"))
                digest.update(b"\0")
                digest.update(str(int(stat.st_size)).encode("ascii"))
                digest.update(b"\0")
                # This fingerprint controls repeated-rejection termination,
                # so sampled hashes are unsafe: a same-size edit outside the
                # sampled regions could be mistaken for no producer progress.
                # Stream the complete file to keep memory usage bounded.
                content_digest = hashlib.sha256()
                with path.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        content_digest.update(chunk)
                digest.update(content_digest.hexdigest().encode("ascii"))
                digest.update(b"\0")
            except OSError:
                continue
        return digest.hexdigest()

    def blocking_policy_codes(self, task: str) -> tuple[str, ...]:
        """Return stable codes for current deterministic completion blockers."""

        controller = getattr(self.agent, "_completion_controller", None)
        if controller is None:
            return ()
        try:
            signals = controller.collect_policy_signals(
                task=task,
                state={"check": "completion_circuit_breaker"},
            )
        except Exception:
            return ()
        return tuple(sorted({
            str(signal.code)
            for signal in signals
            if signal.blocks_completion and getattr(signal, "code", None)
        }))

    @staticmethod
    def text_fingerprint(text: Optional[str]) -> str:
        """Return a stable normalized hash for rejection-loop detection."""

        normalized = re.sub(r"\s+", " ", (text or "").strip().lower())[:2000]
        return hashlib.sha1(normalized.encode("utf-8")).hexdigest()

    def record_rejection(
        self,
        *,
        task: str = "",
        response: str,
        next_action: Optional[str],
    ) -> Optional[str]:
        """Record a completion rejection and detect repeated no-progress loops."""

        agent = self.agent
        if not hasattr(agent, "_completion_rejection_history"):
            agent._completion_rejection_history = []

        blocker_codes = self.blocking_policy_codes(task)
        plan_action = bool(next_action and next_action.startswith("[PLAN]"))
        plan = getattr(agent, "_current_plan", None)
        has_open_plan = plan is not None and plan.has_incomplete_steps()
        if plan_action or has_open_plan:
            # Required work is a continuation instruction, not a terminal failure.
            # Hard time/cost/step limits remain enforced by the execution loop.
            agent._completion_rejection_history.clear()
            return None
        entry = {
            "blockers": blocker_codes,
            "action": (
                self.text_fingerprint(next_action)
                if not blocker_codes
                else "[PLAN]" if plan_action else ""
            ),
            "response": self.text_fingerprint(response),
            "artifacts": self.artifact_fingerprint(),
        }
        agent._completion_rejection_history.append(entry)
        policy = getattr(agent, "_budget_policy", None)
        threshold = max(
            2,
            int(getattr(policy, "repeated_completion_rejections_before_stop", 3)),
        )
        history_limit = max(8, threshold * 2)
        if len(agent._completion_rejection_history) > history_limit:
            agent._completion_rejection_history = agent._completion_rejection_history[-history_limit:]

        same_no_progress = [
            item
            for item in agent._completion_rejection_history
            if item.get("blockers") == entry["blockers"]
            and item["action"] == entry["action"]
            and item["artifacts"] == entry["artifacts"]
        ]
        no_progress = len(same_no_progress) >= threshold
        if not no_progress:
            return None

        action_preview = (next_action or "completion checks still failed").strip()
        if len(action_preview) > 800:
            action_preview = action_preview[:800] + "..."
        return (
            "Task stopped because completion checks rejected the final answer "
            "repeatedly without any artifact changes that indicate producer progress. "
            "The unresolved check was:\n"
            f"{action_preview}\n\n"
            "The framework is returning a blocked result instead of continuing "
            "the same remediation loop."
        )

    async def retrieve_memory_for_continuation(
        self,
        next_action: str,
        task: str = "",
        agent_response: str = "",
    ) -> str:
        """Fetch memory hints that may help after completion reflection rejects."""

        agent = self.agent
        if not agent.memory_manager:
            return ""

        raw_action = (next_action or "").strip()[:800]
        if not raw_action:
            return ""

        try:
            query = getattr(agent, "_continuation_memory_query", None)
            if query and len(query.strip()) >= 10:
                query = query.strip()[:800]
                logger.debug(f"Using judge's memory_query: '{query[:100]}...'")
            else:
                active_skill = agent._get_active_skill_name()
                fallback_parts = []
                if task:
                    fallback_parts.append(task[:200])
                if active_skill:
                    fallback_parts.append(f"stage: {active_skill}")
                fallback_parts.append(raw_action[:400])
                query = " | ".join(fallback_parts)[:800]
                logger.debug(
                    f"Judge memory_query not available, using fallback: "
                    f"'{query[:100]}...'"
                )

            agent._continuation_memory_query = None
            memory_context = await agent.memory_manager.retrieve_for_context(
                query,
                max_tokens=3000,
                section_weights_override={
                    "experience": 0.50,
                    "chunks": 0.15,
                    "working": 0.05,
                    "temporal": 0.05,
                    "semantic": 0.10,
                    "similar": 0.10,
                    "header": 0.05,
                },
                min_similarity_override=0.5,
            )
            if not memory_context or len(memory_context.strip()) < 20:
                return ""

            logger.info(
                f"Retrieved memory context for continuation "
                f"({len(memory_context)} chars)"
            )
            return (
                "\n\n**Relevant memories for this challenge:**\n"
                + memory_context
                + "\n"
            )
        except Exception as exc:
            logger.debug(f"Memory retrieval for continuation failed: {exc}")
            return ""
