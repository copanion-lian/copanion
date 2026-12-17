"""Self-reflection: a small, dedicated completion judge.

The agent loop and skill machinery only need a yes/no completion verdict plus,
when "no", a concrete next action. This module provides that as a *dedicated,
self-contained object* with an explicit input/output contract — instead of a
large policy tangled into ``agent.py``.

Design (deliberately simple):

- **Input is a bounded snapshot** (:class:`ReflectionInput`): the user's task,
  the candidate final response, a few recent conversation turns, a truncated
  trace of the most recent tool calls + results, and the environment's
  deterministic feedback (HARD / SOFT validator messages).
- **Output is a verdict** (:class:`ReflectionOutput`): ``is_complete`` plus an
  optional ``next_action`` (and an optional recovery ``memory_query``).
- **The LLM judge is the final semantic guard when invoked.** Owning workflow
    transition gates may enforce deterministic HARD blocks before reflection.
    HARD feedback included in a task-level reflection is strong evidence and may
    be overridden only after assessing every labeled blocker separately and
    citing concrete evidence. SOFT blocks remain advisory.

The heavy lifting of *gathering* the input from live agent state lives in the
adapter (:mod:`copanion.core.completion.adapter`), keeping this service
focused on the decision itself.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, List, Mapping, Optional, Sequence

from loguru import logger

from copanion.utils.json_repair import robust_json_parse
from copanion.core.completion.review_log import ReviewLog
from copanion.tools.file.tools import ReadFileTool


# ── Markers ───────────────────────────────────────────────────────────────

#: Substring a skill validator uses to mark high-priority deterministic
#: evidence. Fail-closed workflow transition gates enforce this marker before
#: semantic reflection; task-level reflection may still assess stale feedback.
HARD_BLOCK_MARKER = "HARD BLOCK:"

#: Prefix that tags a next-action as structurally-derived so the agent loop does
#: not charge it against the LLM reflection budget.
PLAN_TAG = "[PLAN]"


class _CompletionJudgeTimeout(Exception):
    """The semantic completion judge exceeded its dedicated deadline."""


def is_hard_block(message: Optional[str]) -> bool:
    """True when *message* is high-priority deterministic blocker evidence."""
    return bool(message) and HARD_BLOCK_MARKER in message


def split_hard_blocks(message: Optional[str]) -> tuple[str, ...]:
    """Split independently emitted HARD blocks without losing continuation text."""
    text = (message or "").strip()
    matches = list(re.finditer(r"(?m)^HARD BLOCK:", text))
    if not matches:
        return (text,) if is_hard_block(text) else ()
    return tuple(
        text[match.start() : matches[index + 1].start()].strip()
        if index + 1 < len(matches)
        else text[match.start() :].strip()
        for index, match in enumerate(matches)
    )


def plan_tag(action: Optional[str]) -> Optional[str]:
    """Prefix *action* with ``[PLAN]`` unless it already carries the tag."""
    text = (action or "").strip()
    if not text:
        return None
    return text if text.startswith(PLAN_TAG) else f"{PLAN_TAG} {text}"


# ── Input / output contract ───────────────────────────────────────────────


@dataclass(frozen=True)
class EnvFeedback:
    """Deterministic feedback from the environment (skill validators).

    ``hard_blocks`` are high-priority contract evidence; ``soft_blocks`` are
    advisory suggestions. The LLM judge weighs both and remains the final guard.
    """

    hard_blocks: Sequence[str] = field(default_factory=tuple)
    soft_blocks: Sequence[str] = field(default_factory=tuple)

    @property
    def has_hard_block(self) -> bool:
        return any((m or "").strip() for m in self.hard_blocks)

    @property
    def first_hard_block(self) -> Optional[str]:
        for m in self.hard_blocks:
            if (m or "").strip():
                return m
        return None

    @classmethod
    def from_validation_message(cls, message: Optional[str]) -> "EnvFeedback":
        """Build feedback from a single validator message string.

        Classifies on the ``HARD BLOCK:`` marker — hard when present, soft
        otherwise. Empty / falsy messages yield empty feedback.
        """
        text = (message or "").strip()
        if not text:
            return cls()
        hard = split_hard_blocks(text)
        if hard:
            return cls(hard_blocks=hard)
        return cls(soft_blocks=(text,))


@dataclass(frozen=True)
class ReflectionInput:
    """Bounded snapshot the judge reasons over.

    All sequence fields are expected to be pre-truncated by the caller; the
    service does light secondary clipping only for prompt safety.
    """

    task: str
    final_response: str
    recent_turns: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    actions: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    env_feedback: EnvFeedback = field(default_factory=EnvFeedback)
    execution_summary: str = ""
    plan_summary: str = ""
    skill_state: str = ""
    skill_criteria: str = ""
    completion_evidence: Sequence[str] = field(default_factory=tuple)
    skill_document: str = ""
    stage_name: str = ""
    workspace: Optional[str] = None
    scope: str = "task"  # "task" | "skill"
    reflection_attempt: int = 1
    max_reflections: int = 2
    steering_notes: Sequence[str] = field(default_factory=tuple)
    is_followup: bool = False
    time_snapshot: Optional[Mapping[str, Any]] = None
    #: Optional compact remaining-budget summary (time / cost). When the task
    #: has a wall-clock or cost budget, this tells the judge how much room is
    #: left, so a deferred-but-feasible revision item can be rejected while
    #: budget remains (honesty alone does not excuse skipping feasible work).
    budget_summary: str = ""


@dataclass(frozen=True)
class ReflectionOutput:
    """The judge's verdict."""

    is_complete: bool
    next_action: Optional[str] = None
    reason: str = ""
    review: str = ""
    memory_query: Optional[str] = None


