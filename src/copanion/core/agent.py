"""Main Agent class with agentic loop."""

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Set, Tuple, TYPE_CHECKING, Union
from abc import ABC, abstractmethod

from loguru import logger

from pathlib import Path

from copanion.core.context import Context, MessageRole, ToolCall
from copanion.core.multimodal import (
    ImageInput,
    MultimodalInput,
    build_user_content,
    normalize_input,
)
from copanion.core.agent_loop import AgentLoop
from copanion.core.agent_planning_mixin import PlanningMixin
from copanion.core.agent_prompt_mixin import PromptMixin
from copanion.core.budget_policy import BudgetPolicy
from copanion.core.completion.controller import CompletionController
from copanion.core.completion.judge import CompletionJudge
from copanion.core.completion.providers import (
    SkillValidationPolicyProvider,
)
from copanion.core.completion.decision import CompletionContext
from copanion.core.completion.adapter import (
    CompletionReflectionAgent,
    ReflectionRuntime,
)
from copanion.core.constants import FALLBACK_TOOL_RESULT_MAX_CHARS
from copanion.core.execution_context import (
    AbortRequested,
    ExecutionContext,
    UsageLedgerBinding,
    run_unless_aborted,
)
from copanion.core.failure_classifier import classify_failure
from copanion.core.fragments import is_framework_only
from copanion.core.gpu_resources import gpu_policy_hint, resolve_task_gpu_policy
from copanion.core.plan import TaskPlan
from copanion.core.prompt_composer import PromptComposer
from copanion.core.runtime.output import (
    attach_renderable_artifacts_to_response,
    build_provider_failure_summary,
    extract_renderable_artifacts,
    sanitize_final_response,
)
from copanion.core.runtime.completion_runtime import AgentCompletionRuntime
from copanion.core.runtime.guards import user_abort_decision
from copanion.core.runtime.model import AgentBackboneModelRuntime
from copanion.core.runtime.planning import AgentPlanRuntime
from copanion.core.policy import PolicyAggregator
from copanion.core.session_runtime import (
    canonical_task_text,
    clear_task_time_ledger_reference,
    ensure_session,
    drop_task_workspace,
    forget_task_workspaces_since,
    get_active_task_workspace,
    get_current_session_id,
    get_task_time_ledger_reference,
    list_recent_task_workspaces,
    record_task_workspace_turn,
    rebind_active_task_workspace,
    reserve_task_workspace,
    new_session_id,
    sanitize_session_id,
    set_current_session_id,
    set_current_session_id_if_missing,
    session_root,
    set_task_time_ledger_reference,
    task_workspace_is_unused,
    touch_session,
    legacy_user_files_dirs,
)
from copanion.core.tool_events import ToolEvent
from copanion.core.tool_runner import ToolRunner
from copanion.core.exceptions import (
    AgentError,
    MaxStepsExceeded,
    ToolExecutionError,
    ToolNotFoundError,
)
from copanion.llm.base import CachePolicy
from copanion.llm.model_selection import ModelSelection, bind_model_selection
from copanion.llm.thinking import ThinkingPolicy
from copanion.tools.base import BaseTool
from copanion.utils.config import get_settings
from copanion.utils.json_repair import robust_json_parse

if TYPE_CHECKING:
    from copanion.memory import MemoryManager
    from copanion.skills.executor import SkillExecutor


# Back-compat alias: pre-existing tool modules import `Tool` from here
# (``from copanion.core.agent import Tool``). Unifying both onto ``BaseTool``
# ensures every tool picks up the concurrency / max_result_chars properties.
Tool = BaseTool


def _extract_jsonish_value(text: str, key: str) -> Optional[str]:
    try:
        data = json.loads(text)
    except Exception:
        return None
    if isinstance(data, dict):
        value = data.get(key)
        return str(value) if value is not None else None
    return None


def _extract_label_value(text: str, label: str) -> Optional[str]:
    m = re.search(rf"^\s*{re.escape(label)}:\s*(\S+)\s*$", text or "", re.MULTILINE)
    return m.group(1) if m else None


def _extract_artifacts(text: str) -> List[str]:
    try:
        data = json.loads(text)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    artifact = data.get("artifact")
    if isinstance(artifact, dict) and artifact.get("path"):
        return [str(artifact["path"])]
    artifacts = data.get("artifacts")
    if isinstance(artifacts, list):
        return [
            str(item["path"])
            for item in artifacts
            if isinstance(item, dict) and item.get("path")
        ]
    return []


