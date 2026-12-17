"""Deep-thinking tool — Selective Deep Thinking as an Action (Sel.-Action).

This implements the ``deep_think`` interface from "Deliberation on Demand:
Selective Deep Thinking for Language Agents". Unlike a no-op inline scratchpad,
calling ``deep_think`` triggers a SEPARATE, longer private deliberation pass
(``DTθ(ct)``) over the agent's current task and trajectory. That pass produces a
compact **memo** (the "Response:" section) which is returned as the tool result
and appended to the agent's context to guide future turns; the long private
reasoning (the "Deep think:" section) is discarded to keep context lean.

It is DISTINCT from provider-side extended/adaptive thinking
(``agent_reasoning_effort`` + :mod:`copanion.llm.thinking`): that reasons before
every response. ``deep_think`` is an explicit, model-invoked deliberation that
replaces a normal action when the agent decides it needs to stop and re-plan.

Layer C (substrate): this module must not import ``core/agent.py`` or ``api/``.
The actual inner LLM call is provided by the agent harness via the injected
``deliberate`` callback, so the tool stays decoupled and has no knowledge of the
LLM client, the conversation, or step counters.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Dict

from copanion.tools.base import (
    BaseTool,
    create_json_schema,
    create_string_property,
)


# A callback that runs the deliberation pass and returns the memo string.
# Signature: ``deliberate(focus: str) -> str``.
DeliberateFn = Callable[[str], Awaitable[str]]


class DeepThinkTool(BaseTool):
    """Trigger a separate private deliberation pass returning an insight/reframing memo."""

    def __init__(self, deliberate: DeliberateFn) -> None:
        self._deliberate = deliberate

    @property
    def name(self) -> str:
        return "deep_think"

    @property
    def description(self) -> str:
        return (
            "A private inner-deliberation step: PAUSE normal action to step back "
            "and reconsider, then receive a short note — an insight or reframing, "
            "not an action — added to your context. It does NOT take an "
            "environment/tool action or fetch new data; it runs a separate, "
            "longer reasoning pass over your task and trajectory. Distinct from "
            "`plan_task`, which lays out the steps: `deep_think` questions whether "
            "they are the right steps. It costs an extra reasoning pass, so use it "
            "deliberately. Call it when: the user's request is ambiguous or you "
            "may be solving the wrong problem; recent steps repeated or failed "
            "without progress (possible loop); the latest observation contradicts "
            "your current plan or assumptions; a new sub-goal/phase needs "
            "reframing; or a short rationale is not enough and you must weigh "
            "genuinely different alternatives. For routine steps where one action "
            "obviously advances the task, act directly instead."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "focus": create_string_property(
                    description=(
                        "Optional: what to focus the deliberation on (e.g. "
                        "'why the last 3 attempts failed', 'what the user really "
                        "means by X', 'whether this approach is the right one'). "
                        "Leave empty to deliberate over the whole current state."
                    ),
                ),
            },
            required=[],
        )

    # The deliberation has no side effects on files/state...
    @property
    def is_read_only(self) -> bool:
        return True

    # ...but it is a sequencing barrier (it replaces an action and rewrites the
    # plan), so never batch/parallelize it with other tools.
    @property
    def is_concurrency_safe(self) -> bool:
        return False

    @property
    def max_result_chars(self) -> int:
        # The memo is short by construction; keep it inline (never persist).
        return 8_000

    async def execute_with_context(
        self,
        exec_ctx: Any = None,
        focus: str = "",
        **kwargs: Any,
    ) -> str:
        return await self._deliberate((focus or "").strip())

    async def execute(self, focus: str = "", **kwargs: Any) -> str:
        return await self._deliberate((focus or "").strip())
