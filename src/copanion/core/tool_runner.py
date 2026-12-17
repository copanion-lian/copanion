"""Tool-call parsing and execution for the agent loop.

This module keeps provider-specific tool-call shapes and execution plumbing
outside ``agent.py``. The agent remains the facade, while this runner owns the
repeatable mechanics: normalize tool calls, partition by concurrency safety,
persist large results, append tool messages, and emit stream events.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, List, Mapping, Optional

from loguru import logger

from copanion.core.constants import FALLBACK_TOOL_RESULT_MAX_CHARS
from copanion.core.context import Context, MessageRole
from copanion.core.exceptions import ToolExecutionError, ToolNotFoundError
from copanion.core.execution_context import ExecutionContext
from copanion.core.failure_classifier import classify_failure
from copanion.core.tool_events import ToolEvent
from copanion.tools.orchestrator import (
    ToolBatch,
    execute_batch,
    partition_by_concurrency,
)


@dataclass
class ParsedToolCall:
    """A provider-neutral tool call."""

    id: Optional[str]
    name: str
    input: Dict[str, Any]
    raw: Dict[str, Any]

    def to_runner_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "input": self.input,
            "raw": self.raw,
        }


class ToolCallParser:
    """Normalize tool calls from OpenAI/Anthropic-style response shapes."""

    def parse_many(self, tool_calls: List[Dict[str, Any]]) -> List[ParsedToolCall]:
        return [self.parse(call) for call in tool_calls]

    def parse(self, tool_call: Dict[str, Any]) -> ParsedToolCall:
        tool_call_id = tool_call.get("id")
        tool_name = tool_call.get("name") or tool_call.get("function", {}).get("name") or ""
        tool_input = tool_call.get("input") or tool_call.get("function", {}).get("arguments", {})
        if isinstance(tool_input, str):
            try:
                tool_input = json.loads(tool_input)
            except json.JSONDecodeError:
                tool_input = {}
        if not isinstance(tool_input, dict):
            tool_input = {}
        return ParsedToolCall(
            id=tool_call_id,
            name=tool_name,
            input=tool_input,
            raw=tool_call,
        )


ExecuteTool = Callable[[str, Dict[str, Any]], Awaitable[str]]
FailureRecorder = Callable[[str, Dict[str, Any], str], str]
SemanticFailureClassifier = Callable[[str, str, Dict[str, Any]], tuple[bool, Optional[str]]]
BeforeExecuteHook = Callable[[List[Dict[str, Any]]], None]


class ToolRunner:
    """Execute normalized tool calls and update conversation state."""

    def __init__(
        self,
        *,
        tools: Mapping[str, Any],
        context: Context,
        exec_ctx: ExecutionContext,
        execute_tool: ExecuteTool,
        record_failure: FailureRecorder,
        max_tool_concurrency: int,
        disable_parallel_tools: bool,
        tool_result_preview_chars: int,
        tool_result_budget_bytes: int,
        tool_result_conversation_max_chars: Optional[int] = None,
        tool_result_conversation_preview_chars: Optional[int] = None,
        semantic_failure_classifier: Optional[SemanticFailureClassifier] = None,
        before_execute: Optional[BeforeExecuteHook] = None,
        allowed_tool_names: Optional[set[str]] = None,
    ):
        self.tools = tools
        self.allowed_tool_names = allowed_tool_names
        self.context = context
        self.exec_ctx = exec_ctx
        self.execute_tool = execute_tool
        self.record_failure = record_failure
        self.max_tool_concurrency = max_tool_concurrency
        self.disable_parallel_tools = disable_parallel_tools
        self.tool_result_preview_chars = tool_result_preview_chars
        self.tool_result_budget_bytes = tool_result_budget_bytes
        self.tool_result_conversation_max_chars = (
            int(tool_result_conversation_max_chars or 0)
        )
        self.tool_result_conversation_preview_chars = int(
            tool_result_conversation_preview_chars
            if tool_result_conversation_preview_chars is not None
            else tool_result_preview_chars
        )
        self.semantic_failure_classifier = semantic_failure_classifier
        self.before_execute = before_execute
        self.parser = ToolCallParser()

    async def process(
        self,
        tool_calls: List[Dict[str, Any]],
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Execute tool calls and yield streaming event dictionaries."""
        parsed = [call.to_runner_dict() for call in self.parser.parse_many(tool_calls)]
        if self.before_execute is not None:
            self.before_execute(parsed)

        if self.disable_parallel_tools:
            batches = [ToolBatch(calls=[c], is_safe=False) for c in parsed]
        else:
            batches = partition_by_concurrency(parsed, self.tools)

        for batch_index, batch in enumerate(batches):
            for call in batch.calls:
                start_event = {
                    "type": "tool_start",
                    "tool_name": call["name"],
                    "tool_input": call["input"],
                }
                if call.get("id"):
                    start_event["tool_call_id"] = call["id"]
                yield start_event

            events = await execute_batch(
                batch,
                run_one=self._run_one_with_deadline,
                max_concurrency=self.max_tool_concurrency,
                abort_event=self.exec_ctx.abort_event,
            )

            emitted_guidance: set[str] = set()
            recorded_failure_keys: set[tuple[str, str, str]] = set()
            for call, event in zip(batch.calls, events):
                failure_key = self._batch_failure_key(event)
                record_failure = (
                    failure_key is None or failure_key not in recorded_failure_keys
                )
                if failure_key is not None:
                    recorded_failure_keys.add(failure_key)
                self._append_tool_message(
                    call,
                    event,
                    emitted_guidance=emitted_guidance,
                    record_failure=record_failure,
                )
                yield event.to_stream_dict(preview_chars=500)
                if event.success:
                    for extra_event in self._stream_tool_events(call, event):
                        yield extra_event

            if self.exec_ctx.abort_event.is_set():
                remaining = [c for b in batches[batch_index + 1 :] for c in b.calls]
                for call in remaining:
                    start_event = {
                        "type": "tool_start",
                        "tool_name": call["name"],
                        "tool_input": call["input"],
                    }
                    if call.get("id"):
                        start_event["tool_call_id"] = call["id"]
                    yield start_event
                    self.context.add_message(
                        MessageRole.TOOL,
                        "[Aborted] aborted",
                        metadata={
                            "tool_name": call["name"],
                            "tool_call_id": call.get("id"),
                            "error": True,
                        },
                    )
                    error_event = {
                        "type": "tool_error",
                        "tool_name": call["name"],
                        "output": "aborted",
                        "success": False,
                        "aborted": True,
                    }
                    if call.get("id"):
                        error_event["tool_call_id"] = call["id"]
                    yield error_event
                return

    @staticmethod
    def _deadline_event(call: Dict[str, Any], reason: str) -> ToolEvent:
        return ToolEvent(
            type="tool_error",
            tool_call_id=call.get("id"),
            tool_name=str(call.get("name") or ""),
            tool_input=call.get("input") or {},
            success=False,
            error_text=(
                "Operational deadline: tool execution stopped because the "
                f"{reason}. Validate existing results or finalize."
            ),
            failure_class="timeout",
        )

    @staticmethod
    def _batch_failure_key(event: ToolEvent) -> Optional[tuple[str, str, str]]:
        if event.success or event.aborted:
            return None
        text = str(event.error_text or "")
        lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
        if not lines:
            summary = ""
        elif "validation gate:" in lines[0].lower():
            summary = lines[0]
        else:
            summary = " | ".join(lines[:3])
        return (event.tool_name, str(event.failure_class or ""), summary[:500])

    async def _run_one_with_deadline(self, call: Dict[str, Any]) -> ToolEvent:
        """Run one tool within its current phase, preserving sibling results."""

        deadline = getattr(self.exec_ctx, "deadline", None)
        if deadline is None:
            return await self.run_one(call)
        snapshot = deadline.snapshot()
        source = str(
            self.exec_ctx.metadata.get("_execution_deadline_source") or ""
        )
        available = (
            float("inf")
            if source == "typed_time"
            else snapshot.foreground_remaining_seconds
        )
        if available <= 0:
            return self._deadline_event(call, "final-response floor reached")

        task = asyncio.create_task(self.run_one(call))
        try:
            done, _ = await asyncio.wait({task}, timeout=available)
            if task in done:
                return task.result()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return self._deadline_event(call, "current phase ended")
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def run_one(self, call: Dict[str, Any]) -> ToolEvent:
        """Execute a single parsed tool call and return a typed event."""
        tool_name: str = call["name"]
        tool_input: Dict[str, Any] = call["input"]
        tool_call_id = call.get("id") or ""
        start = time.time()
        blocked_error = call.get("blocked_error")
        if blocked_error:
            failure_class: Optional[str] = None
            if self.semantic_failure_classifier is not None:
                _, failure_class = self.semantic_failure_classifier(
                    tool_name,
                    str(blocked_error),
                    tool_input,
                )
            if not failure_class:
                failure_class = classify_failure(
                    tool_name=tool_name,
                    error_text=str(blocked_error),
                    command=str(tool_input.get("command") or ""),
                ).failure_class
            return ToolEvent(
                type="tool_error",
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                tool_input=tool_input,
                success=False,
                error_text=str(blocked_error),
                failure_class=failure_class,
                duration_ms=(time.time() - start) * 1000,
            )
        try:
            tool = self.tools.get(tool_name)
            if tool is not None:
                validate_input = getattr(tool, "validate_input", None)
                if callable(validate_input):
                    validation_error = validate_input(tool_input)
                    if validation_error:
                        raise ToolExecutionError(
                            f"Invalid input for {tool_name}: {validation_error}"
                        )
                check_permissions = getattr(tool, "check_permissions", None)
                if callable(check_permissions):
                    permission_error = await check_permissions(tool_input, self.exec_ctx)
                    if permission_error:
                        raise ToolExecutionError(
                            f"Permission denied for {tool_name}: {permission_error}"
                        )
            output = await self.execute_tool(tool_name, tool_input)
            semantic_failed = False
            failure_class: Optional[str] = None
            if self.semantic_failure_classifier is not None:
                semantic_failed, failure_class = self.semantic_failure_classifier(
                    tool_name,
                    output,
                    tool_input,
                )
            output, output_path = self._maybe_persist_large_output(
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                output=output,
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
        except (ToolExecutionError, ToolNotFoundError) as exc:
            error_text = str(exc)
            failure_class: Optional[str] = None
            if self.semantic_failure_classifier is not None:
                _, failure_class = self.semantic_failure_classifier(
                    tool_name,
                    error_text,
                    tool_input,
                )
            if not failure_class:
                failure_class = classify_failure(
                    tool_name=tool_name,
                    error_text=error_text,
                    command=str(tool_input.get("command") or ""),
                ).failure_class
            return ToolEvent(
                type="tool_error",
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                tool_input=tool_input,
                success=False,
                error_text=error_text,
                failure_class=failure_class,
                duration_ms=(time.time() - start) * 1000,
            )

    def _append_tool_message(
        self,
        call: Dict[str, Any],
        event: ToolEvent,
        *,
        emitted_guidance: Optional[set[str]] = None,
        record_failure: bool = True,
    ) -> None:
        metadata: Dict[str, Any] = {
            "tool_name": event.tool_name,
            "tool_call_id": call.get("id"),
        }
        if event.output_path:
            metadata["output_path"] = event.output_path
            metadata["tool_result_projected"] = True
        if event.success:
            message_text = event.output or ""
        else:
            metadata["error"] = True
            error_msg = event.error_text or "tool execution failed"
            if event.aborted:
                message_text = "[Aborted] " + error_msg
            else:
                escalation_msg = (
                    self.record_failure(
                        event.tool_name,
                        call["input"],
                        error_msg,
                    )
                    if record_failure
                    else ""
                )
                if escalation_msg and emitted_guidance is not None:
                    guidance_key = " ".join(escalation_msg.split())
                    if guidance_key in emitted_guidance:
                        escalation_msg = ""
                    else:
                        emitted_guidance.add(guidance_key)
                event.guidance = escalation_msg or None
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
        self._drain_visual_observations()

    def _drain_visual_observations(self) -> None:
        """Attach any pending runtime visual observations as a user image turn.

        Screenshot tools register captured images on
        ``exec_ctx.pending_visual_observations`` (Phase 2). Here we drain them
        into a synthetic ``user`` message whose content carries native
        ``image_url`` parts, so the backbone model sees the page on its next
        turn. Provider-portable: images ride in a user message (not a tool
        message, which OpenAI rejects for image content). The context's
        deferred-message handling keeps this correctly ordered after all tool
        responses in the current batch.
        """
        exec_ctx = getattr(self, "exec_ctx", None)
        observations = getattr(exec_ctx, "pending_visual_observations", None)
        if not observations:
            return
        # Snapshot then clear so a failure can't loop or double-attach.
        pending = list(observations)
        observations.clear()
        try:
            from copanion.core.multimodal import build_user_content

            label = (
                "[Visual observation] Screenshot(s) captured by the browser tool, "
                "attached below for direct visual inspection."
            )
            content = build_user_content(label, pending)
            if isinstance(content, str):
                return  # every image failed to encode; nothing to attach
            self.context.add_message(
                MessageRole.USER,
                content,
                metadata={
                    "source": "visual_observation",
                    "has_images": True,
                    "image_count": len(pending),
                },
            )
        except Exception:
            logger.debug("failed to attach visual observations", exc_info=True)

    def _stream_tool_events(
        self,
        call: Dict[str, Any],
        event: ToolEvent,
    ) -> List[Dict[str, Any]]:
        tool = self.tools.get(event.tool_name)
        if tool is None:
            return []
        stream_events = getattr(tool, "stream_events", None)
        if not callable(stream_events):
            return []
        try:
            return list(stream_events(call.get("input") or {}, event.output or ""))
        except Exception:
            logger.debug(
                f"Tool stream_events hook failed for {event.tool_name}",
                exc_info=True,
            )
            return []

    def _maybe_persist_large_output(
        self,
        *,
        tool_call_id: str,
        tool_name: str,
        output: str,
    ) -> tuple[str, Optional[str]]:
        if getattr(self.tools.get(tool_name), "preserve_full_result", False) is True:
            return output, None
        max_chars = self.resolve_max_result_chars(tool_name)
        store = self.exec_ctx.result_store if self.exec_ctx else None
        can_persist = store is not None and bool(tool_call_id)
        conversation_max = self.tool_result_conversation_max_chars
        # Trusted runtime overrides are scoped to an individual tool instance;
        # the tool's own hard output cap still applies.
        tool_inline_limit = getattr(self.tools.get(tool_name), "conversation_inline_chars", None)
        if isinstance(tool_inline_limit, int) and tool_inline_limit > 0:
            conversation_max = tool_inline_limit
        inline_limit = (
            min(max_chars, conversation_max)
            if can_persist and conversation_max > 0
            else max_chars
        )
        if len(output) <= inline_limit:
            return output, None

        if can_persist:
            try:
                stored = store.store(
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    output=output,
                    preview_chars=max(
                        self.tool_result_preview_chars,
                        self.tool_result_conversation_preview_chars,
                    ),
                )
                store.enforce_budget(self.tool_result_budget_bytes)
                if not stored.path.is_file():
                    logger.warning(
                        f"result_store evicted current result for {tool_name}; "
                        "using inline head/tail projection"
                    )
                    return (
                        _bounded_head_tail(output, inline_limit)
                        + f"\n\n[Output truncated - {len(output)} chars total; "
                        "full result exceeded the session storage budget]",
                        None,
                    )
                projection = _bounded_head_tail(
                    output,
                    min(
                        max(0, self.tool_result_conversation_preview_chars),
                        inline_limit,
                    ),
                )
                retrieval_limit = min(10_000, max(500, inline_limit - 1_000))
                message_text = stored.to_message_text(
                    preview_chars=self.tool_result_conversation_preview_chars,
                    projection_text=projection,
                    projection_label="Head/tail projection",
                    retrieval_limit=retrieval_limit,
                )
                if self._tool_is_available("analyze_artifact"):
                    message_text += (
                        f"\n[For goal-scoped extraction: "
                        f"analyze_artifact(path=\"{stored.path}\", goal=\"...\")]"
                    )
                return (
                    message_text,
                    str(stored.path),
                )
            except Exception:
                logger.exception(
                    f"result_store: persist failed for {tool_name}; falling back to truncation"
                )

        return (
            _bounded_head_tail(output, inline_limit)
            + f"\n\n[Output truncated - {len(output)} chars total]",
            None,
        )

    def _tool_is_available(self, tool_name: str) -> bool:
        """Whether a tool is both registered and callable under the active profile.

        In profile/tool-pack mode a tool can be present in ``self.tools`` yet
        excluded by allowed-tool filtering; suggesting such a tool would nudge
        the model toward a call that deterministically fails with
        ``profile_blocked``. When ``allowed_tool_names`` is ``None`` no profile
        filtering is active and registry membership is sufficient.
        """
        if tool_name not in self.tools:
            return False
        if self.allowed_tool_names is None:
            return True
        return tool_name in self.allowed_tool_names

    def resolve_max_result_chars(self, tool_name: str) -> int:
        """Return the per-tool max inline output size before persistence."""
        tool = self.tools.get(tool_name)
        if tool is not None:
            override = getattr(tool, "max_result_chars", None)
            if override:
                return int(override)
        return FALLBACK_TOOL_RESULT_MAX_CHARS


def _bounded_head_tail(text: str, max_chars: int) -> str:
    """Keep both setup and terminal evidence while dropping repetitive bulk."""
    max_chars = max(0, int(max_chars))
    if len(text) <= max_chars:
        return text
    if max_chars <= 0:
        return ""
    marker = "\n\n... [middle characters omitted] ...\n\n"
    if len(marker) >= max_chars:
        marker = "..."[:max_chars]
    content_budget = max(0, max_chars - len(marker))
    omitted = len(text) - content_budget
    detailed_marker = f"\n\n... [{omitted:,} middle characters omitted] ...\n\n"
    if len(detailed_marker) < max_chars:
        marker = detailed_marker
        content_budget = max_chars - len(marker)
    head_chars = content_budget // 2
    tail_chars = content_budget - head_chars
    tail = text[-tail_chars:] if tail_chars else ""
    return text[:head_chars] + marker + tail