# ── The service ────────────────────────────────────────────────────────────


class SelfReflection:
    """Decide completion from a :class:`ReflectionInput`.

    Stateless apart from injected providers. Construct once and reuse; every
    decision is independent.
    """

    #: Max ``read_file`` tool round-trips before forcing a verdict.
    MAX_TOOL_LOOPS = 15

    def __init__(
        self,
        *,
        llm_client_provider: Callable[[], Any],
        temperature_provider: Callable[[], float],
        timeout_provider: Optional[Callable[[], float]] = None,
        log_dir_provider: Optional[Callable[[], Optional[str]]] = None,
    ):
        self._get_llm_client = llm_client_provider
        self._get_temperature = temperature_provider
        self._get_timeout_seconds = timeout_provider or (lambda: 300.0)
        self._get_log_dir = log_dir_provider or (lambda: None)

    async def judge(self, inp: ReflectionInput) -> ReflectionOutput:
        """Return a completion verdict for *inp*.

        A single bounded LLM judge call decides. Deterministic HARD blocks are
        high-priority evidence, but the judge remains authoritative. Overriding
        any HARD block requires a separate evidence-backed assessment for every
        labeled blocker.
        """
        timeout = max(0.0, float(self._get_timeout_seconds() or 0.0))
        started_at = time.monotonic()
        logger.info(
            f"Self-reflection judge started (scope={inp.scope}, "
            f"timeout={timeout:g}s, hard_blocks="
            f"{len(inp.env_feedback.hard_blocks)})"
        )
        judge_task: Optional[asyncio.Task] = None
        try:
            if timeout > 0:
                judge_task = asyncio.create_task(self._run_judge(inp))
                done, _ = await asyncio.wait({judge_task}, timeout=timeout)
                if judge_task not in done:
                    judge_task.cancel()
                    await asyncio.wait({judge_task}, timeout=1.0)
                    raise _CompletionJudgeTimeout
                result = judge_task.result()
            else:
                result = await self._run_judge(inp)
            logger.info(
                "Self-reflection judge completed in "
                f"{time.monotonic() - started_at:.1f}s"
            )
            return result
        except _CompletionJudgeTimeout:
            if inp.env_feedback.has_hard_block:
                hard = inp.env_feedback.first_hard_block or ""
                logger.warning(
                    f"Self-reflection judge timed out after {timeout:g}s while a "
                    "HARD block was present; failing closed (incomplete)."
                )
                return ReflectionOutput(
                    is_complete=False,
                    next_action=plan_tag(hard),
                    reason=(
                        f"Reflection judge timed out after {timeout:g}s; "
                        "HARD block stands."
                    ),
                )
            logger.warning(
                f"Self-reflection judge timed out after {timeout:g}s; "
                "accepting response."
            )
            return ReflectionOutput(
                is_complete=True,
                reason=f"Reflection judge timed out after {timeout:g}s.",
            )
        except asyncio.CancelledError:
            if judge_task is not None and not judge_task.done():
                judge_task.cancel()
                await asyncio.wait({judge_task}, timeout=1.0)
            raise
        except Exception as exc:  # never let reflection crash the loop
            if inp.env_feedback.has_hard_block:
                hard = inp.env_feedback.first_hard_block or ""
                logger.warning(
                    f"Self-reflection judge failed ({exc}) while a HARD block was "
                    "present; failing closed (incomplete)."
                )
                return ReflectionOutput(
                    is_complete=False,
                    next_action=plan_tag(hard),
                    reason=f"Reflection judge unavailable; HARD block stands: {exc}",
                )
            logger.warning(f"Self-reflection judge failed ({exc}); accepting response.")
            return ReflectionOutput(
                is_complete=True,
                reason=f"Reflection judge error: {exc}",
            )

    # -- internals ---------------------------------------------------------

    async def _run_judge(self, inp: ReflectionInput) -> ReflectionOutput:
        review_log = ReviewLog(
            workspace=inp.workspace, stage=inp.stage_name, enabled=inp.scope == "skill",
            log_dir=self._get_log_dir(),
        )
        started_at = time.monotonic()
        try:
            result = await self._run_logged_judge(inp, review_log)
            review_log.write(
                "review_completed", verdict=asdict(result),
                duration_seconds=time.monotonic() - started_at,
            )
            return result
        except asyncio.CancelledError:
            review_log.write(
                "review_cancelled", reason="Cancellation or judge deadline exceeded",
                duration_seconds=time.monotonic() - started_at,
            )
            raise
        except Exception as exc:
            review_log.write(
                "review_error", error_type=type(exc).__name__, error=str(exc),
                duration_seconds=time.monotonic() - started_at,
            )
            raise

    async def _run_logged_judge(
        self, inp: ReflectionInput, review_log: ReviewLog
    ) -> ReflectionOutput:
        system_prompt = self._build_system_prompt(inp)
        user_content = self._build_user_content(inp)
        tools = self._build_tools(inp)

        messages: List[Mapping[str, Any]] = [{"role": "user", "content": user_content}]
        llm_client = self._get_llm_client()
        response: Mapping[str, Any] = {}

        async def call_llm(*, tools: Any, round_id: Any) -> Mapping[str, Any]:
            request = dict(
                system_prompt=system_prompt, messages=messages, tools=tools,
                temperature=self._get_temperature(),
            )
            review_log.write("llm_request", round_id=round_id, request=request)
            result = await llm_client.call(**request)
            review_log.write("llm_response", round_id=round_id, response=result)
            return result

        for loop_i in range(self.MAX_TOOL_LOOPS + 1):
            if loop_i == self.MAX_TOOL_LOOPS:
                messages.append({
                    "role": "user",
                    "content": (
                        "You have exhausted your file-read budget. Return your "
                        "final JSON verdict now."
                    ),
                })
                tools = None
            response = await call_llm(tools=tools, round_id=loop_i)
            tool_calls = response.get("tool_calls") or []
            if not tool_calls or not tools:
                break
            messages.append(self._assistant_tool_msg(response, tool_calls))
            for i, tc in enumerate(tool_calls):
                review_log.write("tool_request", round_id=loop_i, tool_call=tc)
                tool_result = await self._run_judge_tool(tc, i, inp.workspace)
                review_log.write("tool_result", round_id=loop_i, result=tool_result)
                messages.append(tool_result)

        eval_text = response.get("content", "") or ""
        data = robust_json_parse(
            eval_text, expect="object", log_label="self_reflection.judge"
        )
        if not isinstance(data, dict) or (
            inp.scope == "skill" and not self._valid_skill_review(data)
        ):
            # One plain retry without tools.
            messages.append({"role": "assistant", "content": eval_text})
            messages.append({
                "role": "user",
                "content": (
                    "Your previous response did not match the required JSON schema. "
                    "Preserve the complete review in `review_text` for skill checkpoints. Return a "
                    "single JSON object following the system prompt's response format."
                ),
            })
            try:
                retry = await call_llm(tools=None, round_id="schema_retry")
                data = robust_json_parse(
                    retry.get("content", "") or "",
                    expect="object",
                    log_label="self_reflection.judge.retry",
                )
            except Exception as exc:
                review_log.write("retry_error", error_type=type(exc).__name__, error=str(exc))
                logger.warning(f"Self-reflection retry call failed: {exc}")

        review_log.write("parsed_review", review=data)
        return self._parse_verdict(data, inp)

    @staticmethod
    def _valid_skill_review(data: Any) -> bool:
        return (
            isinstance(data, dict)
            and set(data) == {"status", "review_text"}
            and data.get("status") in ("success", "fail")
            and isinstance(data.get("review_text"), str)
            and bool(data["review_text"].strip())
        )

    @staticmethod
    def _parse_verdict(data: Any, inp: ReflectionInput) -> ReflectionOutput:
        if inp.scope == "skill":
            if not SelfReflection._valid_skill_review(data):
                raise ValueError(
                    "Stage reviewer must return status (success or fail) and nonempty review_text."
                )
            return ReflectionOutput(
                is_complete=data["status"] == "success",
                review=json.dumps(data, ensure_ascii=False, indent=2),
            )
        if not isinstance(data, dict):
            # Could not parse the judge's verdict. Fail closed when a HARD block
            # is present (there is no trustworthy judgement to override it);
            # otherwise fail open (accept).
            if inp.env_feedback.has_hard_block:
                hard = inp.env_feedback.first_hard_block or ""
                logger.warning(
                    "Self-reflection: unparseable verdict with a HARD block "
                    "present; failing closed (incomplete)."
                )
                return ReflectionOutput(
                    is_complete=False,
                    next_action=plan_tag(hard),
                    reason="Unparseable judge verdict; HARD block stands.",
                )
            logger.warning("Self-reflection: unparseable verdict; accepting.")
            return ReflectionOutput(is_complete=True, reason="Unparseable judge verdict.")

        raw_complete = data.get("is_complete")
        is_complete = bool(raw_complete if raw_complete is not None else True)
        reason = str(data.get("reasoning") or data.get("reason") or "")
        memory_query = data.get("memory_query") or None
        next_action = data.get("next_action")

        if is_complete:
            if inp.env_feedback.has_hard_block:
                hard_blocks = [
                    message for message in inp.env_feedback.hard_blocks
                    if (message or "").strip()
                ]
                invariant = next(
                    (
                        message
                        for message in hard_blocks
                        if "[NON_OVERRIDABLE]" in message
                    ),
                    None,
                )
                if invariant:
                    logger.warning(
                        "Self-reflection: rejected completion because a "
                        "non-overridable workflow invariant remains."
                    )
                    return ReflectionOutput(
                        is_complete=False,
                        next_action=plan_tag(invariant),
                        reason=(
                            "Deterministic workflow and evidence invariants "
                            "cannot be waived by semantic assessment."
                        ),
                        memory_query=memory_query,
                    )
                assessments = data.get("hard_block_assessments")
                if not SelfReflection._all_hard_blocks_overridden(
                    hard_blocks,
                    assessments,
                ):
                    if inp.reflection_attempt >= inp.max_reflections:
                        logger.warning(
                            "Self-reflection: final judge accepted completion "
                            "without complete HARD-block assessments; honoring "
                            "the final-guard verdict to avoid an unbounded loop."
                        )
                        return ReflectionOutput(
                            is_complete=True,
                            reason=reason,
                            memory_query=memory_query,
                        )
                    hard = hard_blocks[0]
                    logger.warning(
                        "Self-reflection: rejected judge completion because HARD "
                        "block assessments were missing or incomplete."
                    )
                    return ReflectionOutput(
                        is_complete=False,
                        next_action=plan_tag(hard),
                        reason=(
                            "Every HARD block requires a separate concrete "
                            "false-positive assessment before override."
                        ),
                        memory_query=memory_query,
                    )
                logger.warning(
                    "Self-reflection: judge overrode artifact-oriented HARD "
                    "block(s) with complete assessments. HARD evidence count: "
                    f"{len(hard_blocks)} | first: "
                    f"{(inp.env_feedback.first_hard_block or '')[:160]} | "
                    f"reason: {reason[:200]}"
                )
            return ReflectionOutput(
                is_complete=True,
                reason=reason,
                memory_query=memory_query,
            )

        # Incomplete: ensure there is an actionable suggestion. When the judge
        # gave none, fall back to the validator's own message (HARD first), and
        # [PLAN]-tag validator-derived actions so the loop does not charge them
        # against the LLM reflection budget.
        action = (str(next_action).strip() if next_action else "") or _first_blocker(inp)
        if not action:
            action = "Continue working: the task does not yet satisfy the request."
        validator_derived = not next_action and (
            inp.env_feedback.has_hard_block or bool(inp.env_feedback.soft_blocks)
        )
        tagged = plan_tag(action) if validator_derived else action
        return ReflectionOutput(
            is_complete=False,
            next_action=tagged,
            reason=reason,
            memory_query=memory_query,
        )

    @staticmethod
    def _all_hard_blocks_overridden(
        hard_blocks: Sequence[str],
        assessments: Any,
    ) -> bool:
        if not isinstance(assessments, list) or len(assessments) != len(hard_blocks):
            return False
        by_id = {
            str(item.get("id") or "").strip().upper(): item
            for item in assessments
            if isinstance(item, dict)
        }
        for index in range(1, len(hard_blocks) + 1):
            item = by_id.get(f"H{index}")
            if not item:
                return False
            if str(item.get("disposition") or "").strip().lower() != "false_positive":
                return False
            if not str(item.get("evidence") or "").strip():
                return False
        return True

    # -- prompt building ---------------------------------------------------

    @staticmethod
    def _build_skill_system_prompt() -> str:
        return r"""You are a stage reviewer. Your task is to review the current stage's actual deliverables against the completion criteria provided below, decide whether the stage meets those criteria, and provide a complete review report to the main agent. Review only the current stage; do not require later stages to be completed in advance.

## Review Requirements

Inspect relevant files in the current workspace and support your conclusions with verifiable file contents. When you need to check user requirements, read the original user instructions in the workspace.

For auto-research, resolve filesystem paths stored in artifact fields from the
supplied workspace, even when the JSON is inside an Attempt or experiment.
For placeholders or directory shorthand in skill prose, read the registries
specified by the skill; do not infer active IDs from directory names. Links to
references/ and templates/ in the Skill Reference are relative to that skill's
directory. Do not request workspace-root copies of correctly located artifacts.

Organize the report as numbered items, each addressing one independent finding:

- Explain the finding and its relationship to the completion criteria.
- Cite file paths you actually inspected and, where useful, include field names, record IDs, code locations, or short quotations as evidence.
- For issues that prevent the stage from passing, describe the specific defect and, when the evidence supports it, suggest a clear, actionable correction.
- For missing evidence or matters you cannot verify, state the limits of your inspection rather than treating them as confirmed defects in the deliverables.
- When the stage passes, list the main evidence supporting that conclusion.

Let the actual findings determine the number of items; do not invent issues to fill a quota. Avoid vague advice and do not request repetition of completed work supported by valid evidence. Include the complete assessment, evidence, and recommendations, rather than only a summary of subsequent actions.

## Response Format

Return only a valid JSON object containing exactly two fields:

- status: "success" or "fail". Use "success" when the current stage meets its completion criteria. Use "fail" when a required condition remains unresolved or key evidence is insufficient to establish completion.
- review_text: the complete review report as numbered items, separated by line breaks.

The entire JSON object will be returned directly to the main agent. The framework uses status to determine whether the current stage passes.

Do not add Markdown code fences or text outside the JSON object. Encode line breaks inside review_text as \n.

{
  "status": "fail",
  "review_text": "1. A finding, supporting evidence, and any necessary correction.\n\n2. Another finding and its supporting evidence."
}"""

    @staticmethod
    def _build_system_prompt(inp: ReflectionInput) -> str:
        if inp.scope == "skill":
            return SelfReflection._build_skill_system_prompt()
        if inp.scope == "skill":
            scope_line = (
                "- **Skill checkpoint**: judge only whether the active "
                "skill/stage's own deliverables are good enough to deactivate "
                "it. Do NOT reject because later workflow stages remain unfinished."
            )
        else:
            scope_line = (
                "- **Final task checkpoint**: judge the user's latest request in "
                "conversation context. Treat explicit user denial, changed "
                "scope, or stop instructions as constraints, not as missing work."
            )
        reluctance = ""
        if inp.reflection_attempt > 1:
            reluctance = (
                f"\n- This is reflection attempt "
                f"#{inp.reflection_attempt}/{inp.max_reflections}; be "
                f"increasingly reluctant to ask for more work unless a concrete "
                f"blocker remains."
            )
        criteria_hint = ""
        if inp.skill_criteria and inp.workspace:
            criteria_hint = (
                "\n- Skill-specific completion criteria are provided below. Use "
                "them as the semantic rubric and call `read_file` to "
                "verify claims against the actual files BEFORE judging."
            )
        return (
            "You are a completion-reflection judge for an AI agent. You provide "
            "a semantic completion review and remain the final completion guard.\n\n"
            "Decide one thing: can the agent deliver now, or must it continue "
            "with specific feedback? Do not re-plan the whole task or ask it to "
            "repeat completed work.\n\n"
            f"## Scope\n{scope_line}\n\n"
            "## Principles\n"
            "- Text can be the deliverable for simple tasks; files/artifacts may "
            "be the deliverable for complex ones.\n"
            "- Use the execution summary, plan, skill state, validator feedback, "
            "and conversation as facts. Do not infer missing work from style or "
            "length.\n"
            "- A **Validator HARD BLOCK** is the strongest evidence you will "
            "see, especially when it reports unfinished workflow stages, an "
            "unfinished durable plan, or inconsistent state. Treat it as "
            "presumptively real, but you remain the final guard because validators "
            "can occasionally be stale or wrong. Override a blocker only with "
            "direct evidence and only after returning one assessment for "
            "EVERY labeled H1/H2/... blocker. One false positive never invalidates "
            "another blocker. When in doubt, trust the HARD block.\n"
            "- SOFT validator feedback is advisory: weigh it, and override it "
            "more freely when you can name a concrete false positive.\n"
            "- For research-paper deliverables, unresolved citations, empty "
            "bibliographies, missing promised artifacts, and placeholder text "
            "are normally real blockers.\n"
            "- When the user states exact output constraints (\"must end "
            "with\", \"exactly N\", \"must not use\"), verify the response/"
            "artifacts against them.\n"
            "- At final file delivery, check evidence for the workflow export and "
            "any explicitly requested output path. One file satisfies both when "
            "the paths coincide; distinct copies should match.\n"
            "- If the agent's response or tool evidence says it used a "
            "substitute method, weaker source, synthetic artifact, or partial "
            "execution, judge semantically whether that still satisfies the "
            "user's requested fidelity. If it does not, mark incomplete and "
            "ask for the smallest concrete repair.\n"
            "- If the user's request is to revise/improve/fix work per specific "
            "feedback, identify each distinct requested change and check the "
            "response addressed each on its own terms. A substantive ask (new "
            "experiments, new data, added functionality, a real re-run, a "
            "structural rewrite) is NOT satisfied by rewording, a disclaimer, a "
            "down-scoped proxy, or a recomputation on old artifacts. If the "
            "response silently substituted a lighter action for a requested "
            "substantive change, mark incomplete. Honesty is necessary but NOT "
            "sufficient: an item explicitly flagged as 'not done' is acceptable "
            "ONLY when the work it needs genuinely could not fit — it exceeds "
            "the remaining time/cost budget shown below, or needs data / tools / "
            "permissions the agent does not have, or is out of scope. If a "
            "deferred item was actually FEASIBLE within the remaining budget "
            "(e.g. substantial time is left and the item is a bounded re-run or "
            "analysis), mark incomplete and tell the agent to do it now rather "
            "than defer it. Do NOT demand truly impossible work, and do NOT "
            "reject an honest deferral that is genuinely out of budget. "
            "Symmetrically, when the remaining budget is essentially exhausted "
            "(little or no time/cost left shown below) AND the response has "
            "honestly finalized the deliverable — documenting each unfinished "
            "item and the concrete work it still needs INSIDE the artifact "
            "(not just in chat) — accept it: at that point the budget, not you, "
            "bounds how much could be done, so demanding more only causes "
            "churn.\n"
            "- When incomplete, propose the smallest 1-3 concrete next actions "
            "the agent can perform directly."
            f"{criteria_hint}{reluctance}\n\n"
            "## Response Format\n"
            "Return exactly one JSON object:\n"
            "{\n"
            '  "reasoning": "1-3 concise sentences",\n'
            '  "next_action": "concrete next action(s) if incomplete, else null",\n'
            '  "is_complete": true | false,\n'
            '  "memory_query": "recovery search query if incomplete, else null",\n'
            '  "hard_block_assessments": [{"id": "H1", "disposition": '
            '"stands | false_positive", "evidence": "concrete evidence"}]\n'
            "}"
        )

    def _build_user_content(self, inp: ReflectionInput) -> str:
        if inp.scope == "skill":
            parts = [
                f"## Current Stage\n{inp.stage_name or 'Current active stage'}",
                f"## Completion Criteria\n{inp.skill_criteria}",
                f"## Workspace\n{inp.workspace or 'Not available'}",
            ]
            if inp.completion_evidence:
                parts.append(
                    "## Stage Evidence Paths\n"
                    "Start your review with the following evidence files and directories. "
                    "Paths are relative to the workspace above. If a path contains a "
                    "placeholder such as <attempt_id>, substitute the corresponding "
                    "value for the current task.\n\n"
                    + "\n".join(f"- `{path}`" for path in inp.completion_evidence)
                )
            if inp.skill_document:
                parts.append(
                    "## Skill Reference\n"
                    "If you need clarification on the stage requirements or the purpose "
                    f"of these artifacts, refer to `{inp.skill_document}`."
                )
            checks = [m for m in (*inp.env_feedback.hard_blocks, *inp.env_feedback.soft_blocks) if m]
            if checks:
                parts.append("## Existing Check Results\n" + "\n".join(checks))
            if inp.budget_summary:
                parts.append("## Remaining Budget\n" + inp.budget_summary)
            return "\n\n".join(parts)
        parts: List[str] = [f"## Original Task\n{inp.task}", f"## Agent's Response\n{inp.final_response}"]
        if inp.execution_summary:
            parts.append(inp.execution_summary)
        if inp.time_snapshot:
            parts.append(
                "## Time Awareness (structured, authoritative)\n"
                f"Total: {float(inp.time_snapshot.get('total_seconds', 0.0)):.1f}s | "
                f"Elapsed: {float(inp.time_snapshot.get('elapsed_seconds', 0.0)):.1f}s | "
                f"Remaining: {float(inp.time_snapshot.get('remaining_seconds', 0.0)):.1f}s | "
                f"Source: {inp.time_snapshot.get('source', 'unknown')}\n"
                "This is a quality envelope, not a target duration. Accept "
                "complete work early, but do not accept unfinished feasible work "
                "merely to save time. Weigh expected quality gain against both "
                "the remaining time and cost budget."
            )
        if inp.budget_summary:
            parts.append(
                "## Remaining Budget\n"
                "How much room is left for this task. Use it to judge whether a "
                "deferred revision item was genuinely out of budget (acceptable) "
                "or was feasible and should have been done now (incomplete).\n"
                f"{inp.budget_summary}"
            )
        if inp.plan_summary:
            parts.append(f"## Agent's Plan\n{inp.plan_summary}")
        if inp.skill_state:
            parts.append(inp.skill_state)
        if inp.skill_criteria:
            parts.append(
                "## Skill-Specific Completion Criteria\n"
                "(Authoritative semantic rubric from the skill's designer. "
                "Verify claims against real files with read_file.)\n\n"
                f"{inp.skill_criteria}"
            )
        soft = [m for m in inp.env_feedback.soft_blocks if (m or "").strip()]
        hard = [m for m in inp.env_feedback.hard_blocks if (m or "").strip()]
        if hard:
            parts.append(
                "## Validator HARD BLOCKS (critical evidence)\n"
                "A deterministic skill validator reported the following HARD "
                "contract failure(s). This is the strongest, highest-priority "
                "evidence available, but you remain the final guard. For each "
                "blocker, return a separate "
                "`hard_block_assessments` entry; completion is allowed only when "
                "every blocker is a directly evidenced false positive.\n"
                + "\n".join(
                    f"- [H{index}] {message.strip()}"
                    for index, message in enumerate(hard, 1)
                )
            )
        if soft:
            parts.append(
                "## Validator Feedback (advisory)\n"
                + "\n".join(f"- {m.strip()}" for m in soft)
            )
        if inp.actions:
            rows = []
            for i, a in enumerate(list(inp.actions)[-12:], 1):
                status = "ERROR" if a.get("error") else "OK"
                tool = a.get("tool_name", "tool")
                summary = re.sub(r"\s+", " ", str(a.get("summary") or "")).strip()[:220]
                rows.append(f"  {i}. [{status}] {tool}: {summary}")
            parts.append("## Recent Actions\n" + "\n".join(rows))
        turns = self._render_turns(inp.recent_turns)
        if turns:
            parts.append("## Recent Conversation\n" + turns)
        if inp.steering_notes:
            parts.append(
                "## Runtime Human Inputs\n"
                "User messages received during execution. Treat them as "
                "requirements only when they clearly modify the primary "
                "objective.\n"
                + "\n".join(f"- {n}" for n in inp.steering_notes)
            )
        checkpoint = (
            "this skill/stage is ready to deactivate"
            if inp.scope == "skill"
            else "this task is truly complete"
        )
        parts.append(
            f"## Reflection Attempt\n{inp.reflection_attempt}/{inp.max_reflections}\n\n"
            f"Evaluate whether {checkpoint}."
        )
        return "\n\n".join(parts)

    @staticmethod
    def _render_turns(turns: Sequence[Mapping[str, Any]]) -> str:
        rows: List[str] = []
        for msg in list(turns)[-12:]:
            role = str(msg.get("role", ""))
            content = msg.get("content", "")
            if not isinstance(content, str):
                content = str(content)
            text = re.sub(r"\s+", " ", content).strip()
            if not text:
                continue
            if len(text) > 700:
                text = text[:700] + "..."
            rows.append(f"- {role}: {text}")
        return "\n".join(rows)

    def _build_tools(self, inp: ReflectionInput) -> Optional[List[Mapping[str, Any]]]:
        if not (inp.skill_criteria and inp.workspace):
            return None
        return [ReadFileTool(
            base_path=inp.workspace, get_active_workspace=lambda: inp.workspace,
        ).to_dict()]

    # -- tool loop plumbing ------------------------------------------------

    @staticmethod
    def _assistant_tool_msg(
        response: Mapping[str, Any], tool_calls: Sequence[Mapping[str, Any]]
    ) -> Mapping[str, Any]:
        return {
            "role": "assistant",
            "content": response.get("content", "") or "",
            "tool_calls": [
                {
                    "id": tc.get("id") or f"judge_call_{i}",
                    "type": "function",
                    "function": {
                        "name": tc.get("name", ""),
                        "arguments": (
                            tc.get("input")
                            if isinstance(tc.get("input"), str)
                            else json.dumps(tc.get("input") or {})
                        ),
                    },
                }
                for i, tc in enumerate(tool_calls)
            ],
        }

    async def _run_judge_tool(
        self, tc: Mapping[str, Any], i: int, workspace: Optional[str]
    ) -> Mapping[str, Any]:
        tc_id = tc.get("id") or f"judge_call_{i}"
        tc_name = tc.get("name", "")
        raw = tc.get("input")
        try:
            args = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except Exception:
            args = {}
        if tc_name == "read_file" and workspace:
            tool = ReadFileTool(base_path=workspace, get_active_workspace=lambda: workspace)
            try:
                if not isinstance(args, dict):
                    raise ValueError("Tool arguments must be an object")
                # Keep responses bounded using the ordinary reader's pagination,
                # so its footer explains how to retrieve the remaining content.
                args = dict(args)
                requested_limit = args.get("limit")
                if requested_limit is None or requested_limit == 0:
                    args["limit"] = tool.max_result_chars
                elif isinstance(requested_limit, int) and requested_limit > tool.max_result_chars:
                    args["limit"] = tool.max_result_chars
                result = await tool.execute(**args)
            except Exception as exc:
                result = f"Error: {exc}"
        else:
            result = f"Error: tool '{tc_name}' is not available to the reflection judge."
        return {
            "role": "tool",
            "tool_call_id": tc_id,
            "name": tc_name,
            "content": result,
        }


def _first_blocker(inp: ReflectionInput) -> str:
    """Return the first validator blocker text (HARD takes priority over SOFT)."""
    if inp.env_feedback.has_hard_block:
        return (inp.env_feedback.first_hard_block or "").strip()
    for m in inp.env_feedback.soft_blocks:
        if (m or "").strip():
            return m.strip()
    return ""
