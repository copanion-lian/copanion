"""Semantic completion-judge boundary for the agent loop."""

from __future__ import annotations

from typing import Awaitable, Callable, Optional


ReflectFn = Callable[..., Awaitable[tuple[bool, Optional[str]]]]


class CompletionJudge:
    """Adapter around the semantic completion judge implementation.

    The judge is treated as a reflection subagent: it receives a rich task
    snapshot and returns a narrow verdict, while the main loop only consumes
    the verdict. The current implementation still calls an Agent-owned helper
    because that helper owns scoped workspace tools and context assembly.
    """

    def __init__(self, reflect: ReflectFn):
        self._reflect = reflect

    async def judge(
        self,
        *,
        task: str,
        response: str,
        step: int,
        reflection_count: int,
        tool_call_count: int,
        **kwargs,
    ) -> tuple[bool, Optional[str]]:
        return await self._reflect(
            task=task,
            response=response,
            step=step,
            reflection_count=reflection_count,
            tool_call_count=tool_call_count,
            **kwargs,
        )
