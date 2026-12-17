"""Regression guard: the completion judge enforces per-item feedback coverage.

When the user asks to revise/improve/fix work per specific feedback, the judge
prompt must instruct the model to (a) check each requested change was addressed
on its own terms, (b) reject SILENT substitution of a lighter action (rewording,
disclaimer, down-scoped proxy, recomputation on old artifacts) for a substantive
ask, while (c) NOT demanding impossible new work — a transparently-flagged
"not done" item is acceptable. This encodes the fix for the observed failure
where a paper revision only reanalyzed existing data + reworded prose and was
accepted as complete.

The principle is generic (no skill/paper specifics); it lives in the judge
prompt so it applies to any revision/feedback task.
"""

from __future__ import annotations

from copanion.core.completion.reflection import ReflectionInput, SelfReflection


def _judge_prompt(task: str = "Improve the report per the review comments") -> str:
    inp = ReflectionInput(task=task, final_response="Done.")
    return SelfReflection._build_system_prompt(inp)


def test_judge_prompt_has_feedback_coverage_principle():
    prompt = _judge_prompt()
    low = prompt.lower()
    # It talks about revision/feedback tasks and per-item coverage.
    assert "revise/improve/fix" in low
    assert "each" in low and "requested change" in low


def test_judge_prompt_rejects_silent_substitution():
    prompt = _judge_prompt().lower()
    # A substantive ask is not satisfied by cheap proxies.
    assert "rewording" in prompt
    assert "disclaimer" in prompt
    assert "recomputation on old artifacts" in prompt
    # Silent downgrade presented as addressed must be rejected.
    assert "silently substituted" in prompt


def test_judge_prompt_accepts_transparent_deferral():
    """The gate must not loop forever demanding impossible work: an item the
    response honestly flags as not done is acceptable WHEN it is genuinely out
    of budget; truly impossible work must never be demanded."""
    prompt = _judge_prompt().lower()
    assert "do not demand truly impossible work" in prompt
    assert "'not done' is acceptable" in prompt
    assert "genuinely out of budget" in prompt


def test_judge_prompt_couples_deferral_to_remaining_budget():
    """Honesty is necessary but NOT sufficient: a deferred-but-feasible item
    must be rejected while budget remains. This closes the loophole where the
    agent did the cheap subset, honestly deferred the rest, and was accepted."""
    prompt = _judge_prompt().lower()
    assert "honesty is necessary but not sufficient" in prompt
    assert "remaining time/cost budget" in prompt
    # A feasible-within-budget deferral must be turned back into work.
    assert "feasible within the remaining budget" in prompt


def test_reflection_input_carries_budget_summary():
    """The judge must be able to see how much budget is left, and it should be
    rendered into the user-facing content when present."""
    inp = ReflectionInput(
        task="Revise per review comments",
        final_response="Did part of it.",
        budget_summary="- Time: 140 min remaining of a 180 min budget (40 min elapsed).",
    )
    # _build_user_content is an instance method; construct a minimal instance.
    svc = SelfReflection(
        llm_client_provider=lambda: None,
        temperature_provider=lambda: 0.0,
    )
    rendered = svc._build_user_content(inp)
    assert "Remaining Budget" in rendered
    assert "140 min remaining" in rendered


def test_time_snapshot_is_treated_as_a_quality_envelope():
    inp = ReflectionInput(
        task="Complete the requested analysis",
        final_response="Done.",
        time_snapshot={
            "total_seconds": 14_400,
            "elapsed_seconds": 4_800,
            "remaining_seconds": 9_600,
            "source": "current_user_request",
        },
    )
    svc = SelfReflection(
        llm_client_provider=lambda: None,
        temperature_provider=lambda: 0.0,
    )

    rendered = svc._build_user_content(inp)

    assert "quality envelope, not a target duration" in rendered
    assert "unfinished feasible work" in rendered
    assert "remaining time and cost budget" in rendered


def test_principle_is_generic_not_skill_specific():
    """The coverage principle must not hardcode a domain (paper/experiment)."""
    # Isolate exactly the added principle bullet and ensure it stays neutral.
    prompt = _judge_prompt()
    start = prompt.find("revise/improve/fix")
    end = prompt.find("genuinely out of budget", start)
    assert start != -1 and end != -1
    principle = prompt[start:end].lower()
    for banned in ("paper.pdf", "bootstrap", "latex", "auto-research", "neurips"):
        assert banned not in principle


def test_full_skill_review_survives_judge_on_pass_and_failure():
    import asyncio
    import json

    review = "1. Checked `experiment/implementation/methods.json`.\n2. Evidence and limitations: 保留完整审查。"

    async def check(complete):
        class LLM:
            async def call(self, **kwargs):
                return {"content": json.dumps({
                    "status": "success" if complete else "fail",
                    "review_text": review,
                })}
        service = SelfReflection(
            llm_client_provider=LLM,
            temperature_provider=lambda: 0.0,
        )
        result = await service._run_judge(ReflectionInput(
            task="Review this stage", final_response="Ready", scope="skill",
        ))
        assert result.is_complete is complete
        assert json.loads(result.review) == {
            "status": "success" if complete else "fail", "review_text": review,
        }
        assert result.next_action is None

    asyncio.run(check(True))
    asyncio.run(check(False))


def test_skill_reviewer_receives_criteria_without_parent_trajectory():
    service = SelfReflection(llm_client_provider=lambda: None, temperature_provider=lambda: 0.0)
    inp = ReflectionInput(
        task="Unrelated parent task text", final_response="Parent claims success",
        scope="skill", stage_name="research-code-generation", workspace="/tmp/study",
        skill_criteria="Check all active baselines against their implementations.",
        execution_summary="Long parent trajectory", plan_summary="Future stages",
        skill_state="Large pipeline state", budget_summary="Budget narrative",
    )
    content = service._build_user_content(inp)
    assert inp.stage_name in content
    assert inp.workspace in content
    assert inp.skill_criteria in content
    assert inp.budget_summary in content
    for excluded in (inp.task, inp.final_response, inp.execution_summary,
                     inp.plan_summary, inp.skill_state):
        assert excluded not in content


def test_skill_review_retries_invalid_status_and_preserves_full_json():
    import asyncio
    import json
    import pytest

    async def check(second_response):
        replies = iter([
            {"status": "unknown", "review_text": "Cannot verify."},
            second_response,
        ])
        class LLM:
            async def call(self, **kwargs):
                return {"content": json.dumps(next(replies))}
        service = SelfReflection(llm_client_provider=LLM, temperature_provider=lambda: 0.0)
        return await service._run_judge(ReflectionInput(task="Review", final_response="", scope="skill"))

    payload = {"status": "fail", "review_text": "1. Missing evidence in `run.json`.\n2. Repair the record."}
    verdict = asyncio.run(check(payload))
    assert not verdict.is_complete
    assert json.loads(verdict.review) == payload
    with pytest.raises(ValueError, match="Stage reviewer"):
        asyncio.run(check({"status": "success", "review_text": ""}))
