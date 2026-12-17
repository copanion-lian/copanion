import asyncio

from copanion.core.completion.controller import CompletionController
from copanion.core.completion.decision import CompletionContext, CompletionStatus


def test_completion_controller_plan_rejection_does_not_consume_budget():
    async def reflect(**kwargs):
        return False, "[PLAN] finish the current plan"

    async def judge_better(task, a, b):
        return "A"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )

    is_complete, next_action = asyncio.run(
        controller.reflect(
            task="task",
            response="draft",
            step=2,
            reflection_count=0,
            tool_call_count=1,
            schedule_created=False,
        )
    )
    decision = asyncio.run(
        controller.prepare_retry(
            task="task",
            response="draft",
            next_action=next_action,
            reflection_count=0,
            best_response=None,
        )
    )

    assert is_complete is False
    assert decision.reflection_count == 0
    assert decision.best_response == "draft"
    assert decision.revisit_message.startswith("[Revisiting")
    assert decision.guidance is not None
    assert "[PLAN] finish the current plan" in decision.guidance


def test_completion_controller_adds_memory_hints_to_retry_guidance():
    async def reflect(**kwargs):
        return False, "inspect the workspace"

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        assert kwargs["next_action"] == "inspect the workspace"
        return "\n[Experience] prefer existing artifacts first"

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )

    decision = asyncio.run(
        controller.prepare_retry(
            task="revise paper",
            response="draft",
            next_action="inspect the workspace",
            reflection_count=0,
            best_response=None,
        )
    )

    assert decision.reflection_count == 1
    assert "Concrete next steps" in decision.guidance
    assert "[Experience] prefer existing artifacts first" in decision.guidance


def test_completion_controller_schedule_created_skips_reflection():
    called = False

    async def reflect(**kwargs):
        nonlocal called
        called = True
        return False, "should not run"

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )

    result = asyncio.run(
        controller.reflect(
            task="task",
            response="scheduled",
            step=1,
            reflection_count=0,
            tool_call_count=0,
            schedule_created=True,
        )
    )

    assert result == (True, None)
    assert called is False


def test_completion_controller_reflects_on_explicit_deliverable_request():
    called = False

    async def reflect(**kwargs):
        nonlocal called
        called = True
        return True, None

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )

    decision = asyncio.run(
        controller.evaluate_completion(
            task="Produce a saved markdown report in deliverables/report.md.",
            response="Done.",
            step=2,
            reflection_count=0,
            tool_call_count=2,
            action_count=2,
            has_explicit_deliverable_request=True,
        )
    )

    assert decision.is_complete
    assert decision.source == "reflection_subagent"
    assert called is True


def test_completion_controller_reflects_on_explicit_output_constraints():
    called = False

    async def reflect(**kwargs):
        nonlocal called
        called = True
        return True, None

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )

    decision = asyncio.run(
        controller.evaluate_completion(
            task="Write a post that must end with a 5-bullet checklist.",
            response="Done.",
            step=2,
            reflection_count=0,
            tool_call_count=2,
            action_count=2,
            has_explicit_output_constraints=True,
        )
    )

    assert decision.is_complete
    assert decision.source == "reflection_subagent"
    assert called is True


def test_disable_reflection_evaluate_completion_passes_without_judge():
    """With disable_reflection=True, evaluate_completion returns PASS immediately
    and the reflection judge is never consulted — even with force_llm_judge and
    a skill completion checkpoint."""
    called = False

    async def reflect(**kwargs):
        nonlocal called
        called = True
        return False, "should never run"

    async def judge_better(task, a, b):
        return "A"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
        disable_reflection=True,
    )

    decision = asyncio.run(
        controller.evaluate_completion(
            task="long research task",
            response="Done.",
            step=50,
            reflection_count=0,
            tool_call_count=99,
            action_count=99,
            force_llm_judge=True,
            completion_scope="skill",
            has_completion_criteria=True,
        )
    )

    assert decision.is_complete is True
    assert decision.source == "reflection_disabled"
    assert called is False


def test_disable_reflection_reflect_passes_without_judge():
    called = False

    async def reflect(**kwargs):
        nonlocal called
        called = True
        return False, "should never run"

    async def judge_better(task, a, b):
        return "A"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
        disable_reflection=True,
    )

    result = asyncio.run(
        controller.reflect(
            task="task",
            response="draft",
            step=9,
            reflection_count=0,
            tool_call_count=9,
            schedule_created=False,
        )
    )

    assert result == (True, None)
    assert called is False


