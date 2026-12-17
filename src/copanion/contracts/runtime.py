"""Layer B · Harness runtime contracts.

These are the *mechanisms* that turn a model into an agent — the policy and
strategy components. Unlike substrate providers (Layer C), they encode
behavior, not backends. They are swapped rarely and deliberately (e.g. a new
loop strategy), but pinning their seams lets us evolve the core without
touching surfaces or tools.

Conformance (current public surfaces, no edits required):

    WorkflowRegistry   ← copanion.skills.registry.SkillRegistry
    CompletionPolicy   ← copanion.core.completion.controller.CompletionController
    LoopRuntime        ← copanion.core.agent.Agent  (and core.agent_loop.AgentLoop)

``BudgetResolver`` is a NEW first-class component (see refactor spec §6 and
``docs/conventions.md`` → "Cost Budget Cascade"). Its concrete implementation
lands in the Budget & Policy phase; the protocol is declared here so the loop
and bootstrap can type against it from the start.
"""

from __future__ import annotations

from typing import Any, AsyncGenerator, Dict, List, Optional, Protocol, runtime_checkable


@runtime_checkable
class WorkflowRegistry(Protocol):
    """Discovery + lookup of file-based skills (workflow packages).

    Matches ``SkillRegistry``. The harness asks it which skills exist and for
    their prompt-facing summaries; activation/runtime state is owned by the
    executor. Replacing the skill system means implementing this surface.
    """

    def get(self, skill_name: str) -> Optional[Any]: ...

    def get_all(self) -> Dict[str, Any]: ...

    def list_skills(self, include_aliases: bool = ...) -> List[str]: ...

    def get_skills_for_prompt(self, include_instructions: bool = ...) -> str: ...


@runtime_checkable
class CompletionPolicy(Protocol):
    """Decides whether a response truly completes the task.

    Matches ``CompletionController``: run reflection, evaluate completion
    signals, and choose the best final response. This is where copanion's
    signal-collection + LLM-judge self-reflection lives. Swapping the policy
    (e.g. a cheaper heuristic judge) means implementing this surface.
    """

    async def reflect(self, *args: Any, **kwargs: Any) -> Any: ...

    async def evaluate_completion(self, *args: Any, **kwargs: Any) -> Any: ...

    async def choose_final_response(self, *args: Any, **kwargs: Any) -> Any: ...


@runtime_checkable
class LoopRuntime(Protocol):
    """The reason→act→observe control loop, as an event stream.

    Matches ``Agent.run_events`` (and the thin ``AgentLoop.run_events`` facade).
    Surfaces consume the yielded event dicts and never reach into loop
    internals. A future loop variant (e.g. a separated plan/execute runtime)
    conforms by emitting the same event vocabulary (see
    ``copanion.contracts.events``).
    """

    def run_events(
        self, task: str, context: Any = ..., *, images: Any = ...
    ) -> AsyncGenerator[Dict[str, Any], None]: ...


@runtime_checkable
class BudgetResolver(Protocol):
    """Resolve and enforce the per-task cost ceiling (USD).

    NEW first-class component. Precedence cascade (highest wins):
    1. per-task explicit budget from a typed LLM planner decision or tool,
      2. persisted user preference ``max_task_cost_usd`` (all future tasks),
      3. config default ``MAX_TASK_COST_USD`` (fallback).

    The resolver also tracks spend (fed by the same ``on_usage`` callback that
    drives ``TokenTracker``) and answers whether the next call would breach the
    ceiling. Concrete implementation lands in the Budget & Policy phase.
    """

    def resolve_ceiling(self, *, task_text: str) -> float: ...

    def remaining(self) -> float: ...

    def would_exceed(self, next_call_estimate: float) -> bool: ...