def _semantic_tool_failure(
    tool_name: str,
    output: str | None,
    tool_input: Dict[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """Classify outputs where the wrapper ran but the requested action failed."""
    text = (output or "").strip()
    if not text:
        return False, None
    lowered = text.lower()
    markers = (
        "script failed:",
        "command failed with code",
        "command timeout",
        "shell write denied",
        "hard block from completion validator",
        "soft block from completion validator",
        "cannot deactivate",
        "cannot transition",
        "completion validation failed",
        "failed to start background process",
        "status: budget_limit",
        "status: deadline_exceeded",
        "stuck loop detected",
        "stop calling activate_skill",
        "stage has already been visited",
        "blocked:",
    )
    semantic_markers = (
        "http 403",
        "403 - forbidden",
        "403 forbidden",
        "access to this page is forbidden",
        "access is forbidden",
        "access denied",
        "request resembles an abusive automated request",
        "automated request blocked",
        "automated request denied",
        "bot detection",
    )
    if not any(marker in lowered for marker in markers + semantic_markers):
        return False, None
    classified = classify_failure(
        tool_name=tool_name,
        error_text=text,
        command=str((tool_input or {}).get("command") or ""),
    )
    return True, classified.failure_class


# Workspace-reuse scope that represents a deliberate resume of a prior
# workspace's multi-stage workflow, as positively classified by the semantic
# continuation judge. For this scope a carried-over active skill is kept so the
# workflow can continue in-process without re-loading. For EVERY other reuse
# scope the stale skill is reset so it cannot hijack an unrelated follow-up
# request. Resetting is safe for genuine resumes too: the resume advisory
# (``run_resume_transition_hook``) is regenerated from workspace state, so a
# reset workspace can still be re-detected and continued.
_WORKSPACE_RESUME_SCOPES = frozenset({"pipeline_resume"})


def _task_requests_new_workspace(task: str) -> bool:
    text = (task or "").lower()
    markers = (
        "/new_task",
        "/new_session",
        "new task",
        "new workspace",
        "start a new task",
        "separate task",
    )
    return any(m in text for m in markers)


def _relpath(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


class CompletionEvidenceMixin:
    """Evidence gatherers for completion reflection (mixed into ``Agent``).

    These methods read live ``Agent`` state and assemble the bounded
    snapshot the reflection judge consumes  - the ``CompletionContext``
    packet plus the provider callables wired into ``ReflectionRuntime``
    (execution summary, runtime facts, recent
    turns, steering updates, workspace summary). They gather evidence; the
    decision itself lives in :class:`copanion.core.completion.reflection.SelfReflection`.
    ``self`` is the live ``Agent`` at runtime, so every ``self.*`` reference
    resolves exactly as before. No behavior changes.
    """

    def _build_execution_summary(self, max_entries: int = 15) -> str:
        """Build a compact summary of what the agent actually did (tool calls and outcomes).

        This gives the reflection LLM real context about the agent's work,
        so it can judge whether the response is backed by genuine research.

        Args:
            max_entries: Maximum number of tool calls to include in the summary

        Returns:
            A formatted string summarizing the agent's execution, or empty string if no tools used.
        """
        # Use only this task's action history
        start_idx = getattr(self.context, '_task_action_start_index', 0)
        task_actions = self.context.action_history[start_idx:]

        if not task_actions:
            return ""

        lines = [f"## Agent's Execution Summary ({len(task_actions)} tool calls)"]

        # Show the most recent entries (they're most relevant to the final response)
        actions_to_show = task_actions[-max_entries:] if len(task_actions) > max_entries else task_actions
        if len(task_actions) > max_entries:
            lines.append(f"(showing last {max_entries} of {len(task_actions)} calls)\n")

        for i, tc in enumerate(actions_to_show, 1):
            status = "ERROR" if tc.error else "OK"
            # Compact input summary  - show the most informative parameter
            input_summary = ""
            if tc.tool_input:
                # Prioritize showing the query/url/path parameter
                for key in ("query", "url", "path", "selector", "command", "expression", "schedule", "content"):
                    if key in tc.tool_input:
                        val = str(tc.tool_input[key])
                        if len(val) > 100:
                            val = val[:100] + "..."
                        input_summary = f" | {key}={val}"
                        break
                if not input_summary and tc.tool_input:
                    # Fallback: show first key-value
                    first_key = next(iter(tc.tool_input))
                    val = str(tc.tool_input[first_key])
                    if len(val) > 100:
                        val = val[:100] + "..."
                    input_summary = f" | {first_key}={val}"

            # Compact output summary
            output_summary = ""
            if tc.error:
                err = tc.error[:80] + "..." if len(tc.error) > 80 else tc.error
                output_summary = f"  -> Error: {err}"
            elif tc.tool_output:
                out = tc.tool_output
                # For large outputs, show an excerpt so the reflection LLM can verify
                # the agent's answer is grounded in real data (not "making things up").
                if len(out) > 200:
                    excerpt = out.replace('\n', ' ')[:300]
                    output_summary = f"  -> ({len(out)} chars) {excerpt}..."
                else:
                    out_clean = out.replace('\n', ' ')[:80]
                    output_summary = f"  -> {out_clean}"

            lines.append(f"{i}. [{status}] {tc.tool_name}{input_summary}{output_summary}")

        return "\n".join(lines)

    def _build_provider_failure_summary(
        self,
        *,
        best_response: Optional[str],
        error_text: str,
    ) -> str:
        """Build a graceful partial result when the model provider fails mid-task."""

        return build_provider_failure_summary(
            context=self.context,
            best_response=best_response,
            error_text=error_text,
            build_execution_summary=self._build_execution_summary,
        )

    def _completion_runtime_facts(self, task: Optional[str] = None) -> Dict[str, Any]:
        """Return generic facts used by completion policy decisions."""
        runtime = getattr(self, "_completion_runtime", None) or AgentCompletionRuntime(self)
        return runtime.runtime_facts(task=task)

    def _completion_budget_summary(self) -> str:
        """Compact remaining time/cost budget string for the completion judge.

        Kept separate from ``_completion_runtime_facts`` because that dict is
        spread as ``**kwargs`` into ``evaluate_completion`` and must not carry
        extra keys; the budget summary is consumed only by the reflection judge.
        """
        runtime = getattr(self, "_completion_runtime", None) or AgentCompletionRuntime(self)
        return runtime.budget_summary()

    def _completion_message_snapshot(self, max_messages: int = 24) -> tuple:
        """Return a compact recent transcript for completion judging."""
        history = (
            getattr(self.context, "_full_history", None)
            or getattr(self.context, "conversation_history", [])
            or []
        )
        start_idx = int(getattr(self.context, "_task_start_index", 0) or 0)
        history = history[start_idx:]
        rows = []
        for msg in history[-max_messages:]:
            role = getattr(getattr(msg, "role", ""), "value", getattr(msg, "role", ""))
            content = getattr(msg, "content", "")
            if not isinstance(content, str):
                content = str(content)
            if len(content) > 2000:
                content = content[:2000] + "..."
            timestamp = getattr(msg, "timestamp", None)
            rows.append({
                "role": str(role),
                "content": content,
                "timestamp": timestamp.isoformat() if timestamp else None,
            })
        return tuple(rows)

    def _completion_live_steer_updates(self) -> list[str]:
        """Return live steering amendments from the current task transcript."""
        history = (
            getattr(self.context, "_full_history", None)
            or getattr(self.context, "conversation_history", [])
            or []
        )
        start_idx = int(getattr(self.context, "_task_start_index", 0) or 0)
        history = history[start_idx:]
        updates: list[str] = []
        for msg in history:
            role = getattr(getattr(msg, "role", ""), "value", getattr(msg, "role", ""))
            if role != MessageRole.USER.value:
                continue
            metadata = getattr(msg, "metadata", {}) or {}
            content = getattr(msg, "content", "")
            if not isinstance(content, str):
                content = str(content)
            is_live_steer = (
                metadata.get("source") == "live_steer"
                or content.startswith("Live user steering update:")
                or content.startswith("Runtime human input during active task:")
            )
            if not is_live_steer:
                continue
            matches = re.findall(
                r"(?ms)^(?:Steer|Input)\s+\d+\s+\([^)]+\):\s*(.*?)(?=^(?:Steer|Input)\s+\d+\s+\([^)]+\):|\Z)",
                content,
            )
            if matches:
                candidates = matches
            else:
                candidates = [content]
            for candidate in candidates:
                text = re.sub(r"\s+", " ", candidate).strip()
                if text and text not in updates:
                    updates.append(text[:1000])
        return updates

    def _effective_task_for_completion(self, task: str) -> str:
        """Combine the original task with live runtime human inputs.

        Completion reflection needs to see runtime input, but those inputs do
        not automatically replace the primary objective. They may steer the
        task, add side work, or be merely conversational.
        """
        updates = self._completion_live_steer_updates()
        if not updates:
            return task
        lines = [
            task,
            "",
            "Runtime human inputs received during execution:",
        ]
        lines.extend(f"- {update}" for update in updates)
        lines.extend([
            "",
            "Judge these runtime inputs in context. Treat them as requirements "
            "only when they clearly modify the primary objective. If they are "
            "side requests that were handled with tools or a brief response, do "
            "not reject the primary task result just because the final answer "
            "does not become an answer to the side request.",
        ])
        return "\n".join(lines)

    @staticmethod
    def _compact_completion_tool_call(tool_call: ToolCall) -> Dict[str, Any]:
        """Return a bounded action-trajectory row for the completion judge."""
        summary_parts: list[str] = []
        if tool_call.tool_input:
            for key in (
                "query",
                "url",
                "path",
                "selector",
                "command",
                "expression",
                "schedule",
                "content",
            ):
                if key in tool_call.tool_input:
                    val = str(tool_call.tool_input[key])
                    if len(val) > 160:
                        val = val[:160] + "..."
                    summary_parts.append(f"{key}={val}")
                    break
        if tool_call.error:
            err = tool_call.error.replace("\n", " ")
            summary_parts.append(f"error={err[:240]}")
        elif tool_call.tool_output:
            out = tool_call.tool_output.replace("\n", " ")
            summary_parts.append(f"output={out[:240]}")
        timestamp = getattr(tool_call, "timestamp", None)
        return {
            "tool_name": tool_call.tool_name,
            "summary": " | ".join(summary_parts),
            "error": tool_call.error,
            "success": tool_call.success,
            "timestamp": timestamp.isoformat() if timestamp else None,
        }

    def _completion_workspace_summary(self) -> str:
        """Return a compact workspace identifier for completion judging."""
        workspace = ""
        if self.skill_executor:
            try:
                workspace = self.skill_executor.get_active_workspace_path() or ""
            except Exception:
                workspace = ""
        if not workspace:
            try:
                settings = get_settings()
                file_base = settings.file_base_path or "/tmp"
                session_id = getattr(self, "_session_id", None)
                if session_id:
                    task_workspace = get_active_task_workspace(file_base, session_id)
                    workspace = (
                        str(task_workspace.workspace_root)
                        if task_workspace and task_workspace.workspace_root
                        else ""
                    )
            except Exception:
                workspace = ""
        source = self._workspace_source() or ""
        if workspace and source:
            return f"{workspace} (source={source})"
        return workspace or (f"source={source}" if source else "")

    def _build_completion_context(
        self,
        *,
        task: str,
        response: str,
    ) -> CompletionContext:
        """Assemble bounded context for semantic completion judging."""
        runtime = getattr(self, "_completion_runtime", None) or AgentCompletionRuntime(self)
        return runtime.build_context(task=task, response=response)

    def _completion_workspace_path(self) -> str:
        try:
            workspace = self.context.get_environment_state("active_workspace") or ""
        except Exception:
            workspace = ""
        if not workspace and self.skill_executor:
            try:
                workspace = self.skill_executor.get_active_workspace_path() or ""
            except Exception:
                workspace = ""
        return str(workspace or "")


class CompletionLoopHelpersMixin:
    """Loop-side completion mechanisms (mixed into ``Agent``).

    Distinct from the reflection *decision* (in ``reflection.py``) and from
    the *evidence* gatherers above: these are the helpers the agent loop
    uses around a completion verdict  - anti-regression response selection
    (``_judge_better_response``), the repeated-rejection loop guard
    (``_record_completion_rejection`` + fingerprints), the deterministic
    final-answer contract gate (``_completion_contract_failure_reason``),
    and retry memory-hint retrieval (``_retrieve_memory_for_continuation``).
    ``self`` is the live ``Agent`` at runtime. No behavior changes.
    """

    async def _judge_better_response(self, task: str, response_a: str, response_b: str) -> str:
        """Use LLM as judge to determine which response better addresses the task.

        Compares two candidate responses and picks the one that would be more
        useful to the user. Used to prevent quality regression during self-reflection.

        Args:
            task: The original user task
            response_a: First candidate response (typically the earlier/best-known)
            response_b: Second candidate response (typically the latest)

        Returns:
            "A" if response_a is better, "B" if response_b is better.
            Defaults to "A" on failure (prefer the earlier, typically more confident response).
        """
        runtime = getattr(self, "_completion_runtime", None) or AgentCompletionRuntime(self)
        return await runtime.judge_better_response(
            task,
            response_a,
            response_b,
        )

    def _completion_contract_failure_reason(self, task: str) -> Optional[str]:
        """Return a concise unresolved contract failure, if one is present."""
        runtime = getattr(self, "_completion_runtime", None) or AgentCompletionRuntime(self)
        return runtime.contract_failure_reason(task)

    def _completion_artifact_fingerprint(self) -> str:
        """Return a compact fingerprint of task artifacts relevant to completion."""
        runtime = getattr(self, "_completion_runtime", None) or AgentCompletionRuntime(self)
        return runtime.artifact_fingerprint()

    @staticmethod
    def _completion_text_fingerprint(text: Optional[str]) -> str:
        return AgentCompletionRuntime.text_fingerprint(text)

    def _record_completion_rejection(
        self,
        *,
        response: str,
        next_action: Optional[str],
    ) -> Optional[str]:
        """Detect repeated rejected final drafts that make no artifact progress."""
        runtime = getattr(self, "_completion_runtime", None) or AgentCompletionRuntime(self)
        return runtime.record_rejection(
            task=self._effective_task_for_completion(""),
            response=response,
            next_action=next_action,
        )

    async def _retrieve_memory_for_continuation(
        self,
        next_action: str,
        task: str = "",
        agent_response: str = "",
    ) -> str:
        """Retrieve relevant memories for a self-reflection continuation.

        Called when self-reflection rejects and the agent must continue.
        Uses the ``memory_query`` field from the LLM judge's response
        (generated alongside ``next_action`` with full context visibility)
        to search memories. Falls back to a simple concatenation of task
        + active skill + next_action if the judge didn't produce a query.

        Retrieves memories with custom budget weights (50% for experience,
        since procedural tips are most valuable when the agent is stuck)
        and a higher similarity threshold (0.5) to filter noise.

        Args:
            next_action: The LLM judge's suggested next steps.
            task: The original user task.
            agent_response: The agent's response that was rejected
                (truncated to 500 chars to save tokens).

        Returns:
            A formatted string with relevant memory context, or empty string.
        """
        runtime = getattr(self, "_completion_runtime", None) or AgentCompletionRuntime(self)
        return await runtime.retrieve_memory_for_continuation(
            next_action,
            task=task,
            agent_response=agent_response,
        )


class Agent(
    PlanningMixin,
    PromptMixin,
    CompletionEvidenceMixin,
    CompletionLoopHelpersMixin,
):
    """Main agent class with agentic loop."""

    def __init__(
        self,
        llm_client: Any,
        tools: Optional[List[Tool]] = None,
        max_steps: int = 100,
        timeout: int = 0,
        temperature: Optional[float] = None,
        debug: bool = False,
        memory_manager: Optional["MemoryManager"] = None,
        log_dir: Optional[str] = None,
        skill_executor: Optional["SkillExecutor"] = None,
        session_id: Optional[str] = None,
        publish_current_session: bool = False,
        persist_context: bool = True,
    ):
        """Initialize agent.

        Args:
            llm_client: LLM client instance
            tools: List of available tools
            max_steps: Maximum steps for agentic loop
            timeout: Timeout in seconds for agent execution
            temperature: LLM temperature parameter. If omitted, loads AGENT_TEMPERATURE from settings.
            debug: Enable debug logging
            memory_manager: Optional memory manager for long-term memory
            log_dir: Directory to save task execution logs
            skill_executor: Optional skill executor for file-based skills
        """
        settings = get_settings()
        from copanion.core.model_usage import AccountedModelClient

        self.llm_client = (
            llm_client
            if isinstance(llm_client, AccountedModelClient)
            else AccountedModelClient(llm_client)
        )
        self.tools: Dict[str, Tool] = {tool.name: tool for tool in (tools or [])}
        self.max_steps = max_steps
        self.timeout = timeout
        self.temperature = settings.agent_temperature if temperature is None else temperature
        self.debug = debug
        self.context = Context()
        self.memory_manager = memory_manager
        self.log_dir = log_dir
        self.skill_executor = skill_executor
        if self.skill_executor is not None:
            self.skill_executor.agent = self
        self._abort_flag = False # Flag to signal task abortion
        # Runtime human inputs submitted while a long-running task is already
        # active. They are consumed at loop checkpoints and injected as real
        # user context so the model can decide whether to steer, acknowledge,
        # schedule side work, ask a question, or continue the primary task.
        self._pending_steers: List[Dict[str, Any]] = []
        file_base = settings.file_base_path or "/tmp"
        self._publish_session_on_first_run = False
        try:
            if session_id:
                self._session_id = sanitize_session_id(session_id)
                ensure_session(file_base, self._session_id)
                if publish_current_session:
                    set_current_session_id(
                        file_base,
                        self._session_id,
                        updated_by="agent-init",
                        reason="explicit session selection",
                    )
            else:
                current_session_id = get_current_session_id(file_base)
                self._session_id = current_session_id or new_session_id()
                self._publish_session_on_first_run = current_session_id is None
        except Exception:
            self._session_id = "default" # Session ID for file uploads
        self._context_file_base = file_base
        self._persist_context = persist_context and bool(
            getattr(settings, "agent_context_persistence_enabled", True)
        )
        self._context_stores: Dict[str, Any] = {}
        self.context = self._load_session_context(self._session_id)
        # Ambient runtime context threaded through tools/subsystems. The
        # abort_event is the parallel-orchestrator-friendly counterpart of
        # `_abort_flag`; both are kept in sync by abort()/reset_abort().
        from copanion.tools.file.state_cache import FileStateCache
        from copanion.tools.result_store import ToolResultStore

        result_store_base = Path(settings.file_base_path or "/tmp")
        result_store = ToolResultStore(result_store_base, self._session_id)
        file_state = FileStateCache()
        self._exec_ctx: ExecutionContext = ExecutionContext(
            session_id=self._session_id,
            cwd=os.getcwd(),
            session_root=str(session_root(result_store_base, self._session_id)),
            file_state=file_state,
            result_store=result_store,
        )
        # Ensure the session's disk cache is cleaned on abnormal exit as
        # well as normal shutdown  - without this, SIGKILL/Ctrl-C leave
        # tool_results/<session_id>/ on disk and it accumulates over
        # batch jobs.
        try:
            from copanion.core import cleanup as _cleanup_mod
            _cleanup_mod.register(
                f"result-store-{self._session_id}",
                result_store.cleanup_session,
            )
        except Exception:
            pass
        # Parallel-tool knobs
        self._max_tool_concurrency: int = int(getattr(settings, "agent_max_tool_concurrency", 10))
        self._disable_parallel_tools: bool = bool(
            getattr(settings, "agent_disable_parallel_tools", False)
        )
        # Tool-result persistence knobs
        self._tool_result_preview_chars: int = int(
            getattr(settings, "agent_tool_result_preview_chars", 500)
        )
        self._tool_result_conversation_max_chars: int = int(
            getattr(settings, "agent_tool_result_conversation_max_chars", 12_000)
        )
        self._tool_result_conversation_preview_chars: int = int(
            getattr(settings, "agent_tool_result_conversation_preview_chars", 2500)
        )
        self._tool_result_budget_bytes: int = int(
            getattr(settings, "agent_tool_result_session_budget_bytes", 500_000_000)
        )
        # Cache-fingerprint tracker. The tracker is created lazily so
        # tests that build an Agent without an LLM interaction don't log
        # spurious lines.
        self._cache_tracker = None # type: ignore[assignment]
        # Live transcript and cache observability are session-local. Shared
        # services such as the memory manager and tool registry remain on the
        # Agent, but switching API/session ids must not carry raw prior turns,
        # pending tool-call state, or cache turn counters into another session.
        self._session_contexts: Dict[str, Context] = {self._session_id: self.context}
        self._session_cache_trackers: Dict[str, Any] = {self._session_id: self._cache_tracker}
        self._current_plan: Optional[TaskPlan] = None # Dynamic task plan
        self._durable_plan_reconcile_pending: bool = False
        self._durable_plan_loaded_path: Optional[str] = None
        # The plan as an earlier request left it, while this one works on it:
        # its public form and its finished steps. Kept out of plan updates.
        self._plan_before_run: Optional[tuple[dict, frozenset]] = None
        self._first_step_was_direct: bool = False
        self._current_run_created_at: Optional[float] = None
        # Set once a VisionNotSupportedError reveals the backbone is text-only,
        # so later image turns in this session degrade images to text up front
        # instead of each wasting a rejected native round-trip (see
        # ``_should_degrade_images_proactively``).
        self._model_vision_unsupported = False
        # Memory context retrieved at task start (ChromaDB lookup).
        # Lives outside the cacheable system prompt so that two consecutive
        # tasks within a session don't invalidate the cached prefix when
        # their retrieved memories differ. Injected via cached dynamic context
        # frames instead.
        self._task_memory_context: str = ""
        self._run_lock = asyncio.Lock() # Serialize concurrent run()/run_stream() calls
        self._run_lock_owner: Optional[asyncio.Task] = None
        # Stops aimed at the run of one task that does not hold the run lock
        # yet (see abort()): the tasks they are for and, for each task that is
        # waiting for the lock, the future that ends its wait.
        self._stopped_before_start: Set[asyncio.Task] = set()
        self._run_lock_waiters: Dict[asyncio.Task, "asyncio.Future[None]"] = {}
        self._budget_policy = BudgetPolicy(max_steps=max_steps, max_reflections=2)
        self.max_reflections = self._budget_policy.max_reflections # Max self-reflection continuations per run
        # Per-task cost budget (USD). The controller resolves the ceiling via
        # the cascade (per-task prompt > user preference > config default) and
        # mints a BudgetMeter stored on _exec_ctx so subagents share it.
        # ``_user_preferences`` is attached post-construction (bootstrap 5.5),
        # so the controller reads it lazily via a provider thunk.
        from copanion.core.budget import TaskBudget
        self._budget_controller = TaskBudget(
            default_ceiling_usd=float(getattr(settings, "max_task_cost_usd", 0.0) or 0.0),
            hard_stop_multiplier=float(getattr(settings, "budget_hard_stop_multiplier", 1.1) or 1.1),
            breach_behavior=str(getattr(settings, "budget_breach_behavior", "graceful") or "graceful"),
            prefs_provider=lambda: getattr(self, "_user_preferences", None),
        )
        self._budget_breach_announced = False # one-shot per task
        # Spine: event observers (tracing / eval / replay). Each receives every
        # event yielded by run_events() as a raw dict, read-only. Registered at
        # bootstrap via register_event_observer(); never alters the stream.
        self._event_observers: List[Callable[[Dict[str, Any]], None]] = []
        self._recent_tool_calls: List[Tuple[str, str]] = [] # Track (tool_name, key_arg) for loop detection
        # Most recent HARD BLOCK message from skill completion validation,
        # captured so the loop detector can quote it back verbatim when
        # the agent gets stuck retrying the same stage. Cleared whenever
        # validation returns clean.
        self._last_validation_hard_block_msg: Optional[str] = None
        self._continuation_memory_query: Optional[str] = None
        self._model_runtime = AgentBackboneModelRuntime(self)
        self._plan_runtime = AgentPlanRuntime(self)
        self._completion_runtime = AgentCompletionRuntime(self)
        # Track recent tool *failures* for the deterministic loop detector.
        # Each entry is a FailureRecord (see copanion.core.failure_tracker).
        # Diagnosis of *why* a call failed is intentionally left to the LLM
        # (the agent's next turn / self-reflection layer); this list only
        # provides the cheap, deterministic "same call, same error, N times" signal.
        from copanion.core.failure_tracker import FailureRecord # noqa: F401 (typing only)
        self._recent_failures: List["FailureRecord"] = []
        self._failure_window: int = 12 # max entries kept
        self._task_count_since_experience_update: int = 0 # Counter for experience batch trigger
        self._last_log_path: Optional[str] = None
        # Freshly-allocated top-level task workspace eligible for end-of-turn
        # reaping if the task writes no real output (chat / Q&A). A single slot
        # holding ``{workspace_root, task_id}``; overwritten every task and
        # cleared on reap, so it cannot accumulate across a long session.
        self._reapable_workspace: Optional[Dict[str, Any]] = None
        # Background tasks (e.g. post-finalize experience extraction). Held in
        # a strong-reference set so the loop can't garbage-collect them
        # mid-flight; entries are discarded automatically on completion.
        self._bg_tasks: Set[asyncio.Task] = set()
        # Cancel any in-flight background tasks on shutdown so a stuck
        # post-finalize call (e.g. the experience updater blocked on the
        # network) does not keep the process alive after a terminal signal.
        # Registered via a weakref closure so the global cleanup registry does
        # NOT pin this Agent (subagents carry full conversation history and
        # must stay garbage-collectable). Per-session name so subagents
        # register independently and don't overwrite the parent's callback
        # (replace-by-name in the registry).
        try:
            import weakref as _weakref
            from copanion.core import cleanup as _cleanup_mod

            _agent_ref = _weakref.ref(self)

            def _cancel_bg_on_shutdown(_ref=_agent_ref):
                agent = _ref()
                if agent is not None:
                    agent.cancel_background_tasks()

            _cleanup_mod.register(
                f"agent-background-tasks-{self._session_id}",
                _cancel_bg_on_shutdown,
            )
        except Exception:
            pass
        self._completion_reflection_agent = CompletionReflectionAgent(
            ReflectionRuntime(
                get_llm_client=lambda: self.llm_client,
                get_context=lambda: self.context,
                get_skill_executor=lambda: self.skill_executor,
                get_memory_manager=lambda: self.memory_manager,
                get_current_plan=lambda: self._current_plan,
                get_completion_controller=lambda: self._completion_controller,
                get_max_reflections=lambda: self.max_reflections,
                get_temperature=lambda: self.temperature,
                completion_runtime_facts=self._completion_runtime_facts,
                get_budget_summary=self._completion_budget_summary,
                is_scoped_followup_answer_task=self._is_scoped_followup_answer_task,
                sanitize_final_response=self._sanitize_final_response,
                build_execution_summary=self._build_execution_summary,
                get_last_validation_hard_block=(
                    lambda: self._last_validation_hard_block_msg
                ),
                set_last_validation_hard_block=(
                    lambda value: setattr(
                        self, "_last_validation_hard_block_msg", value
                    )
                ),
                get_continuation_memory_query=(
                    lambda: self._continuation_memory_query
                ),
                set_continuation_memory_query=(
                    lambda value: setattr(
                        self, "_continuation_memory_query", value
                    )
                ),
                get_completion_judge_timeout=lambda: float(
                    getattr(settings, "completion_judge_timeout_seconds", 450.0)
                    or 0.0
                ),
                get_log_dir=lambda: self.log_dir,
            )
        )
        self._completion_controller = CompletionController(
            completion_judge=CompletionJudge(
                self._completion_reflection_agent.reflect_on_completion
            ),
            judge_better=self._judge_better_response,
            retrieve_memory_hints=self._retrieve_memory_for_continuation,
            policy_aggregator=PolicyAggregator([
                SkillValidationPolicyProvider(self),
            ]),
            budget_policy=self._budget_policy,
            disable_reflection=bool(
                getattr(settings, "disable_completion_reflection", False)
            ),
        )
        self._prompt_composer = PromptComposer(self)
        self._agent_loop = AgentLoop(self)
        self._active_profile_name = str(
            getattr(settings, "agent_profile", "super_assistant") or "super_assistant"
        )
        self._active_profile = None
        self._active_profile_allowed_tools = None
        try:
            from copanion.core.runtime import AgentRunFactory

            self._run_factory = AgentRunFactory(self)
        except Exception:
            self._run_factory = None

        # Auto-register plan_task tool
        from copanion.tools.plan_tool import PlanTaskTool

        def _get_skill_stages() -> list:
            if not skill_executor:
                return []
            return skill_executor.get_plan_stage_names()

        def _get_activated_stages() -> list:
            if not skill_executor:
                return []
            return skill_executor.get_activated_stage_names()

        def _get_action_history() -> list:
            """Return tool-call history (dicts) used to substantiate
            batched todo->done transitions in plan_task."""
            try:
                return self.context.get_action_history()
            except Exception:
                return []

        plan_tool = PlanTaskTool(
            get_plan=lambda: self._current_plan,
            set_plan=self._set_current_plan,
            get_skill_stages=_get_skill_stages,
            get_activated_stages=_get_activated_stages,
            get_action_history=_get_action_history,
            get_blocked_stage=(
                lambda: getattr(skill_executor, "_last_stage_block", None)
                if skill_executor else None
            ),
            get_workflow_status=(
                lambda: skill_executor.get_active_workflow_status()
                if skill_executor else {}
            ),
        )
        self.tools[plan_tool.name] = plan_tool

        # Auto-register deep_think tool — Selective Deep Thinking as an Action.
        # Calling it runs a SEPARATE deliberation pass over the current
        # trajectory (via self._deep_think_deliberate) and returns a memo that is
        # appended to context. Distinct from provider-side reasoning
        # (agent_reasoning_effort). See docs/design/think-tool-spec.md.
        self._last_deep_think_step: Optional[int] = None
        self._last_deep_think_anchor: Optional[int] = None
        if getattr(settings, "agent_enable_deep_think", True):
            from copanion.tools.thinking import DeepThinkTool

            deep_think_tool = DeepThinkTool(deliberate=self._deep_think_deliberate)
            self.tools[deep_think_tool.name] = deep_think_tool

        # genuinely stuck plan steps. Diagnostics are written under log_dir
        # when available, otherwise the current working directory.
        from copanion.tools.escalation import EscalateBlockedTool

        def _get_escalation_workspace() -> Optional[str]:
            return self.log_dir or None

        escalate_tool = EscalateBlockedTool(
            get_plan=lambda: self._current_plan,
            set_plan=self._set_current_plan,
            get_workspace_dir=_get_escalation_workspace,
        )
        self.tools[escalate_tool.name] = escalate_tool

        # Auto-register the budget tools (set_cost_budget / set_time_budget) —
        # they let the LLM set a per-task or persistent cost / wall-clock
        # ceiling when the user expresses a budget in natural language
        # (replaces brittle regex parsing). Each tool updates the live meter on
        # _exec_ctx (shared with subagents) and/or persists the matching
        # user preference via the budget controller.
        from copanion.tools.budget_tool import create_budget_tools

        for _budget_tool in create_budget_tools(
            get_meter=lambda: getattr(self._exec_ctx, "budget", None),
            controller=self._budget_controller,
            get_or_create_time_awareness=self._get_or_create_time_awareness,
            get_time_started_at_utc=self._time_awareness_started_at_utc,
            get_time_awareness=lambda: self._exec_ctx.time_awareness,
            clear_time_awareness=self._clear_time_awareness,
            assert_can_change_time=self._assert_can_revise_time_awareness,
            on_time_change=self._record_time_awareness_reference,
            on_time_snapshot_change=self._publish_time_awareness_snapshot,
            on_time_disable=self._remove_time_awareness_reference,
        ):
            self.tools[_budget_tool.name] = _budget_tool

        # Auto-register workspace lookup / selection tools. The agent
        # uses these to decide (via its own LLM judgement, not a
        # string-matching heuristic) whether to continue work in a
        # previously-used workspace or start a fresh one. Both tools
        # share a single registry instance; the registry is a no-op
        # when FILE_BASE_PATH is unset.
        from copanion.skills.workspace_registry import WorkspaceRegistry
        from copanion.tools.workspace import (
            LookupWorkspacesTool,
            SetCurrentWorkspaceTool,
        )

        _ws_registry = WorkspaceRegistry()

        def _set_active_workspace(path: Optional[str]) -> None:
            self._bind_active_workspace(path, source="set_current_workspace")

        def _get_task_text() -> str:
            try:
                return getattr(self.context.state, "current_task", "") or ""
            except Exception:
                return ""

        def _get_task_hash() -> str:
            import hashlib
            text = _get_task_text()
            if not text:
                return "__no_task__"
            return hashlib.sha256(text.encode()).hexdigest()[:12]

        lookup_ws_tool = LookupWorkspacesTool(registry=_ws_registry)
        set_ws_tool = SetCurrentWorkspaceTool(
            set_active_workspace=_set_active_workspace,
            get_task_text=_get_task_text,
            get_task_hash=_get_task_hash,
            registry=_ws_registry,
        )
        self.tools[lookup_ws_tool.name] = lookup_ws_tool
        self.tools[set_ws_tool.name] = set_ws_tool

        # Auto-register grant_write_access  - the user-sanctioned write
        # whitelist extension tool. Operates on _exec_ctx.metadata
        # (cleared per task by ``_run_impl`` / ``ReActLoop.run_events``).
        from copanion.tools.grant_write_access import GrantWriteAccessTool
        grant_tool = GrantWriteAccessTool()
        self.tools[grant_tool.name] = grant_tool

        # Initialise the working-memory entry so the agent always sees
        # a stable key (even when the value is None for tasks that
        # don't need a workspace).
        try:
            existing = self.context.get_environment_state("active_workspace")
        except Exception:
            existing = None
        if existing is None:
            self.context.set_environment_state("active_workspace", None)

        # Auto-register skill tools if skill_executor is provided
        if skill_executor:
            from copanion.tools.skill_tools import create_skill_tools

            def _on_master_skill(skill_name: str) -> None:
                """Boost max_steps and max_reflections when a long-running skill is activated mid-run."""
                if skill_name == "auto-research":
                    self._record_research_instructions(activate=True)
                meta = skill_executor.get_master_skill_metadata()
                if not meta:
                    meta = skill_executor.registry.get(skill_name)
                    if meta:
                        meta = meta.metadata
                if meta and meta.max_steps:
                    new_max = max(meta.max_steps, self.max_steps)
                    if new_max != self.max_steps:
                        logger.info(f"Skill '{skill_name}' activated: raised max_steps {self.max_steps}  -> {new_max}")
                        self.max_steps = new_max
                if meta and meta.max_reflections:
                    new_max = max(meta.max_reflections, self.max_reflections)
                    if new_max != self.max_reflections:
                        logger.info(f"Skill '{skill_name}' activated: raised max_reflections {self.max_reflections}  -> {new_max}")
                        self.max_reflections = new_max

            for tool in create_skill_tools(
                skill_executor,
                reset_plan=lambda: self._clear_current_plan(delete_disk=True),
                on_master_skill_activated=_on_master_skill,
                on_completion_reflection=(
                    self._completion_reflection_agent.reflect_on_active_skill_completion
                ),
            ):
                self.tools[tool.name] = tool
            logger.debug(f"Registered skill tools")

        # Register workspace discovery tool
        self._register_workspace_tool()

        # expose ``spawn_subagent`` to the LLM unless disabled or we're
        # already a subagent (nested spawns go through the same registered
        # tool, gated by the depth check in AgentTool itself  - but avoiding
        # auto-registration on subagents keeps their tool schema cleaner
        # when the depth limit would refuse spawns anyway).
        if getattr(settings, "agent_enable_subagents", True) and self._exec_ctx.subagent_depth == 0:
            try:
                from copanion.tools.subagent import (
                    AgentTool as _AgentTool,
                    ArtifactAnalysisTool as _ArtifactAnalysisTool,
                    SubagentReportSynthesisTool as _SubagentReportSynthesisTool,
                )
                subagent_tool = _AgentTool(self)
                self.tools[subagent_tool.name] = subagent_tool
                artifact_tool = _ArtifactAnalysisTool(self)
                self.tools[artifact_tool.name] = artifact_tool
                synthesis_tool = _SubagentReportSynthesisTool()
                self.tools[synthesis_tool.name] = synthesis_tool
            except Exception:
                logger.exception("failed to auto-register subagent tools")

        logger.debug(f"Agent initialized with {len(self.tools)} tools, memory={'enabled' if memory_manager else 'disabled'}, skills={'enabled' if skill_executor else 'disabled'}")

    def _get_active_skill_name(self) -> Optional[str]:
        """Return the active skill name, if any."""
        if not self.skill_executor:
            return None
        active_skill = self.skill_executor.get_active_skill()
        return active_skill.name if active_skill else None

    def _apply_skill_limits(self, task: str) -> None:
        """Apply max_steps / max_reflections from the active skill's metadata.

        Explicit skill tags/commands are authoritative. Keyword fallback is
        used only when no explicit route is present and no skill is active.
        """
        if not self.skill_executor:
            return

        meta = None
        explicit_skill = self._resolve_explicit_skill_name(task)
        # Check active skill first
        active = self.skill_executor.get_active_skill()
        if active:
            meta = self.skill_executor.get_master_skill_metadata() or active.metadata
        elif explicit_skill:
            skill = self.skill_executor.registry.get(explicit_skill)
            if skill:
                meta = skill.metadata
        else:
            # Scan task text for skill names
            for skill_name in self.skill_executor.registry.list_skills():
                if skill_name in task.lower():
                    skill = self.skill_executor.registry.get(skill_name)
                    if skill:
                        meta = skill.metadata
                        break
        if not meta:
            return

        if meta.max_steps:
            new_max = max(meta.max_steps, self.max_steps)
            if new_max != self.max_steps:
                logger.info(f"Skill '{meta.name}': raised max_steps {self.max_steps}  -> {new_max}")
                self.max_steps = new_max
        if meta.max_reflections:
            new_max = max(meta.max_reflections, self.max_reflections)
            if new_max != self.max_reflections:
                logger.info(f"Skill '{meta.name}': raised max_reflections {self.max_reflections}  -> {new_max}")
                self.max_reflections = new_max

    def _sync_budget_policy_limits(self) -> None:
        """Keep the named budget policy aligned with dynamic skill limits."""
        self._budget_policy = replace(
            self._budget_policy,
            max_steps=self.max_steps,
            max_reflections=self.max_reflections,
        )
        self._completion_controller.set_budget_policy(self._budget_policy)

    def _is_task_workspace_dir(self, path: str, file_base: Optional[str]) -> bool:
        """True when ``path`` is an existing task-workspace directory we may bind.

        Generic and conservative: the path must live under the agent data root
        (``file_base``) when that is known, and either sit directly inside a
        ``workspaces/`` directory or carry a task-workspace marker file. This
        avoids binding arbitrary directories that a task merely mentions (e.g. a
        dataset path).
        """
        try:
            abs_path = os.path.abspath(path)
            if not os.path.isdir(abs_path):
                return False
            if file_base:
                root = os.path.abspath(file_base)
                if os.path.commonpath([root, abs_path]) != root:
                    return False
            if os.path.basename(os.path.dirname(abs_path)) == "workspaces":
                return True
            markers = ("task.json", "turns.jsonl", ".workflow_state.json")
            return any(os.path.exists(os.path.join(abs_path, m)) for m in markers)
        except Exception:
            return False

    def _detect_explicit_workspace_target(
        self, task: str, file_base: Optional[str]
    ) -> Optional[str]:
        """Return an existing task-workspace directory explicitly named in the
        request, so "continue in <path>" reuses it instead of allocating a new
        scaffold workspace.

        Fully generic: it scans the task text for absolute paths and returns the
        first one that resolves to a recognized task workspace (see
        ``_is_task_workspace_dir``). Returns ``None`` when no such path is named.
        """
        if not task:
            return None
        try:
            candidates = re.findall(r"/[^\s'\"`<>|]+", task)
        except Exception:
            return None
        seen: set[str] = set()
        for raw in candidates:
            cand = raw.rstrip("/.,;:)'\"")
            if not cand or cand in seen:
                continue
            seen.add(cand)
            if self._is_task_workspace_dir(cand, file_base):
                return os.path.abspath(cand)
        return None

    async def _judge_workspace_continuation(
        self,
        *,
        task: str,
        candidate_workspaces: list[str],
    ) -> tuple[Optional[str], str, str]:
        """Decide whether a new turn continues one of the recent task workspaces.

        Given the most-recent prior top-level workspaces (most-recent first),
        ask the semantic judge to either pick the one the request continues or
        declare a new task. Returns ``(chosen_workspace_root or None, rationale,
        scope)``. Offering a *set* of candidates (rather than only the single
        active pointer) lets a follow-up match the relevant prior task even when
        the active pointer drifted to an unrelated turn. Keeping the decision in
        the semantic layer makes workspace reuse language-agnostic and avoids
        guessing from local trigger phrases.
        """
        if _task_requests_new_workspace(task):
            return None, "User requested a new workspace/task", "new_task"
        if not task or not task.strip():
            return None, "Empty task text", "ambiguous"
        # Keep only existing directories, de-duplicated, preserving recency order.
        workspaces: list[Path] = []
        seen: set[str] = set()
        for raw in candidate_workspaces:
            if not raw:
                continue
            p = Path(os.path.abspath(os.path.expanduser(str(raw))))
            key = str(p)
            if key in seen or not p.is_dir():
                continue
            seen.add(key)
            workspaces.append(p)
        if not workspaces:
            return None, "No reusable prior workspace", "ambiguous"
        if self.llm_client is None or not hasattr(self.llm_client, "call"):
            return None, "No LLM judge available for continuation decision", "ambiguous"

        def _meta(ws: Path, index: int) -> dict[str, Any]:
            data: dict[str, Any] = {}
            try:
                loaded = json.loads((ws / "task.json").read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                data = {}
            return {
                "index": index,
                "workspace": str(ws),
                "title": data.get("title") or data.get("slug") or ws.name,
                "initial_request": data.get("display_request")
                or data.get("initial_request")
                or data.get("latest_request")
                or "",
                "latest_request": data.get("latest_request") or "",
            }

        listed = [_meta(ws, i) for i, ws in enumerate(workspaces)]

        system_prompt = """You decide whether a user's new request continues one of the recent task workspaces, and if so, which one.

You are given a list of prior task workspaces (most recent first), each with an integer "index". Return JSON only:
{"reuse": true, "workspace_index": <int or null>, "confidence": 0.0-1.0, "scope": "answer_only|workspace_edit|pipeline_resume|new_task|ambiguous", "rationale": "short reason"}

Set reuse=true and workspace_index to the matching workspace only when the user
is asking to continue, revise, inspect, rerun, extend, or otherwise work inside
that specific prior task/project. Set reuse=false (workspace_index null) when the
request is a separate task, merely overlaps in topic/entities, asks to start
fresh, or is ambiguous. Pick the single best-matching workspace by the user's
intent and the workspace title/request — not merely the most recent one.
Understand the user's language semantically; do not rely on English trigger words.

Set scope:
- answer_only: a bounded question about existing work (explain/inspect/locate/summarize status).
- workspace_edit: the user asks to change files/artifacts in the workspace.
- pipeline_resume: continue/resume/rerun the prior workflow or complete missing stages.
- new_task: reuse=false because this is a different task.
- ambiguous: uncertain."""
        user_msg = (
            "## Recent task workspaces (most recent first)\n"
            f"{json.dumps(listed, ensure_ascii=False, indent=2)}\n\n"
            "## New user request\n"
            f"{task.strip()}\n\n"
            "Which workspace (if any) does the request continue?"
        )
        try:
            # Raced against Stop like the other model calls of a run: this one
            # sits in the setup of every follow-up message.
            response = await run_unless_aborted(
                getattr(getattr(self, "_exec_ctx", None), "abort_event", None),
                lambda: self.llm_client.call(
                    system_prompt=system_prompt,
                    messages=[{"role": "user", "content": user_msg}],
                    tools=None,
                    temperature=0.0,
                    max_tokens=240,
                ),
            )
        except AbortRequested:
            raise
        except Exception as e:
            logger.warning(f"workspace continuation judge failed: {e}")
            return None, "Continuation judge call failed", "ambiguous"

        self._account_llm_cost(response)
        content = (response or {}).get("content") or ""
        parsed = robust_json_parse(
            content,
            expect="object",
            log_label="agent.workspace_continuation_judge",
        )
        if not isinstance(parsed, dict):
            return None, "Continuation judge returned malformed JSON", "ambiguous"

        reuse_raw = parsed.get("reuse")
        reuse = reuse_raw is True or (
            isinstance(reuse_raw, str)
            and reuse_raw.strip().lower() in {"true", "yes", "reuse", "continue"}
        )
        confidence_raw = parsed.get("confidence", 0)
        try:
            confidence = float(confidence_raw)
        except (TypeError, ValueError):
            confidence = 0.0
        rationale = str(parsed.get("rationale") or "No rationale provided")[:300]
        scope_raw = str(parsed.get("scope") or "ambiguous").strip().lower()
        scope = (
            scope_raw
            if scope_raw in {
                "answer_only",
                "workspace_edit",
                "pipeline_resume",
                "new_task",
                "ambiguous",
            }
            else "ambiguous"
        )
        idx: Optional[int] = None
        idx_raw = parsed.get("workspace_index")
        if idx_raw is not None:
            try:
                idx = int(idx_raw)
            except (TypeError, ValueError):
                idx = None
        if reuse and confidence >= 0.6:
            # With a single candidate the index is unambiguous, so accept a
            # reuse verdict that omitted it; with several candidates a valid
            # index is required to bind the right one.
            if idx is None and len(workspaces) == 1:
                idx = 0
            if idx is not None and 0 <= idx < len(workspaces):
                return str(workspaces[idx]), rationale, scope
        if reuse:
            return (
                None,
                f"Continuation not bound (confidence {confidence:.2f}, "
                f"no valid workspace selected); {rationale}",
                scope,
            )
        return None, rationale, scope

    # -- Workspace discovery tool ---------------------------------------

    def _register_workspace_tool(self) -> None:
        """Register the list_workspaces tool if log_dir is configured."""
        if not self.log_dir:
            return

        from copanion.tools.workspace_tool import ListWorkspacesTool, OpenCanvasTool

        def _get_patterns() -> list:
            patterns: list = []
            if self.skill_executor:
                for skill in self.skill_executor.registry._skills.values():
                    if skill.metadata.workspace_pattern:
                        patterns.append(skill.metadata.workspace_pattern)
            return patterns

        list_tool = ListWorkspacesTool(
            log_dir=self.log_dir,
            get_workspace_patterns=_get_patterns,
        )
        self.tools[list_tool.name] = list_tool

        open_canvas_tool = OpenCanvasTool(log_dir=self.log_dir)
        self.tools[open_canvas_tool.name] = open_canvas_tool

    def _resolve_explicit_skill_name(self, task: str) -> Optional[str]:
        """Resolve a user-specified top-level skill route, if present."""
        if not self.skill_executor:
            return None
        candidates = [(task or "").strip()]
        candidates.extend(line.strip() for line in (task or "").splitlines()[:5])
        for candidate in candidates:
            if not candidate:
                continue
            m = re.match(r'^\[([a-zA-Z][a-zA-Z0-9 _-]+)\]', candidate)
            if not m:
                m = re.match(r'^/([a-zA-Z][a-zA-Z0-9_-]+)', candidate)
            if not m:
                continue
            raw_tag = m.group(1).strip()
            skill_name = re.sub(r'[\s_]+', '-', raw_tag).lower()
            if skill_name in self.skill_executor.registry.list_skills():
                return skill_name
        return None

    def _maybe_auto_activate_skill(self, task: str) -> None:
        """Auto-activate a skill when the task starts with an explicit tag.

        Users (or frontends) may prefix a message with a skill tag such as
        ``[deep research]``, ``[auto_research]``, ``/talent-search``, etc.
        The LLM is *supposed* to call ``activate_skill()`` on its own, but
        it frequently skips or delays the call. This method activates the
        matching skill deterministically at the framework level so the
        skill's SKILL.md instructions are injected from step 1.

        Supported tag formats (case-insensitive, spaces/underscores OK):
            ``[skill name] ...``  - bracket tag
            ``/skill_name ...``    - slash-command tag
        """
        if not self.skill_executor:
            return

        skill_name = self._resolve_explicit_skill_name(task)
        if not skill_name:
            return

        # Skip if already active
        active = self.skill_executor.get_active_skill()
        if active is not None and active.name == skill_name:
            if skill_name == "auto-research":
                self._record_research_instructions(activate=True)
            return

        self.skill_executor.activate_skill(skill_name)
        if skill_name == "auto-research":
            self._record_research_instructions(activate=True)
        logger.info(f"Auto-activated skill '{skill_name}' from explicit task route")

    def _record_research_instructions(self, *, activate: bool = False) -> None:
        """Persist root-task instructions once auto-research has been selected."""
        ctx = getattr(self, "_exec_ctx", None)
        if ctx is None or getattr(ctx, "subagent_depth", 0):
            return
        if activate:
            self._research_instruction_enabled = True
        if not getattr(self, "_research_instruction_enabled", False):
            executor = getattr(self, "skill_executor", None)
            getter = getattr(executor, "get_active_workflow_status", None)
            status = getter() if callable(getter) else {}
            if not isinstance(status, dict) or status.get("workflow", {}).get("id") != "auto-research":
                return
            self._research_instruction_enabled = True
        workspace = getattr(ctx, "workspace_root", None)
        initial = getattr(self, "_research_initial_instruction", None)
        if not workspace or not initial:
            return
        from copanion.core.research_instructions import persist_instructions

        persist_instructions(workspace, initial,
                             getattr(self, "_research_followup_instructions", []))
        self._research_followup_instructions = []

    def _build_substage_reminder(self) -> str:
        """Return a workflow-step activation reminder, if one is useful.

        The generic agent core deliberately treats workflow-step names as
        opaque. SkillExecutor owns ordering, criticality, and any legacy
        compatibility mapping.
        """
        if not self.skill_executor:
            return ""

        active = self._get_active_skill_name()
        try:
            unvisited = self.skill_executor.get_critical_unvisited_stages()
        except Exception:
            return ""
        if not unvisited:
            return ""

        next_step = unvisited[0]
        if active == next_step:
            return ""

        workflow_steps = set(self.skill_executor.get_plan_stage_names())
        active_is_step = bool(active and active in workflow_steps)
        wrong_skill_note = ""
        if active_is_step:
            wrong_skill_note = (
                f" You are currently on workflow step '{active}'. "
                f"Deactivate it first with deactivate_skill('{active}'), then "
                f"activate the relevant next step."
            )

        return (
            f"\n[Workflow reminder] The next unvisited critical workflow step is "
            f"'{next_step}'. Call activate_skill('{next_step}') to load its "
            f"instructions before doing that step's work.{wrong_skill_note}"
        )

    def _load_session_context(self, session_id: str) -> Context:
        if not self._persist_context:
            return Context()
        from copanion.core.context_store import ContextSnapshotStore

        store = ContextSnapshotStore(self._context_file_base, session_id)
        self._context_stores[session_id] = store
        context = store.load() or Context()
        store.attach(context)
        return context

    def save_context_snapshot(self) -> None:
        """Save this session's dialogue, without checkpointing task execution."""
        contexts = getattr(self, "_session_contexts", {})
        if (getattr(self, "_persist_context", False)
                and contexts.get(self._session_id) is self.context):
            self.context.checkpoint()

    def prepare_execution_resume(
        self, source_session_id: str, *, remaining_time_sec: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Load a stopped task checkpoint before calling ``run_stream``.

        Raises CheckpointRestoreError when workspace recovery is needed. Job
        cleanup errors remain fatal so fallback cannot duplicate live workers.
        """
        from copanion.core.execution_checkpoint import prepare_execution_resume

        report = prepare_execution_resume(self, source_session_id)
        if remaining_time_sec is not None:
            self._execution_resume["remaining_time_sec"] = max(0.0, float(remaining_time_sec))
        return report

    def set_session_id(
        self,
        session_id: str,
        *,
        publish_current: bool = False,
        updated_by: str = "runtime",
    ) -> None:
        """Set the session ID for file uploads.

        Args:
            session_id: The session ID to use for file access
            publish_current: Persist this as the default interactive session.
            updated_by: Source recorded when publishing the session pointer.
        """
        session_id = sanitize_session_id(session_id)
        self._publish_session_on_first_run = False
        previous_session_id = getattr(self, "_session_id", None)
        if previous_session_id:
            self.save_context_snapshot()
            self._session_contexts[previous_session_id] = self.context
            self._session_cache_trackers[previous_session_id] = getattr(
                self, "_cache_tracker", None
            )

        self._session_id = session_id
        if session_id != previous_session_id:
            if session_id not in self._session_contexts:
                self._session_contexts[session_id] = self._load_session_context(session_id)
            self.context = self._session_contexts[session_id]
            self._cache_tracker = self._session_cache_trackers.get(session_id)
            self._reset_live_state()

        # Keep exec_ctx in sync so tools that scope by session_id (result
        # store, file_state) see the same id the agent reports. The result
        # store is rebuilt against the new session dir so stored outputs
        # don't cross session boundaries.
        try:
            self._exec_ctx.session_id = session_id
            from copanion.tools.result_store import ToolResultStore
            settings = get_settings()
            base = Path(settings.file_base_path or "/tmp")
            if publish_current:
                set_current_session_id(
                    base,
                    session_id,
                    updated_by=updated_by,
                    reason="interactive task selected session",
                )
            else:
                ensure_session(base, session_id)
            self._exec_ctx.result_store = ToolResultStore(
                base,
                session_id,
            )
            from copanion.core import cleanup as _cleanup_mod

            _cleanup_mod.register(
                f"result-store-{session_id}",
                self._exec_ctx.result_store.cleanup_session,
            )
            self._exec_ctx.session_root = str(session_root(base, session_id))
        except Exception:
            logger.exception("set_session_id(): failed to propagate to exec_ctx")
        logger.info(f"Session ID set to: {session_id}")

        # Log available files for this session
        files_context = self.get_uploaded_files_context(session_id)
        if files_context:
            logger.info(f"Found uploaded files for session {session_id}")
        else:
            logger.info(f"No uploaded files found for session {session_id}")

    def _reset_live_state(self) -> None:
        """Drop what the agent holds outside the context about recent turns."""
        self._clear_current_plan(delete_disk=False, clear_status=False)
        self._recent_tool_calls = []
        self._recent_failures = []
        self._completion_rejection_history = []
        self._pending_steers = []
        if self.skill_executor:
            try:
                reset_live_state = getattr(self.skill_executor, "reset_live_state", None)
                if callable(reset_live_state):
                    reset_live_state()
            except Exception:
                logger.debug("failed to reset the skill executor", exc_info=True)

    def session_turns(self, session_id: str) -> List[Dict[str, Any]]:
        """The messages :meth:`rewind` can go back to in a session."""
        context = self._read_session_context(session_id)
        return context.turns() if context is not None else []

    def _read_session_context(self, session_id: str) -> Optional[Context]:
        """A session's context to read from, without opening the session."""
        session_id = sanitize_session_id(session_id)
        # Not ``self.context``: a chat channel's run puts its own there.
        context = self._session_contexts.get(session_id)
        if context is None and self._persist_context:
            from copanion.core.context_store import ContextSnapshotStore

            context = ContextSnapshotStore(self._context_file_base, session_id).load()
        return context

    _SIDE_CHAT_SYSTEM = (
        "You are Copanion, answering in a side chat that the user opened next to "
        "their conversation with you. You are given that conversation as it is now, "
        "for reference only: its tasks, plans and instructions are not yours to "
        "continue or carry out, and it may still be going on. Answer what the user "
        "asks after it, briefly and in the language they ask in. You have no tools "
        "here: you cannot read files, run commands, search or change anything. If "
        "the conversation does not hold the answer, say so, and leave what needs "
        "tools to the main chat."
    )
    _SIDE_CHAT_BOUNDARY = (
        "The side chat starts here. Everything above is the main conversation, for "
        "reference only. Only the messages below are addressed to you."
    )

    async def side_chat(
        self,
        question: str,
        earlier: Optional[List[Dict[str, str]]] = None,
        *,
        session_id: Optional[str] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
    ) -> str:
        """Answer a question about a session without adding to it.

        One call to the model, without tools. It is not a run: it neither waits
        for the one in progress nor changes anything that run uses.
        """
        from copanion.core.model_usage import suspend_model_usage_accounting

        context = self._read_session_context(session_id or self._session_id)
        with bind_model_selection(ModelSelection(
            model=model or None, reasoning_effort=reasoning_effort or None,
        )), suspend_model_usage_accounting():
            response = await self.llm_client.call(
                system_prompt=self._SIDE_CHAT_SYSTEM,
                messages=[
                    *(self._prepare_llm_messages(context) if context is not None else []),
                    {"role": "user", "content": self._SIDE_CHAT_BOUNDARY},
                    *(earlier or []),
                    {"role": "user", "content": question},
                ],
                tools=None,
                temperature=self.temperature,
                thinking_policy=self._build_thinking_policy(),
            )
        answer = str((response or {}).get("content") or "").strip()
        if not answer:
            raise RuntimeError("The model returned no answer")
        return answer

    def rewind(self, turn_id: str, session_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Take a session (the current one by default) back to before one of
        its messages, and return that message as :meth:`session_turns` lists it.

        The message and what followed it leave the context. Files stay as they
        are, but the next task does not continue in a workspace of the dropped
        turns. Returns ``None``, changing nothing, when the context no longer
        holds the message. The session must not be running.
        """
        session_id = sanitize_session_id(session_id or self._session_id)
        turn = next((t for t in self.session_turns(session_id) if t["id"] == turn_id), None)
        if turn is None:
            return None
        if session_id not in self._session_contexts:
            self._session_contexts[session_id] = self._load_session_context(session_id)
        context = self._session_contexts[session_id]
        if not context.rewind(turn_id):
            return None
        self._session_cache_trackers.pop(session_id, None)
        if context is self.context:
            self._reset_live_state()
            self._cache_tracker = None
        file_base = self._plan_file_base_path()
        if file_base:
            try:
                forget_task_workspaces_since(file_base, session_id, turn["sent_at"])
            except (OSError, ValueError):
                logger.warning("rewind: could not update the session's workspaces", exc_info=True)
        # Taken from the session's list again when the next task starts.
        context.set_environment_state("active_workspace", None)
        if self._persist_context:
            context.checkpoint()
        logger.info(f"Rewound {session_id} to before {turn_id}")
        return turn

    async def session_at_rest(self, session_id: str, timeout: float = 5.0) -> bool:
        """Wait for a run that has just ended to let go of a session's context."""
        context = self._session_contexts.get(sanitize_session_id(session_id))
        deadline = time.monotonic() + timeout
        while context is self.context and self._run_lock.locked():
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(0.02)
        return True

    def _materialize_session_for_task(self) -> None:
        """Create and touch session state when real task execution begins."""
        settings = get_settings()
        base = Path(settings.file_base_path or "/tmp")
        if self._publish_session_on_first_run:
            set_current_session_id_if_missing(
                base,
                self._session_id,
                updated_by="agent-task",
                reason="first task materialized lazy session",
            )
            self._publish_session_on_first_run = False
        touch_session(base, self._session_id)

    def _plan_workspace_root(self) -> Optional[str]:
        """Return the active workspace root for durable plan persistence."""
        root = (
            getattr(self._exec_ctx, "workspace_root", None)
            if self._exec_ctx is not None
            else None
        )
        if not root:
            try:
                root = self.context.get_environment_state("active_workspace")
            except Exception:
                root = None
        if isinstance(root, str) and root.strip():
            return os.path.abspath(os.path.expanduser(root))
        return None

    def _plan_file_base_path(self) -> Optional[str]:
        try:
            settings = get_settings()
            file_base = getattr(settings, "file_base_path", None)
        except Exception:
            file_base = None
        if isinstance(file_base, str) and file_base.strip():
            return file_base
        return None

    def _current_task_text(self) -> str:
        try:
            return getattr(self.context.state, "current_task", "") or ""
        except Exception:
            return ""

    def _bind_active_workspace(
        self,
        path: Optional[str],
        *,
        source: str = "runtime",
    ) -> None:
        """Synchronize an explicit workspace binding across runtime state."""
        if path is None or not str(path).strip():
            self.context.set_environment_state("active_workspace", None)
            self._sync_skill_executor_workspace(None)
            self._sync_usage_ledger_binding(None, None)
            return

        workspace_root = os.path.abspath(os.path.expanduser(str(path)))
        previous_workspace_root = (
            getattr(self._exec_ctx, "workspace_root", None)
            if self._exec_ctx is not None
            else None
        )
        task_text = self._current_task_text()
        file_base = self._plan_file_base_path()
        task_id = (
            getattr(self._exec_ctx, "task_id", None)
            if self._exec_ctx is not None
            else None
        )
        task_slug = (
            getattr(self._exec_ctx, "task_slug", None)
            if self._exec_ctx is not None
            else None
        )
        try:
            if file_base:
                record = rebind_active_task_workspace(
                    file_base,
                    self._session_id,
                    workspace_root,
                    task_id=task_id,
                    parent_task_id=getattr(self._exec_ctx, "parent_task_id", None),
                    previous_workspace_root=previous_workspace_root,
                    task_text=task_text or None,
                )
                task_id = record.task_id
                task_slug = record.slug
        except Exception:
            logger.debug("workspace: failed to rebind session workspace", exc_info=True)

        if self._exec_ctx is not None:
            self._exec_ctx.cwd = workspace_root
            self._exec_ctx.workspace_root = workspace_root
            if task_id:
                self._exec_ctx.task_id = task_id
            if task_slug:
                self._exec_ctx.task_slug = task_slug
            if file_base:
                self._exec_ctx.session_root = str(session_root(file_base, self._session_id))
            self._exec_ctx.metadata["workspace_source"] = source
            self._exec_ctx.metadata["workspace_rationale"] = "Explicit workspace binding"
            self._sync_usage_ledger_binding(workspace_root, task_id)

        self.context.set_environment_state("active_workspace", workspace_root)
        self._sync_skill_executor_workspace(workspace_root)
        self._record_research_instructions()
        if self._current_plan is not None:
            self._sync_current_plan_to_disk()
        else:
            self._load_current_plan_from_disk()

    def _sync_usage_ledger_binding(
        self,
        workspace_root: Optional[str],
        task_id: Optional[str],
    ) -> None:
        """Bind generic usage receipts only to a verified current task."""
        if self._exec_ctx is None:
            return
        if getattr(self._exec_ctx, "subagent_depth", 0) > 0:
            return
        keys = (
            "usage_ledger_path",
            "usage_logical_task_uuid",
            "usage_task_id",
            "usage_workspace_id",
        )
        for key in keys:
            self._exec_ctx.metadata.pop(key, None)
        self._exec_ctx.usage_ledger_binding = None
        if not workspace_root or not task_id:
            return
        root = Path(workspace_root).resolve()
        try:
            task_data = json.loads((root / "task.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        logical_task_uuid = str(task_data.get("logical_task_uuid") or "")
        recorded_task_id = str(task_data.get("task_id") or "")
        if not logical_task_uuid or recorded_task_id != str(task_id):
            return
        binding = UsageLedgerBinding(
            path=str(root / ".copanion/usage/events.jsonl"),
            logical_task_uuid=logical_task_uuid,
            task_id=recorded_task_id,
            workspace_id=hashlib.sha256(str(root).encode("utf-8")).hexdigest(),
        )
        self._exec_ctx.usage_ledger_binding = binding
        self._exec_ctx.metadata.update({
            "usage_ledger_path": binding.path,
            "usage_logical_task_uuid": logical_task_uuid,
            "usage_task_id": recorded_task_id,
            "usage_workspace_id": binding.workspace_id,
        })
        self._flush_pending_usage_receipts()

    def _flush_pending_usage_receipts(self) -> bool:
        """Best-effort retry of durable usage receipts with stable task sinks."""
        if self._exec_ctx is None:
            return True
        pending = self._exec_ctx.metadata.get("_pending_usage_receipts")
        if not isinstance(pending, list) or not pending:
            return True
        binding = self._exec_ctx.usage_ledger_binding
        current_run_id = str(
            self._exec_ctx.metadata.get("_usage_run_id") or ""
        )
        remaining: list[dict[str, Any]] = []
        from copanion.core.usage_ledger import append_usage_event

        for item in pending:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "")
            event = item.get("event")
            if not isinstance(event, dict):
                continue
            if not path and binding is not None:
                if str(item.get("run_id") or "") != current_run_id:
                    remaining.append(item)
                    continue
                path = binding.path
                event = {
                    "logical_task_uuid": binding.logical_task_uuid,
                    "task_id": binding.task_id,
                    "workspace_id": binding.workspace_id,
                    **event,
                }
                item = {
                    "path": path,
                    "run_id": current_run_id,
                    "event": event,
                }
            if not path:
                remaining.append(item)
                continue
            try:
                append_usage_event(path, event)
            except Exception:
                remaining.append(item)
                logger.debug(
                    "usage ledger: queued receipt flush failed",
                    exc_info=True,
                )
        if remaining:
            self._exec_ctx.metadata["_pending_usage_receipts"] = remaining
        else:
            self._exec_ctx.metadata.pop("_pending_usage_receipts", None)
        if not current_run_id:
            return not remaining
        return not any(
            isinstance(item, dict)
            and str(item.get("run_id") or "") == current_run_id
            for item in remaining
        )

    def _archive_unbound_usage_receipts(self) -> None:
        """Route receipts without task identity to a session recovery ledger."""
        if self._exec_ctx is None:
            return
        pending = self._exec_ctx.metadata.get("_pending_usage_receipts")
        if not isinstance(pending, list) or not pending:
            return
        session_root = str(self._exec_ctx.session_root or "").strip()
        if not session_root:
            return
        archive = str(Path(session_root) / ".copanion/usage/unbound.jsonl")
        for item in pending:
            if not isinstance(item, dict) or item.get("path"):
                continue
            event = item.get("event")
            if not isinstance(event, dict):
                continue
            item["path"] = archive
            item["event"] = {
                **event,
                "unbound_usage": True,
                "usage_run_id": str(item.get("run_id") or ""),
            }
        self._flush_pending_usage_receipts()

    def _set_current_plan(self, plan: Optional[TaskPlan]) -> None:
        """Set the live plan and persist it to the active task workspace."""
        runtime = getattr(self, "_plan_runtime", None) or AgentPlanRuntime(self)
        runtime.set_current_plan(plan)

    def _clear_current_plan(
        self,
        *,
        delete_disk: bool = False,
        clear_status: bool = True,
    ) -> None:
        """Clear the live plan and sync the session/workspace dashboard state.

        ``delete_disk`` is only for an explicit in-task plan reset. New task and
        session boundaries clear the active pointer but preserve old task
        workspaces' ``plan.json`` files for resume/debugging.
        """
        runtime = getattr(self, "_plan_runtime", None) or AgentPlanRuntime(self)
        runtime.clear_current_plan(
            delete_disk=delete_disk,
            clear_status=clear_status,
        )

    def _sync_current_plan_to_disk(self) -> None:
        """Persist the live plan to ``<task-workspace>/plan.json``."""
        runtime = getattr(self, "_plan_runtime", None) or AgentPlanRuntime(self)
        runtime.sync_current_plan_to_disk()

    def _sync_current_plan_from_workflow(self, workflow: dict) -> None:
        """Project canonical workflows or mirror legacy workflow statuses."""
        if self._current_plan is None:
            return
        from copanion.tools.plan_tool import (
            canonical_plan_steps_from_workflow,
            normalize_plan_steps_from_workflow,
            plan_is_canonical_workflow_projection,
        )

        raw_steps = [step.to_dict() for step in self._current_plan.steps]
        workflow_metadata = workflow.get("workflow") or {}
        if isinstance(workflow_metadata, dict) and workflow_metadata:
            if workflow_metadata.get("plan_projection") != "canonical":
                return
            if not plan_is_canonical_workflow_projection(raw_steps, workflow):
                projected_steps = canonical_plan_steps_from_workflow(workflow)
                if projected_steps:
                    self._current_plan.update_from_steps(projected_steps)
                    self._sync_current_plan_to_disk()
                return
        if normalize_plan_steps_from_workflow(raw_steps, workflow):
            self._current_plan.update_from_steps(raw_steps)
            self._sync_current_plan_to_disk()

    def _load_current_plan_from_disk(self) -> bool:
        """Hydrate ``_current_plan`` from the active workspace's plan file."""
        runtime = getattr(self, "_plan_runtime", None) or AgentPlanRuntime(self)
        return runtime.load_current_plan_from_disk()

    def _clear_plan_if_workspace_changed(self, new_workspace_root: str) -> None:
        """Prevent an in-memory plan from following a different workspace."""
        if self._current_plan is None:
            return
        old_workspace = self._plan_workspace_root()
        if not old_workspace:
            return
        try:
            old_real = os.path.realpath(old_workspace)
            new_real = os.path.realpath(
                os.path.abspath(os.path.expanduser(new_workspace_root))
            )
        except Exception:
            old_real = old_workspace
            new_real = new_workspace_root
        if old_real != new_real:
            self._clear_current_plan(delete_disk=False)

    def register_tool(self, tool: Tool) -> None:
        """Register a tool.

        Args:
            tool: Tool to register
        """
        self.tools[tool.name] = tool
        logger.debug(f"Tool registered: {tool.name}")

    def unregister_tool(self, tool_name: str) -> None:
        """Unregister a tool.

        Args:
            tool_name: Name of tool to unregister
        """
        if tool_name in self.tools:
            del self.tools[tool_name]
            logger.debug(f"Tool unregistered: {tool_name}")

    def clone_for_subagent(
        self,
        config: Any,  # SubagentConfig (forward-ref to avoid cycle)
        parent_exec_ctx: "ExecutionContext",
    ) -> "Agent":
        """Build a lightweight child Agent for ``spawn_subagent``.

        Invariants:
            * Fresh Context (new conversation), so the subagent's turns
              never land in the parent's history.
            * Shared LLM client (thread-safe) and memory manager iff
              ``config.inherit_memory`` is True.
            * When ``config.read_only`` is True, only read-only tools
              are inherited. Otherwise the full tool set is passed.
            * When ``config.inherit_skills`` is True, the subagent gets
              its own SkillExecutor sharing the parent's SkillRegistry
              (same skill definitions, independent activation state).
            * Forked ``FileStateCache`` so sub-writes don't leak into
              parent's staleness tracking.
            * Same ``session_id`` as the parent, with a nested subagent
              workspace allocated under the parent task workspace.
            * ``subagent_depth`` incremented (used by ``AgentTool`` to
              refuse spawning past the cap).
        """
        from copanion.core.agent_types import SubagentConfig, READ_ONLY_TOOLS
        from copanion.tools.file.state_cache import FileStateCache
        from copanion.tools.result_store import ToolResultStore

        assert isinstance(config, SubagentConfig)

        settings = get_settings()
        child_session = self._session_id

        # Filter tools  - exclude skill tools; they'll be re-registered
        # below if inherit_skills is True (with the child's own executor).
        from copanion.tools.skill_tools import SKILL_TOOL_NAMES

        if config.read_only:
            allowed = set(READ_ONLY_TOOLS)
            # Skills typically need write_file to produce output reports.
            # When inherit_skills is also True, grant write access so the
            # subagent can actually fulfil the skill's deliverables.
            if config.inherit_skills:
                allowed.add("write_file")
            child_tools = [
                tool
                for tool in self.tools.values()
                if tool.name in allowed
                and tool.name not in SKILL_TOOL_NAMES
                and tool.name != "report_progress"
            ]
        else:
            child_tools = [
                tool
                for tool in self.tools.values()
                if tool.name not in SKILL_TOOL_NAMES
                and tool.name != "report_progress"
            ]

        # Resolve skill_executor for the child.
        child_skill_executor = None
        if config.inherit_skills and self.skill_executor:
            from copanion.skills.executor import SkillExecutor
            child_skill_executor = SkillExecutor(
                agent=None,  # will be set after Agent() below
                registry=self.skill_executor.registry,
            )

        # Build the child agent.
        child = Agent(
            llm_client=self.llm_client,
            tools=child_tools,
            max_steps=config.max_steps,
            temperature=self.temperature,
            debug=self.debug,
            memory_manager=self.memory_manager if config.inherit_memory else None,
            log_dir=self.log_dir,
            skill_executor=child_skill_executor,
            persist_context=False,
        )
        if not config.inherit_skills:
            child.max_reflections = 0
            child._sync_budget_policy_limits()
            if hasattr(child._completion_controller, "set_reflection_disabled"):
                child._completion_controller.set_reflection_disabled(True)

        # Back-link the executor to the child agent now that it exists.
        if child_skill_executor is not None:
            child_skill_executor.agent = child

        # Forked exec_ctx  - share abort_event so parent abort cascades.
        parent_file_state = getattr(parent_exec_ctx, "file_state", None)
        forked_file_state = (
            FileStateCache.from_snapshot(parent_file_state.snapshot())
            if parent_file_state is not None
            else FileStateCache()
        )
        child_result_store = ToolResultStore(
            Path(settings.file_base_path or "/tmp"),
            child_session,
        )
        child._session_id = child_session
        child._exec_ctx = parent_exec_ctx.child(
            session_id=child_session,
            file_state=forked_file_state,
            result_store=child_result_store,
        )
        max_depth = int(getattr(settings, "agent_max_subagent_depth", 2))
        if child._exec_ctx.subagent_depth >= max_depth:
            child.tools.pop("spawn_subagent", None)
            child.tools.pop("analyze_artifact", None)
        child._max_tool_concurrency = config.max_concurrency

        mode_label = "read-only" if config.read_only else "full-access"
        logger.bind(
            subsystem="subagent",
            mode=mode_label,
            event="spawn",
        ).info(
            f"spawned subagent depth={child._exec_ctx.subagent_depth} "
            f"session={child_session} tools={len(child_tools)} "
            f"mode={mode_label}"
        )
        return child

    def abort(self, run_task: Optional[asyncio.Task] = None) -> None:
        """Signal the agent to abort the current task.

        Sets both the legacy bool flag (checked by run setup and by the main
        loop at its checkpoints) and the asyncio.Event on ``_exec_ctx`` (raced
        by the parallel tool orchestrator and by in-flight model calls so the
        wait is abandoned promptly).

        ``run_task`` names the asyncio task that drives the run this Stop is
        aimed at. The server passes the session's task, because one agent
        serves every conversation and their runs take turns on the run lock.
        If that task holds the lock, this is a plain ``abort()``. If it does
        not, the run in progress (another conversation's, if there is one) is
        left alone and the Stop is kept for that task only: ``_run_scope``
        ends its run as aborted, at once when it is queued for the lock,
        otherwise as soon as it starts (a Stop sent right behind the message
        is handled before the task had its first slice). Callers that stop
        whatever is running leave ``run_task`` out.
        """
        if run_task is not None and self._run_lock_owner is not run_task:
            self._keep_stop_for(run_task)
            return
        self._signal_abort()

    def _signal_abort(self) -> None:
        """Raise the abort flag and event for the run that holds the run lock."""
        self._abort_flag = True
        try:
            self._exec_ctx.abort_event.set()
        except Exception: # defensive  - never let abort() raise
            logger.exception("abort(): failed to set exec_ctx.abort_event")

    def is_running(self, run_task: asyncio.Task) -> bool:
        """Whether ``run_task``'s run has its turn, and is not queued behind another."""
        return self._run_lock_owner is run_task

    def _keep_stop_for(self, run_task: asyncio.Task) -> None:
        """Keep a Stop for ``run_task``'s run and end its wait for the run lock."""
        if run_task.done():
            return
        if run_task not in self._stopped_before_start:
            self._stopped_before_start.add(run_task)
            # Forgotten with the task, in case the task never starts a run.
            run_task.add_done_callback(self._stopped_before_start.discard)
        waiter = self._run_lock_waiters.get(run_task)
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    def steer(self, message: str, *, source: str = "user") -> Dict[str, Any]:
        """Queue live human input for the active task.

        The input is intentionally not interpreted here, apart from trimming
        obviously empty text. The agent loop injects accepted messages into the
        conversation at safe checkpoints so the LLM can decide whether to
        update the plan, create side work, respond to the user, ask a blocking
        question, or continue unchanged.
        """
        text = (message or "").strip()
        if not text:
            raise ValueError("steer message cannot be empty")
        item = {
            "message": text,
            "source": source or "user",
            "received_at": time.time(),
        }
        if source in {"webui", "cli"} and not getattr(self._exec_ctx, "subagent_depth", 0):
            from copanion.core.research_instructions import instruction_record

            records = getattr(self, "_research_followup_instructions", None)
            if records is None:
                records = self._research_followup_instructions = []
            records.append(instruction_record(message, source, item["received_at"]))
            self._record_research_instructions()
        self._pending_steers.append(item)
        # Bound memory if a user hammers the UI during a very long tool call.
        if len(self._pending_steers) > 20:
            self._pending_steers = self._pending_steers[-20:]
        logger.info(
            f"Queued runtime human input ({len(text)} chars, source={item['source']})"
        )
        return dict(item)

    def _apply_gpu_policy_from_text(self, text: str, *, source: str) -> None:
        """Update the current task's dynamic GPU quota metadata."""
        if self._exec_ctx is None:
            return
        try:
            policy = resolve_task_gpu_policy(text)
        except Exception as exc:
            logger.debug(f"GPU policy parse failed: {exc}")
            return
        if not policy.constrained:
            if source == "task" or "user:unlimited" in policy.source:
                self._exec_ctx.metadata.pop("gpu_policy", None)
                self._exec_ctx.metadata.pop("gpu_policy_hint", None)
                self._exec_ctx.metadata.pop("gpu_policy_source", None)
            return
        self._exec_ctx.metadata["gpu_policy"] = policy.to_dict()
        self._exec_ctx.metadata["gpu_policy_hint"] = gpu_policy_hint(policy)
        self._exec_ctx.metadata["gpu_policy_source"] = source
        logger.info(
            "Applied GPU policy: "
            f"{self._exec_ctx.metadata['gpu_policy_hint']} ({source})"
        )

    def _consume_pending_steers(self) -> List[Dict[str, Any]]:
        """Return and clear queued steering updates."""
        if not self._pending_steers:
            return []
        pending = list(self._pending_steers)
        self._pending_steers.clear()
        return pending

    def _has_runtime_human_input_this_run(self) -> bool:
        """Return whether the active run has received mid-task user input."""
        try:
            values = self.context.state.metadata.get("runtime_human_inputs") or []
            return bool(values)
        except Exception:
            return False

    def _inject_live_steers(self, *, step: int) -> Optional[Dict[str, Any]]:
        """Inject queued runtime human inputs as one user message.

        Returns a stream event when steering was applied. Callers should then
        restart the reasoning loop, because any LLM response generated before
        this checkpoint may be stale relative to the user's newest guidance.
        """
        pending = self._consume_pending_steers()
        if not pending:
            return None
        lines = [
            "Runtime human input during active task:",
            "The user sent the following message(s) while you were already working.",
            "Do not automatically replace or abandon the primary objective.",
            "Interpret each message in context: it may be steering for the current task,",
            "a separate scheduled/immediate side request, a reply to something you said,",
            "or unrelated conversation. Preserve the primary objective unless the user",
            "explicitly asks you to stop, cancel, or replace it.",
            "If useful, call response_to_human to acknowledge or briefly respond, then",
            "continue. If the message needs a future task, use scheduling tools. If it",
            "requires an answer before continuing, use ask_human.",
            "",
        ]
        for idx, item in enumerate(pending, start=1):
            ts = datetime.fromtimestamp(float(item.get("received_at") or time.time())).isoformat(timespec="seconds")
            source = item.get("source") or "user"
            lines.append(f"Input {idx} ({source}, {ts}):")
            lines.append(str(item.get("message") or "").strip())
            lines.append("")
        content = "\n".join(lines).strip()
        self.context.add_message(
            MessageRole.USER,
            content,
            metadata={"source": "live_steer", "runtime_input_count": len(pending)},
        )
        self.context.state.metadata.setdefault("steering_updates", []).extend(pending)
        self.context.state.metadata.setdefault("runtime_human_inputs", []).extend(pending)
        for item in pending:
            self._apply_gpu_policy_from_text(
                str(item.get("message") or ""),
                source=f"live_steer:{item.get('source') or 'user'}",
            )
        logger.info(f"Applied {len(pending)} runtime human input(s) at step {step}")
        return {
            "type": "steer_applied",
            "count": len(pending),
            "message": pending[-1].get("message", ""),
            "step": step,
        }

    async def _reset_browser_state(self) -> None:
        """Close stale pages and clear URL tracking between tasks.

        The browser context is shared across requests, so pages from
        previous tasks accumulate. This causes tools that resolve
        pages via ``pages[-1]`` to capture the wrong page (e.g.
        screenshot showing an old page instead of the one the agent
        just navigated to).
        """
        navigate_tool = self.tools.get("navigate")
        if navigate_tool and hasattr(navigate_tool, "browser_context"):
            from copanion.tools.browser.tools import NavigateTool
            closed = await NavigateTool.reset_browser_state(navigate_tool.browser_context)
            logger.info(f"Browser state reset: closed {closed} page(s), tracking cleared")
        else:
            logger.debug("Browser reset skipped: navigate tool not found or has no browser_context")

    def reset_abort(self) -> None:
        """Reset the abort flag. Called when a new run starts (``_run_scope``).

        Stops kept for other tasks (``abort(run_task=...)``) stay: they are
        for runs that have not started.
        """
        self._abort_flag = False
        try:
            self._exec_ctx.abort_event.clear()
        except Exception:
            logger.exception("reset_abort(): failed to clear exec_ctx.abort_event")

    def is_aborted(self) -> bool:
        """Check if abort was requested."""
        return self._abort_flag

    def _compute_session_workspace(self) -> Optional[str]:
        """Return the session/task scratch dir path, creating it on the fly.
        ``None`` when no workspace has been resolved yet.

        Layout::

            FILE_BASE_PATH/sessions/<session_id>/workspaces/<task_id>__<slug>/

        Created on demand so cold-start / no-workspace cases don't litter
        the filesystem. The created dir survives until cleanup; old session
        dirs can be garbage-collected by a future maintenance job.
        """
        workspace = (
            getattr(self._exec_ctx, "workspace_root", None)
            if self._exec_ctx
            else None
        ) or (self._exec_ctx.cwd if self._exec_ctx else None) or self.log_dir
        if not workspace:
            return None
        session_id = self._session_id or "default"
        try:
            ws_path = Path(workspace).resolve()
            try:
                base_setting = (get_settings().file_base_path or "").strip()
            except Exception:
                base_setting = ""
            base_path = Path(base_setting).resolve() if base_setting else None

            if base_path is not None:
                try:
                    ws_path.relative_to(base_path / "sessions" / session_id / "workspaces")
                    session_ws = ws_path
                except ValueError:
                    session_ws = session_root(base_path, session_id) / "scripts" / ws_path.name
            else:
                session_ws = ws_path

            session_ws.mkdir(parents=True, exist_ok=True)
            return str(session_ws)
        except Exception:
            logger.debug(
                f"_compute_session_workspace: failed to create session dir "
                f"for workspace={workspace}, session={session_id}; returning None",
                exc_info=True,
            )
            return None

    def get_uploaded_files_context(self, session_id: str = "default") -> str:
        """Get information about user-uploaded files.

        Args:
            session_id: The session ID for the user's files

        Returns:
            String describing uploaded files, or empty string if none
        """
        try:
            from copanion.utils.config import get_settings

            # Get file base path from settings (consistent with server)
            settings = get_settings()
            file_base_path = settings.file_base_path if settings.file_base_path else "/tmp"
            user_file_dirs = list(legacy_user_files_dirs(file_base_path, session_id))

            logger.debug(f"Looking for files in: {user_file_dirs}")

            existing_dirs = [p for p in user_file_dirs if p.exists()]
            if not existing_dirs:
                logger.debug(f"No uploaded file dirs exist for session={session_id}")
                return ""

            files = []
            seen_names = set()
            for user_files_dir in existing_dirs:
                for item in user_files_dir.iterdir():
                    if item.name in seen_names:
                        continue
                    seen_names.add(item.name)
                    files.append(item)
            if not files:
                logger.debug(f"No files in directories: {existing_dirs}")
                return ""

            # File type mapping
            file_type_map = {
                '.pdf': 'PDF document',
                '.xlsx': 'Excel spreadsheet',
                '.xls': 'Excel spreadsheet',
                '.docx': 'Word document',
                '.doc': 'Word document',
                '.png': 'Image (PNG)',
                '.jpg': 'Image (JPEG)',
                '.jpeg': 'Image (JPEG)',
                '.gif': 'Image (GIF)',
                '.bmp': 'Image (BMP)',
                '.webp': 'Image (WebP)',
                '.txt': 'Text file',
                '.md': 'Markdown file',
                '.json': 'JSON file',
                '.csv': 'CSV file',
                '.py': 'Python file',
            }

            # Build context about uploaded files
            file_list = []
            for f in files:
                if f.is_file():
                    size = f.stat().st_size
                    size_str = f"{size / 1024:.1f} KB" if size > 1024 else f"{size} bytes"
                    file_type = file_type_map.get(f.suffix.lower(), "file")
                    file_list.append(f" - {f.name} ({size_str}, {file_type}) - Path: {f}")

            if not file_list:
                return ""

            return f"""
## User Uploaded Files
The user has uploaded the following files that you can access using the read_file tool:
{chr(10).join(file_list)}

IMPORTANT: When the user asks about "my file", "the uploaded file", "the attached file", "the paper I uploaded", "the spreadsheet", "the document", or similar references, you MUST use the read_file tool to read these files first.

Supported file types (all handled automatically by read_file):
- PDF documents (.pdf) - text extraction
- Excel spreadsheets (.xlsx, .xls) - data extraction with sheet names
- Word documents (.docx, .doc) - text and table extraction
- Images (.png, .jpg, .jpeg, .gif, .bmp, .webp) - OCR text extraction
- Text files (.txt, .md, .json, .csv, .py, etc.) - raw content

Use the FULL PATH shown above when calling read_file."""

        except Exception as e:
            logger.warning(f"Failed to get uploaded files context: {e}")
            return ""

    def get_tools(self) -> List[Dict[str, Any]]:
        """Get all tools as list of dicts for LLM.

        Returns:
            List of tool dictionaries
        """
        allowed = getattr(self, "_active_profile_allowed_tools", None)
        tools = self.tools.values()
        if getattr(self._exec_ctx, "subagent_depth", 0) > 0:
            tools = [tool for tool in tools if tool.name != "set_time_budget"]
        if allowed is not None:
            tools = [tool for tool in tools if tool.name in allowed]
        return [tool.to_dict() for tool in tools]

    def _get_or_create_time_awareness(self):
        """Create task-local time awareness only after an LLM activation."""

        if getattr(self._exec_ctx, "subagent_depth", 0) > 0:
            raise RuntimeError("subagents cannot create or revise task time awareness")
        service = self._exec_ctx.time_awareness
        if service is not None:
            return service

        import uuid
        from pathlib import Path

        from copanion.core.time_awareness import TimeAwarenessService

        settings = get_settings()
        ledger_id = uuid.uuid4().hex
        checkpoint = (
            Path(settings.file_base_path or "/tmp")
            / "time_ledgers"
            / f"{ledger_id}.json"
        )
        service = TimeAwarenessService(checkpoint)
        self._exec_ctx.time_awareness = service
        self._exec_ctx.metadata["time_ledger_id"] = ledger_id
        return service

    def _clear_time_awareness(self) -> None:
        self._exec_ctx.time_awareness = None
        self._exec_ctx.subprocess_env.pop(
            "COPANION_TIME_AWARENESS_CHECKPOINT",
            None,
        )
        self._exec_ctx.subprocess_env.pop(
            "COPANION_TIME_AWARENESS_SNAPSHOT",
            None,
        )
        self._exec_ctx.metadata.pop("time_ledger_id", None)

    def _publish_time_awareness_snapshot(self) -> None:
        service = self._exec_ctx.time_awareness
        state = service.export_state() if service is not None else None
        if state is None:
            self._exec_ctx.subprocess_env.pop(
                "COPANION_TIME_AWARENESS_SNAPSHOT",
                None,
            )
            return
        self._exec_ctx.subprocess_env[
            "COPANION_TIME_AWARENESS_SNAPSHOT"
        ] = json.dumps(state, ensure_ascii=False, sort_keys=True)

    def _record_time_awareness_reference(
        self,
        activation_payload: Dict[str, Any],
    ) -> None:
        self._publish_time_awareness_snapshot()
        if not self._exec_ctx.metadata.get("time_reference_allowed"):
            return
        workspace = self._exec_ctx.workspace_root
        ledger_id = self._exec_ctx.metadata.get("time_ledger_id")
        if not workspace or not ledger_id:
            return
        try:
            set_task_time_ledger_reference(
                workspace,
                ledger_id=str(ledger_id),
                activation_payload=activation_payload,
            )
        except (OSError, ValueError, json.JSONDecodeError):
            logger.warning("Failed to persist time-awareness task reference", exc_info=True)

    def _remove_time_awareness_reference(self) -> None:
        if not self._exec_ctx.metadata.get("time_reference_allowed"):
            return
        workspace = self._exec_ctx.workspace_root
        if workspace:
            try:
                clear_task_time_ledger_reference(workspace)
            except (OSError, ValueError, json.JSONDecodeError):
                logger.warning(
                    "Failed to remove time-awareness task reference",
                    exc_info=True,
                )

    def _assert_can_revise_time_awareness(self) -> None:
        if getattr(self._exec_ctx, "subagent_depth", 0) > 0:
            raise RuntimeError("subagents cannot create or revise task time awareness")

    async def _restore_time_awareness(self) -> bool:
        """Restore only the private ledger derived from the resolved workspace."""

        if (
            getattr(self._exec_ctx, "subagent_depth", 0) > 0
            or self._exec_ctx.metadata.get("workspace_continuation_scope")
            not in _WORKSPACE_RESUME_SCOPES
        ):
            return False
        workspace = self._exec_ctx.workspace_root
        reference = (
            get_task_time_ledger_reference(workspace)
            if workspace
            else None
        )
        if reference is None:
            return False
        from pathlib import Path
        from copanion.core.time_awareness import TimeAwarenessService

        settings = get_settings()
        checkpoint = (
            Path(settings.file_base_path or "/tmp")
            / "time_ledgers"
            / f"{reference['ledger_id']}.json"
        )
        service = TimeAwarenessService(
            checkpoint,
            expected_provenance_hash=reference["activation_payload_hash"],
        )
        try:
            restored = await service.load()
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            logger.warning("Ignoring invalid time-awareness checkpoint", exc_info=True)
            restored = False
        if restored:
            self._exec_ctx.time_awareness = service
            self._exec_ctx.metadata["time_ledger_id"] = reference["ledger_id"]
            self._publish_time_awareness_snapshot()
        else:
            self._remove_time_awareness_reference()
        return restored

    def _time_awareness_started_at_utc(self):
        """Return this run's existing request timestamp as a UTC anchor."""

        from datetime import datetime, timezone

        timestamp = self._current_run_created_at
        if timestamp is None:
            return datetime.now(timezone.utc)
        return datetime.fromtimestamp(timestamp, timezone.utc)

    def _init_task_budget(self, task: str) -> None:
        """Mint or inherit the per-task cost meter for ``task``.

        Top-level runs (``subagent_depth == 0``) always start a FRESH meter so
        each new prompt resolves its own ceiling and begins at zero spend — the
        ExecutionContext is long-lived on the Agent, so a stale meter from a
        prior task must not leak forward. Subagents (depth > 0) inherit the
        parent's meter via ``exec_ctx.child()`` and must NOT reset it.
        """
        is_top_level_run = getattr(self._exec_ctx, "subagent_depth", 0) == 0
        if not (is_top_level_run or self._exec_ctx.budget is None):
            return
        try:
            meter = self._budget_controller.start_task()
            self._exec_ctx.budget = meter
            if meter.enabled:
                logger.info(
                    f"[budget] task ceiling resolved: ${meter.ceiling_usd:.2f} "
                    f"(hard stop ${meter.ceiling_usd * meter.hard_stop_multiplier:.2f})"
                )
        except Exception as e:
            logger.warning(f"[budget] failed to initialize task budget: {e}")

    def _account_llm_cost(self, response: "Optional[Dict[str, Any]]") -> None:
        """Add one LLM response's USD cost to the shared per-task meter.

        Centralizes cost accounting so every task-related model call — not just
        the main loop's ``_call_llm`` — is metered (continuation/anti-regression
        judges, the first-step planner, the budget/timeout final summary). The
        meter lives on ``exec_ctx`` and is shared with subagents, so each call
        is counted exactly once by whichever agent issued it. Best-effort —
        never let cost accounting break the loop.
        """
        if not response:
            return
        try:
            if response.get("_usage_accounted"):
                return
            from copanion.core.budget import cost_of_usage
            model = str(
                response.get("_model") or getattr(self.llm_client, "model", "") or ""
            )
            usage = response.get("usage") or {}
            cost = cost_of_usage(usage, model=model)
            meter = getattr(getattr(self, "_exec_ctx", None), "budget", None)
            if meter is not None and getattr(meter, "enabled", False):
                meter.add(cost)
            event = {
                "event_id": uuid.uuid4().hex,
                "recorded_at": datetime.now().astimezone().isoformat(),
                "provider": str(getattr(self.llm_client, "provider", "") or "unknown"),
                "model": model or "unknown",
                "deployment": str(getattr(self.llm_client, "deployment", "") or ""),
                "provider_request_id": str(response.get("id") or usage.get("request_id") or ""),
                "prompt_tokens": int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
                "cached_tokens": int(usage.get("cached_input_tokens") or 0),
                "completion_tokens": int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
                "reasoning_tokens": int(usage.get("reasoning_tokens") or 0),
                "estimated_cost": cost if cost > 0 else None,
            }
            binding = getattr(self._exec_ctx, "usage_ledger_binding", None)
            pending = self._exec_ctx.metadata.setdefault(
                "_pending_usage_receipts", []
            )
            if not isinstance(pending, list):
                pending = []
                self._exec_ctx.metadata["_pending_usage_receipts"] = pending
            if binding is not None:
                pending.append({
                    "path": binding.path,
                    "run_id": str(
                        self._exec_ctx.metadata.get("_usage_run_id") or ""
                    ),
                    "event": {
                    "logical_task_uuid": binding.logical_task_uuid,
                    "task_id": binding.task_id,
                    "workspace_id": binding.workspace_id,
                    **event,
                    },
                })
            elif getattr(self._exec_ctx, "subagent_depth", 0) == 0:
                pending.append({
                    "path": "",
                    "run_id": str(
                        self._exec_ctx.metadata.get("_usage_run_id") or ""
                    ),
                    "event": event,
                })
            self._flush_pending_usage_receipts()
        except Exception:
            logger.debug("[budget] usage accounting failed", exc_info=True)

    async def _call_llm(
        self,
        system_prompt: str,
        messages: List[Dict[str, str]],
    ) -> Tuple[str, Optional[List[Dict[str, Any]]]]:
        """Call LLM with messages.

        Args:
            system_prompt: System prompt
            messages: List of messages

        Returns:
            Tuple of (response_text, tool_calls)
        """
        runtime = getattr(self, "_model_runtime", None) or AgentBackboneModelRuntime(self)
        return await runtime.call_with_tools(
            system_prompt,
            messages,
            rebuild_provider_input=lambda: self._rebuild_provider_input(system_prompt),
        )

    def _rebuild_provider_input(
        self,
        system_prompt: str,
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """Rebuild current provider messages with one volatile trailing hint."""

        self._refresh_dynamic_context_frames()
        messages = list(self._prompt_composer.build_messages() or [])
        for frame in self._prompt_composer.build_prompt_frames() or []:
            if getattr(frame, "placement", None) != "trailing_hint":
                continue
            metadata = getattr(frame, "metadata", {}) or {}
            messages.append({
                "role": metadata.get("role", "user"),
                "content": getattr(frame, "content", ""),
            })
        return system_prompt, messages

    def _build_cache_policy(self) -> Optional[CachePolicy]:
        """Return a CachePolicy reflecting the current settings, or None."""
        runtime = getattr(self, "_model_runtime", None) or AgentBackboneModelRuntime(self)
        return runtime.build_cache_policy()

    def _build_thinking_policy(self) -> Optional[ThinkingPolicy]:
        """Return a ThinkingPolicy reflecting the current settings."""
        runtime = getattr(self, "_model_runtime", None) or AgentBackboneModelRuntime(self)
        return runtime.build_thinking_policy()

    async def _maybe_compact(self) -> None:
        """Run two-tier compaction if enabled.

        Swallows any exception so a buggy compaction pass can't take down
        the main loop  - we'd rather grow context than crash mid-task.
        """
        try:
            from copanion.core.compaction import apply_compaction
            await apply_compaction(
                self,
                system_prompt=str(getattr(self, "_active_system_prompt", "") or ""),
            )
        except Exception:
            logger.exception("compaction raised; continuing without compacting this turn")

    def _compact_at_skill_transition(self, completed_skill: str) -> None:
        """Insert a deterministic artifact-oriented boundary after a stage."""
        try:
            from copanion.core.compaction.transition import apply_transition_compaction

            result = apply_transition_compaction(self, completed_skill)
            if result.applied:
                logger.info(
                    "Compacted completed skill '{}': elided={} artifacts={}",
                    completed_skill,
                    result.elided_count,
                    result.artifact_count,
                )
        except Exception:
            logger.exception(
                "skill-transition compaction failed; preserving full history"
            )

    async def _emergency_compact_and_retry_setup(self) -> None:
        """Aggressively shrink ``conversation_history`` after a context-length
        or timeout error from the LLM call.

        Calls the autocompact emergency tier directly with a tiny kept
        tail  - bypassing the normal entry-threshold gate of
        ``apply_compaction`` (which would no-op below 85% headroom).
        Failure is logged and tolerated; the caller will hit the same
        ceiling next turn if the compaction couldn't free enough space.
        """
        try:
            from copanion.core.compaction.autocompact import apply_autocompact
            from copanion.utils.config import get_settings
            settings = get_settings()
            keep_tail = int(getattr(settings, "agent_compaction_emergency_keep_tail", 2))
            target = int(getattr(settings, "agent_compaction_autocompact_target_chars", 2_000))
            await apply_autocompact(
                self.context,
                llm_client=self.llm_client,
                task_context="",
                target_chars=target,
                keep_tail_turns=keep_tail,
            )
        except Exception:
            logger.exception(
                "emergency autocompact raised; continuing with original (over-budget) history"
            )

    # ── deep_think: prompts + token budget (model-agnostic verbal pass) ──
    # deep_think is a prompt-steered VERBAL deliberation — it does NOT use the
    # provider's reasoning_effort. Depth is a soft token *budget* realized via
    # s1-style "Wait" budget-forcing: the model is nudged to keep deliberating
    # until the budget (or this round cap) is reached, then a short memo is
    # synthesized. The long reasoning is discarded.
    _DEEP_THINK_MAX_ROUNDS = 5

    # Reasoning phase: free-form divergent thinking only (no memo yet).
    _DEEP_THINK_REASON_SYSTEM = (
        "You are the agent's private inner mind. The agent has paused to think — "
        "not to narrate the next action, but to deliberate the way a person thinks "
        "silently to themselves. You see its task, the full conversation and action "
        "trajectory so far, the current plan and active-skill guidance, and the "
        "latest state. You do NOT take actions or call tools — you only think.\n\n"
        "Think divergently, expansively, and honestly — write several substantial "
        "paragraphs of genuine exploration:\n"
        "- Second-guess the current approach: 'but wait — what if this assumption "
        "is wrong?', 'have I actually verified that, or just assumed it?', 'why did "
        "the last few attempts fail to move the needle?'.\n"
        "- Re-read the user's request for AMBIGUITY or unstated intent you may have "
        "glossed over; weigh alternative interpretations and whether you're solving "
        "the right problem at all.\n"
        "- Hunt for dead ends, unproductive LOOPS, or contradictions: are the "
        "recent steps repeating the same action(s) or oscillating (e.g. A→B→A→B) "
        "without real progress, or retrying a failing call unchanged? If so, "
        "diagnose WHY it isn't advancing and commit to a genuinely different move "
        "to break out.\n"
        "- Branch deliberately: sketch two or three genuinely different ways "
        "forward and weigh their risks; do not anchor on the first idea. It is "
        "fine — encouraged — to change your mind mid-thought.\n\n"
        "First check whether the previous deliberation's proposed action was actually "
        "executed, using subsequent tool operations and results. Distinguish observed "
        "outcomes from announcements, plan edits, and successful preparation tools. "
        "When enough information is available, recommend a directly executable action; "
        "do not reopen complete preparation. Recommend another check only for a specific "
        "unresolved gap, explaining which decision its answer would change.\n\n"
        "Deliberation and plan text are revisable strategies, not new user constraints. "
        "Verify restrictions, permissions, scope, and acceptance criteria against the "
        "actual user instructions and applicable skill. Never infer a prohibition from "
        "a preference (for example, local-first does not mean no external search). "
        "Correct unsupported constraints instead of propagating them.\n\n"
        "This is pure inner reasoning. Do NOT write a conclusion, summary, or "
        "note-to-self yet — just think out loud."
    )

    # Wait-forcing nudge injected between rounds to spend the thinking budget.
    _DEEP_THINK_WAIT_NUDGE = (
        "Wait — don't settle yet. Challenge an assumption you just made, try a "
        "genuinely different angle, or stress-test your current direction for "
        "failure modes. Keep thinking out loud; do not summarize yet."
    )

    # Memo phase: compress the private reasoning into a short note-to-self.
    _DEEP_THINK_MEMO_SYSTEM = (
        "You are the agent's private inner mind. You have just finished a long "
        "private deliberation. Now write a compact note-to-self that will be added "
        "to the agent's working context to steer its next moves. Distinguish verified "
        "constraints from suggested strategies; never turn a prior memo or plan's "
        "assumption into a user restriction or relax acceptance criteria on that basis. "
        "If the prior action is still unexecuted, say so and identify the actual blocker "
        "or a directly executable action, without adding another general preparation pass."
    )

    def _approx_tokens(self, text: str) -> int:
        """Rough token estimate (~4 chars/token), for budgeting only."""
        return max(1, len(text or "") // 4)

    def _deep_think_token_budget(self) -> int:
        """Resolve the verbal-deliberation token budget.

        Prefers the explicit ``deep_think_token_budget``; falls back to mapping
        the deprecated ``deep_think_reasoning_effort`` enum to a budget so old
        configs keep working. The budget is a soft target realized via
        Wait-forcing, not a hard provider cap.
        """
        try:
            settings = get_settings()
        except Exception:
            return 1500
        explicit = getattr(settings, "deep_think_token_budget", 0)
        try:
            if int(explicit) > 0:
                return int(explicit)
        except (TypeError, ValueError):
            pass
        raw = str(getattr(settings, "deep_think_reasoning_effort", "medium") or "medium").lower()
        return {
            "disabled": 512, "off": 512, "none": 512,
            "low": 512, "medium": 1500, "high": 4000, "adaptive": 1500,
        }.get(raw, 1500)

    @staticmethod
    def _clean_deep_think_memo(content: str) -> str:
        """Normalize the memo-phase output into the note-to-self.

        The memo phase is asked for the note directly (no labeled sections), but
        tolerate a single LEADING ``Response:`` / ``Memo:`` / ``Note(-to-self):``
        label if the model adds one. Unlike the old combined-format parser this
        does NOT search for a marker mid-text, so a memo that merely mentions the
        word 'response' is never truncated.
        """
        import re

        text = (content or "").strip()
        if not text:
            return ""
        m = re.match(
            r"(?is)^\s*(?:response|memo|note(?:[\s-]*to[\s-]*self)?)\s*:\s*(.+)\Z",
            text,
        )
        if m:
            text = m.group(1).strip()
        return text

    def _deep_think_base_messages(self, focus: str = "") -> List[Dict[str, Any]]:
        """Build the message list the deliberation reasons over: the trajectory,
        the dynamic context hint, and a 'deliberate now' instruction."""
        try:
            messages = list(self._prepare_llm_messages() or [])
        except Exception:
            try:
                messages = list(self.context.get_conversation_history() or [])
            except Exception:
                messages = []

        # ``deep_think`` runs WHILE its own tool call is mid-execution, so the
        # latest history turn is an assistant message whose tool_calls have no
        # tool responses yet. Sending that unanswered tool_calls turn to the
        # provider is a hard 400 ("must be followed by tool messages responding
        # to each tool_call_id"). Deliberate over the trajectory up to but
        # excluding the in-flight tool-call turn.
        while (
            messages
            and isinstance(messages[-1], dict)
            and messages[-1].get("role") == "assistant"
            and messages[-1].get("tool_calls")
        ):
            messages.pop()

        # Mirror the main loop's per-turn context: persisted cached context
        # frames in history carry bulky plan/skill/memory/upload context, and
        # this compact trailing hint carries volatile user context and frame
        # pointers. Without this the deliberation sees only the raw transcript.
        try:
            dynamic_hint = self._build_dynamic_context_hint()
            if dynamic_hint is not None:
                messages = messages + [dynamic_hint]
        except Exception:
            logger.debug("deep_think: dynamic context hint failed", exc_info=True)

        # Compacted history may retain a strategy but omit its original scope.
        # Supply the runtime request verbatim so advice can check its authority.
        task = getattr(getattr(getattr(self, "context", None), "state", None), "current_task", "")
        if isinstance(task, str) and task.strip():
            messages.append({
                "role": "user",
                "content": "Runtime task request (later user updates in the trajectory still apply):\n" + task,
            })
        followthrough = self._deep_think_followthrough_context()
        if followthrough:
            messages.append({"role": "user", "content": followthrough})

        focus = (focus or "").strip()
        focus_clause = f" Focus especially on: {focus}." if focus else ""
        return messages + [
            {
                "role": "user",
                "content": (
                    "[[AGENT_HINT: DeepThink]] Pause and deliberate now over the "
                    "task, the full conversation/trajectory, and the action steps "
                    f"taken so far.{focus_clause} Think out loud — do not summarize "
                    "or take an action yet. [[/AGENT_HINT]]"
                ),
            }
        ]

    def _deep_think_scope(self) -> tuple:
        """Keep the last memo local to this context and task, across compaction."""
        context = getattr(self, "context", None)
        state = getattr(context, "state", None)
        return (
            id(context),
            getattr(state, "current_task", None),
            getattr(context, "_task_action_start_index", 0),
        )

    def _deep_think_followthrough_context(self) -> str:
        """Give deliberation evidence of execution since its last successful memo."""
        checkpoint = getattr(self, "_deep_think_checkpoint", None)
        if not checkpoint or checkpoint["scope"] != self._deep_think_scope():
            return ""
        actions = getattr(getattr(self, "context", None), "action_history", [])
        start = checkpoint["action_index"]
        if start > len(actions):
            return ""  # History was reset; do not infer missing execution.
        subsequent = actions[start:]
        # Bounded observation, not an automatic quality/progress verdict. Retain
        # both the immediate response and the latest operations on long runs.
        selected = subsequent if len(subsequent) <= 24 else subsequent[:8] + subsequent[-16:]
        rows = []
        for action in selected:
            name = getattr(action, "tool_name", "?")
            inputs = json.dumps(getattr(action, "tool_input", None), ensure_ascii=False, default=str)
            if len(inputs) > 1600:
                inputs = inputs[:800] + " ... [input excerpt] ... " + inputs[-800:]
            error = getattr(action, "error", None)
            output = str(error or getattr(action, "tool_output", "") or "")
            if len(output) > 600:
                output = output[:300] + " ... [output excerpt] ... " + output[-300:]
            rows.append(f"{name}: {inputs} -> {'ERROR' if error else 'returned'}: {output}")
        return (
            "[[AGENT_HINT: DeepThinkFollowThrough]]\n"
            "Previous memo (advice, not user authority):\n" + checkpoint["memo"] +
            f"\nSubsequent tool operations: {len(subsequent)} total; showing {len(selected)}.\n" +
            ("\n".join(rows) or "No subsequent tool operation recorded.") +
            "\nAssess whether the proposed action was executed, merely announced, or "
            "blocked by a specific missing prerequisite. Plan updates and successful "
            "reads/searches alone do not prove the target artifact changed. Excerpts "
            "can be incomplete; use the trajectory and do not infer failure merely "
            "from an omitted action. If the advice remains applicable, carry the "
            "unexecuted action forward rather than restarting diagnosis. If it is "
            "wrong or superseded, correct it using current evidence and instructions.\n"
            "[[/AGENT_HINT]]"
        )

    def _account_deep_think_cost(self, response: Any) -> None:
        try:
            self._account_llm_cost(response)
        except Exception:
            logger.debug("deep_think: cost accounting failed", exc_info=True)

    @staticmethod
    def _deep_think_response_text(response: Any) -> str:
        if not isinstance(response, dict):
            return ""
        return str(
            response.get("content")
            or response.get("reasoning_content")
            or ""
        ).strip()

    def _recent_action_trace(self, n: int = 12) -> str:
        """Compact recent tool-call sequence for loop / cycle detection.

        Returns an oldest→newest arrow chain like
        ``read_file(x) [ok] → write_file(y) [ok] → read_file(x) [ok] → …`` so a
        deliberation can spot A→B→A→B oscillations or unproductive retries.
        """
        try:
            start = int(getattr(self.context, "_task_action_start_index", 0) or 0)
            actions = self.context.action_history[start:]
        except Exception:
            actions = []
        if not actions:
            return ""
        rows: List[str] = []
        for tc in actions[-n:]:
            name = getattr(tc, "tool_name", "?") or "?"
            key = ""
            ti = getattr(tc, "tool_input", None)
            if isinstance(ti, dict):
                for k in ("url", "query", "path", "selector", "command", "expression", "filename"):
                    val = ti.get(k)
                    if val:
                        key = str(val)
                        break
            if len(key) > 60:
                key = key[:60] + "…"
            status = "ERR" if getattr(tc, "error", None) else "ok"
            rows.append(f"{name}({key}) [{status}]" if key else f"{name} [{status}]")
        return " → ".join(rows)

    def _forced_deep_think_focus(self) -> str:
        """Focus directive for an auto-triggered (forced) deep_think.

        Steers the deliberation toward detecting unproductive loops / repeating
        cycles and proposing a concrete escape, and supplies a compact recent-
        action trace as evidence.
        """
        directive = (
            "You were triggered automatically after several steps with no "
            "deliberation. Look hard for UNPRODUCTIVE LOOPS or REPEATING CYCLES "
            "in the recent actions — the same action(s) repeated, an A→B→A→B "
            "oscillation, or retrying a failing call without changing anything — "
            "where the trajectory is not actually progressing toward the goal. If "
            "you find one, name the cycle, explain WHY it is not advancing, and "
            "propose a CONCRETE, genuinely different next action to break out (or "
            "stop to re-plan / ask the user). If there is no loop, deliberate "
            "normally about whether the current approach is still right."
        )
        trace = self._recent_action_trace()
        if trace:
            return f"{directive} Recent actions (oldest→newest): {trace}"
        return directive

    async def _deep_think_deliberate(self, focus: str = "") -> str:
        """Run a separate, prompt-steered VERBAL deliberation pass.

        Implements the Sel.-Action ``deep_think`` operation as a model-agnostic
        verbal-reasoning pass (NOT the provider's reasoning_effort): the model
        thinks out loud and is Wait-forced to keep deliberating until a token
        budget is reached, then compresses its reasoning into a compact memo
        returned to the agent. The long reasoning is discarded.
        """
        base_messages = self._deep_think_base_messages(focus)
        budget = self._deep_think_token_budget()

        reasoning = ""
        think_messages = base_messages
        for _round in range(self._DEEP_THINK_MAX_ROUNDS):
            try:
                response = await self.llm_client.call(
                    system_prompt=self._DEEP_THINK_REASON_SYSTEM,
                    messages=think_messages,
                    tools=None,
                    temperature=self.temperature,
                )
            except Exception:
                logger.exception("deep_think: reasoning round failed")
                break
            self._account_deep_think_cost(response)
            chunk = self._deep_think_response_text(response)
            if not chunk:
                usage = response.get("usage", {}) if isinstance(response, dict) else {}
                logger.warning(
                    "deep_think: model returned no visible or reasoning text "
                    f"(finish_reason={response.get('finish_reason') if isinstance(response, dict) else None}, "
                    f"output_tokens={usage.get('output_tokens', usage.get('completion_tokens', 0))}, "
                    f"reasoning_tokens={usage.get('reasoning_tokens', 0)})"
                )
                break
            reasoning = (reasoning + "\n\n" + chunk).strip() if reasoning else chunk
            # Budget reached → stop forcing more rounds.
            if self._approx_tokens(reasoning) >= budget:
                break
            # Otherwise Wait-force another divergent pass over the accrued thought.
            think_messages = think_messages + [
                {"role": "assistant", "content": chunk},
                {"role": "user", "content": self._DEEP_THINK_WAIT_NUDGE},
            ]

        if not reasoning:
            logger.warning(
                "deep_think: exploratory pass produced no extractable reasoning; "
                "trying direct memo synthesis"
            )
            memo = await self._deep_think_write_memo(
                base_messages,
                (
                    "The exploratory pass returned no visible text. Deliberate "
                    "internally from the trajectory and produce the grounded "
                    "note-to-self directly."
                ),
            )
            if memo:
                return memo
            return (
                "Deep-think could not produce a memo this time; proceed with the "
                "most grounded next action based on the latest observation."
            )

        memo = await self._deep_think_write_memo(base_messages, reasoning)
        if not memo:
            return (
                "No actionable memo produced; proceed with the most grounded next "
                "action based on the latest observation."
            )
        return memo

    async def _deep_think_write_memo(
        self, base_messages: List[Dict[str, Any]], reasoning: str
    ) -> str:
        """Compress the private deliberation into a short note-to-self memo."""
        messages = base_messages + [
            {"role": "assistant", "content": "Deep think:\n" + reasoning},
            {
                "role": "user",
                "content": (
                    "[[AGENT_HINT: DeepThinkMemo]] Now write your note-to-self: a "
                    "compact memo (3-10 sentences) the agent will read going "
                    "forward. Lead with the KEY INSIGHT or REFRAMING your thinking "
                    "produced — the assumption to drop, the ambiguity to resolve, "
                    "the dead end to abandon, or the better strategy you found — "
                    "NOT a restatement of the task and NOT a step-by-step script. "
                    "If you spotted an unproductive loop or repeated cycle, name it "
                    "and state the concrete next action that breaks out of it. "
                    "Close with the high-level direction it implies. No bullet "
                    "lists. [[/AGENT_HINT]]"
                ),
            },
        ]
        try:
            response = await self.llm_client.call(
                system_prompt=self._DEEP_THINK_MEMO_SYSTEM,
                messages=messages,
                tools=None,
                temperature=self.temperature,
            )
        except Exception:
            logger.exception("deep_think: memo synthesis failed")
            return ""
        self._account_deep_think_cost(response)
        content = self._deep_think_response_text(response)
        memo = self._clean_deep_think_memo(content)
        if memo:
            self._deep_think_checkpoint = {
                "scope": self._deep_think_scope(),
                "action_index": len(getattr(getattr(self, "context", None), "action_history", [])),
                "memo": memo,
            }
        return memo

    def _deep_think_rate_limit_skip(self, tool_input: Dict[str, Any]) -> Optional[str]:
        """Enforce the per-step `deep_think` rate limit.

        Returns a skip message (which becomes the tool result) when the call is
        rate-limited, or ``None`` when the `deep_think` call is allowed to run.
        At most one `deep_think` is permitted per ``deep_think_step_window``
        consecutive agent steps; a window of 0 disables the limit.
        """
        try:
            window = int(getattr(get_settings(), "deep_think_step_window", 0) or 0)
        except Exception:
            window = 0
        try:
            cur = int(getattr(self.context.state, "current_step", 0) or 0)
        except Exception:
            cur = 0

        # Reset the marker at task boundaries so a stale value from a prior
        # task can't block the first deliberation of a new one.
        # ``_task_action_start_index`` changes whenever a new task starts.
        try:
            anchor = getattr(self.context, "_task_action_start_index", 0)
        except Exception:
            anchor = 0
        if getattr(self, "_last_deep_think_anchor", None) != anchor:
            self._last_deep_think_step = None
            self._last_deep_think_anchor = anchor

        last = getattr(self, "_last_deep_think_step", None)

        if window <= 0:
            self._last_deep_think_step = cur
            return None

        if last is not None and (cur - last) < window:
            msg = (
                f"[deep_think skipped] Rate-limited: at most one `deep_think` per "
                f"{window} steps (last used at step {last}, now step {cur}). Take "
                f"a concrete action instead of deliberating again."
            )
            try:
                self.context.add_tool_call(
                    ToolCall(
                        tool_name="deep_think",
                        tool_input=tool_input,
                        tool_output=msg,
                        success=True,
                    )
                )
            except Exception:
                pass
            return msg

        self._last_deep_think_step = cur
        return None

    async def _execute_tool(self, tool_name: str, tool_input: Dict[str, Any]) -> str:
        """Execute a tool.

        Args:
            tool_name: Name of tool to execute
            tool_input: Tool input parameters

        Returns:
            Tool output

        Raises:
            ToolNotFoundError: If tool not found
            ToolExecutionError: If tool execution fails
        """
        if tool_name not in self.tools:
            raise ToolNotFoundError(f"Tool not found: {tool_name}")

        tool = self.tools[tool_name]
        # Deep-think rate limit: at most one `deep_think` per
        # ``deep_think_step_window`` consecutive steps (0 disables). Enforced
        # here in the harness because the tool itself has no step awareness.
        if tool_name == "deep_think":
            skip_msg = self._deep_think_rate_limit_skip(tool_input)
            if skip_msg is not None:
                return skip_msg
        try:
            logger.debug(f"Executing tool: {tool_name} with input: {tool_input}")
            start_time = time.time()
            validate_input = getattr(tool, "validate_input", None)
            if callable(validate_input):
                validation_error = validate_input(tool_input)
                if validation_error:
                    raise ToolExecutionError(
                        f"Invalid input for {tool_name}: {validation_error}"
                    )
            check_permissions = getattr(tool, "check_permissions", None)
            if callable(check_permissions):
                permission_error = await check_permissions(tool_input, self._exec_ctx)
                if permission_error:
                    raise ToolExecutionError(
                        f"Permission denied for {tool_name}: {permission_error}"
                    )
            # Route through ``execute_with_context`` so tools that opted into
            # the ExecutionContext hook (file_state, result_store, abort)
            # receive it. Default implementation on BaseTool falls back to
            # ``execute(**kwargs)`` so untouched tools still work.
            output = await tool.execute_with_context(self._exec_ctx, **tool_input)
            execution_time = time.time() - start_time
            semantic_failed, failure_class = _semantic_tool_failure(
                tool_name, output, tool_input
            )

            # Record tool call
            tool_call = ToolCall(
                tool_name=tool_name,
                tool_input=tool_input,
                tool_output=output,
                error=output if semantic_failed else None,
                execution_time=execution_time,
                success=not semantic_failed,
                failure_class=failure_class,
                artifacts=_extract_artifacts(output),
                job_id=_extract_jsonish_value(output, "job_id") or _extract_label_value(output, "Job ID"),
            )
            self.context.add_tool_call(tool_call)

            if semantic_failed:
                logger.debug(
                    f"Tool returned semantic failure: {tool_name} "
                    f"({execution_time:.2f}s)"
                )
            else:
                logger.debug(f"Tool executed successfully: {tool_name} ({execution_time:.2f}s)")
            return output
        except Exception as e:
            error_msg = str(e)
            logger.error(f"Tool execution failed: {tool_name}, error: {error_msg}")
            if tool_name == "execute_command" and "VALIDATION GATE:" in error_msg:
                self._last_validation_hard_block_msg = error_msg

            # Record failed tool call
            tool_call = ToolCall(
                tool_name=tool_name,
                tool_input=tool_input,
                error=error_msg,
                success=False,
                failure_class=classify_failure(
                    tool_name=tool_name,
                    error_text=error_msg,
                    command=str(tool_input.get("command") or ""),
                ).failure_class,
            )
            self.context.add_tool_call(tool_call)

            raise ToolExecutionError(f"Tool execution failed: {tool_name}, error: {error_msg}")


    def _workspace_source(self) -> Optional[str]:
        exec_ctx = getattr(self, "_exec_ctx", None)
        meta = getattr(exec_ctx, "metadata", {}) if exec_ctx else {}
        if isinstance(meta, dict):
            source = meta.get("workspace_source")
            return str(source) if source else None
        return None

    def _workspace_continuation_scope(self) -> Optional[str]:
        exec_ctx = getattr(self, "_exec_ctx", None)
        meta = getattr(exec_ctx, "metadata", {}) if exec_ctx else {}
        if isinstance(meta, dict):
            scope = meta.get("workspace_continuation_scope")
            return str(scope) if scope else None
        return None

    def _is_scoped_followup_answer_task(self, task: Optional[str] = None) -> bool:
        """Return true for narrow questions about an existing task workspace.

        These turns should be allowed to read/reuse the active workspace, but
        they are not requests to resume or revalidate the whole skill pipeline.
        """
        if not getattr(self, "_first_step_was_direct", False):
            return False
        return (
            self._workspace_source() == "active_task_reuse"
            and self._workspace_continuation_scope() == "answer_only"
        )


    def _sanitize_final_response(self, text: str) -> str:
        """Remove leaked control prefixes from user-visible final text."""

        return sanitize_final_response(text)

    def _extract_renderable_artifacts(self, max_items: int = 3) -> List[str]:
        """Extract renderable markdown artifacts (images/files) from task tool outputs."""
        return extract_renderable_artifacts(self.context, max_items=max_items)

    def _extract_downloadable_deliverables(self, max_items: int = 5) -> List[str]:
        """Extract download links for key deliverable files written during the task.

        Scans write_file tool calls for important output files (PDF, .tex, .md
        in paper/ or deliverables/ dirs) and returns markdown links that point
        to the /download endpoint.
        """
        start_idx = getattr(self.context, '_task_action_start_index', 0)
        task_actions = self.context.action_history[start_idx:]
        if not task_actions:
            return []

        # Patterns for deliverable file paths
        _deliverable_pattern = re.compile(
            r'(/[^\s"\']+/(?:deliverables|paper)/[^\s"\']*'
            r'\.(?:pdf|tex|md|docx|bib))\b',
            re.IGNORECASE,
        )

        seen_paths: set = set()
        deliverables: List[str] = []

        for tc in reversed(task_actions):
            tool_name = getattr(tc, 'tool_name', '')
            # Check write_file outputs and execute_command outputs
            # that might mention created deliverables
            if tool_name not in ('write_file', 'execute_command'):
                continue
            # Also check tool_input for the path (write_file stores it there)
            texts_to_scan = []
            if tc.tool_output:
                texts_to_scan.append(tc.tool_output)
            if isinstance(tc.tool_input, dict):
                path_val = tc.tool_input.get('path', '')
                if isinstance(path_val, str):
                    texts_to_scan.append(path_val)

            for text in texts_to_scan:
                for match in _deliverable_pattern.finditer(text):
                    fpath = match.group(1)
                    if fpath in seen_paths:
                        continue
                    if not os.path.isfile(fpath):
                        continue
                    seen_paths.add(fpath)
                    fname = os.path.basename(fpath)
                    from copanion.utils.downloads import download_url_for_path
                    dl_url = download_url_for_path(fpath)
                    deliverables.append(f"[Download {fname}]({dl_url})")
                    if len(deliverables) >= max_items:
                        return list(reversed(deliverables))

        return list(reversed(deliverables))

    def _attach_renderable_artifacts_to_response(self, response_text: str) -> str:
        """Append renderable image artifacts to final response.

        Download links are NOT appended automatically  - the agent decides
        what downloadable resources to surface based on its own judgement
        or explicit user requests. The write_file tool already includes
        download URLs in its output, so the agent has what it needs.
        """
        return attach_renderable_artifacts_to_response(
            context=self.context,
            response_text=response_text,
            max_items=3,
            settings_getter=get_settings,
        )

    async def _store_episode(
        self,
        task: str,
        outcome: str,
        tool_call_count: int,
        duration_seconds: float,
        success: bool,
        actions: Optional[List[str]] = None,
        runtime_inputs: Optional[List[Any]] = None,
        response_count: Optional[int] = None,
    ) -> None:
        """Store an episode in memory if memory manager is available.

        Args:
            task: The task that was performed
            outcome: The outcome/result
            tool_call_count: Number of tool calls made
            duration_seconds: Time taken in seconds
            success: Whether the task succeeded
        """
        if not self.memory_manager:
            return

        try:
            if actions is None:
                # Get list of unique tools used from action history
                actions = list(set(
                    tc.tool_name for tc in self.context.action_history
                ))
            if runtime_inputs is None:
                runtime_inputs = (
                    self.context.state.metadata.get("runtime_human_inputs") or []
                )
            if response_count is None:
                exec_meta = getattr(self._exec_ctx, "metadata", {}) or {}
                try:
                    response_count = int(exec_meta.get("response_to_human_count") or 0)
                except (TypeError, ValueError):
                    response_count = 0
            if response_count and "response_to_human" not in actions:
                actions.append("response_to_human")
            interaction_notes: list[str] = []
            if response_count:
                interaction_notes.append(
                    f"sent {response_count} non-final response_to_human update(s)"
                )
            if runtime_inputs:
                interaction_notes.append(
                    f"received {len(runtime_inputs)} runtime human input(s)"
                )
            if interaction_notes:
                outcome = (
                    f"{outcome}\n\nMid-task interaction: "
                    + "; ".join(interaction_notes)
                    + "."
                )

            # Use smart summarization instead of simple truncation
            # This preserves key information from long outcomes
            from copanion.memory.chunker import summarize_for_memory

            summarized_outcome = summarize_for_memory(
                outcome,
                max_length=2000, # Allow longer summaries for better context
                preserve_key_info=True,
            )

            await self.memory_manager.store_episode(
                task=task,
                outcome=summarized_outcome,
                actions=actions,
                success=success,
                tool_calls_count=tool_call_count,
                duration_seconds=duration_seconds,
            )
            logger.debug(f"Episode stored in memory (success={success}, outcome_len={len(summarized_outcome)})")

            # Run companion reflection if soul.md exists
            _companion_reflector = getattr(self, "_companion_reflector", None)
            _soul_mgr = getattr(self, "_soul_manager", None)
            if _companion_reflector is not None and _soul_mgr is not None and _soul_mgr.is_user_understanding_active():
                try:
                    from copanion.memory.types import EpisodicMemory as _EpisodicMemory
                    _ep = _EpisodicMemory(
                        content=f"Task: {task}\nOutcome: {summarized_outcome}",
                        task=task,
                        outcome=summarized_outcome,
                        actions=actions,
                        success=success,
                        tool_calls_count=tool_call_count,
                        duration_seconds=duration_seconds,
                    )
                    import asyncio as _asyncio
                    _asyncio.create_task(
                        _companion_reflector.reflect_companion(
                            episode=_ep,
                            soul_manager=_soul_mgr,
                            memory_manager=self.memory_manager,
                        )
                    )
                except Exception as _ce:
                    logger.debug(f"Companion reflection task creation failed (non-fatal): {_ce}")
        except Exception as e:
            logger.warning(f"Failed to store episode in memory: {e}")

    async def _maybe_trigger_experience_batch(self) -> None:
        """Trigger the experience batch updater after N tasks.

        Works in all modes (CLI, API, channels). The counter increments
        on every ``_finalize_task`` call. When it reaches the configured
        threshold (``EXPERIENCE_UPDATE_TASK_THRESHOLD``), the updater runs
        in the post-finalize background task so final-result delivery does
        not wait on extraction.

        The batch updater processes ALL accumulated logs since its last
        run, so multi-turn workflows are handled correctly. The counter
        resets after each trigger regardless of whether the updater finds
        anything new.
        """
        updater = getattr(self, "_experience_updater", None)
        if updater is None:
            return

        settings = get_settings()
        if not settings.experience_enabled or not settings.experience_auto_extract:
            return

        self._task_count_since_experience_update += 1
        threshold = settings.experience_update_task_threshold
        if threshold <= 0:
            return # disabled

        if self._task_count_since_experience_update >= threshold:
            self._task_count_since_experience_update = 0
            try:
                logger.info(
                    f"Experience batch update triggered (task counter reached {threshold})"
                )
                await updater.run()
                logger.info("Experience batch update completed")
            except Exception as e:
                logger.warning(f"Experience batch update failed: {e}")

    def _spawn_detached_experience_drain(self) -> bool:
        """Spawn a detached subprocess to run the experience batch
        updater. Returns ``True`` when a child was spawned.

        Intended for **one-shot CLI mode only**: it trades the
        "result + bookkeeping all durable before exit" contract for a
        ~20-75 s reduction in perceived CLI latency. The CLI parser
        (``copanion.main.cli``) clears ``BACKGROUND_DETACH_AT_EXIT``
        for long-lived modes (``--api``, ``--chat``, ``--scheduler``)
        so this path is never taken there — spawning one detached
        child per task in a server would just waste resources without
        any user-visible benefit (those modes already deliver the
        result before the in-process updater runs).

        Mirrors the threshold + enablement gates of
        :meth:`_maybe_trigger_experience_batch` so that the
        in-process and detached paths never disagree on whether a
        batch is due. When this returns ``False`` the caller should
        fall back to the in-process await.

        The child runs ``python -m copanion.cli.experience_drain``
        which re-reads settings from the inherited environment and
        executes the same updater. Stdio is detached
        (``/dev/null``) and the child gets its own process session
        (``start_new_session=True``) so it survives the parent's
        exit without orphaning the controlling terminal.
        """
        if getattr(self, "_experience_updater", None) is None:
            return False
        try:
            settings = get_settings()
        except Exception:
            return False
        if not settings.experience_enabled or not settings.experience_auto_extract:
            return False
        threshold = settings.experience_update_task_threshold
        if threshold <= 0:
            return False

        # Mirror the in-process counter semantics: increment, gate,
        # reset on trigger. If the spawn below raises we leave the
        # counter at 0, which is safe (the worst case is one extra
        # batch trigger on the next finalize call).
        self._task_count_since_experience_update += 1
        if self._task_count_since_experience_update < threshold:
            return False
        self._task_count_since_experience_update = 0

        try:
            import subprocess
            import sys as _sys

            cmd = [_sys.executable, "-m", "copanion.cli.experience_drain"]
            popen_kwargs: Dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
                # Inherit the parent's env so the child resolves the
                # same FILE_BASE_PATH, OPENAI_*, EXPERIENCE_* settings.
                "env": os.environ.copy(),
            }
            # POSIX-only: detach from the controlling terminal and
            # process group so the child outlives ``kill -HUP`` /
            # terminal close on the parent CLI. The rest of Copanion
            # already assumes POSIX (signal handling in cleanup.py),
            # so guard rather than branch.
            if hasattr(os, "setsid"):
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(cmd, **popen_kwargs)
            logger.info(
                "Experience batch update detached to subprocess "
                f"(pid={proc.pid}); CLI exit will not wait for it"
            )
            return True
        except Exception as e:
            logger.warning(
                f"Failed to spawn detached experience updater: {e}; "
                "falling back to in-process extraction"
            )
            # Restore the counter so the in-process fallback the
            # caller is about to run still sees the threshold met.
            self._task_count_since_experience_update = threshold
            return False

    def _spawn_background(self, coro, *, name: Optional[str] = None) -> Optional[asyncio.Task]:
        """Schedule ``coro`` on the running loop without blocking the caller.

        Used for post-finalize work (e.g. the experience batch updater) that
        the user shouldn't have to wait for. The task is held in
        ``self._bg_tasks`` so the loop can't garbage-collect it before it
        finishes; the discard callback removes it on completion.

        If no event loop is running (e.g. someone calls a sync code path
        from ``__del__``), the coroutine is closed and ``None`` returned  - 
        we never raise from a fire-and-forget call site.
        """
        try:
            task = asyncio.create_task(coro, name=name)
        except RuntimeError:
            # No running loop  - close the coroutine to suppress
            # "coroutine was never awaited" and bail out silently.
            try:
                coro.close()
            except Exception:
                pass
            return None

        self._bg_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                logger.warning(
                    f"Background task '{t.get_name()}' failed: {exc}"
                )

        task.add_done_callback(_done)
        return task

    def cancel_background_tasks(self) -> int:
        """Request cancellation of all pending fire-and-forget background tasks.

        Invoked from the unified cleanup path (signal handler / atexit) so a
        stuck post-finalize task — e.g. the experience updater blocked on a
        network call — does not keep the process alive on shutdown. This is the
        cooperative half of the shutdown fix; ``cleanup._arm_hard_exit`` is the
        hard guarantee if a task can't be interrupted in time.

        Synchronous and best-effort: ``task.cancel()`` only flags the task (the
        loop delivers ``CancelledError`` when it next runs), so it is safe to
        call from a signal handler (same thread as the loop) and from atexit
        (where the loop may already be closed). Never raises. On the normal CLI
        path the background tasks are already awaited to completion before exit,
        so this finds nothing pending and is a no-op there.

        Returns:
            The number of tasks for which cancellation was requested.
        """
        cancelled = 0
        for task in list(getattr(self, "_bg_tasks", ()) or ()):
            try:
                if not task.done():
                    task.cancel()
                    cancelled += 1
            except Exception:  # noqa: BLE001 — cleanup must never raise
                pass
        if cancelled:
            logger.debug(
                f"cancel_background_tasks: requested cancel of {cancelled} "
                "pending background task(s) on shutdown"
            )
        return cancelled

    async def wait_for_background_tasks(self, timeout: Optional[float] = None) -> None:
        """Drain pending fire-and-forget background tasks.

        Call from CLI shutdown or test teardown so that critical
        post-finalize work (notably the experience batch updater) is
        durable before the process exits.

        Args:
            timeout: Maximum seconds to wait. ``None`` or ``0`` means
                "wait indefinitely"  - appropriate for CLI / batch jobs
                where the user is already blocked on the result.
                Positive values cap the wait so a stuck job can't hold
                up an interactive server's shutdown forever.

        Behaviour notes:
            - Logs the names of pending tasks at the start of the wait
              so monitoring can see what's still in flight.
            - When ``timeout > 0`` and the deadline is hit, logs the
              names of the still-running tasks (not just the count) so
              dropped writes are debuggable. Tasks are *not* cancelled
               - the loop will eventually drain them on its own (or the
              process will exit, losing them).
        """
        pending = [t for t in self._bg_tasks if not t.done()]
        if not pending:
            return

        names = [t.get_name() for t in pending]
        if timeout is None or timeout <= 0:
            logger.info(
                f"wait_for_background_tasks: draining {len(pending)} task(s) "
                f"with no timeout: {names}"
            )
            await asyncio.gather(*pending, return_exceptions=True)
            return

        logger.info(
            f"wait_for_background_tasks: draining {len(pending)} task(s) "
            f"with timeout={timeout}s: {names}"
        )
        # ``asyncio.wait`` (unlike ``asyncio.wait_for``) does NOT cancel
        # the pending coroutines on timeout  - we want the experience
        # updater to keep running in the background even if we give up
        # waiting for it, since asyncio's process-exit hook may still
        # let it finish before the loop closes.
        done, still_pending = await asyncio.wait(pending, timeout=timeout)
        if still_pending:
            still_names = [t.get_name() for t in still_pending]
            logger.warning(
                f"wait_for_background_tasks: {len(still_pending)} task(s) "
                f"still running after {timeout}s: {still_names}. Their "
                f"writes may be lost when the process exits  - increase "
                f"BACKGROUND_DRAIN_TIMEOUT_SECONDS (or set it to 0 for "
                f"unbounded wait) if this is the experience updater on "
                f"a heavy task."
            )

    # -- Shared helpers (used by both run() and run_stream()) -----------


    @staticmethod
    def _is_framework_hint_only(content: Any) -> bool:
        """True iff ``content`` is *entirely* a framework hint block.

        Distinguishes two shapes that both start with ``[[AGENT_HINT:``:
        pure scaffolding (one hint block and nothing else) from a
        hint-prepended real user message, which has user text after the
        closing tag and is therefore a genuine turn.
        """
        return is_framework_only(content)

    def _deliverable_channel_hint_lines(self) -> List[str]:
        """Return per-channel final-deliverable guidance for UserContext."""
        info = getattr(self.context, "channel_info", None)
        channel = ""
        delivery = ""
        if isinstance(info, dict):
            channel = str(info.get("channel") or "").lower()
            delivery = str(info.get("delivery") or "").lower()

        if channel == "cli":
            return [
                "delivery_channel: cli",
                "deliverable_policy: For generated files, list local filesystem "
                "paths. You may mention `/open <path>` to open a file and "
                "`/reveal <path>` to show it in the file manager. Do not rely "
                "on browser `/download?...` links in CLI-facing final answers.",
            ]

        if channel == "feishu" or delivery == "attachments":
            return [
                "delivery_channel: feishu",
                "deliverable_policy: Keep final deliverable responses brief. "
                "Mention what was created, include the concrete local file "
                "path or deliverable ref so the backend can resolve it, and "
                "expect the channel adapter to upload the file as an attachment. "
                "Avoid browser-only `/download?...` links for Feishu users.",
            ]

        return [
            "delivery_channel: webui_or_api",
            "deliverable_policy: For downloadable non-image deliverables, use "
            "raw markdown `/download?path=...` links. For images/screenshots, "
            "embed them inline with markdown image syntax.",
        ]

    def _build_durable_plan_reconciliation_hint(self) -> str:
        """Explain how to reconcile a plan loaded from workspace state."""
        if not getattr(self, "_durable_plan_reconcile_pending", False):
            return ""
        if not self._current_plan:
            return ""
        loaded_path = getattr(self, "_durable_plan_loaded_path", None)
        source = f" from `{loaded_path}`" if loaded_path else ""
        return (
            "## Durable Plan Reconciliation\n"
            f"A task plan was loaded{source} for the active workspace. "
            "Treat it as prior task state for the current user message, not "
            "as a fresh plan to overwrite automatically.\n"
            "- If the message continues the same objective, proceed with the "
            "next incomplete step.\n"
            "- If the message extends or changes the objective, call "
            "`plan_task` to revise or append steps while preserving completed "
            "evidence and results.\n"
            "- If all steps are complete but the message asks for more work, "
            "call `plan_task` before finalizing.\n"
            "- Replace or clear the plan only when the user clearly starts an "
            "unrelated task or explicitly asks to discard it."
        )

    def _prepare_llm_messages(self, context: Optional[Context] = None) -> List[Dict[str, Any]]:
        """Serialize conversation history into LLM-ready message format.

        Converts the internal conversation history to the format expected by
        the LLM client, handling tool_calls metadata and tool response messages.

        Returns:
            List of message dicts with role, content, and optional tool metadata
        """
        context = context or self.context
        # Skill instructions are chronological events: preserve prior versions
        # and append replacements/clear markers where they were generated.
        # Removing or moving a sent skill would invalidate the cached history
        # prefix. Other dynamic frames retain the configured dedupe policy.
        latest_frame_idx_by_key: Dict[str, int] = {}
        dedupe_frames = True
        try:
            from copanion.utils.config import get_settings as _get_settings

            dedupe_frames = bool(
                getattr(_get_settings(), "prompt_frame_dedupe_enabled", True)
            )
        except Exception:
            dedupe_frames = True
        if dedupe_frames:
            for idx, msg in enumerate(context.conversation_history):
                meta = getattr(msg, "metadata", {}) or {}
                if meta.get("source") == "dynamic_context_frame":
                    key = str(meta.get("dynamic_context_frame_key") or "")
                    if key:
                        latest_frame_idx_by_key[key] = idx

        history = list(enumerate(context.conversation_history))
        if dedupe_frames:
            # The discovery catalog is stable; active skills stay in history
            # order, after the tool results that caused their activation.
            prefix_keys = ("skills_registry",)
            prefix_indices = {
                latest_frame_idx_by_key[key]
                for key in prefix_keys if key in latest_frame_idx_by_key
            }
            prefix = []
            for key in prefix_keys:
                if key in latest_frame_idx_by_key:
                    idx = latest_frame_idx_by_key[key]
                    prefix.append((idx, context.conversation_history[idx]))
            history = prefix + [(idx, msg) for idx, msg in history if idx not in prefix_indices]

        messages = []
        current_model = getattr(getattr(self, "llm_client", None), "model", None)
        for idx, msg in history:
            meta = getattr(msg, "metadata", {}) or {}
            if (meta.get("source") == "dynamic_context_frame"
                    and meta.get("dynamic_context_frame_key") in {"plan", "subagent_outputs"}):
                # Restored contexts may contain obsolete current-state frames.
                # Plan and report status are rendered only in the live tail;
                # filter every legacy revision consistently, even without dedupe.
                continue
            if dedupe_frames:
                meta = getattr(msg, "metadata", {}) or {}
                if meta.get("source") == "dynamic_context_frame":
                    key = str(meta.get("dynamic_context_frame_key") or "")
                    # The newest skill frame (including a clear marker) wins
                    # semantically; older skill frames remain cacheable history.
                    if key and key != "skill" and latest_frame_idx_by_key.get(key) != idx:
                        continue
            message_dict = {
                "role": msg.role.value,
                "content": msg.content,
                # Keep a ref to the source Message so that LLM-side compression
                # can persist the result and avoid re-compressing every call.
                "_source_msg": msg,
            }
            if msg.role == MessageRole.ASSISTANT and "tool_calls" in msg.metadata:
                tool_calls_data = msg.metadata["tool_calls"]
                message_dict["tool_calls"] = [
                    {
                        "id": tc.get("id", f"call_{i}"),
                        "type": "function",
                        "function": {
                            "name": tc.get("name"),
                            "arguments": tc.get("input") if isinstance(tc.get("input"), str) else json.dumps(tc.get("input", {})),
                        },
                    }
                    for i, tc in enumerate(tool_calls_data)
                ]
                # Provider reasoning payloads (encrypted items, signatures)
                # are only valid for the model that produced them, so a turn
                # recorded under another model is replayed without them.
                produced_by = msg.metadata.get("reasoning_model")
                replay_reasoning = (
                    not produced_by
                    or not isinstance(current_model, str)
                    or produced_by == current_model
                )
                if replay_reasoning and "reasoning_details" in msg.metadata:
                    message_dict["reasoning_details"] = msg.metadata[
                        "reasoning_details"
                    ]
                if replay_reasoning and "reasoning" in msg.metadata:
                    message_dict["reasoning"] = msg.metadata["reasoning"]
            if msg.role == MessageRole.TOOL and "tool_call_id" in msg.metadata:
                message_dict["tool_call_id"] = msg.metadata["tool_call_id"]
                if "tool_name" in msg.metadata:
                    message_dict["name"] = msg.metadata["tool_name"]
            messages.append(message_dict)

        # NOTE  - UserContext is NO LONGER prepended to the latest real
        # user message. Doing that mutated the cacheable prefix every
        # turn (the ``now`` field changes per second), causing the
        # provider's prompt-cache prefix to permanently collapse on
        # long-running tasks. The same content is now emitted
        # via ``_build_dynamic_context_hint()`` as part of the trailing hint
        # message, which is the LAST message and is excluded from the
        # fingerprint by ``_call_llm``. Keeping this block as a no-op stub
        # documents the intentional removal so a future refactor doesn't
        # re-introduce the regression.

        return messages

    def _tool_telemetry_snapshot(self, tool_call_count: int) -> Dict[str, Any]:
        """Return named counters without conflating requests, records, or events."""

        execution = getattr(self, "_exec_ctx", None)
        metadata = getattr(execution, "metadata", {}) or {}
        event_counts = metadata.get("run_tool_event_counts") or {}
        start_index = getattr(self.context, "_task_action_start_index", 0)
        return {
            "parent_model_requested_tool_calls": int(tool_call_count),
            "parent_recorded_tool_executions": len(
                self.context.action_history[start_index:]
            ),
            "emitted_tool_starts": int(event_counts.get("starts") or 0),
            "emitted_tool_results": int(event_counts.get("results") or 0),
            "emitted_tool_errors": int(event_counts.get("errors") or 0),
            "total_emitted_tool_events": sum(
                int(event_counts.get(key) or 0)
                for key in ("starts", "results", "errors")
            ),
            "profile_blocked_tool_calls": int(
                event_counts.get("profile_blocked") or 0
            ),
            "framework_forced_tool_starts": int(
                event_counts.get("framework_forced_starts") or 0
            ),
            "aborted_tool_calls": int(event_counts.get("aborted") or 0),
            "subagent_tool_calls": int(
                metadata.get("subagent_tool_calls") or 0
            ),
        }

    def write_task_log_snapshot(
        self,
        *,
        task: str,
        outcome: str,
        step: int,
        tool_call_count: int,
        start_time: float,
        success: bool = False,
    ) -> Optional[str]:
        """Build + write the task JSON log synchronously; return its path.

        Best-effort and fully exception-isolated so it is safe to call from a
        cancellation handler: it performs no ``await`` and only a fast disk
        write, so a task interrupted by shutdown/cancel (which skips the normal
        ``_finalize_task`` path) still leaves a discoverable agent-logs entry.
        """
        try:
            elapsed_time = time.time() - start_time
            log_path, log_entry = self.context.build_task_log_entry(
                task=task,
                outcome=outcome,
                success=success,
                steps=step,
                tool_calls=tool_call_count,
                duration_seconds=elapsed_time,
                log_dir=self.log_dir,
            )
            log_entry["session_id"] = self._session_id
            log_entry["telemetry"] = Agent._tool_telemetry_snapshot(
                self,
                tool_call_count,
            )
            written = self.context.write_task_log_entry(log_path, log_entry)
            if written:
                self._last_log_path = written
            return written
        except Exception:
            logger.debug("write_task_log_snapshot failed", exc_info=True)
            return None

    async def _finalize_task(
        self,
        task: str,
        outcome: str,
        step: int,
        tool_call_count: int,
        start_time: float,
        success: bool = True,
    ) -> None:
        """Finalize task execution without blocking result delivery.

        This method performs the state updates, immutable snapshots, and
        immediate process cleanup needed before the user sees the final
        result. The task JSON log is written immediately so parent/subagent
        consumers can read ``_last_log_path`` as soon as the result is
        returned. Heavy persistence work (memory embeddings and experience
        extraction) runs in a tracked background task.

        Args:
            task: The original task
            outcome: The final response or error message
            step: Number of steps completed
            tool_call_count: Number of tool calls made
            start_time: Task start timestamp (time.time())
            success: Whether the task completed successfully
        """
        elapsed_time = time.time() - start_time

        # Reap a freshly-allocated task workspace that the turn never used
        # (chat / Q&A with no output): delete the empty ``T00N__slug`` dir and
        # its session-manifest entry so they don't accumulate over a long
        # conversation. Must run before the next task's continuation judge
        # inspects the session manifest.
        try:
            self._reap_unused_task_workspace()
        except Exception as e:
            logger.debug(f"unused workspace reap failed: {e}")

        if success:
            self.context.update_state(
                is_completed=True,
                is_running=False,
                error=None,
            )
        else:
            self.context.update_state(
                is_completed=False,
                is_running=False,
                error=outcome,
            )

        log_path, log_entry = self.context.build_task_log_entry(
            task=task,
            outcome=outcome,
            success=success,
            steps=step,
            tool_calls=tool_call_count,
            duration_seconds=elapsed_time,
            log_dir=self.log_dir,
        )
        log_entry["telemetry"] = self._tool_telemetry_snapshot(tool_call_count)
        log_entry["session_id"] = self._session_id
        written_log_path = self.context.write_task_log_entry(log_path, log_entry)
        # Subagents return compact summaries; keep the saved full log path
        # discoverable immediately so the parent can inspect details if
        # truncation hid them. Clear stale paths if the foreground write failed.
        self._last_log_path = written_log_path

        action_names = sorted({
            str(a.get("tool_name"))
            for a in log_entry.get("action_history", [])
            if isinstance(a, dict) and a.get("tool_name")
        })
        runtime_inputs = list(
            self.context.state.metadata.get("runtime_human_inputs") or []
        )
        exec_meta = getattr(self._exec_ctx, "metadata", {}) or {}
        try:
            response_count = int(exec_meta.get("response_to_human_count") or 0)
        except (TypeError, ValueError):
            response_count = 0
        try:
            from copanion.utils.config import get_settings as _get_settings
            reap_file_base = (
                getattr(_get_settings(), "file_base_path", None) or self.log_dir or "/tmp"
            )
        except Exception:
            reap_file_base = self.log_dir or "/tmp"
        session_id = self._session_id

        # Children share the root's session: only the root may reap its jobs.
        # Child-created jobs remain available to the parent until root cleanup.
        # Use zero grace so cleanup is bounded; SIGTERM precedes escalation.
        try:
            from copanion.core.gpu_resources import release_dead_gpu_reservations
            from copanion.core.jobs import reap_session_bg_jobs

            if self._exec_ctx.subagent_depth == 0:
                reap_session_bg_jobs(
                    reap_file_base,
                    session_id,
                    include_subagent_sessions=True,
                    grace_seconds=0.0,
                    preserve_persistent_jobs=True,
                )
            release_dead_gpu_reservations()
        except Exception:
            logger.debug(
                "foreground background-job reaper failed",
                exc_info=True,
            )

        self._spawn_background(
            self._post_finalize_task(
                task=task,
                outcome=outcome,
                tool_call_count=tool_call_count,
                duration_seconds=elapsed_time,
                success=success,
                actions=action_names,
                runtime_inputs=runtime_inputs,
                response_count=response_count,
                log_entry=log_entry,
            ),
            name="post_finalize_task",
        )

    async def _post_finalize_task(
        self,
        *,
        task: str,
        outcome: str,
        tool_call_count: int,
        duration_seconds: float,
        success: bool,
        actions: List[str],
        runtime_inputs: List[Any],
        response_count: int,
        log_entry: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Run heavyweight finalization after the final result is delivered."""

        from copanion.core.model_usage import suspend_model_usage_accounting

        with suspend_model_usage_accounting():
            await self._run_post_finalize_task(
                task=task,
                outcome=outcome,
                tool_call_count=tool_call_count,
                duration_seconds=duration_seconds,
                success=success,
                actions=actions,
                runtime_inputs=runtime_inputs,
                response_count=response_count,
                log_entry=log_entry,
            )

    async def _run_post_finalize_task(
        self,
        *,
        task: str,
        outcome: str,
        tool_call_count: int,
        duration_seconds: float,
        success: bool,
        actions: List[str],
        runtime_inputs: List[Any],
        response_count: int,
        log_entry: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Execute maintenance that must not be charged to the finished task."""

        timings: Dict[str, float] = {}

        def _elapsed_since(start: float) -> float:
            return round((time.perf_counter() - start) * 1000.0, 1)

        start = time.perf_counter()
        await self._store_episode(
            task=task,
            outcome=outcome,
            tool_call_count=tool_call_count,
            duration_seconds=duration_seconds,
            success=success,
            actions=list(actions),
            runtime_inputs=list(runtime_inputs),
            response_count=response_count,
        )
        timings["memory_store_ms"] = _elapsed_since(start)

        # Archive the full task transcript for future study. Writes to a
        # dedicated, retrieval-excluded ChromaDB collection so it never leaks
        # back into working memory. Best-effort and non-fatal.
        if log_entry is not None and self.memory_manager is not None:
            try:
                from copanion.utils.config import get_settings as _gs

                archive_enabled = bool(
                    getattr(_gs(), "full_history_archive_enabled", True)
                )
            except Exception:
                archive_enabled = True
            if archive_enabled:
                start = time.perf_counter()
                try:
                    await self.memory_manager.archive_full_history(log_entry)
                except Exception:
                    logger.debug("full-history archive failed", exc_info=True)
                timings["full_history_archive_ms"] = _elapsed_since(start)

        # Counter-based experience batch trigger:
        # In CLI mode there is no background scheduler, so we use a task
        # counter to periodically fire the batch updater. This processes
        # ALL accumulated logs (not just the current task), which correctly
        # handles multi-turn workflows whose logs span multiple files.
        #
        # When ``BACKGROUND_DETACH_AT_EXIT=true`` (or the equivalent
        # ``--detach-background`` CLI flag), the extraction is launched
        # as a detached subprocess so the CLI exits within ~1s of the
        # final result instead of blocking the user for the 20-75s the
        # LLM extraction can take. Falls back to the in-process path
        # if the spawn fails or no spawn is needed (counter below
        # threshold, system disabled, …).
        #
        # Otherwise (default), the call is awaited inside the
        # already-background post-finalizer so a shutdown drain can
        # make the work durable without delaying the final_result
        # event.
        start = time.perf_counter()
        spawned = False
        try:
            if get_settings().background_detach_at_exit:
                spawned = self._spawn_detached_experience_drain()
        except Exception:
            logger.debug(
                "background_detach_at_exit check failed; using in-process path",
                exc_info=True,
            )
            spawned = False
        if not spawned:
            await self._maybe_trigger_experience_batch()
        timings["experience_update_ms"] = _elapsed_since(start)
        logger.info(f"Post-finalize background work completed: {timings}")

    async def _process_tool_calls(
        self, tool_calls: List[Dict[str, Any]]
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Execute tool calls through the shared ToolRunner."""
        runner = self._make_tool_runner()
        async for event in runner.process(tool_calls):
            yield event
        return

        """Execute tool calls with concurrency-safety-aware batching.

        Orchestrator partitions calls into ordered batches (safe calls fan
        out in parallel up to ``_max_tool_concurrency``; unsafe calls run
        serially in their own batch). tool_result messages are appended to
        ``self.context`` in LLM-issue order  - provider APIs require
        tool_use/tool_result pairs to match by sequence, so completion
        order is irrelevant here.

        Yields stream-event dicts matching the pre-upgrade shape:
        ``{type: "tool_start"|"tool_result", tool_name, ...}``.
        """
        from copanion.tools.orchestrator import (
            ToolBatch,
            execute_batch,
            partition_by_concurrency,
        )

        # -- Parse every call up-front so `tool_start` events reflect the
        # full batch even when we dispatch serially.
        parsed: List[Dict[str, Any]] = []
        for tool_call in tool_calls:
            tool_call_id = tool_call.get("id")
            tool_name = tool_call.get("name") or tool_call.get("function", {}).get("name")
            tool_input = tool_call.get("input") or tool_call.get("function", {}).get("arguments", {})
            if isinstance(tool_input, str):
                try:
                    tool_input = json.loads(tool_input)
                except json.JSONDecodeError:
                    tool_input = {}
            parsed.append(
                {
                    "id": tool_call_id,
                    "name": tool_name,
                    "input": tool_input,
                    "raw": tool_call,
                }
            )
        self._mark_background_job_barrier_violations(parsed)

        if self._disable_parallel_tools:
            # Force single-call batches (regression-safe mode).
            batches = [ToolBatch(calls=[c], is_safe=False) for c in parsed]
        else:
            batches = partition_by_concurrency(parsed, self.tools)

        for batch in batches:
            # Emit all tool_start events for the batch upfront so streaming
            # UIs can show "N tools in flight" rather than sequential pops.
            for call in batch.calls:
                yield {
                    "type": "tool_start",
                    "tool_name": call["name"],
                    "tool_input": call["input"],
                }

            events = await execute_batch(
                batch,
                run_one=self._run_one_tool,
                max_concurrency=self._max_tool_concurrency,
                abort_event=self._exec_ctx.abort_event,
            )

            # Append to conversation history in LLM-issue order (events
            # already returned in call-index order by the orchestrator).
            for call, event in zip(batch.calls, events):
                metadata: Dict[str, Any] = {
                    "tool_name": event.tool_name,
                    "tool_call_id": call.get("id"),
                }
                if event.success:
                    message_text = event.output or ""
                else:
                    metadata["error"] = True
                    error_msg = event.error_text or "tool execution failed"
                    if event.aborted:
                        message_text = "[Aborted] " + error_msg
                    else:
                        escalation_msg = self._record_and_evaluate_failure(
                            tool_name=event.tool_name,
                            tool_input=call["input"],
                            error_msg=error_msg,
                        )
                        message_text = (
                            f"Error: {error_msg}\n\n"
                            f"[IMPORTANT: This tool failed. DO NOT give up! Try alternative approaches.]"
                        )
                        if escalation_msg:
                            message_text += f"\n\n{escalation_msg}"

                self.context.add_message(
                    MessageRole.TOOL,
                    message_text,
                    metadata=metadata,
                )
                yield event.to_stream_dict(preview_chars=500)

            # Abort early: if the batch triggered an abort, skip remaining
            # batches. The orchestrator already emitted aborted events for
            # this batch's outstanding calls, but later batches should not
            # start  - flush them as aborts so the LLM sees one result per
            # tool_use.
            if self._exec_ctx.abort_event.is_set():
                remaining = [c for b in batches[batches.index(batch) + 1 :] for c in b.calls]
                for call in remaining:
                    yield {
                        "type": "tool_start",
                        "tool_name": call["name"],
                        "tool_input": call["input"],
                    }
                    self.context.add_message(
                        MessageRole.TOOL,
                        "[Aborted] aborted",
                        metadata={
                            "tool_name": call["name"],
                            "tool_call_id": call.get("id"),
                            "error": True,
                        },
                    )
                    yield {
                        "type": "tool_error",
                        "tool_name": call["name"],
                        "output": "aborted",
                        "success": False,
                        "aborted": True,
                    }
                return

    def _make_tool_runner(self) -> ToolRunner:
        """Build a tool runner bound to the agent's current mutable state."""
        return ToolRunner(
            tools=self.tools,
            context=self.context,
            exec_ctx=self._exec_ctx,
            execute_tool=self._execute_tool,
            record_failure=lambda tool_name, tool_input, error_msg: self._record_and_evaluate_failure(
                tool_name=tool_name,
                tool_input=tool_input,
                error_msg=error_msg,
            ),
            max_tool_concurrency=self._max_tool_concurrency,
            disable_parallel_tools=self._disable_parallel_tools,
            tool_result_preview_chars=self._tool_result_preview_chars,
            tool_result_budget_bytes=self._tool_result_budget_bytes,
            tool_result_conversation_max_chars=self._tool_result_conversation_max_chars,
            tool_result_conversation_preview_chars=self._tool_result_conversation_preview_chars,
            semantic_failure_classifier=_semantic_tool_failure,
            before_execute=self._before_tool_batch,
            allowed_tool_names=getattr(self, "_active_profile_allowed_tools", None),
        )

    def _before_tool_batch(self, calls: list[dict[str, Any]]) -> None:
        """Run all same-turn ordering barriers before a tool batch executes."""
        self._mark_background_job_barrier_violations(calls)
        self._mark_experiment_validation_barrier_violations(calls)

    def _mark_experiment_validation_barrier_violations(
        self, calls: list[dict[str, Any]]
    ) -> None:
        """Force a two-turn validate-then-launch sequence for experiments.

        If a model turn requests ``validate_experiment_code`` *and* an
        experiment launcher (via ``execute_command`` /
        ``start_background_command``) in the same batch, the launch cannot
        rely on the validation result: the validation marker may not be
        written yet (parallel batch), or a stale passing marker can satisfy
        the shell gate before the fresh failed result lands. Block the launch
        so the agent must read the validation outcome and only launch on the
        next turn once a current passing marker exists.
        """
        validates = [
            call for call in calls
            if (call.get("name") or "") == "validate_experiment_code"
        ]
        if not validates:
            return
        try:
            from copanion.tools.shell.tools import ExecuteCommandTool
        except Exception:
            return
        launch_tools = {"execute_command", "start_background_command"}
        run_cwd = getattr(self._exec_ctx, "cwd", None)
        for call in calls:
            name = call.get("name") or ""
            if name not in launch_tools:
                continue
            tool_input = call.get("input") or {}
            command = str(tool_input.get("command") or "")
            if not command.strip():
                continue
            cwd = str(tool_input.get("working_dir") or run_cwd or "") or None
            try:
                scripts = ExecuteCommandTool._direct_scripts_for_command(command, cwd)
                requires_validation = any(
                    ExecuteCommandTool._script_requires_experiment_validation(script)
                    for script in scripts
                )
            except Exception:
                requires_validation = False
            if not requires_validation:
                continue
            call["blocked_error"] = (
                "This experiment launcher was issued in the same tool-call turn "
                "as validate_experiment_code. Validation and execution must be "
                "separate turns so the launch can rely on a current passing "
                "validation marker. Wait for the validate_experiment_code result; "
                "if it passed, launch this command in the next turn. If it "
                "failed, fix the reported errors and re-validate first."
            )

    def _mark_background_job_barrier_violations(self, calls: list[dict[str, Any]]) -> None:
        """Prevent same-turn waits/checks for a job id not yet returned."""
        seen_start = False
        job_control = {
            "wait_for_background_command",
            "check_background_command",
            "stop_background_command",
            "reattach_background_job",
        }
        for call in calls:
            name = call.get("name") or ""
            if name == "start_background_command":
                seen_start = True
                continue
            if not seen_start or name not in job_control:
                continue
            job_id = str((call.get("input") or {}).get("job_id") or "").strip()
            qualifier = "with a guessed job_id" if job_id else "before a job_id was available"
            call["blocked_error"] = (
                "This background-job control call was issued in the same tool-call "
                f"turn as start_background_command {qualifier}. Wait for "
                "the start_background_command result, then call this tool in the "
                "next turn using the exact returned job_id."
            )

    async def _run_one_tool(self, call: Dict[str, Any]) -> ToolEvent:
        """Execute a single parsed tool_call and return a typed event.

        Used as the ``run_one`` callback by the tool orchestrator. Classifies
        ToolNotFoundError / ToolExecutionError as tool_error events; any
        other exception bubbles so the orchestrator's outer try can convert
        it uniformly.
        """
        tool_name: str = call["name"]
        tool_input: Dict[str, Any] = call["input"]
        tool_call_id = call.get("id") or ""
        start = time.time()
        blocked_error = call.get("blocked_error")
        if blocked_error:
            return ToolEvent(
                type="tool_error",
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                tool_input=tool_input,
                success=False,
                error_text=str(blocked_error),
                duration_ms=(time.time() - start) * 1000,
            )
        try:
            output = await self._execute_tool(tool_name, tool_input)
            semantic_failed, failure_class = _semantic_tool_failure(
                tool_name, output, tool_input
            )
            max_chars = self._resolve_max_result_chars(tool_name)
            output_path: Optional[str] = None
            preserve_full = getattr(self.tools.get(tool_name), "preserve_full_result", False) is True
            if len(output) > max_chars and not preserve_full:
                # persist the full output to disk and replace the
                # in-conversation message with preview + path. Falls back
                # to inline char-slice truncation if the result store is
                # unavailable (e.g. tests without exec_ctx wiring).
                store = self._exec_ctx.result_store if self._exec_ctx else None
                if store is not None and tool_call_id:
                    try:
                        stored = store.store(
                            tool_call_id=tool_call_id,
                            tool_name=tool_name,
                            output=output,
                            preview_chars=self._tool_result_preview_chars,
                        )
                        store.enforce_budget(self._tool_result_budget_bytes)
                        output = stored.to_message_text()
                        output_path = str(stored.path)
                    except Exception:
                        logger.exception(
                            f"result_store: persist failed for {tool_name}; falling back to truncation"
                        )
                        output = (
                            output[:max_chars]
                            + f"\n\n[Output truncated - {len(output)} chars total, showing first {max_chars}]"
                        )
                else:
                    output = (
                        output[:max_chars]
                        + f"\n\n[Output truncated - {len(output)} chars total, showing first {max_chars}]"
                    )
            return ToolEvent(
                type="tool_error" if semantic_failed else "tool_result",
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                tool_input=tool_input,
                output=None if semantic_failed else output,
                output_path=output_path,
                success=not semantic_failed,
                error_text=output if semantic_failed else None,
                failure_class=failure_class,
                duration_ms=(time.time() - start) * 1000,
            )
        except ToolExecutionError as e:
            classified = classify_failure(
                tool_name=tool_name,
                error_text=str(e),
                command=str(tool_input.get("command") or ""),
            )
            return ToolEvent(
                type="tool_error",
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                tool_input=tool_input,
                success=False,
                error_text=str(e),
                failure_class=classified.failure_class,
                duration_ms=(time.time() - start) * 1000,
            )
        except ToolNotFoundError as e:
            classified = classify_failure(tool_name=tool_name, error_text=str(e))
            return ToolEvent(
                type="tool_error",
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                tool_input=tool_input,
                success=False,
                error_text=str(e),
                failure_class=classified.failure_class,
                duration_ms=(time.time() - start) * 1000,
            )

    def _resolve_max_result_chars(self, tool_name: str) -> int:
        """Return the per-tool max inline output size before persistence.

        Every ``BaseTool`` subclass provides ``max_result_chars`` via a
        default or override. The fallback below only fires for legacy
        duck-typed tools that bypass ``BaseTool`` entirely.
        """
        tool = self.tools.get(tool_name)
        if tool is not None:
            override = getattr(tool, "max_result_chars", None)
            if override:
                return int(override)
        return FALLBACK_TOOL_RESULT_MAX_CHARS

    def _record_and_evaluate_failure(
        self,
        tool_name: str,
        tool_input: Dict[str, Any],
        error_msg: str,
    ) -> str:
        """Append a failure to the tracker and return any escalation guidance.

        Deterministic loop detector for gap 1+2 of the self-healing design.
        It does NOT classify *why* a call failed  - that diagnosis is left
        to the LLM, which has the full conversation context and the raw
        error message and is far better at semantic interpretation than
        any regex table. This method only counts identical-call failures
        and, on repetition, injects a structured "you appear stuck" hint
        that includes the raw error excerpt verbatim.

        Returns an empty string when no extra guidance is warranted.
        """
        try:
            from copanion.core.failure_tracker import (
                FailureRecord,
                evaluate_failures,
            )
        except Exception as e: # pragma: no cover - defensive import guard
            logger.debug(f"failure_tracker import failed: {e}")
            return ""

        # Derive the same key_arg used by the repetition detector so the two
        # signals stay aligned.
        key_arg = ""
        if isinstance(tool_input, dict):
            for k in ("url", "query", "selector", "command", "path", "filename"):
                if k in tool_input:
                    key_arg = str(tool_input[k])
                    break
            if not key_arg:
                try:
                    key_arg = json.dumps(tool_input, sort_keys=True)
                except (TypeError, ValueError):
                    key_arg = str(tool_input)

        excerpt = (error_msg or "")[:500]
        record = FailureRecord(
            tool_name=tool_name,
            key_arg=key_arg,
            error_excerpt=excerpt,
        )
        self._recent_failures.append(record)
        if len(self._recent_failures) > self._failure_window:
            self._recent_failures = self._recent_failures[-self._failure_window:]

        decision = evaluate_failures(self._recent_failures)
        if decision.level in ("force", "escalate"):
            logger.warning(
                f"Failure escalation [{decision.level}]: {tool_name} "
                f"x{decision.repeat_count}"
            )
        return decision.message

    def _resolve_vision_input_mode(self) -> str:
        """Return the configured backbone vision-input mode (auto|native|text)."""
        try:
            mode = str(
                getattr(get_settings(), "llm_vision_input", "auto") or "auto"
            ).strip().lower()
        except Exception:
            mode = "auto"
        return mode if mode in {"auto", "native", "text"} else "auto"

    @property
    def _model_vision_unsupported(self) -> bool:
        """Whether the model in use is known to reject native image input.

        Tracked per model: a text-only verdict for one model must not make a
        vision-capable model selected for another run lose its images.
        """
        return self._vision_model_key() in self.__dict__.get(
            "_vision_unsupported_models", ()
        )

    @_model_vision_unsupported.setter
    def _model_vision_unsupported(self, value: bool) -> None:
        models = self.__dict__.setdefault("_vision_unsupported_models", set())
        if value:
            models.add(self._vision_model_key())
        else:
            models.discard(self._vision_model_key())

    def _vision_model_key(self) -> str:
        model = getattr(getattr(self, "llm_client", None), "model", None)
        return model if isinstance(model, str) else ""

    def _should_degrade_images_proactively(self) -> bool:
        """Whether to fold images to text BEFORE the model call.

        - ``text``: the backbone is declared text-only -> always degrade up front.
        - ``native``: never degrade up front (force native delivery).
        - ``auto``: degrade only after a VisionNotSupportedError earlier in this
          session has revealed the model is text-only, so repeat image turns
          don't each waste a guaranteed-to-fail native round-trip.
        """
        mode = self._resolve_vision_input_mode()
        if mode == "text":
            return True
        if mode == "native":
            return False
        return bool(getattr(self, "_model_vision_unsupported", False))

    async def _degrade_images_to_text(self) -> bool:
        """Convert native image content in history to text descriptions.

        Graceful-degradation path for text-only models: when a request carrying
        native ``image_url`` content parts is rejected (``VisionNotSupportedError``),
        each image is routed through the configured ``image2text`` VLM and the
        message is rewritten as a text-only ``[Image description]`` block. The
        rewrite is persisted in ``conversation_history`` so subsequent turns
        don't re-trigger the failure. Returns ``True`` when any message was
        rewritten.
        """
        from copanion.core.multimodal import (
            fold_images_to_text,
            image_part_sources,
        )
        from copanion.tools.vision.image_to_text import describe_image_source

        try:
            settings = get_settings()
        except Exception:
            settings = None
        on_usage = getattr(self.llm_client, "_on_usage", None)

        changed = False
        for msg in self.context.conversation_history:
            sources = image_part_sources(msg.content)
            if not sources:
                continue
            descriptions: List[str] = []
            for src in sources:
                desc = await describe_image_source(
                    src, settings=settings, on_usage=on_usage
                )
                descriptions.append(desc or "[image could not be described]")
            msg.content = fold_images_to_text(msg.content, descriptions)
            msg.metadata["images_degraded_to_text"] = True
            changed = True
        return changed

    # -- Workspace resolution ------------------------------------------

    async def _resolve_and_apply_workspace(self, task: str) -> None:
        """Pick a task-scoped workspace and thread it everywhere.

        Called once per ``run``/``run_stream`` invocation, BEFORE the
        system prompt is built. The chosen path is written to:

          * ``self._exec_ctx.cwd``  - read by ``_build_user_context_hint``
            and (via ``execute_with_context``) by tools that need a cwd.
          * ``self.context.environment_state['active_workspace']``  - 
            the canonical "where am I working" slot used by the
            existing skill executor / workspace tools.

        Honours the existing ``active_workspace`` value when set
        externally (e.g. by a skill activation in a prior turn or by
        ``set_current_workspace``) so we don't override an explicit
        binding.

        Soft-fails on any error: workspace resolution must never crash
        the agent; we fall back to the current ``_exec_ctx.cwd``.
        """
        # A new task supersedes any prior reap candidate. Only a fresh
        # top-level allocation below re-arms it; reuse / resolver / subagent
        # paths leave it cleared so those workspaces are never reaped.
        self._reapable_workspace = None
        try:
            settings = get_settings()
        except Exception:
            settings = None

        try:
            already_set = self.context.get_environment_state("active_workspace")
        except Exception:
            already_set = None

        launch_cwd = (self._exec_ctx.cwd if self._exec_ctx else os.getcwd()) or os.getcwd()

        # ``WORKSPACE_RESOLUTION=cwd`` is an explicit batch/CI contract. The
        # session-workspace authority below normally allocates a fresh task
        # directory whenever FILE_BASE_PATH is set, but that must not override
        # a caller that deliberately bound the process cwd to an existing
        # checkout (for example, a repository benchmark harness).
        workspace_mode = str(
            getattr(settings, "workspace_resolution", "auto") or "auto"
        ).strip().lower()
        parent_workspace = (
            getattr(self._exec_ctx, "parent_workspace_root", None)
            if self._exec_ctx is not None
            else None
        )
        if workspace_mode == "cwd" and not parent_workspace:
            resolved_path = os.path.abspath(os.path.expanduser(launch_cwd))
            self._clear_plan_if_workspace_changed(resolved_path)
            self._bind_active_workspace(resolved_path, source="launch_cwd_forced")
            if self._exec_ctx is not None:
                self._exec_ctx.metadata["workspace_rationale"] = (
                    "WORKSPACE_RESOLUTION=cwd (forced)"
                )
                self._exec_ctx.metadata["workspace_continuation_scope"] = "workspace_edit"
            logger.info(
                f"Workspace: {resolved_path} (source=launch_cwd_forced)  - "
                "WORKSPACE_RESOLUTION=cwd (forced)"
            )
            return

        # New session-scoped workspace authority. A task is a multi-turn
        # objective, so followups reuse the active workspace unless the user
        # asks for a new task/session. Subagents always inherit the parent's
        # session and nest below the parent task workspace.
        file_base = getattr(settings, "file_base_path", None) if settings else None
        if file_base:
            try:
                parent_workspace = (
                    getattr(self._exec_ctx, "parent_workspace_root", None)
                    if self._exec_ctx is not None
                    else None
                )
                parent_task_id = (
                    getattr(self._exec_ctx, "parent_task_id", None)
                    if self._exec_ctx is not None
                    else None
                )
                hydrated_active = None
                if not already_set and not parent_workspace:
                    hydrated_active = get_active_task_workspace(file_base, self._session_id)
                    if hydrated_active:
                        already_set = hydrated_active.workspace_root
                        try:
                            self.context.set_environment_state("active_workspace", already_set)
                        except Exception:
                            pass
                reuse_active = False
                reuse_rationale = ""
                reuse_scope = "ambiguous"
                explicit_target = (
                    None if parent_workspace
                    else self._detect_explicit_workspace_target(task, file_base)
                )
                prebound_child = False
                if parent_workspace and isinstance(already_set, str):
                    try:
                        candidate = Path(already_set).resolve(strict=True)
                        allowed = Path(parent_workspace).resolve() / "subagents"
                        prebound_child = (
                            candidate.is_dir()
                            and allowed in candidate.parents
                        )
                    except (OSError, RuntimeError, ValueError):
                        prebound_child = False
                if prebound_child:
                    reuse_active = True
                    reuse_rationale = "prebound isolated subagent workspace"
                    reuse_scope = "continuation"
                elif explicit_target:
                    # The request explicitly names an existing task workspace to
                    # continue in. Bind it directly instead of asking the judge
                    # (which may misclassify a continuation as a new task and
                    # allocate an empty scaffold workspace).
                    already_set = explicit_target
                    reuse_active = True
                    reuse_rationale = "explicit existing workspace named in the request"
                    _, _, reuse_scope = await self._judge_workspace_continuation(
                        task=task,
                        candidate_workspaces=[explicit_target],
                    )
                    if reuse_scope not in {
                        "answer_only",
                        "workspace_edit",
                        "pipeline_resume",
                    }:
                        reuse_scope = "continuation"
                elif not parent_workspace:
                    # Offer the judge the most recent real top-level workspaces
                    # (not just the single active pointer, which can drift to an
                    # unrelated trivial turn) so a follow-up binds to the task it
                    # actually continues.
                    candidate_roots: list[str] = []
                    if isinstance(already_set, str) and os.path.isdir(already_set):
                        candidate_roots.append(already_set)
                    try:
                        for tw in list_recent_task_workspaces(
                            file_base, self._session_id, limit=5
                        ):
                            candidate_roots.append(tw.workspace_root)
                    except Exception as e:
                        logger.debug(f"list recent task workspaces failed: {e}")
                    chosen_ws, reuse_rationale, reuse_scope = await self._judge_workspace_continuation(
                        task=task,
                        candidate_workspaces=candidate_roots,
                    )
                    if chosen_ws:
                        already_set = chosen_ws
                        reuse_active = True
                if reuse_active:
                    resolution = None
                    resolved_path = os.path.abspath(os.path.expanduser(already_set))
                    # Reusing an existing (already materialized) workspace —
                    # never a candidate for end-of-turn reaping.
                    self._reapable_workspace = None
                    turn_record = record_task_workspace_turn(
                        file_base,
                        self._session_id,
                        resolved_path,
                        task,
                        display_text=canonical_task_text(task),
                    )
                    task_id = (
                        turn_record.task_id
                        if turn_record
                        else getattr(self._exec_ctx, "task_id", None) if self._exec_ctx else None
                    )
                    task_slug = (
                        turn_record.slug
                        if turn_record
                        else getattr(self._exec_ctx, "task_slug", None) if self._exec_ctx else None
                    )
                    rationale = f"Reusing active task workspace: {reuse_rationale}"
                    source = "active_task_reuse"
                    # A follow-up that reuses a prior workspace but is NOT a
                    # deliberate pipeline resume (e.g. "improve the paper by
                    # addressing these weaknesses", or an explicitly path-named
                    # workspace that the user wants to edit rather than resume)
                    # must not stay trapped inside a stale orchestrator skill
                    # left active by the previous run. Otherwise that skill's
                    # completion contract hijacks the request — forcing, say, a
                    # LaTeX-export/formatting workflow when the user asked for
                    # substantive edits. Resetting drops only the in-memory
                    # active-skill pointer; workspace-scoped stage records are
                    # preserved and the resume advisory is regenerated from
                    # workspace state, so a genuine resume can still re-detect
                    # and continue. Only the judge's positive ``pipeline_resume``
                    # verdict keeps the skill active in-process.
                    if (
                        not parent_workspace
                        and reuse_scope not in _WORKSPACE_RESUME_SCOPES
                    ):
                        self._reset_skill_live_state_for_new_task()
                else:
                    tw = reserve_task_workspace(
                        file_base,
                        self._session_id,
                        task,
                        parent_task_id=parent_task_id,
                        parent_workspace_root=parent_workspace,
                        display_text=canonical_task_text(task),
                    )
                    # A FRESH top-level workspace is a candidate for reaping if
                    # the task ends up writing no real output (chat / Q&A).
                    # Subagent workspaces (parent_workspace set) always do work,
                    # so they are never reaped. Single slot — overwritten each
                    # task, so it cannot accumulate over a long session.
                    self._reapable_workspace = (
                        None
                        if parent_workspace
                        else {"workspace_root": tw.workspace_root, "task_id": tw.task_id}
                    )
                    resolution = None
                    resolved_path = tw.workspace_root
                    task_id = tw.task_id
                    task_slug = tw.slug
                    rationale = (
                        "Allocated subagent workspace under parent task"
                        if parent_workspace
                        else (
                            f"Allocated session-scoped task workspace"
                            + (f" ({reuse_rationale})" if reuse_rationale else "")
                        )
                    )
                    source = "session_task_workspace"
                    reuse_scope = "new_task"
                    # A brand-new top-level task must not inherit the previous
                    # task's active skill / session-scoped skill state, which
                    # would otherwise run the prior workflow against an unrelated
                    # request and write scaffold files that block reaping of this
                    # fresh workspace. Subagents keep the parent's skill context.
                    if not parent_workspace:
                        self._reset_skill_live_state_for_new_task()

                self._clear_plan_if_workspace_changed(resolved_path)
                if self._exec_ctx is not None:
                    self._exec_ctx.cwd = resolved_path
                    self._exec_ctx.workspace_root = resolved_path
                    self._exec_ctx.task_id = task_id
                    self._exec_ctx.task_slug = task_slug
                    self._exec_ctx.session_root = str(session_root(file_base, self._session_id))
                    self._exec_ctx.metadata["workspace_source"] = source
                    self._exec_ctx.metadata["workspace_rationale"] = rationale
                    self._exec_ctx.metadata["workspace_continuation_scope"] = reuse_scope
                    self._exec_ctx.metadata["write_extra_whitelist"] = set()
                    self._exec_ctx.metadata["write_grant_history"] = []
                    self._sync_usage_ledger_binding(resolved_path, task_id)
                self.context.set_environment_state("active_workspace", resolved_path)
                self._sync_skill_executor_workspace(resolved_path)
                if self._current_plan is None:
                    self._load_current_plan_from_disk()
                resume_target = None
                resume_is_prior = False
                if source == "active_task_reuse":
                    resume_target = resolved_path
                elif (
                    isinstance(already_set, str)
                    and os.path.isdir(already_set)
                    and os.path.abspath(already_set) != os.path.abspath(resolved_path)
                ):
                    # A new workspace was allocated, but a prior task workspace
                    # exists in this session. A continuation request most likely
                    # works there, so reconcile/surface its status — the declared
                    # script is inert unless that path holds its state, which
                    # naturally filters out unrelated prior tasks.
                    resume_target = already_set
                    resume_is_prior = True
                if resume_target and self.skill_executor is not None:
                    try:
                        hook = getattr(
                            self.skill_executor, "run_resume_transition_hook", None
                        )
                        advisory = hook(workspace=resume_target) if callable(hook) else None
                        if advisory and self._exec_ctx is not None:
                            self._exec_ctx.metadata["resume_status_advisory"] = advisory
                            self._exec_ctx.metadata["resume_status_workspace"] = resume_target
                            self._exec_ctx.metadata["resume_status_is_prior"] = resume_is_prior
                    except Exception as e:
                        logger.debug(f"resume transition hook failed: {e}")
                logger.info(
                    f"Workspace: {resolved_path} (source={source})  - {rationale}"
                )
                return
            except AbortRequested:
                # Stop was pressed while the continuation judge was deciding.
                # Without its verdict neither reusing a workspace nor reserving
                # a new one is right, so the binding stays as it was; setup
                # ends the run at its next checkpoint.
                logger.info("Workspace resolution stopped by user abort")
                return
            except Exception as e:
                logger.warning(f"session workspace allocation failed; falling back: {e}")

        try:
            from copanion.core.workspace_resolver import resolve_workspace
        except Exception as e:
            logger.warning(f"workspace_resolver unavailable, skipping resolution: {e}")
            return

        try:
            resolution = await resolve_workspace(
                task=task,
                settings=settings,
                llm_client=self.llm_client,
                launch_cwd=launch_cwd,
                already_set=already_set if isinstance(already_set, str) else None,
            )
        except Exception as e:
            logger.warning(f"workspace resolution failed (non-fatal): {e}")
            return

        if not resolution or not resolution.path:
            return

        # Apply
        self._clear_plan_if_workspace_changed(resolution.path)
        try:
            if self._exec_ctx is not None:
                self._exec_ctx.cwd = resolution.path
                self._exec_ctx.workspace_root = resolution.path
                # Preserve resolution metadata for tools / hints that
                # want to surface the rationale (e.g. UserContext).
                self._exec_ctx.metadata["workspace_source"] = resolution.source
                self._exec_ctx.metadata["workspace_rationale"] = resolution.rationale
                self._exec_ctx.metadata["workspace_continuation_scope"] = (
                    "ambiguous"
                    if getattr(resolution, "source", "") == "active_task_reuse"
                    else "new_task"
                )
                # Clear the per-task user-granted write whitelist  - 
                # grants from a prior task must NOT carry over (they
                # may name paths that the new task has no business
                # touching). The grant_write_access tool repopulates
                # this set during the current task.
                self._exec_ctx.metadata["write_extra_whitelist"] = set()
                self._exec_ctx.metadata["write_grant_history"] = []
        except Exception as e:
            logger.debug(f"workspace: failed to update _exec_ctx.cwd: {e}")
        try:
            self.context.set_environment_state("active_workspace", resolution.path)
        except Exception as e:
            logger.debug(f"workspace: failed to set active_workspace env state: {e}")
        self._sync_skill_executor_workspace(resolution.path)
        if self._current_plan is None:
            self._load_current_plan_from_disk()

        logger.info(resolution.as_log_line())

    def _reap_unused_task_workspace(self) -> None:
        """Remove a freshly-allocated task workspace that went unused.

        A top-level task gets its workspace directory allocated up front so the
        durable-plan / reuse / subagent machinery can rely on it existing during
        the turn. But a chat / Q&A turn that produces no output would otherwise
        leave an empty ``T00N__slug`` directory and a session-manifest entry
        behind. At task end we reap such workspaces: if the only files present
        are the bookkeeping ``task.json`` / ``turns.jsonl`` (no deliverables,
        plan, scripts, or sub-dirs), the directory and its manifest record are
        deleted. This keeps ``sessions/<id>/workspaces`` and ``status.json``
        from accumulating one entry per trivial turn over a long-running
        conversation.
        """
        reapable = self._reapable_workspace
        self._reapable_workspace = None
        if not reapable:
            return
        workspace_root = reapable.get("workspace_root")
        task_id = reapable.get("task_id")
        if not workspace_root:
            return
        # Never reap the workspace the agent actually ended up bound to having
        # done work in if it was rebound/reused mid-turn.
        try:
            if not task_workspace_is_unused(workspace_root):
                return
        except OSError:
            return
        try:
            file_base = getattr(get_settings(), "file_base_path", None)
        except Exception:
            file_base = None
        if not file_base:
            return
        try:
            drop_task_workspace(
                file_base,
                self._session_id,
                workspace_root,
                task_id=task_id,
            )
        except Exception as e:
            logger.debug(f"failed to reap unused task workspace: {e}")
            return
        # The reaped path is still recorded as the live ``active_workspace``.
        # Clear it (only when it still points at the deleted dir) so the next
        # turn re-hydrates from the session manifest and can continue the most
        # recent *real* task workspace instead of a now-deleted placeholder.
        try:
            current = self.context.get_environment_state("active_workspace")
            if isinstance(current, str) and os.path.abspath(
                os.path.expanduser(current)
            ) == os.path.abspath(os.path.expanduser(str(workspace_root))):
                self.context.set_environment_state("active_workspace", None)
        except Exception as e:
            logger.debug(f"failed to clear reaped active_workspace: {e}")

    def _sync_skill_executor_workspace(self, path: Optional[str]) -> None:
        if self.skill_executor is None:
            return
        try:
            self.skill_executor.bind_workspace_scope(path)
        except Exception as e:
            logger.debug(f"workspace: failed to sync skill executor workspace: {e}")

    def _reset_skill_live_state_for_new_task(self) -> None:
        """Drop carried-over active-skill / session-scoped skill state at a new
        top-level task boundary.

        A prior task's orchestrator skill staying active would otherwise run its
        workflow against an unrelated new request (and write scaffold/plan files
        that prevent the fresh workspace from being reaped). The executor keeps
        workspace-scoped stage records, so a genuine continuation that reuses an
        existing workspace can still resume its stages.
        """
        executor = self.skill_executor
        if executor is None:
            return
        reset = getattr(executor, "reset_live_state", None)
        if not callable(reset):
            return
        try:
            reset()
        except Exception as e:
            logger.debug(f"skill live-state reset for new task failed: {e}")

    # -- Main execution methods -----------------------------------------

    async def run(
        self,
        task: "Union[str, Dict[str, Any], MultimodalInput]",
        context: "Optional[Context]" = None,
        *,
        images: Any = None,
        session_id: Optional[str] = None,
        publish_current_session: bool = False,
        on_tool_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
    ) -> str:
        """Run agent on a task and return the final response text.

        ``run`` is a compatibility/convenience wrapper over the canonical
        event stream. The agent state machine lives in ``run_events`` /
        ``run_stream`` so streaming and non-streaming callers cannot drift.

        Args:
            task: User task description. Either a plain string, or a structured
                multimodal input (a ``MultimodalInput`` or a ``dict`` with
                ``text``/``images`` keys) for native image input.
            context: Optional external Context. When provided the agent uses
                this context instead of its default ``self.context``. This
                enables multi-session support (one Context per channel chat).
            images: Optional image attachments (paths / URLs / ``ImageInput``)
                merged with any images carried by ``task``.
            model: Model for this run only (main loop, sub-agents and every
                other model call the run makes). ``None`` keeps the default.
            reasoning_effort: Reasoning effort for this run only
                (``disabled|low|medium|high|xhigh|adaptive``). ``None`` keeps
                the configured ``agent_reasoning_effort``.

        Returns:
            Final result text.

        Raises:
            AgentError: If execution emits an error or ends without a final
                result.
        """
        final_result: Optional[str] = None
        aborted_result: Optional[str] = None

        async for event in self._invoke_run_events(
            task,
            context,
            images=images,
            session_id=session_id,
            publish_current_session=publish_current_session,
            on_tool_event=on_tool_event,
            model=model,
            reasoning_effort=reasoning_effort,
        ):
            event_type = event.get("type")
            if event_type == "final_result":
                final_result = str(event.get("content") or "")
            elif event_type == "aborted":
                aborted_result = str(event.get("message") or "Task aborted.")
            elif event_type == "error":
                raise AgentError(str(event.get("message") or "Agent execution failed"))

        if final_result is not None:
            return final_result
        if aborted_result is not None:
            return aborted_result
        raise AgentError("Agent execution ended without a final result")

    async def run_stream(
        self,
        task: "Union[str, Dict[str, Any], MultimodalInput]",
        context: "Optional[Context]" = None,
        *,
        images: Any = None,
        session_id: Optional[str] = None,
        publish_current_session: bool = False,
        on_tool_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        context_window: Optional[int] = None,
        compact_at: Optional[int] = None,
        turn_id: Optional[str] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Run agent on a task with streaming output.

        Args:
            task: User task description (string or structured multimodal input).
            context: Optional external Context for multi-session support.
            images: Optional image attachments merged with ``task``.
            model: Model for this run only; ``None`` keeps the default.
            reasoning_effort: Reasoning effort for this run only; ``None``
                keeps the configured default.
            context_window: Size of the context window for this run, used only
                when the size of its model is not known.
            compact_at: Tokens at which this run summarizes older messages;
                ``None`` keeps the configured limits.
            turn_id: Names this message for :meth:`rewind` later.

        Yields:
            Events during execution:
            - {"type": "start", "task": str}
            - {"type": "step_start", "step": int, "max_steps": int}
            - {"type": "thinking", "content": str, "has_tool_calls": bool}
            - {"type": "tool_start", "tool_name": str, "tool_input": dict}
            - {"type": "tool_result", "tool_name": str, "output": str, "success": bool}
            - {"type": "tool_error", "tool_name": str, "output": str, "success": False}
            - {"type": "forcing_continuation", "reason": str, "next_action": str}
            - {"type": "plan_update", "plan": dict}
            - {"type": "step_complete", "step": int, "tool_calls_this_step": int, "total_tool_calls": int}
            - {"type": "aborted", "message": str, "step": int, "tool_calls": int}
            - {"type": "stopping", "reason": str, "steps": int, "tool_calls": int, "elapsed_time": float}
            - {"type": "final_result", "content": str, "steps": int, "tool_calls": int}
            - {"type": "error", "message": str}
        """
        async for event in self._invoke_run_events(
            task,
            context,
            images=images,
            session_id=session_id,
            publish_current_session=publish_current_session,
            on_tool_event=on_tool_event,
            model=model,
            reasoning_effort=reasoning_effort,
            context_window=context_window,
            compact_at=compact_at,
            turn_id=turn_id,
        ):
            yield event

    async def _invoke_run_events(
        self,
        task: "Union[str, Dict[str, Any], MultimodalInput]",
        context: "Optional[Context]" = None,
        *,
        images: Any = None,
        session_id: Optional[str] = None,
        publish_current_session: bool = False,
        on_tool_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        context_window: Optional[int] = None,
        compact_at: Optional[int] = None,
        turn_id: Optional[str] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        selection = ModelSelection(
            model=model or None,
            reasoning_effort=reasoning_effort or None,
            context_window=context_window or None,
            compact_at=compact_at or None,
        )
        # One run at a time: say so to whoever is kept waiting.
        waits = self._run_lock.locked() and self._run_lock_owner is not asyncio.current_task()
        if waits:
            yield {"type": "status", "message": "Waiting for another conversation to finish…"}
        async with self._run_scope() as started:
            if started is False:
                yield self._stopped_before_start_event()
                return
            if waits:
                yield {"type": "status", "message": "Starting task execution"}
            if session_id:
                self.set_session_id(
                    session_id,
                    publish_current=publish_current_session,
                    updated_by="agent-run",
                )
            self._turn_id = turn_id
            self._materialize_session_for_task()
            previous_emitter = self._exec_ctx.on_tool_event
            if on_tool_event is not None:
                self._exec_ctx.on_tool_event = on_tool_event
            try:
                events = self.run_events(task, context, images=images).__aiter__()
                while True:
                    # The selection is task-local state: bound while the run
                    # executes and released while the caller holds an event,
                    # so it never outlives the run or leaks to the consumer.
                    with bind_model_selection(selection):
                        try:
                            event = await events.__anext__()
                        except StopAsyncIteration:
                            break
                    yield event
            finally:
                if on_tool_event is not None:
                    self._exec_ctx.on_tool_event = previous_emitter

    async def run_events(
        self,
        task: "Union[str, Dict[str, Any], MultimodalInput]",
        context: "Optional[Context]" = None,
        *,
        images: Any = None,
        session_id: Optional[str] = None,
        publish_current_session: bool = False,
        on_tool_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Run agent and yield the canonical event stream.

        This is the migration seam for collapsing ``run`` and ``run_stream``
        onto one event-native reason/action/observe loop. Every yielded event
        is also fanned out to any registered ``EventObserver`` (spine hook for
        tracing / eval / replay) before being handed to the caller.

        ``task`` may be a plain string or a structured multimodal input; image
        attachments (from ``task`` and/or the ``images`` argument) are
        normalized here and threaded into the user turn.
        """
        text, image_inputs = normalize_input(task, images)
        already_scoped = self._run_lock_owner is asyncio.current_task()
        async with self._run_scope() as started:
            if started is False:
                # Not a run of this agent, so observers are not told either.
                yield self._stopped_before_start_event()
                return
            previous_emitter = None
            if not already_scoped:
                if session_id:
                    self.set_session_id(
                        session_id,
                        publish_current=publish_current_session,
                        updated_by="agent-run",
                    )
                self._materialize_session_for_task()
                previous_emitter = self._exec_ctx.on_tool_event
                if on_tool_event is not None:
                    self._exec_ctx.on_tool_event = on_tool_event
            views = getattr(self, "_research_views", None)
            if views is not None:
                views.begin_turn()
            try:
                async for event in self._agent_loop.run_events(
                    text, context, images=image_inputs
                ):
                    if views is not None:
                        notice = views.update(self, event)
                        if notice:
                            self._notify_event_observers(notice)
                            yield notice
                    self._notify_event_observers(event)
                    yield event
            finally:
                self.save_context_snapshot()
                if not already_scoped and on_tool_event is not None:
                    self._exec_ctx.on_tool_event = previous_emitter

    @asynccontextmanager
    async def _run_scope(self):
        """Serialize runs while allowing one task to delegate through overrides.

        Yields ``False``, holding nothing, when a Stop aimed at this task's
        run (``abort(run_task=...)``) found it queued behind another run. The
        agent is busy with that run, so the caller reports this one as aborted
        without touching the agent.
        """
        task = asyncio.current_task()
        if task is not None and self._run_lock_owner is task:
            yield True
            return

        if not await self._acquire_run_lock(task):
            yield False
            return
        self._run_lock_owner = task
        # A Stop belongs to the run that was active when it was pressed, so
        # clear any stale request here: at the very start of a run, before
        # this run awaits anything. The reset used to sit at the end of setup,
        # which silently wiped a Stop pressed while the workspace was being
        # resolved or the first-step planner was running. Resetting up front
        # keeps such a Stop pending for the loop to honour, while a Stop aimed
        # at the previous run (e.g. the server pre-empting it for a new
        # message) still cannot leak into this one.
        self.reset_abort()
        # The one Stop that must survive the reset is the one kept for this
        # very run before it began (``abort(run_task=...)``, e.g. sent right
        # behind the message). Setup finds it at its first checkpoint and the
        # run ends as aborted.
        if task in self._stopped_before_start:
            self._stopped_before_start.discard(task)
            self._signal_abort()
        try:
            yield True
        finally:
            self._run_lock_owner = None
            self._run_lock.release()

    async def _acquire_run_lock(self, task: Optional[asyncio.Task]) -> bool:
        """Take the run lock for ``task``; ``False`` if a Stop for it came first.

        A run queued behind another one can only be stopped while it waits
        here, so the wait is raced against the Stop kept for its task. A wait
        that is given up (Stop, or the task being cancelled) never keeps the
        lock, and never disturbs the run that holds it.
        """
        lock = self._run_lock
        waiters = self._run_lock_waiters
        if task is None or not (lock.locked() or waiters):
            # Free, so this does not suspend (or there is no task to stop).
            await lock.acquire()
            return True
        if task in self._stopped_before_start:
            # Stopped before it even began to wait.
            self._stopped_before_start.discard(task)
            return False

        stop: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        acquiring = asyncio.ensure_future(lock.acquire())
        waiters[task] = stop
        acquired = False
        try:
            await asyncio.wait({acquiring, stop}, return_when=asyncio.FIRST_COMPLETED)
            if acquiring.done():
                # Also when the Stop arrived in the same moment: the lock is
                # ours, so the run starts and ends at its first checkpoint.
                acquired = acquiring.result()
        finally:
            waiters.pop(task, None)
            if not acquired:
                self._give_up_run_lock(acquiring)
        if not acquired:
            self._stopped_before_start.discard(task)
        return acquired

    def _give_up_run_lock(self, acquiring: "asyncio.Future[bool]") -> None:
        """Abandon a wait for the run lock without leaving the lock held."""

        def release_if_acquired(done: "asyncio.Future[bool]") -> None:
            # The lock was handed over just before the wait was given up.
            if not done.cancelled() and done.exception() is None:
                self._run_lock.release()

        acquiring.cancel()
        acquiring.add_done_callback(release_if_acquired)

    @staticmethod
    def _stopped_before_start_event() -> Dict[str, Any]:
        """The terminal event of a run that was stopped while still queued."""
        return {
            "type": "aborted",
            "message": user_abort_decision().message,
            "step": 0,
            "tool_calls": 0,
            "success": False,
            "reason": "aborted",
        }

    def register_event_observer(
        self, observer: "Callable[[Dict[str, Any]], None] | Any"
    ) -> None:
        """Register a spine ``EventObserver`` to receive every run event.

        Accepts either a plain callable ``(event_dict) -> None`` or an object
        with an ``on_event(event_dict)`` method (the
        ``copanion.contracts.EventObserver`` protocol). Observers are read-only:
        they cannot alter or stop the stream, and exceptions they raise are
        swallowed so a buggy observer can never break a task.
        """
        if observer is None:
            return
        if not callable(observer):
            on_event = getattr(observer, "on_event", None)
            if not callable(on_event):
                logger.warning(
                    "register_event_observer: ignoring object without "
                    "__call__ or on_event()"
                )
                return
            observer = on_event
        self._event_observers.append(observer)

    def _notify_event_observers(self, event: Dict[str, Any]) -> None:
        """Fan an event out to all observers; never let one break the run."""
        if not self._event_observers:
            return
        for observer in self._event_observers:
            try:
                # Observers are read-only (tracing / eval / replay). Hand each
                # a shallow copy so a buggy observer that mutates top-level keys
                # cannot alter the event the channel/user subsequently sees.
                observer(dict(event))
            except Exception:
                logger.debug("event observer raised; ignoring", exc_info=True)

    def clear_context(self) -> None:
        """Clear agent context."""
        self.context.clear_history()
        logger.debug("Agent context cleared")

    def get_context(self) -> Dict[str, Any]:
        """Get current context.

        Returns:
            Context dictionary
        """
        return self.context.to_dict()
