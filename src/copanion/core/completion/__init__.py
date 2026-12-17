"""Completion-reflection subsystem.

The agent loop only needs a yes/no completion verdict (plus a next action when
"no"). This package provides that, organised in three tiers:

Tier 1 — generic policy primitives live in :mod:`copanion.core.policy` (shared,
not completion-specific) and :mod:`.workflow_policy`.

Tier 2 — the pure decision and its data contract:
  * :mod:`.reflection`  — :class:`SelfReflection`, the LLM completion judge
    (HARD validator blocks are high-priority evidence; the judge is the final
    guard). Pure ``ReflectionInput -> ReflectionOutput``; no Agent coupling.
  * :mod:`.decision`    — the generic completion decision/context/trigger types
    the agent loop understands.

Tier 3 — orchestration and agent glue:
  * :mod:`.controller`  — :class:`CompletionController`, the boundary between the
    loop and the heavy machinery (and the ``disable_reflection`` escape hatch).
  * :mod:`.judge`       — :class:`CompletionJudge`, a thin reflect-callable adapter.
  * :mod:`.adapter`     — :class:`CompletionReflectionAgent`, gathers live Agent
    state into a :class:`~.reflection.ReflectionInput`.
  * :mod:`.providers`   — skill-validation policy providers.
  * :mod:`.artifact_audit` — advisory artifact-quality helpers.

Import canonical names from this package, e.g.
``from copanion.core.completion import CompletionController, SelfReflection``.
"""

from __future__ import annotations

from copanion.core.completion.adapter import (
    CompletionReflectionAgent,
    ReflectionRuntime,
)
from copanion.core.completion.artifact_audit import (
    completion_artifact_quality_notes,
    task_mentions_explicit_deliverable,
    task_mentions_explicit_output_constraints,
)
from copanion.core.completion.controller import (
    CompletionController,
    ReflectionDecision,
)
from copanion.core.completion.decision import (
    CompletionContext,
    CompletionDecision,
    CompletionStatus,
    ReflectionTriggerContext,
    ReflectionTriggerDecision,
    ReflectionTriggerPolicy,
)
from copanion.core.completion.judge import CompletionJudge, ReflectFn
from copanion.core.completion.providers import (
    ArtifactQualityPolicyProvider,
    SkillValidationPolicyProvider,
)
from copanion.core.completion.reflection import (
    EnvFeedback,
    HARD_BLOCK_MARKER,
    PLAN_TAG,
    ReflectionInput,
    ReflectionOutput,
    SelfReflection,
    is_hard_block,
    plan_tag,
)
from copanion.core.completion.workflow_policy import WorkflowPolicyChecks

__all__ = [
    # Tier 2 — decision
    "SelfReflection",
    "ReflectionInput",
    "ReflectionOutput",
    "EnvFeedback",
    "is_hard_block",
    "plan_tag",
    "HARD_BLOCK_MARKER",
    "PLAN_TAG",
    "CompletionStatus",
    "CompletionDecision",
    "CompletionContext",
    "ReflectionTriggerContext",
    "ReflectionTriggerDecision",
    "ReflectionTriggerPolicy",
    # Tier 3 — orchestration & glue
    "CompletionController",
    "ReflectionDecision",
    "CompletionJudge",
    "ReflectFn",
    "CompletionReflectionAgent",
    "ReflectionRuntime",
    "SkillValidationPolicyProvider",
    "ArtifactQualityPolicyProvider",
    "WorkflowPolicyChecks",
    # artifact audit helpers
    "task_mentions_explicit_deliverable",
    "task_mentions_explicit_output_constraints",
    "completion_artifact_quality_notes",
]
