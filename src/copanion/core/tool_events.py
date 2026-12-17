"""Typed tool execution events produced by the orchestrator.

`ToolEvent` is the internal typed mirror of the stream-event dicts that
`Agent._process_tool_calls` has always yielded. External consumers (WebSocket,
CLI) still receive dicts via `to_stream_dict()` so the on-wire shape is
unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Literal, Optional

ToolEventType = Literal["tool_start", "tool_result", "tool_error"]


@dataclass
class ToolEvent:
    """A single tool execution event.

    Attributes:
        type: Event phase.
        tool_call_id: LLM-provided tool_call id (from the tool_use block).
        tool_name: Tool name.
        tool_input: Parsed tool input (dict).
        output: Full or preview output text. For `tool_result`, the full
            output when inline; for `tool_error`, the error message. The
            orchestrator trims to 500 chars for streaming previews.
        output_path: When the output was persisted to disk, the path.
        success: True for tool_result, False for tool_error / abort.
        duration_ms: Wall-clock execution time.
        error_text: Detailed error (populated when success=False).
        aborted: True when the call was cancelled by abort_event.
    """

    type: ToolEventType
    tool_call_id: Optional[str]
    tool_name: str
    tool_input: Dict[str, Any] = field(default_factory=dict)
    output: Optional[str] = None
    output_path: Optional[str] = None
    success: bool = True
    duration_ms: Optional[float] = None
    error_text: Optional[str] = None
    failure_class: Optional[str] = None
    guidance: Optional[str] = None
    aborted: bool = False

    def to_stream_dict(self, *, preview_chars: int = 500) -> Dict[str, Any]:
        """Render as the dict shape yielded by `Agent._process_tool_calls`.

        Preserves the on-wire contract used by streaming consumers.
        """
        out: Dict[str, Any] = {
            "type": self.type,
            "tool_name": self.tool_name,
        }
        if self.tool_call_id:
            out["tool_call_id"] = self.tool_call_id
        if self.type == "tool_start":
            out["tool_input"] = self.tool_input
            return out

        # tool_result / tool_error
        text = self.output or self.error_text or ""
        preview = text[:preview_chars] + "..." if len(text) > preview_chars else text
        out["output"] = preview
        out["success"] = self.success
        if self.output_path:
            out["output_path"] = self.output_path
        if self.failure_class:
            out["failure_class"] = self.failure_class
        if self.guidance:
            guidance = self.guidance
            out["guidance"] = (
                guidance[:2000] + "..." if len(guidance) > 2000 else guidance
            )
        if self.aborted:
            out["aborted"] = True
        return out
