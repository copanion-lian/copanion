"""Repeated-failure detection (deterministic loop detector).

Responsibility
--------------
This module does ONE thing: detect when the agent is calling the same
tool with the same key argument repeatedly and getting errors.  It does
**not** try to interpret *why* a call failed — that diagnosis is left to
the LLM (the agent itself on its next turn, or the self-reflection
layer at completion time), which has the full conversation context and
is much better at semantic interpretation than any regex table.

Design rationale
----------------
An earlier version of this file shipped a regex-based error
*classifier* that mapped error strings to categories like
``FILE_NOT_FOUND`` and emitted category-specific hints.  That approach
was brittle (only catches errors phrased the way the table author
anticipated) and redundant (the LLM already sees the error and can
reason about it).  The current design keeps only the deterministic
counting — the part the LLM cannot do reliably or cheaply — and lets
the LLM handle the diagnosis.

What this module emits
----------------------
When the same ``(tool_name, key_arg)`` pair has failed N times in a row
the tracker returns an :class:`EscalationDecision` whose ``message``
field tells the agent (1) it appears to be stuck and (2) what its
allowed next actions are (change strategy, escalate, mark step
skipped).  The raw error excerpt is included verbatim so the LLM can
diagnose the cause itself.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List


@dataclass
class FailureRecord:
    """One entry in the recent-failures tracker."""

    tool_name: str
    key_arg: str
    error_excerpt: str  # truncated; passed back to the LLM verbatim
    failure_class: str = "unknown"
    workflow_stage: str = ""


@dataclass
class EscalationDecision:
    """Result of evaluating recent failures.

    ``level`` semantics:

    - ``"none"``     — nothing to inject (run shorter than ``suggest_at``).
    - ``"suggest"``  — soft hint; agent is encouraged to vary its next call.
    - ``"force"``    — agent MUST change tool, key arg, or strategy.
    - ``"escalate"`` — agent MUST call ``escalate_blocked``, mark the step
                       skipped via ``plan_task``, or call ``ask_human``.
    """

    level: str
    repeat_count: int
    message: str  # guidance to inject into the conversation; "" when level=none


# Thresholds — tuned conservatively so genuine retries (1-2 attempts) are
# allowed but persistent looping is interrupted quickly.
SUGGEST_AT = 2
FORCE_AT = 3
ESCALATE_AT = 5


def evaluate_failures(
    history: List[FailureRecord],
    *,
    suggest_at: int = SUGGEST_AT,
    force_at: int = FORCE_AT,
    escalate_at: int = ESCALATE_AT,
) -> EscalationDecision:
    """Inspect the most-recent failure run and decide on guidance level.

    A "run" is a tail of consecutive failures sharing the same
    ``(tool_name, key_arg)`` pair — the deterministic signal that the
    agent is stuck rather than making varied attempts.  Diagnosis of
    *why* the call fails is intentionally left to the LLM.

    Args:
        history: Failure records in chronological order (oldest first).
        suggest_at: First soft-hint threshold.
        force_at: Mandatory-strategy-change threshold.
        escalate_at: Mandatory-escalation threshold.

    Returns:
        :class:`EscalationDecision` describing what to inject (empty
        message when no action is needed).
    """
    if not history:
        return EscalationDecision("none", 0, "")

    last = history[-1]
    run = 1
    for prev in reversed(history[:-1]):
        if prev.tool_name == last.tool_name and prev.key_arg == last.key_arg:
            run += 1
        else:
            break

    if run < suggest_at:
        return EscalationDecision("none", run, "")

    key_short = (last.key_arg[:80] + "…") if len(last.key_arg) > 80 else last.key_arg
    err_short = last.error_excerpt or "(no error message)"

    if run >= escalate_at:
        msg = (
            f"[[AGENT_HINT: REPEATED FAILURE — ESCALATION REQUIRED]] "
            f"`{last.tool_name}` has failed {run} times in a row on "
            f"`{key_short}`. You appear to be stuck.\n"
            f"Last error: {err_short}\n"
            f"You MUST do one of the following on your next turn:\n"
            f"  (a) Call `escalate_blocked` with a diagnostic dump.\n"
            f"  (b) Call `plan_task` to mark the current step `skipped` "
            f"with a written reason.\n"
            f"  (c) Call `ask_human` for guidance.\n"
            f"Do NOT call `{last.tool_name}` again with the same key arg. "
            f"Use the error message above to diagnose the cause yourself "
            f"before deciding which option fits."
        )
        return EscalationDecision("escalate", run, msg)

    if run >= force_at:
        msg = (
            f"[[AGENT_HINT: SAME FAILURE {run}x — STRATEGY MUST CHANGE]] "
            f"`{last.tool_name}` keeps failing on `{key_short}`.\n"
            f"Last error: {err_short}\n"
            f"On your next turn you MUST change at least one of: "
            f"(i) the tool, (ii) the key argument (re-derive it from the "
            f"filesystem with `list_dir`/`execute_command`), or (iii) fall "
            f"back to a shell command via `execute_command`. "
            f"If none is viable, call `escalate_blocked`. "
            f"Diagnose the error yourself — do not just retry."
        )
        return EscalationDecision("force", run, msg)

    # suggest_at <= run < force_at
    msg = (
        f"[[AGENT_HINT: same failure repeated]] `{last.tool_name}` "
        f"failed {run} times on `{key_short}`.\n"
        f"Last error: {err_short}\n"
        f"Diagnose the cause and vary your next attempt — do not call the "
        f"same tool with the same key argument again."
    )
    return EscalationDecision("suggest", run, msg)


def adaptive_replan_hint(history: List[FailureRecord]) -> str:
    """Request model-owned replanning when validation failures move around.

    Identical-call retry limits cannot detect a repair loop whose command and
    error text change on every pass. Two validation failures from different
    calls in the same workflow stage are enough to expose that broader shape;
    the model still decides whether to repair, narrow unsupported material,
    pivot, continue another viable step, or ask the user.
    """
    if not history:
        return ""
    latest = history[-1]
    if latest.failure_class != "validation_failed" or not latest.workflow_stage:
        return ""
    previous = next(
        (
            record
            for record in reversed(history[:-1])
            if record.workflow_stage == latest.workflow_stage
            and record.failure_class == "validation_failed"
            and (
                record.tool_name != latest.tool_name
                or record.key_arg != latest.key_arg
                or record.error_excerpt != latest.error_excerpt
            )
        ),
        None,
    )
    if previous is None:
        return ""
    return (
        "[[AGENT_HINT: ADAPTIVE REPLAN CHECKPOINT]] Validation is still "
        f"failing inside workflow stage `{latest.workflow_stage}`, but the "
        "failing command or blocker has changed. Treat this as a possible "
        "multi-defect repair path, not proof of convergence. Before another "
        "repair, reassess the complete remaining path against live time and "
        "valid evidence. Update the plan when scope or priorities should "
        "change. The model may continue repair, narrow scope, close the "
        "attempt, defer, stop, or proceed to a non-paper report, but must "
        "explain why the chosen path fits and must not use unvalidated "
        "results downstream."
    )


__all__ = [
    "FailureRecord",
    "EscalationDecision",
    "evaluate_failures",
    "adaptive_replan_hint",
    "SUGGEST_AT",
    "FORCE_AT",
    "ESCALATE_AT",
]