def test_reflection_disabled_property_reflects_constructor_arg():
    async def reflect(**kwargs):
        return True, None

    async def judge_better(task, a, b):
        return "A"

    async def memories(**kwargs):
        return ""

    on = CompletionController(
        reflect=reflect, judge_better=judge_better, retrieve_memory_hints=memories,
    )
    off = CompletionController(
        reflect=reflect, judge_better=judge_better, retrieve_memory_hints=memories,
        disable_reflection=True,
    )
    assert on.reflection_disabled is False
    assert off.reflection_disabled is True


def test_completion_controller_choose_final_response_can_revert():
    async def reflect(**kwargs):
        return True, None

    async def judge_better(task, a, b):
        return "A"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )

    final = asyncio.run(
        controller.choose_final_response(
            task="task",
            response="new weaker answer",
            reflection_count=1,
            best_response="old stronger answer",
        )
    )

    assert final == "old stronger answer"


def test_evaluate_completion_skips_short_generic_reflection():
    called = False

    async def reflect(**kwargs):
        nonlocal called
        called = True
        return False, "should not run"

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )

    decision = asyncio.run(
        controller.evaluate_completion(
            task="say hi",
            response="Hi!",
            step=1,
            reflection_count=0,
            tool_call_count=0,
            action_count=0,
        )
    )

    assert decision.status == CompletionStatus.PASS
    assert decision.reason == "short_low_risk_trajectory"
    assert called is False


def test_evaluate_completion_skips_short_followup_context():
    called = False

    async def reflect(**kwargs):
        nonlocal called
        called = True
        return False, "should not run"

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )
    context = CompletionContext(
        task_prompt="please continue polishing it",
        final_response="Done.",
        conversation_history=(
            {"role": "user", "content": "Draft the report."},
        ),
        is_followup=True,
    )

    decision = asyncio.run(
        controller.evaluate_completion(
            task="please continue polishing it",
            response="Done.",
            step=1,
            reflection_count=0,
            tool_call_count=0,
            action_count=0,
            reflection_context=context,
        )
    )

    assert decision.status == CompletionStatus.PASS
    assert decision.reason == "short_low_risk_trajectory"
    assert called is False


def test_evaluate_completion_reflects_for_open_plan_or_skill_criteria():
    calls = []

    async def reflect(**kwargs):
        calls.append(kwargs)
        return True, None

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )

    open_plan_decision = asyncio.run(
        controller.evaluate_completion(
            task="do a planned task",
            response="done",
            step=1,
            reflection_count=0,
            tool_call_count=0,
            action_count=0,
            has_open_plan=True,
        )
    )
    criteria_decision = asyncio.run(
        controller.evaluate_completion(
            task="skill task",
            response="done",
            step=1,
            reflection_count=0,
            tool_call_count=0,
            action_count=0,
            has_completion_criteria=True,
        )
    )

    assert open_plan_decision.source == "reflection_subagent"
    assert open_plan_decision.reason == "open_plan_state"
    assert criteria_decision.source == "reflection_subagent"
    assert criteria_decision.reason == "skill_completion_criteria"
    assert len(calls) == 2


def test_evaluate_completion_returns_guidance_at_reflection_limit_with_blocker():
    called = False

    async def reflect(**kwargs):
        nonlocal called
        called = True
        return False, "should not run"

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        return ""

    class _BlockingProvider:
        name = "test_blocker"

        def collect(self, context):
            from copanion.core.policy import PolicySeverity, PolicySignal

            return [
                PolicySignal(
                    code="missing_references",
                    severity=PolicySeverity.BLOCK,
                    message="References heading not found",
                    source=self.name,
                )
            ]

    from copanion.core.policy import PolicyAggregator

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
        policy_aggregator=PolicyAggregator([_BlockingProvider()]),
    )

    decision = asyncio.run(
        controller.evaluate_completion(
            task="write paper",
            response="best available paper",
            step=20,
            reflection_count=2,
            max_reflections=2,
            tool_call_count=40,
            action_count=40,
            has_completion_validator=True,
        )
    )

    assert decision.status == CompletionStatus.CONTINUE_WITH_FEEDBACK
    assert decision.source == "reflection_limit"
    assert decision.feedback.startswith("[PLAN]")
    assert "References heading not found" in decision.feedback
    assert called is False


def test_evaluate_completion_accepts_without_judge_at_reflection_limit_when_clean():
    called = False

    async def reflect(**kwargs):
        nonlocal called
        called = True
        return False, "should not run"

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )

    decision = asyncio.run(
        controller.evaluate_completion(
            task="finish report",
            response="done",
            step=20,
            reflection_count=2,
            max_reflections=2,
            tool_call_count=40,
            action_count=40,
        )
    )

    assert decision.status == CompletionStatus.PASS
    assert decision.source == "reflection_limit"
    assert called is False


