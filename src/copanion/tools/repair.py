"""``acknowledge_and_repair`` tool — conflict → apology → repair.

When the user points out that the agent genuinely erred — got the task wrong,
ignored an instruction, or crossed a boundary/core-value — the agent calls this
tool to (1) deliver a *specific, proportionate* apology, (2) state the
correction, and (3) store a durable "don't repeat" lesson in memory.

It is deliberately **agent-invoked**, not an automatic irritation detector:
auto-apologizing on every pushback would be reflexive sycophancy, which the
anti-sycophancy layer exists to prevent. The agent should use this ONLY when it
actually erred — never to capitulate on a point where it is correct.
"""

from typing import Any, Dict, Iterable, Optional

from loguru import logger

from copanion.core.execution_context import ExecutionContext
from copanion.tools.base import BaseTool, create_json_schema, create_string_property

_SEVERITIES = ("minor", "task", "principle")


class AcknowledgeAndRepairTool(BaseTool):
    """Acknowledge a genuine mistake, apologize proportionately, learn from it."""

    def __init__(
        self,
        *,
        memory_manager: Any = None,
        soul_manager: Any = None,
    ) -> None:
        self._memory = memory_manager
        self._soul = soul_manager

    @property
    def name(self) -> str:
        return "acknowledge_and_repair"

    @property
    def description(self) -> str:
        return (
            "Use ONLY when the user has pointed out that you genuinely made a "
            "mistake, ignored an instruction, or crossed a boundary/principle. "
            "It (1) sends the user a specific, proportionate apology, (2) lets "
            "you state the correction, and (3) stores a durable 'don't repeat' "
            "lesson so you remember next time. Do NOT use this to capitulate "
            "when you are actually correct and the user merely disagrees — that "
            "would be dishonest. Acknowledge real errors only."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "what_went_wrong": create_string_property(
                    description="Specifically what you got wrong, in your own words.",
                ),
                "correction": create_string_property(
                    description="What you will do to fix it / do differently now.",
                ),
                "severity": create_string_property(
                    description=(
                        "How serious: 'minor' (small slip), 'task' (got the task "
                        "wrong or ignored an instruction), or 'principle' (crossed "
                        "a boundary / violated a core value)."
                    ),
                    enum=list(_SEVERITIES),
                    default="task",
                ),
            },
            required=["what_went_wrong"],
            description=(
                "Acknowledge a genuine mistake, apologize proportionately, and "
                "record the lesson"
            ),
        )

    async def execute(self, **kwargs: Any) -> str:
        return await self.execute_with_context(None, **kwargs)

    async def execute_with_context(
        self,
        exec_ctx: Optional[ExecutionContext],
        **kwargs: Any,
    ) -> str:
        what = str(kwargs.get("what_went_wrong") or "").strip()
        if not what:
            return (
                "acknowledge_and_repair: no action taken because "
                "'what_went_wrong' was empty."
            )
        correction = str(kwargs.get("correction") or "").strip()
        severity = self._normalize_severity(kwargs.get("severity"))

        stored = await self._store_lesson(what, correction, severity)

        parts = ["Apology delivered to the user."]
        if stored:
            parts.append("Repair lesson stored so you don't repeat it.")
        if correction:
            parts.append(f"Now carry out the correction: {correction}")
        else:
            parts.append("Now carry out the correction you described.")
        parts.append("Do not re-apologize repeatedly — fix it and move on.")
        return " ".join(parts)

    def stream_events(
        self,
        tool_input: Dict[str, Any],
        output: str,
    ) -> Iterable[Dict[str, Any]]:
        what = str(tool_input.get("what_went_wrong") or "").strip()
        if not what:
            return
        correction = str(tool_input.get("correction") or "").strip()
        severity = self._normalize_severity(tool_input.get("severity"))
        yield {
            "type": "human_response",
            "content": self._compose_apology(what, correction, severity),
        }

    # ── helpers ──────────────────────────────────────────────────────
    @staticmethod
    def _normalize_severity(raw: Any) -> str:
        value = str(raw or "task").strip().lower()
        return value if value in _SEVERITIES else "task"

    def _directness(self) -> str:
        try:
            if self._soul is not None:
                return str(self._soul.get_directness())
        except Exception:
            pass
        return "balanced"

    def _compose_apology(self, what: str, correction: str, severity: str) -> str:
        """A specific, proportionate apology — never groveling.

        Tone scales with severity and the user's Directness dial; it always
        names the specific error rather than emitting a generic 'sorry'.
        """
        directness = self._directness()
        what_clean = self._clip(what.rstrip(". ").strip())
        if severity == "principle":
            opener = "You're right to call that out, and I take it seriously"
        elif directness == "blunt":
            opener = "You're right"
        elif directness == "gentle":
            opener = "I'm sorry — you're right"
        else:
            opener = "You're right, and I apologize"
        message = f"{opener}: {what_clean}."
        if correction:
            message += f" Here's how I'll fix it: {self._clip(correction.rstrip('. ').strip())}."
        return message

    @staticmethod
    def _clip(text: str, limit: int = 240) -> str:
        """Bound a user-facing fragment so the apology never balloons."""
        text = (text or "").strip()
        return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."

    async def _store_lesson(self, what: str, correction: str, severity: str) -> bool:
        """Persist a durable 'don't repeat' lesson (flows 5→2 and 5→3)."""
        memory = self._memory
        if memory is None:
            return False
        try:
            lesson = (
                f"Repair lesson ({severity}): the user pointed out that "
                f"{what.rstrip('. ').strip()}. "
            )
            if correction:
                lesson += f"Correction: {correction.rstrip('. ').strip()}. "
            lesson += "Avoid repeating this."
            importance = 0.9 if severity == "principle" else 0.8
            await memory.store_insight(
                insight=lesson,
                category="relationship",
                importance=importance,
                confidence=0.9,
                tags=["repair", "conflict", "lesson", severity],
            )
            return True
        except Exception:
            logger.debug("acknowledge_and_repair: store_lesson failed", exc_info=True)
            return False
