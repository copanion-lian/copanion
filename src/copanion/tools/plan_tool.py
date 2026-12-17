"""plan_task tool — lets the agent create and update a dynamic task plan.

The tool writes directly to a ``TaskPlan`` object stored on the ``Agent``
instance.  Because the plan is injected into LLM context every turn, the
tool output itself is kept minimal (just a confirmation).
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from loguru import logger

from copanion.core.agent import Tool
from copanion.core.plan import PlanEvidence, PlanStep, TaskPlan

if TYPE_CHECKING:
    pass  # Agent imported at runtime to avoid circular dependency

_PLAN_CONTEXT_LOCATION = "Active Context > Plan Status"


# Common English stopwords plus plan-template filler that don't
# carry semantic weight when matching a step description against tool
# calls. Kept short on purpose — the goal is to drop generic glue
# words, not to do real NLP.
_STEP_STOPWORDS: frozenset = frozenset({
    "the", "a", "an", "and", "or", "of", "for", "to", "in", "on",
    "at", "is", "are", "be", "with", "from", "by", "as", "into",
    "this", "that", "these", "those", "it", "its", "their", "user",
    "page", "pages", "step", "steps", "task", "tasks", "result",
    "results", "content", "data", "ok", "first", "next", "then",
    "finally", "ensure", "verify", "check", "make", "sure", "wait",
    "continue", "provide", "provided", "current", "available",
})

# Look back at most this many recent tool calls when checking whether
# a step description is substantiated by the agent's action history.
# The plan tool itself accounts for several of the most-recent slots,
# so we want a window that covers the realistic span of "tool work
# the agent did since the last plan_task call".
_ACTION_HISTORY_WINDOW: int = 30


def _legacy_stage_order(name: str) -> Optional[int]:
    """Return an old ordinal stage number from names like ``03-search``."""
    import re as _re

    match = _re.match(r"^(\d{2})-", str(name))
    return int(match.group(1)) if match else None


def _mentions_stage(description: str, stage_name: str) -> bool:
    """Return True if ``description`` references a workflow stage.

    Semantic stage names are matched directly. Legacy ordinal stage
    references ("Stage 3", "03-search") remain accepted at the boundary
    for old skill prose.
    """
    import re as _re

    if stage_name and _re.search(
        rf"(?<![A-Za-z0-9_-]){_re.escape(stage_name)}(?![A-Za-z0-9_-])",
        description,
        flags=_re.IGNORECASE,
    ):
        return True
    stage_order = _legacy_stage_order(stage_name)
    if stage_order is None:
        return False
    pattern = rf"(?:[Ss]tage\s+0?{stage_order}\b|\b{stage_order:02d}-)"
    return bool(_re.search(pattern, description))


def _stage_description_substantiated(
    description: str,
    activated_stages: List[str],
) -> bool:
    """Return True if a plan step's stage reference was actually activated."""
    return any(_mentions_stage(description, stage) for stage in activated_stages)

def _matches_workflow_step(description: str, step: Dict[str, Any]) -> bool:
    skill = str(step.get("skill") or "")
    return _mentions_stage(description, skill)


