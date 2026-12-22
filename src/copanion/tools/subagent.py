"""``spawn_subagent`` tool — exposes subagent spawning to the main LLM.

The main agent registers ``AgentTool(self)`` when enabled. The LLM then
decides when to delegate scoped work to a sub-agent:

    spawn_subagent(
        read_only=True,
        prompt="Search the repo for all files matching X and summarise.",
        description="Find files matching X",
    )

The LLM controls the sub-agent's behaviour via:
- ``read_only`` — restricts the tool set to safe, read-only tools.
- ``system_prompt`` — optional custom instructions appended to the base
  system prompt (e.g. "You are a code reviewer. Be direct and specific.").
- ``prompt`` — self-contained task instructions.

The subagent runs to completion and returns a single summary string. Its
tool calls and intermediate turns do NOT appear in the parent's
conversation history, which keeps the parent's context tight.

Depth limit (``agent_max_subagent_depth``) prevents runaway recursion.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict

from loguru import logger

from copanion.contracts.events import workflow_shape_signature
from copanion.core.agent_types import build_subagent_config
from copanion.core.exceptions import ToolExecutionError
from copanion.tools.base import (
    BaseTool,
    create_json_schema,
    create_string_property,
)
from copanion.utils.config import get_settings

if TYPE_CHECKING:
    from copanion.core.agent import Agent
    from copanion.core.execution_context import ExecutionContext


@dataclass
class SubagentRun:
    """One subagent of this process, as the Background tasks pane shows it."""

    child_id: str
    session_id: str
    label: str
    prompt: str
    started_at: float
    task: "asyncio.Task[Any]"
    status: str = "running"  # running | completed | failed | stopped
    activity: str = ""
    done: int | None = None
    total: int | None = None
    ended_at: float | None = None
    result: str = ""
    stopped_by_user: bool = False


# The running ones and the last few that ended, oldest first.
_SUBAGENT_RUNS: "OrderedDict[str, SubagentRun]" = OrderedDict()
_ENDED_RUNS_KEPT = 50
_RESULT_CHARS_KEPT = 20_000


def subagent_runs() -> list[SubagentRun]:
    return list(_SUBAGENT_RUNS.values())


def find_subagent_run(child_id: str) -> SubagentRun | None:
    return _SUBAGENT_RUNS.get(child_id)


def stop_subagent_run(child_id: str) -> bool:
    """Stop one subagent and leave its parent running. Safe from any thread."""
    run = _SUBAGENT_RUNS.get(child_id)
    if run is None or run.status != "running" or run.task.done():
        return False
    run.stopped_by_user = True
    run.task.get_loop().call_soon_threadsafe(run.task.cancel)
    return True


def _note_subagent_ended(run: SubagentRun, status: str, result: str = "") -> None:
    run.status = status
    run.ended_at = time.time()
    run.activity = ""
    run.result = result[:_RESULT_CHARS_KEPT]
    ended = [key for key, value in _SUBAGENT_RUNS.items() if value.status != "running"]
    for key in ended[:-_ENDED_RUNS_KEPT]:
        _SUBAGENT_RUNS.pop(key, None)


def _compact_progress_text(value: Any, *, limit: int = 120) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit]


_WORKFLOW_STATUSES = frozenset({
    "done", "doing", "todo", "skipped", "skip", "blocked", "cancelled",
})


def _canonical_workflow_statuses(steps: Any) -> list[str]:
    if not isinstance(steps, list) or not all(
        isinstance(step, dict) for step in steps
    ):
        return []
    statuses = []
    for step in steps:
        status = str(step.get("status") or "todo").strip().lower()
        statuses.append(status if status in _WORKFLOW_STATUSES else "todo")
    return statuses


def _subagent_progress_bridge(
    parent_ctx: "ExecutionContext",
    child: Any,
    *,
    description: str,
    child_id: str | None = None,
) -> tuple[
    Callable[..., None],
    Callable[[Dict[str, Any]], None],
    Dict[str, str],
]:
    """Build compact child-event forwarding without exposing child content."""
    emitter = getattr(parent_ctx, "on_tool_event", None)
    child_id = child_id or f"subagent-{uuid.uuid4().hex}"
    label = _compact_progress_text(description or child_id, limit=80)
    current_phase = "starting"
    last_signature: tuple[Any, ...] | None = None
    terminal_state = {"status": ""}
    progress_state: Dict[str, Any] = {}

    def publish(
        *,
        status: str = "running",
        phase: str | None = None,
        activity: str = "",
        completed: int | None = None,
        total: int | None = None,
        workflow_shape: str | None = None,
        workflow_statuses: list[str] | None = None,
        clear_workflow: bool = False,
    ) -> None:
        nonlocal current_phase, last_signature
        if not callable(emitter):
            return
        if phase:
            current_phase = _compact_progress_text(phase)
        if status in {"completed", "failed", "stopped"}:
            terminal_state["status"] = status
        payload: Dict[str, Any] = {
            "type": "subagent_progress",
            "child_id": child_id,
            "label": label,
            "phase": current_phase,
            "activity": _compact_progress_text(activity),
            "status": status,
            "depth": int(getattr(child._exec_ctx, "subagent_depth", 1) or 1),
            "workflow_capable": getattr(child, "skill_executor", None) is not None,
        }
        if clear_workflow:
            progress_state.pop("completed", None)
            progress_state.pop("total", None)
            progress_state.pop("workflow_shape", None)
            progress_state.pop("workflow_statuses", None)
        if completed is not None:
            progress_state["completed"] = max(0, int(completed))
        if total is not None:
            progress_state["total"] = max(0, int(total))
        if workflow_shape is not None:
            if workflow_shape:
                progress_state["workflow_shape"] = workflow_shape
            else:
                progress_state.pop("workflow_shape", None)
        if workflow_statuses is not None:
            progress_state["workflow_statuses"] = list(workflow_statuses)
        payload.update(progress_state)
        signature = tuple(sorted(payload.items()))
        if signature == last_signature:
            return
        last_signature = signature
        run = _SUBAGENT_RUNS.get(child_id)
        if run is not None and status == "running":
            run.activity = payload["activity"] or current_phase
            run.done = progress_state.get("completed")
            run.total = progress_state.get("total")
        try:
            emitter(payload)
        except Exception:
            logger.debug("subagent progress emitter raised; ignoring", exc_info=True)

    def observe(event: Any) -> None:
        if not isinstance(event, dict):
            return
        event_type = str(event.get("type") or "")
        workflow_status: Any = event if event_type == "workflow_status" else None
        workflow_lookup_succeeded = event_type == "workflow_status"
        if workflow_status is None and event_type in {"tool_result", "tool_error"}:
            skill_executor = getattr(child, "skill_executor", None)
            get_workflow_status = getattr(
                skill_executor, "get_active_workflow_status", None
            )
            if callable(get_workflow_status):
                try:
                    workflow_status = get_workflow_status() or None
                    workflow_lookup_succeeded = True
                except Exception:
                    logger.debug(
                        "subagent workflow progress lookup failed; ignoring",
                        exc_info=True,
                    )
        if isinstance(workflow_status, dict):
            steps = workflow_status.get("steps", [])
            if not isinstance(steps, list) or not all(
                isinstance(step, dict) for step in steps
            ):
                return
            if not steps:
                publish(phase="working", clear_workflow=True)
                return
            workflow_statuses = _canonical_workflow_statuses(steps)
            workflow_shape = workflow_shape_signature(workflow_status)
            if not workflow_shape or len(workflow_statuses) != len(steps):
                return
            completed = sum(
                status in {"done", "skipped", "skip"}
                for status in workflow_statuses
            )
            active_index = next(
                (
                    index for index, status in enumerate(workflow_statuses, start=1)
                    if status == "doing"
                ),
                None,
            )
            phase = (
                f"workflow step {active_index}/{len(steps)}"
                if active_index is not None and steps
                else f"workflow progress {completed}/{len(steps)}"
            )
            publish(
                phase=phase,
                completed=completed,
                total=len(workflow_statuses),
                workflow_shape=workflow_shape,
                workflow_statuses=workflow_statuses,
            )
        elif workflow_lookup_succeeded:
            publish(phase="working", clear_workflow=True)
        elif event_type in {"tool_result", "tool_error"}:
            publish(activity="")
        if event_type == "tool_start":
            tool_name = _compact_progress_text(event.get("tool_name"), limit=60)
            publish(activity=f"running {tool_name}" if tool_name else "working")
        elif event_type == "final_result":
            publish(status="completed", activity="completed")
        elif event_type == "aborted":
            publish(status="stopped", activity="stopped")
        elif event_type == "error":
            publish(status="failed", activity="failed")

    return publish, observe, terminal_state


class AgentTool(BaseTool):
    """LLM-facing tool that spawns a subagent."""

    # Depth limit default — overridden by ``settings.agent_max_subagent_depth``.
    # Kept in sync with the config default (2). Higher values risk runaway
    # recursion: stage-04 of auto-research was observed to spawn depth-3
    # sub-sub-sub-agents that hit their own max_steps before returning.
    DEFAULT_MAX_DEPTH = 2

    # metadata: subagents spawn independent runtimes, so concurrent
    # spawns don't race. Each gets its own session_id / result_store and
    # forked file_state.
    is_concurrency_safe = True

    def __init__(self, parent_agent: "Agent"):
        self._parent = parent_agent

    @property
    def name(self) -> str:
        return "spawn_subagent"

    @property
    def description(self) -> str:
        return (
            "Spawn a sub-agent to handle a scoped sub-task without "
            "polluting your own context. The sub-agent gets a fresh "
            "conversation and cannot see your history. Use for deep "
            "exploration, research, planning, code review, or any work "
            "where a clean slate is easier than reasoning within the "
            "current turn. "
            "For comparison tasks with several independent entities, prefer "
            "one focused read-only sub-agent per entity, then synthesize the "
            "returned reports yourself. If multiple sub-agents return "
            "report_path values, call integrate_subagent_reports before "
            "writing a substantial final artifact. "
            "Set read_only=true to restrict the sub-agent to read-only "
            "tools (search, read files, browse). "
            "Set inherit_skills=true to let the sub-agent activate and "
            "use workflow skills (e.g. citation-check). "
            "Optionally pass a system_prompt to frame the sub-agent's "
            "role (e.g. 'You are a code reviewer'). "
            "Supply self-contained instructions in `prompt` — the "
            "sub-agent cannot see your conversation. Returns the "
            "sub-agent's final summary as a single string."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "read_only": {
                    "type": "boolean",
                    "description": (
                        "If true, the sub-agent only gets read-only tools "
                        "(web search, read files, browse pages, screenshots). "
                        "Use for research, exploration, planning, and review "
                        "tasks that should not modify state. "
                        "If false (default), it inherits the full tool set."
                    ),
                    "default": False,
                },
                "inherit_skills": {
                    "type": "boolean",
                    "description": (
                        "If true, the sub-agent inherits the parent's skill "
                        "registry and can activate/use workflow skills "
                        "(e.g. citation-check, deep-research). Each sub-agent "
                        "gets its own independent skill executor. "
                        "If false (default), no skills are available."
                    ),
                    "default": False,
                },
                "system_prompt": create_string_property(
                    description=(
                        "Optional custom instructions appended to the "
                        "sub-agent's system prompt. Use to frame its role "
                        "and constraints (e.g. 'You are a planning agent. "
                        "Produce a numbered plan. Do not execute it.'). "
                        "If omitted, a sensible default is used."
                    ),
                ),
                "description": create_string_property(
                    description="3-5 word summary of the sub-task (logging only).",
                ),
                "prompt": create_string_property(
                    description=(
                        "Self-contained instructions for the sub-agent. Include "
                        "everything it needs — it does not see the parent's "
                        "conversation."
                    ),
                ),
                "output_schema": create_string_property(
                    description=(
                        "Preferred compact return shape: inspection_report, "
                        "findings, json, or freeform. Defaults to inspection_report."
                    ),
                    enum=["inspection_report", "findings", "json", "freeform"],
                    default="inspection_report",
                ),
                "max_return_chars": {
                    "type": "integer",
                    "description": (
                        "Maximum characters returned to the parent context. "
                        "Default 3000."
                    ),
                    "minimum": 500,
                    "maximum": 20000,
                    "default": 3000,
                },
                "max_cost_fraction": {
                    "type": "number",
                    "description": (
                        "Optional fraction (0 < value <= 1) of the parent's "
                        "remaining USD task budget reserved for this subagent. "
                        "All spend still accrues to the shared parent meter. "
                        "Use for bounded parallel fan-out that must preserve a "
                        "parent synthesis reserve."
                    ),
                    "exclusiveMinimum": 0,
                    "maximum": 1,
                },
                "workspace_root": create_string_property(
                    description=(
                        "Optional existing isolated workspace for this child. "
                        "It must be a real directory below the current parent "
                        "workspace's subagents/ directory with no symlinked "
                        "path components. Use when a workflow initializes child "
                        "artifacts before spawning the worker."
                    ),
                ),
            },
            required=["prompt"],
        )

    async def execute(self, **kwargs: Any) -> str:
        """Spawn and await a subagent.

        Args:
            read_only: If True, restrict to read-only tools.
            system_prompt: Optional custom system-prompt addendum.
            prompt: Self-contained task for the sub-agent.
            description: Optional short label for logs.

        Returns:
            The sub-agent's final message.

        Raises:
            ToolExecutionError: Depth-limit exceeded or subagent
                runtime failure.
        """
        prompt = kwargs.get("prompt") or ""
        read_only = bool(kwargs.get("read_only", False))
        inherit_skills = bool(kwargs.get("inherit_skills", False))
        system_prompt = kwargs.get("system_prompt") or ""
        description = kwargs.get("description") or ""
        output_schema = kwargs.get("output_schema") or "inspection_report"
        max_return_chars = int(kwargs.get("max_return_chars") or 3000)
        max_cost_fraction_raw = kwargs.get("max_cost_fraction")
        max_cost_fraction = (
            float(max_cost_fraction_raw)
            if max_cost_fraction_raw is not None
            else None
        )
        workspace_root = kwargs.get("workspace_root") or ""

        if not prompt:
            raise ToolExecutionError("spawn_subagent requires 'prompt'")

        config = build_subagent_config(
            read_only=read_only,
            inherit_skills=inherit_skills,
            system_prompt=system_prompt,
            description=description,
            max_cost_fraction=max_cost_fraction,
            workspace_root=workspace_root,
        )

        settings = get_settings()
        max_depth = int(
            getattr(settings, "agent_max_subagent_depth", self.DEFAULT_MAX_DEPTH)
        )
        parent_ctx = self._parent._exec_ctx
        if parent_ctx.subagent_depth >= max_depth:
            raise ToolExecutionError(
                f"Maximum subagent depth ({max_depth}) reached — refusing to "
                f"spawn. Reconsider the approach or break the task differently."
            )

        # Build the framing prompt. The sub-agent starts from scratch, so
        # the framing tells it both *that* it's a sub-agent and *what* its
        # scope is. The parent is responsible for making `prompt` self
        # contained.
        parent_session = parent_ctx.session_id
        mode_label = "read-only" if read_only else "full-access"
        framed_prompt = (
            f"<parent_task_context>\n"
            f"Spawned by agent session={parent_session} for: "
            f"{description or 'sub-task'} (mode: {mode_label})\n"
            f"</parent_task_context>\n\n"
            f"<your_task>\n{prompt}\n</your_task>\n\n"
            f"Respond with compact structured output for the parent agent. "
            f"Preferred schema: {output_schema}. Keep the final answer focused "
            f"on findings, paths, confidence, and next recommendation."
        )

        run_factory = getattr(self._parent, "_run_factory", None)
        if run_factory is not None and hasattr(run_factory, "create_child_runtime"):
            child = await run_factory.create_child_runtime(
                kind="subagent",
                config=config,
                parent_exec_ctx=parent_ctx,
            )
        else:
            child = self._parent.clone_for_subagent(config, parent_ctx)
        if config.workspace_root:
            parent_root = Path(str(parent_ctx.workspace_root or "")).resolve()
            allowed_root = parent_root / "subagents"
            requested = Path(config.workspace_root).expanduser()
            if not requested.is_absolute():
                requested = parent_root / requested
            lexical = Path(os.path.abspath(requested))
            current = parent_root
            try:
                relative = lexical.relative_to(parent_root)
            except ValueError as exc:
                raise ToolExecutionError(
                    "workspace_root must be inside the current parent workspace"
                ) from exc
            for part in relative.parts:
                current = current / part
                if current.is_symlink():
                    raise ToolExecutionError(
                        f"workspace_root contains a symlink: {current}"
                    )
            resolved = lexical.resolve(strict=True)
            if allowed_root not in resolved.parents or not resolved.is_dir():
                raise ToolExecutionError(
                    "workspace_root must be an existing directory below "
                    f"{allowed_root}"
                )
            child._exec_ctx.cwd = str(resolved)
            child._exec_ctx.workspace_root = str(resolved)
            child.context.set_environment_state("active_workspace", str(resolved))
        if config.max_cost_fraction is not None:
            parent_meter = getattr(parent_ctx, "budget", None)
            if parent_meter is not None and getattr(parent_meter, "enabled", False):
                from copanion.core.budget import BudgetSlice

                child._exec_ctx.budget = BudgetSlice.from_remaining_fraction(
                    parent_meter,
                    config.max_cost_fraction,
                )
        child_id = f"subagent-{uuid.uuid4().hex}"
        publish_progress, observe_progress, terminal_state = _subagent_progress_bridge(
            parent_ctx,
            child,
            description=description,
            child_id=child_id,
        )
        register_observer = getattr(child, "register_event_observer", None)
        if callable(register_observer):
            register_observer(observe_progress)
        # A task of its own, so that this subagent can be stopped alone. When
        # the parent is stopped, waiting for it here cancels it as well.
        run = SubagentRun(
            child_id=child_id,
            session_id=str(parent_session or ""),
            label=_compact_progress_text(description or prompt, limit=120),
            prompt=prompt,
            started_at=time.time(),
            task=asyncio.ensure_future(child.run(framed_prompt)),
        )
        _SUBAGENT_RUNS[child_id] = run
        publish_progress()
        try:
            result = await run.task
        except asyncio.CancelledError:
            publish_progress(status="stopped", activity="stopped")
            _note_subagent_ended(run, "stopped")
            parent_task = asyncio.current_task()
            # Task.cancelling() is there from Python 3.11 on.
            cancelling = getattr(parent_task, "cancelling", None)
            if run.stopped_by_user and not (cancelling and cancelling()):
                return (
                    "The user stopped this sub-agent before it finished, so "
                    "there is no result. Do not start it again unless the "
                    "user asks; carry on without it, or say what is missing."
                )
            raise
        except Exception as e:
            publish_progress(status="failed", activity="failed")
            _note_subagent_ended(run, "failed", str(e))
            logger.bind(
                subsystem="subagent",
                read_only=read_only,
                event="error",
            ).exception("subagent run failed")
            raise ToolExecutionError(f"subagent error: {e}")
        if not terminal_state.get("status"):
            publish_progress(status="completed", activity="completed")
        _note_subagent_ended(run, terminal_state["status"] or "completed", str(result or ""))

        try:
            child_telemetry = child._exec_ctx.metadata.get("run_telemetry") or {}
            child_total = int(
                child_telemetry.get("parent_model_requested_tool_calls") or 0
            ) + int(child_telemetry.get("subagent_tool_calls") or 0)
            parent_ctx.metadata["subagent_tool_calls"] = int(
                parent_ctx.metadata.get("subagent_tool_calls") or 0
            ) + child_total
        except (AttributeError, TypeError, ValueError):
            logger.debug("subagent telemetry aggregation failed", exc_info=True)

        report_path = _write_subagent_report(
            result=result,
            description=description,
            mode_label=mode_label,
            parent_workspace_root=parent_ctx.workspace_root,
            child_workspace_root=child._exec_ctx.workspace_root,
            full_log_path=getattr(child, "_last_log_path", None),
        )
        synthesis_hint = _record_subagent_report_path(parent_ctx, report_path)
        compact = _compact_subagent_result(
            result=result,
            description=description,
            mode_label=mode_label,
            output_schema=output_schema,
            max_return_chars=max_return_chars,
            full_log_path=getattr(child, "_last_log_path", None),
            report_path=report_path,
            child_workspace_root=child._exec_ctx.workspace_root,
            synthesis_hint=synthesis_hint,
        )
        logger.bind(
            subsystem="subagent",
            read_only=read_only,
            event="complete",
        ).info(
            f"subagent returned ({len(result)} chars) "
            f"session={child._session_id} depth={child._exec_ctx.subagent_depth}"
        )
        return compact


class ArtifactAnalysisTool(BaseTool):
    """Goal-scoped artifact reader backed by the existing subagent runtime."""

    is_concurrency_safe = True

    def __init__(self, parent_agent: "Agent"):
        self._parent = parent_agent

    @property
    def name(self) -> str:
        return "analyze_artifact"

    @property
    def description(self) -> str:
        return (
            "Analyze a large saved artifact or persisted tool-result file in "
            "an isolated read-only subagent, then return only the information "
            "needed for a specific goal. Use when a compact tool-result preview "
            "is insufficient and reading the full artifact in the main context "
            "would add too much prompt churn. Provide the artifact path and a "
            "focused extraction/analysis goal."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "path": create_string_property(
                    description=(
                        "Path to the artifact or persisted tool-result file. "
                        "Use the exact path shown in the compact tool result."
                    ),
                ),
                "goal": create_string_property(
                    description=(
                        "Focused extraction or analysis goal. State what "
                        "information the parent needs and what to ignore."
                    ),
                ),
                "context": create_string_property(
                    description=(
                        "Optional compact parent-task context, constraints, "
                        "or known facts needed to interpret the artifact."
                    ),
                ),
                "output_schema": create_string_property(
                    description=(
                        "Preferred compact return shape: findings, json, "
                        "inspection_report, or freeform. Defaults to findings."
                    ),
                    enum=["findings", "json", "inspection_report", "freeform"],
                    default="findings",
                ),
                "max_return_chars": {
                    "type": "integer",
                    "description": (
                        "Maximum characters returned to the parent context. "
                        "Default 4000."
                    ),
                    "minimum": 500,
                    "maximum": 20000,
                    "default": 4000,
                },
            },
            required=["path", "goal"],
        )

    async def execute(self, **kwargs: Any) -> str:
        path = (kwargs.get("path") or "").strip()
        goal = (kwargs.get("goal") or "").strip()
        context = (kwargs.get("context") or "").strip()
        output_schema = (kwargs.get("output_schema") or "findings").strip()
        if output_schema not in {"findings", "json", "inspection_report", "freeform"}:
            output_schema = "findings"
        try:
            max_return_chars = int(kwargs.get("max_return_chars") or 4000)
        except (TypeError, ValueError):
            max_return_chars = 4000
        max_return_chars = max(500, min(max_return_chars, 20000))

        if not path:
            raise ToolExecutionError("analyze_artifact requires 'path'")
        if not goal:
            raise ToolExecutionError("analyze_artifact requires 'goal'")
        if "read_file" not in self._parent.tools:
            raise ToolExecutionError(
                "analyze_artifact requires the read_file tool to inspect artifacts"
            )

        prompt_parts = [
            "You are analyzing a saved artifact for the parent agent.",
            "",
            f"Artifact path: {path}",
            "",
            "Goal:",
            goal,
            "",
        ]
        if context:
            prompt_parts.extend(["Relevant parent context:", context, ""])
        prompt_parts.extend(
            [
                "Instructions:",
                "- Use read_file on the artifact path. Start with the preview if useful, then page through exact slices as needed.",
                "- Extract only information relevant to the goal; ignore unrelated bulk content.",
                "- Include paths, offsets, page numbers, headings, or short evidence snippets when they help the parent verify your findings.",
                "- Do not rewrite the full artifact. Return compact processed data for the parent agent.",
            ]
        )

        return await AgentTool(self._parent).execute(
            read_only=True,
            inherit_skills=False,
            system_prompt=(
                "You are an artifact-analysis subagent. Your job is to inspect "
                "large saved outputs and return compact, evidence-grounded "
                "findings for the parent agent."
            ),
            description="Analyze artifact",
            prompt="\n".join(prompt_parts),
            output_schema=output_schema,
            max_return_chars=max_return_chars,
        )


class SubagentReportSynthesisTool(BaseTool):
    """Read completed subagent reports and build a parent-facing synthesis."""

    is_concurrency_safe = False

    @property
    def name(self) -> str:
        return "integrate_subagent_reports"

    @property
    def description(self) -> str:
        return (
            "Read durable reports produced by prior sub-agents and synthesize "
            "them before writing a substantial final artifact. Use after "
            "multiple sub-agents complete, especially for comparisons, audits, "
            "research, planning, debugging, architecture analysis, or any task "
            "where child reports should be reduced into one coherent view. "
            "The tool is generic: it extracts key findings, cross-report "
            "themes, contrasts, evidence references, coverage gaps, and a "
            "recommended final structure. It writes a synthesis markdown file "
            "under subagent_reports/ and returns a compact summary."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "report_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional list of subagent report paths. If omitted, "
                        "the tool discovers markdown reports in the current "
                        "workspace's subagent_reports/ directory."
                    ),
                    "default": [],
                },
                "task_goal": create_string_property(
                    description=(
                        "The parent task goal or final artifact goal. Used "
                        "only to label the synthesis and estimate coverage."
                    ),
                ),
                "focus": create_string_property(
                    description=(
                        "Optional synthesis focus, such as correctness, "
                        "tradeoffs, risks, implementation evidence, or next "
                        "steps. Keep this generic."
                    ),
                ),
                "max_bytes_per_report": {
                    "type": "integer",
                    "description": (
                        "Maximum bytes to read from each report. Defaults to "
                        "120000 to preserve detail while bounding context."
                    ),
                    "minimum": 1000,
                    "maximum": 500000,
                    "default": 120000,
                },
                "output_path": create_string_property(
                    description=(
                        "Optional output markdown path. Relative paths are "
                        "resolved under the current workspace. Defaults to a "
                        "timestamped file in subagent_reports/."
                    ),
                ),
            },
        )

    async def execute(self, **kwargs: Any) -> str:
        return await self.execute_with_context(None, **kwargs)

    async def execute_with_context(
        self,
        exec_ctx: "ExecutionContext | None",
        **kwargs: Any,
    ) -> str:
        workspace_root = (
            Path(exec_ctx.workspace_root)
            if exec_ctx is not None and exec_ctx.workspace_root
            else None
        )
        if workspace_root is None:
            workspace_root = Path.cwd()
        workspace_root = workspace_root.resolve()

        max_bytes = int(kwargs.get("max_bytes_per_report") or 120000)
        max_bytes = max(1000, min(max_bytes, 500000))
        task_goal = (kwargs.get("task_goal") or "").strip()
        focus = (kwargs.get("focus") or "").strip()
        output_path_arg = (kwargs.get("output_path") or "").strip()

        report_paths = _resolve_report_paths(
            raw_paths=kwargs.get("report_paths"),
            workspace_root=workspace_root,
        )
        if not report_paths:
            raise ToolExecutionError(
                "No subagent reports found. Pass report_paths or run this "
                "from a workspace containing subagent_reports/*.md."
            )

        reports: list[dict[str, Any]] = []
        skipped: list[str] = []
        for path in report_paths:
            try:
                text = _read_text_prefix(path, max_bytes)
            except Exception as exc:
                skipped.append(f"{path}: {exc}")
                continue
            reports.append(_analyze_report(path, text, workspace_root))

        if not reports:
            raise ToolExecutionError(
                "Unable to read any subagent reports. "
                + ("Skipped: " + "; ".join(skipped[:5]) if skipped else "")
            )

        synthesis = _build_subagent_synthesis(
            reports=reports,
            task_goal=task_goal,
            focus=focus,
            skipped=skipped,
        )
        output_path = _resolve_synthesis_output_path(
            output_path_arg=output_path_arg,
            workspace_root=workspace_root,
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(synthesis["markdown"], encoding="utf-8")
        if exec_ctx is not None:
            _record_subagent_synthesis(
                exec_ctx,
                synthesis_path=str(output_path),
                reports_read=[r["path"] for r in reports],
            )

        preview = {
            "success": True,
            "synthesis_path": str(output_path),
            "reports_read": [r["path"] for r in reports],
            "key_findings_count": sum(len(r["findings"]) for r in reports),
            "evidence_items_count": len(synthesis["evidence_index"]),
            "coverage_gaps": synthesis["coverage_gaps"],
            "preview": synthesis["preview"],
        }
        if skipped:
            preview["skipped"] = skipped[:5]
        return json.dumps(preview, indent=2, sort_keys=True)


def _write_subagent_report(
    *,
    result: str,
    description: str,
    mode_label: str,
    parent_workspace_root: str | None,
    child_workspace_root: str | None,
    full_log_path: str | None,
) -> str | None:
    """Persist a subagent's full final answer under the parent workspace.

    The compact tool result is intentionally small, but synthesis-heavy parent
    tasks often need the full worker report later. Saving this file is a
    generic delegation primitive: it applies to research, code review,
    planning, debugging, and presentation tasks alike.
    """
    if not parent_workspace_root:
        return None
    try:
        report_dir = Path(parent_workspace_root) / "subagent_reports"
        report_dir.mkdir(parents=True, exist_ok=True)
        slug = _slugify(description or "subagent")
        stamp = int(time.time() * 1000)
        path = report_dir / f"{stamp}_{slug}.md"
        path.write_text(
            "\n".join(
                [
                    "# Subagent Report",
                    "",
                    f"- Description: {description or 'sub-task'}",
                    f"- Mode: {mode_label}",
                    f"- Child workspace: {child_workspace_root or 'unknown'}",
                    f"- Full log: {full_log_path or 'unknown'}",
                    "",
                    "## Final Answer",
                    "",
                    result.strip(),
                    "",
                ]
            ),
            encoding="utf-8",
        )
        receipt = {
            "kind": "copanion_subagent_report_receipt",
            "version": 2,
            "report_path": str(path.resolve()),
            "report_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "mode": mode_label,
            "description": description or "sub-task",
            "child_workspace_root": child_workspace_root or "unknown",
            "full_log_path": full_log_path or "unknown",
            "created_at_unix_ms": stamp,
        }
        if full_log_path and Path(full_log_path).is_file():
            receipt["full_log_sha256"] = hashlib.sha256(
                Path(full_log_path).read_bytes()
            ).hexdigest()
        receipt_path = path.with_suffix(path.suffix + ".receipt.json")
        receipt_path.write_text(
            json.dumps(receipt, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return str(path)
    except Exception:
        logger.bind(subsystem="subagent", event="report_write_failed").exception(
            "failed to persist subagent report"
        )
        return None


def _record_subagent_report_path(
    exec_ctx: "ExecutionContext | None",
    report_path: str | None,
) -> str | None:
    """Store durable subagent-output paths in parent runtime metadata.

    The metadata is intentionally generic. It does not require subagents to
    write reports themselves; ``spawn_subagent`` persists their final answers
    and records those paths so the parent can decide whether a reduce pass is
    useful before substantial final synthesis.
    """
    if exec_ctx is None or not report_path:
        return None
    metadata = getattr(exec_ctx, "metadata", None)
    if not isinstance(metadata, dict):
        return None
    paths = metadata.setdefault("subagent_report_paths", [])
    if not isinstance(paths, list):
        paths = []
        metadata["subagent_report_paths"] = paths
    if report_path not in paths:
        paths.append(report_path)
    synthesized_paths_raw = metadata.get("subagent_reports_synthesized_paths")
    synthesized_paths = (
        set(str(p) for p in synthesized_paths_raw if isinstance(p, str))
        if isinstance(synthesized_paths_raw, list)
        else set()
    )
    unsynthesized_count = sum(1 for p in paths if p not in synthesized_paths)
    if unsynthesized_count < 2:
        return None
    return (
        f"{unsynthesized_count} subagent outputs have durable report_path "
        "artifacts that have not been integrated yet. If you are preparing a "
        "substantial final artifact, comparison, decision, or long-form answer, "
        "call integrate_subagent_reports with these paths before final synthesis. "
        "For tiny delegated checks with a brief direct answer, this is optional."
    )


def _record_subagent_synthesis(
    exec_ctx: "ExecutionContext",
    *,
    synthesis_path: str,
    reports_read: list[str],
) -> None:
    metadata = getattr(exec_ctx, "metadata", None)
    if not isinstance(metadata, dict):
        return
    known_paths = metadata.get("subagent_report_paths")
    synthesized_paths_raw = metadata.get("subagent_reports_synthesized_paths")
    synthesized_paths = (
        set(str(p) for p in synthesized_paths_raw if isinstance(p, str))
        if isinstance(synthesized_paths_raw, list)
        else set()
    )
    synthesized_paths.update(reports_read)
    metadata["subagent_reports_synthesized_paths"] = sorted(synthesized_paths)
    if isinstance(known_paths, list):
        metadata["subagent_reports_synthesized_count"] = sum(
            1 for p in known_paths if p in synthesized_paths
        )
    else:
        metadata["subagent_reports_synthesized_count"] = len(reports_read)
    metadata["last_subagent_synthesis_path"] = synthesis_path


def _resolve_report_paths(
    *,
    raw_paths: Any,
    workspace_root: Path,
) -> list[Path]:
    paths: list[Path] = []
    if isinstance(raw_paths, str) and raw_paths.strip():
        raw_items: list[Any] = [raw_paths]
    elif isinstance(raw_paths, list):
        raw_items = raw_paths
    else:
        raw_items = []

    for item in raw_items:
        if not isinstance(item, str) or not item.strip():
            continue
        path = Path(item.strip())
        if not path.is_absolute():
            path = workspace_root / path
        try:
            resolved = path.resolve()
        except Exception:
            continue
        if resolved.is_file():
            paths.append(resolved)

    if not paths:
        report_dir = workspace_root / "subagent_reports"
        if report_dir.is_dir():
            paths.extend(sorted(report_dir.glob("*.md")))

    seen: set[str] = set()
    unique: list[Path] = []
    for path in paths:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def _read_text_prefix(path: Path, max_bytes: int) -> str:
    data = path.read_bytes()[:max_bytes]
    return data.decode("utf-8", errors="replace")


def _resolve_synthesis_output_path(
    *,
    output_path_arg: str,
    workspace_root: Path,
) -> Path:
    if output_path_arg:
        path = Path(output_path_arg)
        if not path.is_absolute():
            path = workspace_root / path
        return path.resolve()
    stamp = int(time.time() * 1000)
    return (workspace_root / "subagent_reports" / f"synthesis_{stamp}.md").resolve()


def _analyze_report(path: Path, text: str, workspace_root: Path) -> dict[str, Any]:
    title = _first_heading(text) or path.stem
    headings = _extract_headings(text)[:20]
    findings = _extract_report_findings(text)[:12]
    evidence = _extract_report_evidence(text)[:20]
    paths = _extract_paths(text)[:30]
    parsed = _parse_jsonish(text)
    if parsed is not None:
        findings = _dedupe_strings(
            findings + [f["message"] for f in _extract_structured_findings(parsed)]
        )[:12]
        evidence = _merge_evidence_items(
            evidence,
            _extract_source_evidence(parsed),
        )[:20]
        paths = sorted(set(paths + _extract_paths(parsed)))[:30]
    contrasts = _extract_contrast_lines(text)[:8]
    return {
        "path": str(path),
        "relative_path": _relative_to(path, workspace_root),
        "title": title,
        "headings": headings,
        "findings": findings,
        "evidence": evidence,
        "paths": paths,
        "contrasts": contrasts,
        "text": text,
    }


def _first_heading(text: str) -> str | None:
    for line in text.splitlines():
        stripped = line.strip()
        match = re.match(r"^#{1,3}\s+(.+)$", stripped)
        if match:
            return match.group(1).strip()
    return None


def _extract_headings(text: str) -> list[str]:
    headings: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        match = re.match(r"^#{1,4}\s+(.+)$", stripped)
        if match:
            headings.append(match.group(1).strip())
    return _dedupe_strings(headings)


def _extract_report_findings(text: str) -> list[str]:
    findings: list[str] = []
    capture = False
    section_pattern = re.compile(
        r"\b(findings?|observations?|risks?|recommendations?|summary|"
        r"architecture|evidence|takeaways?)\b",
        flags=re.I,
    )
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if re.match(r"^#{1,4}\s+", stripped):
            capture = bool(section_pattern.search(stripped))
            continue
        if stripped.startswith(("-", "*", "•")):
            item = stripped.lstrip("-*• ").strip()
            if capture or len(findings) < 4:
                findings.append(item)
        elif re.match(
            r"^(finding|observation|risk|recommendation|issue|takeaway)\b",
            stripped,
            flags=re.I,
        ):
            findings.append(stripped)
        if len(findings) >= 20:
            break
    if findings:
        return _dedupe_strings(_clean_lines(findings))

    # Fallback to compact, content-bearing paragraphs.
    paragraphs = _paragraphs(text)
    return _dedupe_strings(_clean_lines(paragraphs[:8]))


def _extract_report_evidence(text: str) -> list[dict[str, str]]:
    evidence: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        paths = _path_candidates(line)
        if not paths:
            continue
        note = _trim_line(line, 260)
        for path in paths:
            if path in seen:
                continue
            seen.add(path)
            item = {"path": path}
            if note and note != path:
                item["note"] = note
            evidence.append(item)
            if len(evidence) >= 30:
                return evidence
    return evidence


def _extract_contrast_lines(text: str) -> list[str]:
    markers = (
        "however",
        "whereas",
        "while ",
        "unlike",
        "but ",
        "tradeoff",
        "trade-off",
        "difference",
        "contrast",
        "conflict",
        "risk",
        "limitation",
    )
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip().lstrip("-*• ").strip()
        lowered = stripped.lower()
        if len(stripped) < 30:
            continue
        if any(marker in lowered for marker in markers):
            lines.append(_trim_line(stripped, 220))
    return _dedupe_strings(lines)


def _build_subagent_synthesis(
    *,
    reports: list[dict[str, Any]],
    task_goal: str,
    focus: str,
    skipped: list[str],
) -> dict[str, Any]:
    themes = _cross_report_themes(reports)
    contrasts = _cross_report_contrasts(reports)
    evidence_index = _merge_all_evidence(reports)[:60]
    coverage_gaps = _coverage_gaps(reports, task_goal)
    final_structure = _recommended_final_structure(reports, focus)
    markdown = _format_synthesis_markdown(
        reports=reports,
        task_goal=task_goal,
        focus=focus,
        themes=themes,
        contrasts=contrasts,
        evidence_index=evidence_index,
        coverage_gaps=coverage_gaps,
        final_structure=final_structure,
        skipped=skipped,
    )
    preview_parts = []
    if themes:
        preview_parts.append("Themes: " + "; ".join(themes[:3]))
    if contrasts:
        preview_parts.append("Contrasts: " + "; ".join(contrasts[:2]))
    if coverage_gaps:
        preview_parts.append("Coverage gaps: " + "; ".join(coverage_gaps[:3]))
    preview = " ".join(preview_parts) or f"Integrated {len(reports)} reports."
    return {
        "markdown": markdown,
        "evidence_index": evidence_index,
        "coverage_gaps": coverage_gaps,
        "preview": _trim_line(preview, 900),
    }


def _format_synthesis_markdown(
    *,
    reports: list[dict[str, Any]],
    task_goal: str,
    focus: str,
    themes: list[str],
    contrasts: list[str],
    evidence_index: list[dict[str, str]],
    coverage_gaps: list[str],
    final_structure: list[str],
    skipped: list[str],
) -> str:
    lines = [
        "# Subagent Report Synthesis",
        "",
        "## Context",
        "",
        f"- Task goal: {task_goal or 'not provided'}",
        f"- Focus: {focus or 'general synthesis'}",
        f"- Reports read: {len(reports)}",
    ]
    if skipped:
        lines.append(f"- Reports skipped: {len(skipped)}")
    lines.extend(["", "## Reports Read", ""])
    for report in reports:
        lines.append(f"- `{report['relative_path']}`: {report['title']}")

    lines.extend(["", "## Key Findings By Report", ""])
    for report in reports:
        lines.append(f"### {report['title']}")
        lines.append("")
        if report["findings"]:
            for finding in report["findings"][:8]:
                lines.append(f"- {finding}")
        else:
            lines.append("- No compact findings extracted; inspect the report directly.")
        lines.append("")

    lines.extend(["## Cross-Report Themes", ""])
    if themes:
        lines.extend(f"- {theme}" for theme in themes)
    else:
        lines.append("- No recurring themes extracted across reports.")
    lines.extend(["", "## Contrasts, Tradeoffs, Or Disagreements", ""])
    if contrasts:
        lines.extend(f"- {contrast}" for contrast in contrasts)
    else:
        lines.append("- No explicit contrasts extracted; compare the per-report findings.")
    lines.extend(["", "## Evidence Index", ""])
    if evidence_index:
        lines.append("| Source | Evidence cue |")
        lines.append("| --- | --- |")
        for item in evidence_index[:40]:
            source = item.get("path", "")
            note = (item.get("note") or "").replace("|", "\\|")
            lines.append(f"| `{source}` | {note} |")
    else:
        lines.append("- No concrete paths, URLs, or source cues extracted.")

    lines.extend(["", "## Coverage Gaps", ""])
    if coverage_gaps:
        lines.extend(f"- {gap}" for gap in coverage_gaps)
    else:
        lines.append("- No obvious coverage gaps detected mechanically.")

    lines.extend(["", "## Recommended Final Structure", ""])
    lines.extend(f"{idx}. {item}" for idx, item in enumerate(final_structure, 1))
    if skipped:
        lines.extend(["", "## Skipped Reports", ""])
        lines.extend(f"- {item}" for item in skipped[:10])
    lines.append("")
    return "\n".join(lines)


def _cross_report_themes(reports: list[dict[str, Any]]) -> list[str]:
    stopwords = {
        "about",
        "after",
        "agent",
        "also",
        "and",
        "are",
        "but",
        "can",
        "core",
        "for",
        "from",
        "has",
        "have",
        "into",
        "its",
        "not",
        "that",
        "the",
        "their",
        "this",
        "with",
    }
    report_terms: list[set[str]] = []
    for report in reports:
        text = " ".join(report.get("headings", []) + report.get("findings", []))
        terms = {
            t.lower()
            for t in re.findall(r"\b[A-Za-z][A-Za-z0-9_-]{3,}\b", text)
            if t.lower() not in stopwords
        }
        report_terms.append(terms)
    counts: dict[str, int] = {}
    for terms in report_terms:
        for term in terms:
            counts[term] = counts.get(term, 0) + 1
    threshold = 2 if len(reports) > 1 else 1
    themes = [
        f"`{term}` appears across {count} report(s)"
        for term, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        if count >= threshold
    ]
    return themes[:10]


def _cross_report_contrasts(reports: list[dict[str, Any]]) -> list[str]:
    contrasts: list[str] = []
    for report in reports:
        title = report.get("title") or report.get("relative_path") or "report"
        for line in report.get("contrasts", [])[:3]:
            contrasts.append(f"{title}: {line}")
    return _dedupe_strings(contrasts)[:12]


def _merge_all_evidence(reports: list[dict[str, Any]]) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    for report in reports:
        title = report.get("title", "")
        for item in report.get("evidence", []):
            copy = dict(item)
            note = copy.get("note") or ""
            if title and title not in note:
                copy["note"] = _trim_line(f"{title}: {note}", 300)
            merged.append(copy)
    return _merge_evidence_items([], merged)


def _coverage_gaps(reports: list[dict[str, Any]], task_goal: str) -> list[str]:
    gaps: list[str] = []
    if len(reports) < 2:
        gaps.append("Only one report was integrated; cross-report comparison is limited.")
    if any(not r.get("findings") for r in reports):
        gaps.append("At least one report had no mechanically extracted findings.")
    if any(not r.get("evidence") for r in reports):
        gaps.append("At least one report had no extracted source/path evidence.")

    expected = _expected_entities_from_goal(task_goal)
    if expected:
        combined = "\n".join(
            r.get("title", "") + "\n" + "\n".join(r.get("headings", []))
            for r in reports
        ).lower()
        missing = [entity for entity in expected if entity.lower() not in combined]
        if missing:
            gaps.append(
                "Potentially under-covered requested entities/topics: "
                + ", ".join(missing[:8])
            )
    return gaps[:8]


def _expected_entities_from_goal(task_goal: str) -> list[str]:
    if not task_goal:
        return []
    entities: list[str] = []
    for quoted in re.findall(r"`([^`]{2,80})`", task_goal):
        entities.append(quoted.strip())
    for path in _path_candidates(task_goal):
        name = Path(path).name or path
        entities.append(name.strip())
    for phrase in re.findall(r"\b[A-Z][A-Za-z0-9._-]*(?:\s+[A-Z][A-Za-z0-9._-]*){0,3}\b", task_goal):
        cleaned = phrase.strip()
        if len(cleaned) > 2:
            entities.append(cleaned)
    return _dedupe_strings(entities)[:20]


def _recommended_final_structure(
    reports: list[dict[str, Any]],
    focus: str,
) -> list[str]:
    structure = [
        "State the overall answer or synthesis in one concise opening.",
        "Summarize each major report/entity/topic with concrete evidence.",
        "Compare recurring themes, differences, and tradeoffs across reports.",
        "Call out gaps, uncertainty, and any checks the final artifact should not overclaim.",
        "Finish with prioritized recommendations or next steps.",
    ]
    if focus:
        structure.insert(1, f"Address the requested focus explicitly: {focus}.")
    if len(reports) >= 3:
        structure.insert(3, "Use a compact matrix when it helps compare many entities or dimensions.")
    return structure


def _merge_evidence_items(
    first: list[dict[str, str]],
    second: list[dict[str, str]],
) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in first + second:
        path = item.get("path", "").strip()
        if not path:
            continue
        note = (item.get("note") or "").strip()
        marker = (path, note)
        if marker in seen:
            continue
        seen.add(marker)
        normalized = {"path": path}
        if note:
            normalized["note"] = _trim_line(note, 300)
        merged.append(normalized)
    return merged


def _paragraphs(text: str) -> list[str]:
    chunks = re.split(r"\n\s*\n", text)
    return [
        _trim_line(chunk.replace("\n", " ").strip(), 260)
        for chunk in chunks
        if 40 <= len(chunk.strip()) <= 600 and not chunk.lstrip().startswith("#")
    ]


def _clean_lines(lines: list[str]) -> list[str]:
    return [_trim_line(line, 240) for line in lines if line and line.strip()]


def _dedupe_strings(items: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for item in items:
        cleaned = re.sub(r"\s+", " ", item.strip())
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(cleaned)
    return deduped


def _trim_line(text: str, limit: int) -> str:
    cleaned = re.sub(r"\s+", " ", text.strip())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit].rsplit(" ", 1)[0] + "..."


def _relative_to(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)


def _compact_subagent_result(
    *,
    result: str,
    description: str,
    mode_label: str,
    output_schema: str,
    max_return_chars: int,
    full_log_path: str | None,
    report_path: str | None = None,
    child_workspace_root: str | None = None,
    synthesis_hint: str | None = None,
) -> str:
    if output_schema == "freeform" and len(result) <= max_return_chars:
        return result

    provenance = {"full_log_path": full_log_path}
    if report_path:
        provenance["report_path"] = report_path
    if child_workspace_root:
        provenance["child_workspace_root"] = child_workspace_root

    unparsed = object()
    parsed = _parse_jsonish(result, default=unparsed)
    if output_schema == "json" and parsed is not unparsed:
        payload = dict(parsed) if isinstance(parsed, dict) else {"result": parsed}
        # Model content must not impersonate framework-produced artifact paths.
        for key in ("report_path", "full_log_path", "child_workspace_root", "next_step_hint"):
            payload.pop(key, None)
        payload.update(provenance)
        if synthesis_hint:
            payload["next_step_hint"] = synthesis_hint
        text = json.dumps(payload, indent=2, sort_keys=True)
        if len(text) <= max_return_chars:
            return text

    paths = _extract_paths(result)[:20]
    findings = []
    source_evidence = []
    if parsed is not unparsed:
        findings = _extract_structured_findings(parsed)
        source_evidence = _extract_source_evidence(parsed)
        paths = sorted(set(paths + _extract_paths(parsed)))[:30]
        nested = _parse_nested_summary(parsed)
        if nested is not None:
            findings = (findings + _extract_structured_findings(nested))[:12]
            source_evidence = (source_evidence + _extract_source_evidence(nested))[:12]
            paths = sorted(set(paths + _extract_paths(nested)))[:30]

    bullets = []
    for line in result.splitlines():
        s = line.strip()
        if s.startswith(("-", "*", "•")):
            bullets.append(s.lstrip("-*• ").strip())
        elif re.match(r"^(finding|issue|risk|recommendation)\b", s, flags=re.I):
            bullets.append(s)
        if len(bullets) >= 12:
            break

    summary = result.strip()
    if len(summary) > 900:
        summary = summary[:900].rsplit("\n", 1)[0] + "\n[truncated]"
    payload = {
        "description": description,
        "mode": mode_label,
        "status": "ok",
        "summary": summary,
        "findings": findings[:12]
        or [{"severity": "info", "message": b} for b in bullets[:8]],
        "paths": paths,
        "confidence": "medium",
        **provenance,
    }
    if source_evidence:
        payload["source_evidence"] = source_evidence[:12]
    if synthesis_hint:
        payload["next_step_hint"] = synthesis_hint
    text = json.dumps(payload, indent=2, sort_keys=True)
    if len(text) <= max_return_chars:
        return text
    payload["summary"] = payload["summary"][: max(200, max_return_chars // 3)] + "\n[truncated]"
    text = json.dumps(payload, indent=2, sort_keys=True)
    if len(text) <= max_return_chars:
        return text
    minimal = {
        "description": description,
        "mode": mode_label,
        "status": "ok",
        "summary": payload["summary"][: max(80, max_return_chars // 4)] + "\n[truncated]",
        "findings": payload["findings"][:3],
        "paths": payload["paths"][:5],
        "confidence": payload["confidence"],
        **provenance,
    }
    if synthesis_hint:
        minimal["next_step_hint"] = synthesis_hint
    text = json.dumps(minimal, indent=2, sort_keys=True)
    if len(text) <= max_return_chars:
        return text
    # Keep JSON and durable paths intact, even if the paths alone exceed the
    # preview budget. Slicing serialized JSON destroys both the shape and links.
    return json.dumps({"summary": "[truncated]", **provenance}, indent=2, sort_keys=True)


def _slugify(text: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip().lower()).strip("-._")
    return slug[:80] or "subagent"


def _parse_jsonish(text: str, *, default: Any = None) -> Any:
    """Parse common JSON-like subagent answers without requiring perfection.

    Subagents often return the requested report as raw JSON, fenced JSON, or
    a short preamble followed by a JSON object. Normalizing that output is a
    generic parent/child-agent primitive: the parent should not lose useful
    findings merely because the final answer was wrapped in prose.
    """
    stripped = (text or "").strip()
    if not stripped:
        return default
    candidates = [stripped]
    fenced = re.findall(r"```(?:json)?\s*(.*?)```", stripped, flags=re.I | re.S)
    candidates.extend(s.strip() for s in fenced)
    first_obj, last_obj = stripped.find("{"), stripped.rfind("}")
    if first_obj != -1 and last_obj > first_obj:
        candidates.append(stripped[first_obj:last_obj + 1])
    first_arr, last_arr = stripped.find("["), stripped.rfind("]")
    if first_arr != -1 and last_arr > first_arr:
        candidates.append(stripped[first_arr:last_arr + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except Exception:
            continue
    return default


def _parse_nested_summary(value: Any) -> Any | None:
    if isinstance(value, dict):
        for key in ("summary", "report", "result", "content"):
            nested = value.get(key)
            if isinstance(nested, str):
                parsed = _parse_jsonish(nested)
                if parsed is not None:
                    return parsed
    return None


def _walk(value: Any) -> Any:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        yield value
        for child in value:
            yield from _walk(child)
    else:
        yield value


def _extract_structured_findings(value: Any) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    seen: set[str] = set()
    finding_keys = {"findings", "issues", "risks", "recommendations", "observations"}
    for obj in _walk(value):
        if not isinstance(obj, dict):
            continue
        for key, items in obj.items():
            if key.lower() not in finding_keys or not isinstance(items, list):
                continue
            for item in items:
                normalized = _normalize_finding(item)
                if not normalized:
                    continue
                message = normalized["message"]
                if message in seen:
                    continue
                seen.add(message)
                findings.append(normalized)
                if len(findings) >= 12:
                    return findings
    return findings


def _normalize_finding(item: Any) -> dict[str, str] | None:
    if isinstance(item, str):
        message = item.strip()
        return {"severity": "info", "message": message} if message else None
    if not isinstance(item, dict):
        return None
    message = ""
    for key in ("message", "finding", "summary", "description", "topic", "area", "claim"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            message = value.strip()
            break
    if not message:
        parts = [
            str(v).strip()
            for v in item.values()
            if isinstance(v, (str, int, float)) and str(v).strip()
        ]
        message = "; ".join(parts[:3])
    if not message:
        return None
    severity = str(item.get("severity") or item.get("level") or "info").lower()
    return {"severity": severity, "message": message}


def _extract_paths(value: Any) -> list[str]:
    paths: set[str] = set()
    for obj in _walk(value):
        if isinstance(obj, str):
            paths.update(_path_candidates(obj))
    return sorted(paths)[:30]


def _path_candidates(text: str) -> list[str]:
    """Extract concrete file/source references without slash-fragment noise."""
    candidates: set[str] = set()
    patterns = [
        r"https?://[^\s,;)\]\"']+",
        r"/(?:[A-Za-z0-9._+-]+/){1,}[A-Za-z0-9._+-]+",
        r"\b(?:[A-Za-z0-9._+-]+/){1,}[A-Za-z0-9._+-]+\.[A-Za-z0-9]+",
        r"\b[A-Za-z0-9._+-]+\.(?:py|ts|tsx|js|jsx|md|json|toml|yaml|yml|rs|go|java|cpp|c|h)\b",
    ]
    for pattern in patterns:
        candidates.update(re.findall(pattern, text))
    return sorted(_clean_path_candidate(p) for p in candidates if _clean_path_candidate(p))


def _clean_path_candidate(path: str) -> str | None:
    cleaned = path.strip().rstrip(".,;:)]}'\"`")
    if not cleaned:
        return None
    if cleaned.startswith("http://") or cleaned.startswith("https://"):
        return cleaned
    if "/" in cleaned:
        parts = [p for p in cleaned.split("/") if p]
        if len(parts) >= 2:
            return cleaned
        return None
    if "." in cleaned:
        return cleaned
    return None


def _extract_source_evidence(value: Any) -> list[dict[str, str]]:
    evidence: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for obj in _walk(value):
        if not isinstance(obj, dict):
            continue
        path = None
        for key in ("path", "file", "source", "url"):
            candidate = obj.get(key)
            if isinstance(candidate, str) and candidate.strip():
                cleaned = _clean_path_candidate(candidate)
                if cleaned:
                    path = cleaned
                    break
        if not path:
            continue
        note = ""
        for key in ("symbol", "excerpt", "finding", "message", "description", "topic"):
            candidate = obj.get(key)
            if isinstance(candidate, str) and candidate.strip():
                note = candidate.strip()
                break
        marker = (path, note)
        if marker in seen:
            continue
        seen.add(marker)
        item = {"path": path}
        if note:
            item["note"] = note[:300]
        evidence.append(item)
        if len(evidence) >= 12:
            return evidence
    return evidence