def test_evaluate_completion_returns_guidance_for_open_plan_at_reflection_limit():
    called = False

    async def reflect(**kwargs):
        nonlocal called
        called = True
        return True, None

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )

    decision = asyncio.run(
        controller.evaluate_completion(
            task="finish report",
            response="best available draft",
            step=20,
            reflection_count=2,
            max_reflections=2,
            tool_call_count=40,
            action_count=40,
            has_open_plan=True,
        )
    )

    assert decision.status == CompletionStatus.CONTINUE_WITH_FEEDBACK
    assert decision.source == "reflection_limit"
    assert "unfinished steps" in decision.feedback
    assert called is False


def test_evaluate_completion_forwards_reflection_context():
    calls = []

    async def reflect(**kwargs):
        calls.append(kwargs)
        return True, None

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )
    context = CompletionContext(
        task_prompt="please continue polishing it",
        final_response="I polished the draft.",
        conversation_history=(
            {"role": "user", "content": "Draft the report."},
            {"role": "assistant", "content": "Draft created."},
        ),
        action_trajectory=(
            {"tool_name": "write_file", "summary": "path=report.md"},
        ),
        execution_summary="## Agent's Execution Summary\n1. write_file report.md",
        is_followup=True,
    )

    decision = asyncio.run(
        controller.evaluate_completion(
            task="please continue polishing it",
            response="I polished the draft.",
            step=10,
            reflection_count=0,
            tool_call_count=1,
            action_count=10,
            reflection_context=context,
        )
    )

    assert decision.status == CompletionStatus.PASS
    assert calls[0]["reflection_context"] is context


def test_evaluate_completion_forced_skill_reflection_beats_schedule_flag():
    calls = []

    async def reflect(**kwargs):
        calls.append(kwargs)
        return True, None

    async def judge_better(task, a, b):
        return "B"

    async def memories(**kwargs):
        return ""

    controller = CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )

    decision = asyncio.run(
        controller.evaluate_completion(
            task="skill checkpoint",
            response="stage done",
            step=1,
            reflection_count=0,
            tool_call_count=0,
            action_count=0,
            schedule_created=True,
            completion_scope="skill",
            force_llm_judge=True,
        )
    )

    assert decision.status == CompletionStatus.PASS
    assert decision.reason == "forced"
    assert len(calls) == 1


def _limit_controller():
    async def reflect(**kwargs):
        raise AssertionError("judge must not be called past the reflection limit")

    async def judge_better(task, a, b):
        return "A"

    async def memories(**kwargs):
        return ""

    return CompletionController(
        reflect=reflect,
        judge_better=judge_better,
        retrieve_memory_hints=memories,
    )


def test_open_plan_does_not_block_a_stage_exit_at_the_reflection_limit():
    """A stage cannot be held open by the steps that run after it closes."""
    controller = _limit_controller()

    decision = asyncio.run(
        controller.evaluate_completion(
            task="skill completion checkpoint",
            response="stage deliverables are done",
            step=5,
            reflection_count=99,
            tool_call_count=10,
            action_count=10,
            completion_scope="skill",
            has_open_plan=True,
        )
    )

    assert decision.status == CompletionStatus.PASS
    assert decision.reason == "reflection_limit_reached_without_blockers"


def test_open_plan_still_blocks_whole_task_completion_at_the_reflection_limit():
    controller = _limit_controller()

    decision = asyncio.run(
        controller.evaluate_completion(
            task="finish the whole task",
            response="done",
            step=5,
            reflection_count=99,
            tool_call_count=10,
            action_count=10,
            has_open_plan=True,
        )
    )

    assert decision.status == CompletionStatus.CONTINUE_WITH_FEEDBACK
    assert "durable task plan still contains unfinished steps" in (
        decision.feedback or ""
    )


def test_skill_review_forwarded_on_both_pass_and_failure():
    review = "1. Checked `methods.json`.\n2. Full assessment and evidence."

    async def check(complete):
        async def reflect(**kwargs):
            return complete, review

        async def judge_better(*args):
            return "A"

        async def memories(**kwargs):
            return ""

        controller = CompletionController(
            reflect=reflect,
            judge_better=judge_better,
            retrieve_memory_hints=memories,
        )
        decision = await controller.evaluate_completion(
            task="Review stage", response="Ready", step=2,
            reflection_count=0, tool_call_count=1, action_count=1,
            force_llm_judge=True, completion_scope="skill",
        )
        assert decision.is_complete is complete
        assert decision.feedback == review

    asyncio.run(check(True))
    asyncio.run(check(False))
