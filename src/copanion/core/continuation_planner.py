"""Continuation guidance helpers for incomplete agent responses."""

from __future__ import annotations

from typing import Awaitable, Callable, Optional


MemoryHintFn = Callable[..., Awaitable[str]]


class ContinuationPlanner:
    """Build retry messages after completion reflection rejects a response."""

    def build_revisit_message(self, response: str) -> str:
        collapsed = response[:500] + "..." if len(response) > 500 else response
        return (
            "[Revisiting - see self-reflection feedback below.]\n"
            f"Previous draft (truncated): {collapsed}"
        )

    async def build_guidance(
        self,
        *,
        task: str,
        response: str,
        next_action: Optional[str],
        retrieve_memory_hints: MemoryHintFn,
    ) -> str:
        guidance = self.build_base_guidance(next_action)
        exp_hints = await retrieve_memory_hints(
            next_action=next_action or "",
            task=task,
            agent_response=response,
        )
        if exp_hints:
            guidance += exp_hints
        return guidance

    def build_base_guidance(self, next_action: Optional[str]) -> str:
        if next_action and not next_action.startswith("[PLAN]"):
            return (
                "[[AGENT_HINT: System]] Self-reflection found the task is not yet complete.\n"
                f"Concrete next steps:\n{next_action}\n\n"
                "Use tool calls to execute these steps. "
                "Do NOT output a text-only response - make concrete progress with tools. "
                "Partial results based on real data are acceptable.\n"
            )
        if next_action:
            return (
                f"[[AGENT_HINT: System]] {next_action}\n\n"
                "Use tool calls (write_file, read_file, execute_command, academic_search) "
                "to fix the issue above. "
                "Do NOT output a text-only response - make concrete progress with tools.\n"
            )
        return (
            "[[AGENT_HINT: System]] Based on self-reflection, the task needs more work. "
            "Continue working on the task by calling the appropriate tools. "
            "Do NOT output a text-only response - use tool calls to make progress. "
            "Partial results based on real data are acceptable.\n"
        )