def _projected_workflow_steps(workflow: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return workflow rows selected for the public task-plan projection."""
    steps = [
        step for step in (workflow.get("steps") or []) if isinstance(step, dict)
    ]
    metadata = workflow.get("workflow") or {}
    if not isinstance(metadata, dict):
        return steps
    planned = metadata.get("planned_stages")
    if not isinstance(planned, list):
        return steps
    planned_ids = {str(stage) for stage in planned if str(stage).strip()}
    return [step for step in steps if str(step.get("skill") or "") in planned_ids]


def normalize_plan_steps_from_workflow(
    raw_steps: List[dict], workflow: Dict[str, Any]
) -> int:
    """Mirror unambiguous canonical workflow status into plan-step dictionaries."""
    workflow_steps = _projected_workflow_steps(workflow)
    normalized = 0
    for raw_step in raw_steps:
        changed = False
        description = str(raw_step.get("description") or "")
        matches = [
            step for step in workflow_steps
            if _matches_workflow_step(description, step)
        ]
        if len(matches) != 1:
            continue
        workflow_step = matches[0]
        status = str(workflow_step.get("status") or "todo").lower()
        if status == "skip":
            status = "skipped"
        if status not in {"todo", "doing", "done", "skipped"}:
            continue
        if raw_step.get("status") != status:
            raw_step["status"] = status
            changed = True
        result = str(workflow_step.get("result") or "").strip()
        if result and status in {"done", "skipped"}:
            if raw_step.get("result") != result:
                raw_step["result"] = result
                changed = True
        elif status in {"todo", "doing"} and "result" in raw_step:
            raw_step.pop("result", None)
            changed = True
        if status == "done":
            evidence = raw_step.setdefault("evidence", [])
            ref = str(workflow_step.get("skill") or "")
            if not any(
                isinstance(item, dict)
                and item.get("type") == "stage_activated"
                and item.get("ref") == ref
                for item in evidence
            ):
                evidence.append({
                    "type": "stage_activated",
                    "ref": ref,
                    "timestamp": time.time(),
                    "summary": "Mirrored from canonical workflow state",
                })
                changed = True
        if changed:
            normalized += 1
    return normalized


def plan_is_canonical_workflow_projection(
    raw_steps: List[dict], workflow: Dict[str, Any]
) -> bool:
    """Return whether every canonical workflow row has one distinct plan row."""
    workflow_steps = _projected_workflow_steps(workflow)
    if len(raw_steps) != len(workflow_steps) or not workflow_steps:
        return False
    matched_skills: list[str] = []
    for raw_step in raw_steps:
        description = str(raw_step.get("description") or "")
        matches = [
            step for step in workflow_steps
            if _matches_workflow_step(description, step)
        ]
        if len(matches) != 1:
            return False
        matched_skills.append(str(matches[0].get("skill") or ""))
    expected = [str(step.get("skill") or "") for step in workflow_steps]
    return len(set(matched_skills)) == len(expected) and matched_skills == expected


def canonical_plan_steps_from_workflow(workflow: Dict[str, Any]) -> List[dict]:
    """Build stable plan rows from the durable orchestrator workflow."""
    rows: List[dict] = []
    for index, step in enumerate(_projected_workflow_steps(workflow), start=1):
        skill = str(step.get("skill") or step.get("id") or f"stage-{index}")
        detail = str(step.get("description") or "").strip()
        status = str(step.get("status") or "todo").lower()
        if status == "skip":
            status = "skipped"
        if status not in {"todo", "doing", "done", "skipped"}:
            status = "todo"
        row: dict[str, Any] = {
            "id": index,
            "description": f"{skill}: {detail}" if detail else skill,
            "status": status,
        }
        result = str(step.get("result") or "").strip()
        if result and status in {"done", "skipped"}:
            row["result"] = result
        rows.append(row)
    return rows


def _step_keywords(description: str) -> List[str]:
    """Extract content words from a plan step description.

    Filters out short tokens (<3 chars), pure-numeric tokens, and the
    stopword list above. Returns a deduplicated lowercase list,
    preserving the order of first occurrence.
    """
    import re as _re

    seen: Dict[str, None] = {}
    for token in _re.findall(r"[A-Za-z][A-Za-z0-9_-]+", description):
        t = token.lower()
        if len(t) < 3 or t in _STEP_STOPWORDS or t.isdigit():
            continue
        seen.setdefault(t)
    return list(seen.keys())


def _step_substantiated_by_history(
    description: str,
    action_history: List[Dict[str, Any]],
    *,
    window: int = _ACTION_HISTORY_WINDOW,
    min_overlap: int = 1,
) -> bool:
    """Return True if recent tool calls plausibly carried out the step.

    We scan the last ``window`` entries of ``action_history`` for a
    tool call whose name OR a snippet of the input/output overlaps the
    step description's content keywords by ``min_overlap`` or more.
    The check is intentionally generous: the goal is to detect
    "obvious tool work happened" not to forensically verify it.
    """
    keywords = _step_keywords(description)
    if not keywords:
        # No content words to match against — fall back to "any tool
        # call in the window" so a step like "Take a screenshot" with
        # only stopwords still substantiates when ``screenshot`` ran.
        return any(
            isinstance(entry, dict)
            and entry.get("success") is not False
            and not entry.get("error")
            for entry in action_history[-window:]
        )

    keyword_set = set(keywords)
    for entry in reversed(action_history[-window:]):
        if not isinstance(entry, dict):
            continue
        if entry.get("success") is False or entry.get("error"):
            continue
        haystack_parts: List[str] = []
        name = entry.get("tool_name") or ""
        if isinstance(name, str):
            haystack_parts.append(name.replace("_", " "))
        tool_input = entry.get("tool_input")
        if isinstance(tool_input, dict):
            for v in tool_input.values():
                if isinstance(v, str):
                    haystack_parts.append(v[:200])
                elif isinstance(v, (int, float, bool)):
                    haystack_parts.append(str(v))
        elif isinstance(tool_input, str):
            haystack_parts.append(tool_input[:200])
        tool_output = entry.get("tool_output")
        if isinstance(tool_output, str):
            haystack_parts.append(tool_output[:400])
        haystack = " ".join(haystack_parts).lower()
        if not haystack:
            continue
        # Cheap word-boundary-ish substring check: count keyword hits.
        # The substring form catches plurals / morphological variants
        # ("screenshot" matches "screenshots", "navigate" matches
        # "navigation") without bringing in a stemmer.
        hits = sum(1 for kw in keyword_set if kw in haystack)
        if hits >= min_overlap:
            return True
    return False


_ACTION_WORDS = frozenset({
    "run", "execute", "command", "shell", "test", "train", "evaluate",
    "write", "create", "generate", "save", "copy", "artifact", "file",
    "read", "open", "navigate", "click", "search", "fetch", "download",
    "install", "build", "deploy", "start", "wait", "background", "job",
    "model", "metrics", "checkpoint", "report",
})


def _step_needs_positive_evidence(description: str) -> bool:
    return bool(set(_step_keywords(description)) & _ACTION_WORDS)


def _evidence_from_raw_step(raw_step: Dict[str, Any]) -> List[PlanEvidence]:
    evidence: List[PlanEvidence] = []
    for item in raw_step.get("evidence") or []:
        if isinstance(item, dict):
            evidence.append(PlanEvidence.from_dict(item))
    return evidence


def _explicit_evidence_valid(evidence: List[PlanEvidence]) -> bool:
    for ev in evidence:
        if ev.type == "artifact_exists":
            if ev.ref and os.path.exists(ev.ref):
                return True
        elif ev.type in {"tool_success", "job_completed", "stage_activated", "manual_reason"}:
            if ev.ref:
                return True
    return False


def _derived_evidence(
    description: str,
    action_history: List[Dict[str, Any]],
    activated_stages: List[str],
) -> PlanEvidence | None:
    import re as _re

    for stage in activated_stages:
        if _mentions_stage(description, stage):
            return PlanEvidence(
                type="stage_activated",
                ref=stage,
                timestamp=time.time(),
                summary=f"Activated workflow step {stage}",
            )

    for idx, entry in enumerate(reversed(action_history[-_ACTION_HISTORY_WINDOW:])):
        if not isinstance(entry, dict):
            continue
        if entry.get("success") is False or entry.get("error"):
            continue
        if _step_substantiated_by_history(description, [entry], window=1):
            tool_name = entry.get("tool_name") or "tool"
            output = entry.get("tool_output") or ""
            return PlanEvidence(
                type="tool_success",
                ref=f"action_history:-{idx + 1}:{tool_name}",
                timestamp=time.time(),
                summary=output[:200] if isinstance(output, str) else None,
            )
    return None


class PlanTaskTool(Tool):
    """Create or update a task plan.

    The agent calls this tool to:
    - Create an initial plan (provide *goal* + *steps*)
    - Update step statuses and results (provide *steps* with updated fields)
    - Add new steps (include them in the *steps* array)

    Updates may send only changed step fields. Merge patches into the current
    plan before applying the same authoritative-state validation as full lists.
    """

    def __init__(
        self,
        get_plan: Any,
        set_plan: Any,
        get_skill_stages: Any = None,
        get_activated_stages: Any = None,
        get_action_history: Any = None,
        get_blocked_stage: Any = None,
        get_workflow_status: Any = None,
    ):
        """
        Args:
            get_plan: Callable that returns the current TaskPlan or None.
            set_plan: Callable(TaskPlan) that stores the plan on the agent.
            get_skill_stages: Optional callable that returns a sorted list of
                ALL workflow stage skill names defined by the active
                multi-stage skill (e.g., ['research-topic-init',
                'research-paper-draft', ...]), or an empty list otherwise.
                Used to validate that a new plan references the skill's
                stages.
            get_activated_stages: Optional callable that returns the set of
                stage sub-skill names that have actually been activated
                during this run.  Used to validate todo→done transitions:
                a step claiming completion of a workflow stage requires that
                stage to have been visited. If omitted, falls back to
                ``get_skill_stages`` for backward compatibility.
            get_action_history: Optional callable that returns the agent's
                tool-call history (list of dicts with ``tool_name``,
                ``tool_input``, ``tool_output``).  Used to substantiate
                batched ``todo → done`` transitions for non-skill tasks:
                if the recent action history shows tool calls whose name
                or output matches the step's keywords, the transition is
                allowed.  Without this hook, free-form (non-stage) plans
                always require stepwise ``todo → doing → done`` updates.
        """
        self._get_plan = get_plan
        self._set_plan = set_plan
        self._get_skill_stages = get_skill_stages
        self._get_activated_stages = get_activated_stages
        self._get_action_history = get_action_history
        self._get_blocked_stage = get_blocked_stage
        self._get_workflow_status = get_workflow_status
        # Fingerprint of the last plan payload the tool accepted.
        # Used to debounce no-op re-emissions where the agent calls
        # ``plan_task`` with bit-for-bit identical (goal, steps) after
        # every successful tool — a pattern that, in trajectory
        # analysis, has accounted for up to ~45% of all tool calls in
        # a single run with zero behavioural change per call.
        self._last_fingerprint: Optional[str] = None
        # Telemetry counter so we can see in logs how many no-ops the
        # debounce actually swallowed between meaningful updates.
        self._noop_count_since_change: int = 0

    @property
    def name(self) -> str:
        return "plan_task"

    @property
    def description(self) -> str:
        return (
            "Create or update a task plan for multi-step tasks. "
            "Call once to create a plan (provide goal + steps), then call again "
            "with step_updates to send only changed fields for existing step IDs. "
            "Do not resend unchanged steps or make unchanged updates. The full "
            "current plan is provided in the trailing Active Context. "
            "Record observed outcomes in result, not promises such as 'editing now'. "
            "Keep intended actions in the step description and concrete blockers in "
            "blocked_reason. Do not repeatedly reword an unchanged intention as progress. "
            "Plan text cannot introduce user restrictions or relax acceptance criteria. "
            "Tip: you can call plan_task alongside other tools in the same turn "
            "to update progress without wasting a turn. "
            "Note: mark a step 'skipped' only when you have evidence it is unnecessary "
            "(e.g., a prior step made it redundant) or after an actual attempt showed it is infeasible. "
            "Do not skip action steps based on untested assumptions. "
            "For plans that delegate several substantial sub-tasks to subagents "
            "and then produce a final artifact or decision, include a generic "
            "synthesis step before final writing (for example, integrate the "
            "subagent outputs and check coverage gaps)."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        # Azure rejects root combinators; execute validates the alternative payloads.
        schema = {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "string",
                    "description": (
                        "One-line summary of the overall task. "
                        "Required when creating a new plan; optional on updates."
                    ),
                },
                "steps": {
                    "type": "array",
                    "description": (
                        "Complete list of plan steps. Each step: "
                        '{id: number, description: string, status: "todo"|"doing"|"done"|"skipped", result?: string}. '
                        "Use for creation or structural replacement/additions. "
                        "Prefer step_updates for changes to existing steps."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer", "description": "Step number (sequential from 1)"},
                            "description": {"type": "string", "description": "Short action label"},
                            "status": {
                                "type": "string",
                                "enum": ["todo", "doing", "done", "skipped"],
                                "description": "Step status",
                            },
                            "result": {
                                "type": "string",
                                "description": (
                                    "Observed outcome, not a future intention or announcement. "
                                    "Use when marking done (what was achieved) "
                                    "or skipped (WHY it is being skipped — required for skips)."
                                ),
                            },
                            "evidence": {
                                "type": "array",
                                "description": (
                                    "Optional evidence records supporting a done step. "
                                    "Each item: {type, ref, timestamp?, summary?}."
                                ),
                                "items": {"type": "object"},
                            },
                            "blocked_reason": {
                                "type": "string",
                                "description": "Why the step is blocked, if known.",
                            },
                        },
                        "required": ["id", "description", "status"],
                    },
                },
            },
            "required": [],
        }
        schema["properties"]["step_updates"] = {
            "type": "array",
            "minItems": 1,
            "description": (
                "Update existing steps by ID, including only changed fields, "
                'e.g. [{"id": 2, "status": "doing"}]. Omitted fields and steps '
                "are preserved. Requires an existing plan; do not combine with steps."
            ),
            "items": {
                **schema["properties"]["steps"]["items"],
                "required": ["id"],
                "additionalProperties": False,
            },
        }
        return schema

    async def execute(self, **kwargs) -> str:
        goal: Optional[str] = kwargs.get("goal")
        raw_steps: List[dict] = kwargs.get("steps", [])

        plan = self._get_plan()
        previous_steps = {step.id: step.to_dict() for step in plan.steps} if plan else {}
        if "step_updates" in kwargs:
            if "steps" in kwargs:
                return json.dumps({"status": "error", "message": "Use either steps or step_updates, not both."})
            if plan is None:
                return json.dumps({"status": "error", "message": "Create a plan with steps before using step_updates."})
            updates = kwargs["step_updates"]
            if not isinstance(updates, list) or not updates:
                return json.dumps({"status": "error", "message": "step_updates must be a nonempty array."})
            merged = {step.id: step.to_dict() for step in plan.steps}
            seen = set()
            allowed = {"id", "description", "status", "result", "evidence", "blocked_reason"}
            for update in updates:
                if not isinstance(update, dict) or set(update) - allowed:
                    return json.dumps({"status": "error", "message": "Each step update must contain only supported step fields."})
                step_id = update.get("id")
                if isinstance(step_id, bool) or not isinstance(step_id, int) or step_id not in merged:
                    return json.dumps({"status": "error", "message": "Each step update must name an existing integer step ID."})
                if step_id in seen:
                    return json.dumps({"status": "error", "message": f"Duplicate step update for ID {step_id}."})
                if "status" in update and (
                    not isinstance(update["status"], str)
                    or update["status"] not in {"todo", "doing", "done", "skipped"}
                ):
                    return json.dumps({"status": "error", "message": f"Invalid status for step {step_id}."})
                for field in ("description", "result", "blocked_reason"):
                    if field in update and not isinstance(update[field], str):
                        return json.dumps({"status": "error", "message": f"{field} must be a string."})
                if "evidence" in update and (
                    not isinstance(update["evidence"], list)
                    or not all(isinstance(item, dict) for item in update["evidence"])
                ):
                    return json.dumps({"status": "error", "message": "evidence must be an array of records."})
                seen.add(step_id)
                merged[step_id].update(update)
            raw_steps = [merged[step.id] for step in plan.steps]

        if not raw_steps:
            return json.dumps({"status": "error", "message": "steps or step_updates array is required"})

        notes = []  # Accumulated warnings/notes to include in the response

        # ── Debounce: skip when this call is bit-for-bit identical
        # to the previous accepted update. The agent commonly emits
        # an unchanged plan_task after every successful tool call;
        # the full path through this method runs ~10 validators and
        # re-renders the plan into LLM context, with zero behaviour
        # change. The fingerprint compares the normalised payload
        # (sorted JSON over goal + steps), so an unchanged status
        # update is debounced and any genuine change — even a single
        # ``"todo" -> "doing"`` transition — bypasses the cache and
        # goes through the full path.
        workflow_status = None
        if self._get_workflow_status:
            try:
                workflow_status = self._get_workflow_status() or {}
            except Exception:
                workflow_status = {}
        if plan is not None:
            fp = self._compute_fingerprint(goal or plan.goal, raw_steps, workflow_status)
            if fp and fp == self._last_fingerprint:
                self._noop_count_since_change += 1
                logger.debug(
                    "plan_task: no-op (identical payload to previous call; "
                    f"#{self._noop_count_since_change} since last change)"
                )
                done_count = sum(
                    1 for s in plan.steps if s.status in ("done", "skipped")
                )
                return json.dumps({
                    "status": "ok",
                    "noop": True,
                    "changed_step_ids": [],
                    "progress": f"{done_count}/{len(plan.steps)} done",
                    "plan_location": _PLAN_CONTEXT_LOCATION,
                })

        if plan is None:
            # Creating a new plan — no work has been done yet.
            # If steps are pre-marked as "done", silently reset them to
            # "todo" rather than hard-rejecting.  The agent sometimes marks
            # the skill-activation step as "done" which is understandable
            # but misleading for progress tracking.
            pre_done = [s for s in raw_steps if s.get("status") == "done"]
            if pre_done:
                for s in pre_done:
                    s["status"] = "todo"
                notes.append(
                    f"Note: {len(pre_done)} step(s) were pre-marked 'done' "
                    f"and have been reset to 'todo'. Mark them 'done' only "
                    f"after completing the actual work."
                )

            # When a multi-stage skill is active, validate that the plan
            # references the skill's stages. The agent sometimes ignores
            # stage-based pipelines and creates a generic plan. Check that
            # at least SOME step descriptions mention semantic stage names
            # (legacy "Stage N" / "NN-" references also count). This catches the
            # common failure mode where the agent creates a 3-4 step generic
            # plan instead of a stage-aligned pipeline.
            if self._get_skill_stages:
                stages = self._get_skill_stages()
                if stages:
                    import re as _re
                    step_descs = " ".join(s.get("description", "") for s in raw_steps)
                    mentioned = {
                        stage for stage in stages
                        if _mentions_stage(step_descs, stage)
                    }
                    if len(mentioned) < min(2, len(stages)):
                        stage_list = ", ".join(stages)
                        notes.append(
                            f"Warning: A multi-stage skill is active with "
                            f"stages: {stage_list}. Your plan only references "
                            f"{len(mentioned)} stage(s). Consider updating "
                            f"your plan to follow the skill's stage pipeline "
                            f"(e.g., semantic skill names such as "
                            f"'research-topic-init')."
                        )

            if not goal:
                goal = "Task plan"
            plan = TaskPlan(goal=goal, steps=[])
            logger.info(f"Task plan created: '{goal}' with {len(raw_steps)} steps")
        else:
            # Updating existing plan
            if goal:
                plan.goal = goal

            # Guard against plan shrinkage: if the agent sends drastically fewer
            # steps than the current plan, it may be replacing the master plan
            # with a sub-task plan (for example, replacing a full workflow with
            # a single-step revision plan). This loses track of incomplete steps
            # and tricks the completion check into accepting 3/3 as "all done".
            #
            # If the new step count is less than half the old AND the old plan
            # had incomplete steps, reject the replacement and ask the agent to
            # send the full plan.
            old_total = len(plan.steps)
            new_total = len(raw_steps)
            old_incomplete = sum(1 for s in plan.steps if s.status in ("todo", "doing"))
            if old_total > 0 and new_total < old_total and old_incomplete > 0:
                # The agent is shrinking the plan while work remains.
                # ALWAYS block: the agent must send the full plan with all
                # steps when updating.  Dropping steps (whether sub-task
                # replacements or subset copies) causes premature completion.
                logger.warning(
                    f"Plan shrinkage blocked: agent sent {new_total} steps "
                    f"but existing plan has {old_total} steps with "
                    f"{old_incomplete} incomplete."
                )
                return json.dumps({
                    "status": "error",
                    "message": (
                        f"Cannot reduce the plan from {old_total} to {new_total} "
                        f"steps while {old_incomplete} steps are still incomplete. "
                        f"Send the FULL plan with ALL {old_total} steps with "
                        f"updated statuses."
                    ),
                    "progress": plan.progress_summary(),
                    "plan_location": _PLAN_CONTEXT_LOCATION,
                })
            if old_total >= 3 and new_total < old_total and old_incomplete == 0:
                # The plan is already complete, so a late one-step "summary"
                # plan does not create a premature-completion risk. It does,
                # however, destroy the durable evidence that long-horizon
                # runtime monitors inspect after finalization. Keep the
                # completed plan intact and report success with a warning so
                # the agent can continue to final answer without polluting the
                # persisted plan.
                logger.warning(
                    f"Completed plan shrink ignored: agent sent {new_total} "
                    f"steps but existing completed plan has {old_total} steps."
                )
                return json.dumps({
                    "status": "ok",
                    "message": (
                        f"Ignored request to reduce the completed plan from "
                        f"{old_total} to {new_total} steps. The existing "
                        "completed plan was preserved for durable progress "
                        "tracking. To add follow-up work, send the full "
                        "existing plan plus appended new steps."
                    ),
                    "progress": plan.progress_summary(),
                    "plan_location": _PLAN_CONTEXT_LOCATION,
                })

        if self._get_workflow_status:
            workflow = workflow_status if isinstance(workflow_status, dict) else {}
            normalized = normalize_plan_steps_from_workflow(raw_steps, workflow)
            if normalized:
                notes.append(
                    f"Normalized {normalized} workflow-aligned plan step(s) "
                    "from canonical orchestrator state."
                )
            workflow_steps = workflow.get("steps") or []
            incomplete_workflow_steps = [
                step for step in workflow_steps
                if str(step.get("status") or "todo").lower()
                not in {"done", "skip", "skipped"}
            ]
            plan_is_terminal = all(
                str(step.get("status") or "todo").lower()
                in {"done", "skipped"}
                for step in raw_steps
            )
            if workflow_steps and incomplete_workflow_steps and plan_is_terminal:
                count = len(incomplete_workflow_steps)
                return json.dumps({
                    "status": "error",
                    "message": (
                        "Cannot mark the overall plan complete while the canonical "
                        f"workflow still has {count} incomplete step"
                        f"{'s' if count != 1 else ''}. Keep the plan active and "
                        "continue from canonical workflow state."
                    ),
                    "progress": plan.progress_summary(),
                    "plan_location": _PLAN_CONTEXT_LOCATION,
                })

        # Replace steps with the authoritative list from the agent
        # But first, check for fabricated progress and mass-skipping.
        #
        # Key insight: legitimate work transitions todo → doing → done.
        # Fabrication jumps todo → done (the agent never started the step).
        # We block any todo→done transition — the agent must mark a step
        # "doing" before it can mark it "done".  Steps already "doing" can
        # be marked "done" freely (that's normal completion).
        if plan.steps:
            old_step_statuses = {s.id: s.status for s in plan.steps}
            newly_skipped = []  # (description, has_reason) tuples
            todo_to_done = []  # steps jumping from todo straight to done
            strict_raw = os.environ.get("PLAN_EVIDENCE_STRICT")
            if strict_raw is None:
                try:
                    from copanion.utils.config import get_settings
                    strict_evidence = bool(getattr(get_settings(), "plan_evidence_strict", True))
                except Exception:
                    strict_evidence = True
            else:
                strict_evidence = strict_raw.lower() not in {"0", "false", "no", "off"}
            for rs in raw_steps:
                step_id = rs.get("id")
                new_status = rs.get("status", "")
                old_status = old_step_statuses.get(step_id, "")
                if new_status == "done" and self._get_blocked_stage:
                    try:
                        blocked = self._get_blocked_stage() or {}
                    except Exception:
                        blocked = {}
                    blocked_stage = str(blocked.get("stage") or "")
                    if blocked_stage:
                        import re as _re_block
                        desc = rs.get("description", f"Step {step_id}")
                        m = _re_block.search(r'[Ss]tage\s+(\d{1,2})', desc)
                        mentions_blocked = (
                            blocked_stage in desc
                            or (
                                m is not None
                                and blocked_stage.startswith(f"{int(m.group(1)):02d}-")
                            )
                        )
                        if mentions_blocked:
                            return json.dumps({
                                "status": "error",
                                "message": (
                                    f"Cannot mark step {step_id} done because "
                                    f"stage {blocked_stage} is blocked by the "
                                    "completion validator. Fix the validator "
                                    "predicate and successfully deactivate the "
                                    "stage before marking this plan step done."
                                ),
                                "blocked_stage": blocked_stage,
                                "validator_message": str(blocked.get("message") or "")[:1000],
                                "progress": plan.progress_summary(),
                                "plan_location": _PLAN_CONTEXT_LOCATION,
                            })
                if new_status == "skipped" and old_status in ("todo", "doing"):
                    reason = (rs.get("result") or "").strip()
                    newly_skipped.append((rs.get("description", f"Step {step_id}"), bool(reason)))
                elif new_status == "done" and old_status == "todo":
                    todo_to_done.append(rs.get("description", f"Step {step_id}"))
                if new_status == "skipped" and old_status in ("todo", "doing"):
                    reason = (rs.get("result") or "").strip()
                    if not reason:
                        return json.dumps({
                            "status": "error",
                            "message": (
                                f"Cannot mark step {step_id} as skipped without a "
                                "non-empty result explaining why."
                            ),
                            "progress": plan.progress_summary(),
                            "plan_location": _PLAN_CONTEXT_LOCATION,
                        })

            if len(newly_skipped) > 2:
                # Allow mass-skips ONLY if every skipped step has a reason.
                # This distinguishes thoughtful plan adjustment ("earlier results
                # made stages 10-13 redundant because...") from lazy skipping.
                without_reason = [desc for desc, has_reason in newly_skipped if not has_reason]
                if without_reason:
                    logger.warning(
                        f"Mass-skip blocked: {len(newly_skipped)} skips, "
                        f"{len(without_reason)} lack reasons: {without_reason[:3]}"
                    )
                    return json.dumps({
                        "status": "error",
                        "message": (
                            f"You are trying to skip {len(newly_skipped)} steps at once. "
                            f"This is allowed only if EVERY skipped step has a 'result' "
                            f"field explaining WHY it should be skipped. "
                            f"{len(without_reason)} step(s) are missing reasons: "
                            f"{', '.join(without_reason[:5])}. "
                            f"Add a reason for each skip, or work on the steps instead."
                        ),
                        "progress": plan.progress_summary(),
                        "plan_location": _PLAN_CONTEXT_LOCATION,
                    })
                else:
                    logger.info(
                        f"Mass-skip allowed ({len(newly_skipped)} steps) — all have reasons: "
                        f"{[desc for desc, _ in newly_skipped[:3]]}"
                    )

            # Block mass-fabrication: marking MULTIPLE steps as "done" that were
            # never "doing" is the hallmark of hallucinated progress (agent claims
            # "Completed in earlier run" for steps it never touched).  A single
            # todo→done is allowed — the agent may legitimately do work and mark
            # it done in one update.  Two or more is suspicious — BUT we allow
            # it if the corresponding skill stages were actually ACTIVATED (the
            # executor tracks activated stages, which is ground truth — merely
            # having the stage *defined* in the skill is NOT enough).
            if len(todo_to_done) >= 2:
                # Two substantiation paths exist:
                #   1. Skill-stage match: the step description names a
                #      "Stage N" that the executor confirms was activated.
                #   2. Action-history match: the agent's recent tool
                #      calls plausibly carried out the step.  The check
                #      compares step keywords (verbs/nouns) against the
                #      tool name and a snippet of the tool output.
                # A step that satisfies *either* path is treated as
                # substantiated.  Only when 2+ steps fail BOTH paths do
                # we reject — preserving the anti-hallucination guard
                # while removing the bookkeeping tax for routine
                # tool-driven work (e.g., browsing).
                if self._get_activated_stages:
                    try:
                        _activated_stages = list(self._get_activated_stages() or [])
                    except Exception:
                        _activated_stages = []
                else:
                    # Fallback: treat all defined stages as "activated".
                    # This is the OLD permissive behavior — strongly prefer
                    # passing get_activated_stages.
                    _activated_stages = (
                        self._get_skill_stages() if self._get_skill_stages else []
                    )

                _action_history: List[Dict[str, Any]] = []
                if self._get_action_history:
                    try:
                        _action_history = list(self._get_action_history() or [])
                    except Exception:
                        _action_history = []

                _unsubstantiated = []
                by_desc = {rs.get("description", f"Step {rs.get('id')}"): rs for rs in raw_steps}
                for desc in todo_to_done:
                    raw = by_desc.get(desc, {})
                    explicit = _evidence_from_raw_step(raw)
                    if _explicit_evidence_valid(explicit):
                        continue
                    # Path 1: workflow-stage substantiation.
                    if _stage_description_substantiated(desc, _activated_stages):
                        continue
                    # Path 2: action-history-substantiation.
                    if _action_history and _step_substantiated_by_history(
                        desc, _action_history
                    ):
                        continue
                    _unsubstantiated.append(desc)

                if len(_unsubstantiated) >= 2:
                    logger.warning(
                        f"Mass todo→done blocked: agent tried to mark {len(todo_to_done)} "
                        f"steps done without starting them: {todo_to_done[:3]}"
                    )
                    return json.dumps({
                        "status": "error",
                        "message": (
                            f"Cannot mark {len(_unsubstantiated)} steps as 'done' that "
                            f"were never started (still 'todo'). "
                            f"You must mark each step 'doing' first, complete the actual "
                            f"work, then mark it 'done'. Work through steps one at a time. "
                            f"Alternatively, if you have genuinely completed these steps, "
                            f"update them one at a time in separate plan_task calls."
                        ),
                        "progress": plan.progress_summary(),
                        "plan_location": _PLAN_CONTEXT_LOCATION,
                    })
                else:
                    logger.info(
                        f"Allowing mass todo→done ({len(todo_to_done)} steps) — "
                        f"transitions substantiated by skill stages or action history"
                    )

            if strict_evidence:
                if self._get_activated_stages:
                    try:
                        _activated_stages = list(self._get_activated_stages() or [])
                    except Exception:
                        _activated_stages = []
                else:
                    _activated_stages = (
                        self._get_skill_stages() if self._get_skill_stages else []
                    )
                _action_history = []
                if self._get_action_history:
                    try:
                        _action_history = list(self._get_action_history() or [])
                    except Exception:
                        _action_history = []

                for rs in raw_steps:
                    step_id = rs.get("id")
                    new_status = rs.get("status", "")
                    old_status = old_step_statuses.get(step_id, "")
                    if new_status != "done" or old_status not in ("todo", "doing"):
                        continue
                    desc = rs.get("description", f"Step {step_id}")
                    explicit = _evidence_from_raw_step(rs)
                    if _explicit_evidence_valid(explicit):
                        continue
                    derived = _derived_evidence(desc, _action_history, _activated_stages)
                    if derived is not None:
                        rs.setdefault("evidence", []).append(derived.to_dict())
                        continue
                    result_reason = (rs.get("result") or "").strip()
                    if result_reason and not _step_needs_positive_evidence(desc):
                        rs.setdefault("evidence", []).append(PlanEvidence(
                            type="manual_reason",
                            ref=f"plan_step:{step_id}",
                            timestamp=time.time(),
                            summary=result_reason[:200],
                        ).to_dict())
                        continue
                    logger.warning(
                        f"Plan transition rejected for step {step_id}: done without evidence"
                    )
                    return json.dumps({
                        "status": "error",
                        "message": (
                            f"Cannot mark step {step_id} as done without positive evidence. "
                            "Attach evidence (tool_success, artifact_exists, job_completed, "
                            "stage_activated, or manual_reason for reasoning-only steps) "
                            "or complete the action first."
                        ),
                        "progress": plan.progress_summary(),
                        "plan_location": _PLAN_CONTEXT_LOCATION,
                    })

        plan.update_from_steps(raw_steps)
        self._set_plan(plan)

        done_count = sum(1 for s in plan.steps if s.status in ("done", "skipped"))
        total = len(plan.steps)

        # Cache the accepted payload's fingerprint so the next
        # bit-for-bit identical call is debounced at the top of
        # ``execute()``. We hash the post-mutation raw_steps (and the
        # plan's resolved goal, since the agent can omit ``goal`` on
        # updates) so the comparison key matches what the next call
        # will produce.
        new_fp = self._compute_fingerprint(plan.goal, raw_steps, workflow_status)
        if new_fp:
            self._last_fingerprint = new_fp
            self._noop_count_since_change = 0

        result = {
            "status": "ok",
            "progress": f"{done_count}/{total} done",
            "changed_step_ids": [step.id for step in plan.steps
                                 if previous_steps.get(step.id) != step.to_dict()],
            "plan_location": _PLAN_CONTEXT_LOCATION,
        }
        # Attach any notes accumulated during plan creation (pre-done
        # step resets, stage-reference warnings, etc.).
        if notes:
            result["notes"] = " | ".join(notes)
        return json.dumps(result)

    @staticmethod
    def _compute_fingerprint(
        goal: Optional[str],
        raw_steps: List[dict],
        workflow_status: Any = None,
    ) -> str:
        """Deterministic hash of a plan payload.

        Used by the debounce check at the top of :meth:`execute` to
        recognise identical re-emissions. Two calls with the same
        ``(goal, steps)`` produce the same fingerprint regardless of
        dict key order in the LLM's tool-call JSON.

        Returns an empty string when the payload can't be serialised
        (which falls back to "no debounce" — safe).
        """
        import hashlib

        def _norm_step(s: dict) -> dict:
            return {
                "id": s.get("id"),
                "description": (s.get("description") or "").strip(),
                "status": s.get("status") or "",
                "result": (s.get("result") or "").strip(),
                "blocked_reason": (s.get("blocked_reason") or "").strip(),
                "evidence": s.get("evidence") or [],
            }

        payload = {
            "goal": (goal or "").strip(),
            "steps": [_norm_step(s) for s in (raw_steps or [])],
            "workflow": workflow_status or {},
        }
        try:
            blob = json.dumps(
                payload,
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            )
        except (TypeError, ValueError):
            return ""
        return hashlib.md5(blob.encode("utf-8")).hexdigest()
