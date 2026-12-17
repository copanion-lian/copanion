"""Non-blocking response-to-human tool.

Lets a running agent send a visible assistant message without ending the
current long-horizon task and without waiting for a reply.
"""

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Optional

from copanion.core.execution_context import ExecutionContext
from copanion.tools.base import BaseTool, create_json_schema, create_string_property


class RespondToHumanTool(BaseTool):
    """Send a non-final, non-blocking message to the human user."""

    @property
    def name(self) -> str:
        return "response_to_human"

    @property
    def description(self) -> str:
        return (
            "Send a visible message to the human user while continuing the "
            "current task. Use this for progress updates, acknowledgements, "
            "or brief replies that do not require the user's answer. This is "
            "non-blocking and is NOT a final answer. For questions that require "
            "the user's response before continuing, use ask_human instead."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "message": create_string_property(
                    description=(
                        "The user-visible message to send. Keep it concise and "
                        "do not include private reasoning."
                    ),
                ),
            },
            required=["message"],
            description="Send a non-final message to the human and keep working",
        )

    async def execute(self, **kwargs: Any) -> str:
        return await self.execute_with_context(None, **kwargs)

    async def execute_with_context(
        self,
        exec_ctx: Optional[ExecutionContext],
        **kwargs: Any,
    ) -> str:
        message = str(kwargs.get("message") or "").strip()
        if not message:
            return "response_to_human: no message was sent because message was empty."

        if exec_ctx is not None:
            metadata = exec_ctx.metadata
            count = int(metadata.get("response_to_human_count") or 0) + 1
            metadata["response_to_human_count"] = count
            records = metadata.setdefault("response_to_human_messages", [])
            if isinstance(records, list):
                preview = message if len(message) <= 160 else message[:157].rstrip() + "..."
                records.append({
                    "sent_at": datetime.now(timezone.utc).isoformat(),
                    "message_preview": preview,
                })
                del records[:-20]

        return (
            "Message sent to the human user. Continue the current task unless "
            "the user's latest input explicitly changed what should happen next."
        )

    def stream_events(
        self,
        tool_input: Dict[str, Any],
        output: str,
    ) -> Iterable[Dict[str, Any]]:
        message = str(tool_input.get("message") or "").strip()
        if message:
            yield {
                "type": "human_response",
                "content": message,
            }
