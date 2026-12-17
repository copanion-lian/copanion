"""Robustness tests for the review/revise loop.

These tests cover independent safety mechanisms in the self-reflection /
skill-validation feedback loop:

* **HARD blocks are strongest evidence** — a deterministic ``HARD BLOCK`` from
    a skill validator defaults to rejection, but the LLM judge remains the final
    guard and may identify a concrete false positive. Every blocker must be
    assessed separately so one false positive does not hide the rest.
* **Loop-detector hint enrichment** — when the agent calls
  ``deactivate_skill`` repeatedly, the injected recovery hint quotes
  the validator's most recent HARD BLOCK message verbatim. The
  ``DeactivateSkillTool`` itself prepends a short framing preamble so
  the LLM cannot mistake the validator's instruction for an
  informational note.
* **LLM client timeout plumbing** — the OpenAI client builds an
  explicit ``httpx.Timeout`` with all four socket categories bounded,
  so streaming-read sockets cannot block indefinitely.
"""

from __future__ import annotations

import asyncio
import types

import httpx
import pytest
from tests.stream_helpers import chat_stream

from copanion.core.agent import Agent
from copanion.core.budget_policy import BudgetPolicy
from copanion.core.completion.adapter import (
    CompletionReflectionAgent,
    ReflectionRuntime,
)
from copanion.core.completion.reflection import (
    EnvFeedback,
    ReflectionInput,
    SelfReflection,
    is_hard_block,
    plan_tag,
)
from copanion.core.runtime.completion_runtime import AgentCompletionRuntime


# ──────────────────────────────────────────────────────────────────────
# Test helpers
# ──────────────────────────────────────────────────────────────────────


def _agent_skeleton() -> Agent:
    """Bare Agent instance for testing static-ish helpers."""
    agent = Agent.__new__(Agent)
    agent._last_validation_hard_block_msg = None
    agent._recent_tool_calls = []
    agent._completion_rejection_history = []
    return agent


def _reflection_skeleton() -> CompletionReflectionAgent:
    """Minimal reflection service for verdict-adaptation tests."""
    state = {
        "continuation_memory_query": None,
        "last_validation_hard_block": None,
    }
    runtime = ReflectionRuntime(
        get_llm_client=lambda: None,
        get_context=lambda: None,
        get_skill_executor=lambda: None,
        get_memory_manager=lambda: None,
        get_current_plan=lambda: None,
        get_completion_controller=lambda: None,
        get_max_reflections=lambda: 2,
        get_temperature=lambda: 0.0,
        completion_runtime_facts=lambda: {},
        get_budget_summary=lambda: "",
        is_scoped_followup_answer_task=lambda _task=None: False,
        sanitize_final_response=lambda text: text,
        build_execution_summary=lambda: "",
        get_last_validation_hard_block=lambda: state["last_validation_hard_block"],
        set_last_validation_hard_block=lambda value: state.__setitem__(
            "last_validation_hard_block",
            value,
        ),
        get_continuation_memory_query=lambda: state["continuation_memory_query"],
        set_continuation_memory_query=lambda value: state.__setitem__(
            "continuation_memory_query",
            value,
        ),
    )
    return CompletionReflectionAgent(runtime)


@pytest.mark.parametrize("evidence", [[], [
    "idea/literature/searches.json", "idea/literature/search_results/",
    "idea/literature/papers.json", "idea/literature_reviews/background.md",
]])
def test_stage_evidence_metadata_reaches_reviewer_prompt(evidence):
    from dataclasses import replace

    service = _reflection_skeleton()
    skill = types.SimpleNamespace(
        name="research-literature-search",
        path="/tmp/framework/skills/research-literature-search",
        metadata=types.SimpleNamespace(completion_evidence=evidence),
    )
    executor = types.SimpleNamespace(
        get_completion_criteria=lambda: "Review the content at the paths defined in SKILL.md.",
        get_active_skill=lambda: skill,
        get_active_workspace_path=lambda: "/tmp/research-task",
        render_reflection_pipeline_state=lambda **kwargs: "",
    )
    service._runtime = replace(service._runtime, get_skill_executor=lambda: executor)
    inp = service._build_input(
        task="Research", response="Ready", reflection_count=0, max_reflections=2,
        completion_scope="skill", env_feedback=EnvFeedback(), reflection_context=None,
    )
    assert inp.completion_evidence == tuple(evidence)
    prompt = service._reflection._build_user_content(inp)
    assert inp.skill_criteria in prompt
    assert ("## Stage Evidence Paths" in prompt) == bool(evidence)
    for path in evidence:
        assert f"- `{path}`" in prompt
    if evidence:
        assert "Paths are relative to the workspace" in prompt
    assert "refer to `/tmp/framework/skills/research-literature-search/SKILL.md`" in prompt
    task_prompt = service._reflection._build_user_content(replace(inp, scope="task"))
    assert "## Stage Evidence Paths" not in task_prompt


class _FakeLLM:
    """Records calls and returns a canned JSON verdict."""

    _INJECTED_MSG_PREFIXES = ("[[AGENT_HINT:",)

    def __init__(self, content: str):
        self._content = content
        self.calls = 0

    async def call(self, *, system_prompt, messages, tools=None, temperature=0.0):
        self.calls += 1
        return {"content": self._content, "tool_calls": []}


def _judge(content: str) -> SelfReflection:
    llm = _FakeLLM(content)
    svc = SelfReflection(
        llm_client_provider=lambda: llm,
        temperature_provider=lambda: 0.0,
    )
    svc._fake_llm = llm  # type: ignore[attr-defined]  # expose for assertions
    return svc


# ──────────────────────────────────────────────────────────────────────
# SelfReflection: HARD blocks are high-priority evidence; judge is final guard
# (BUG-D-VALIDATOR-OVERRIDE — judge is final; evidence stays independently visible)
# ──────────────────────────────────────────────────────────────────────


def test_hard_block_defaults_to_rejection_when_judge_agrees():
    """A HARD block is surfaced to the judge as high-priority evidence; when the
    judge agrees it is a real blocker, the verdict is incomplete."""
    svc = _judge(
        '{"is_complete": false, "reasoning": "the deliverable really is missing"}'
    )
    inp = ReflectionInput(
        task="Write the paper",
        final_response="The paper is done.",
        env_feedback=EnvFeedback(
            hard_blocks=("HARD BLOCK: final deliverable(s) missing: paper.pdf",)
        ),
    )
    out = asyncio.run(svc.judge(inp))
    assert out.is_complete is False
    assert out.next_action is not None
    assert "paper.pdf" in out.next_action
    assert out.next_action.startswith("[PLAN]")
    # The judge IS consulted (it is the final guard, not a short-circuit).
    assert svc._fake_llm.calls == 1


def test_hard_block_fails_closed_when_completion_judge_times_out():
    class NeverReturnsLLM:
        async def call(self, **_kwargs):
            await asyncio.Event().wait()

    svc = SelfReflection(
        llm_client_provider=lambda: NeverReturnsLLM(),
        temperature_provider=lambda: 0.0,
        timeout_provider=lambda: 0.01,
    )
    inp = ReflectionInput(
        task="Complete every stage",
        final_response="I will continue with the remaining work.",
        env_feedback=EnvFeedback(
            hard_blocks=(
                "HARD BLOCK: the durable workflow has unfinished stages",
            )
        ),
    )

    out = asyncio.run(svc.judge(inp))

    assert out.is_complete is False
    assert out.next_action is not None
    assert out.next_action.startswith("[PLAN]")
    assert "timed out after 0.01s" in out.reason


def test_hard_block_can_be_overridden_by_judge_with_reason():
    """An artifact-oriented false positive needs a labeled evidence assessment."""
    svc = _judge(
        '{"is_complete": true, "reasoning": "validator checked a stale path; '
        'the requested file research_summary.md exists", '
        '"hard_block_assessments": [{"id": "H1", '
        '"disposition": "false_positive", "evidence": '
        '"research_summary.md exists at the user-requested path"}]}'
    )
    inp = ReflectionInput(
        task="Write the summary as research_summary.md",
        final_response="research_summary.md written.",
        env_feedback=EnvFeedback(
            hard_blocks=("HARD BLOCK: report.md not found",)
        ),
    )
    out = asyncio.run(svc.judge(inp))
    assert out.is_complete is True
    assert svc._fake_llm.calls == 1


def test_non_overridable_workflow_invariant_rejects_final_judge_override():
    svc = _judge(
        '{"is_complete": true, "reasoning": "H1 is a stale path; '
        'H2 is superseded by the user stopping exploration", '
        '"hard_block_assessments": ['
        '{"id": "H1", "disposition": "false_positive", '
        '"evidence": "The replacement artifact exists at the requested path"},'
        '{"id": "H2", "disposition": "false_positive", '
        '"evidence": "The agent claims the workflow can be skipped"}]}'
    )
    inp = ReflectionInput(
        task="Complete the research run",
        final_response="Done.",
        env_feedback=EnvFeedback(hard_blocks=(
            "HARD BLOCK: stale path check",
            "HARD BLOCK: [NON_OVERRIDABLE] cannot finalize the task yet — the auto-research "
            "workflow still has 4 unfinished critical stage(s)",
        )),
    )

    out = asyncio.run(svc.judge(inp))

    assert out.is_complete is False
    assert out.next_action is not None
    assert "NON_OVERRIDABLE" in out.next_action
    assert svc._fake_llm.calls == 1


def test_structural_label_does_not_replace_final_judge_authority():
    svc = _judge(
        '{"is_complete": true, "reasoning": "the state check is stale", '
        '"hard_block_assessments": [{"id": "H1", '
        '"disposition": "false_positive", "evidence": '
        '"the agent says the iteration record is sufficient"}]}'
    )
    inp = ReflectionInput(
        task="Complete the research run",
        final_response="Done.",
        env_feedback=EnvFeedback(hard_blocks=(
            "HARD BLOCK: [STRUCTURAL] iteration decision is inconsistent",
        )),
    )

    out = asyncio.run(svc.judge(inp))

    assert out.is_complete is True
    assert svc._fake_llm.calls == 1


def test_multiple_hard_blocks_are_separately_labeled_in_prompt():
    svc = _judge('{"is_complete": false}')
    inp = ReflectionInput(
        task="Complete the research run",
        final_response="Done.",
        env_feedback=EnvFeedback(hard_blocks=(
            "HARD BLOCK: stale path check",
            "HARD BLOCK: stale budget snapshot",
        )),
    )

    prompt = svc._build_user_content(inp)
    assert "[H1] HARD BLOCK: stale path check" in prompt
    assert "[H2] HARD BLOCK: stale budget snapshot" in prompt


def test_copanion016_four_unfinished_stages_are_strong_but_overridable_evidence():
    svc = _judge(
        '{"is_complete": true, "reasoning": "The path check is stale and the '
        'deliverables are sufficient despite workflow state.", '
        '"hard_block_assessments": ['
        '{"id": "H1", "disposition": "false_positive", "evidence": '
        '"The manuscript no longer contains the reported internal paths"},'
        '{"id": "H2", "disposition": "false_positive", "evidence": '
        '"The plan claims all deliverables were produced"}]}'
    )
    inp = ReflectionInput(
        task="Run the complete 24-hour auto-research pipeline and deliver a paper.",
        final_response="The paper and reproducibility package are complete.",
        env_feedback=EnvFeedback(hard_blocks=(
            "HARD BLOCK: paper/main.tex exposes absolute, session-specific, "
            "or hidden workspace paths in reader-facing prose",
            "HARD BLOCK: cannot finalize the task yet — the auto-research "
            "workflow still has 4 unfinished critical stage(s): "
            "research-paper-draft, research-review-verification, "
            "research-latex-export, research-presentation-review",
        )),
        time_snapshot={
            "total_seconds": 86_400,
            "elapsed_seconds": 7_126,
            "remaining_seconds": 79_274,
            "source": "set_time_budget",
        },
    )

    prompt = svc._build_system_prompt(inp)
    rendered = svc._build_user_content(inp)
    out = asyncio.run(svc.judge(inp))

    assert "presumptively real" in prompt
    assert "remain the final guard" in prompt
    assert "4 unfinished critical stage(s)" in rendered
    assert out.is_complete is True


def test_validation_message_preserves_independent_hard_blocks():
    feedback = EnvFeedback.from_validation_message(
        "HARD BLOCK: first failure\nfirst detail\n"
        "HARD BLOCK: second failure\nsecond detail"
    )
    assert feedback.hard_blocks == (
        "HARD BLOCK: first failure\nfirst detail",
        "HARD BLOCK: second failure\nsecond detail",
    )


def test_incomplete_hard_block_assessment_requests_one_revision():
    svc = _judge('{"is_complete": true}')
    inp = ReflectionInput(
        task="Write the paper",
        final_response="Done.",
        env_feedback=EnvFeedback(hard_blocks=("HARD BLOCK: paper.pdf missing",)),
    )

    out = asyncio.run(svc.judge(inp))

    assert out.is_complete is False


def test_final_judge_verdict_escapes_incomplete_assessment_loop():
    svc = _judge('{"is_complete": true, "reasoning": "completion is sufficient"}')
    inp = ReflectionInput(
        task="Write the paper",
        final_response="Done.",
        env_feedback=EnvFeedback(hard_blocks=("HARD BLOCK: paper.pdf missing",)),
        reflection_attempt=2,
        max_reflections=2,
    )

    out = asyncio.run(svc.judge(inp))

    assert out.is_complete is True
    assert out.reason == "completion is sufficient"


def test_hard_block_fails_closed_when_judge_unparseable():
    """When the judge verdict can't be parsed AND a HARD block is present, fail
    closed (incomplete) — there is no trustworthy judgement to override it."""
    svc = _judge("not json at all")
    inp = ReflectionInput(
        task="t",
        final_response="r",
        env_feedback=EnvFeedback(hard_blocks=("HARD BLOCK: missing file",)),
    )
    out = asyncio.run(svc.judge(inp))
    assert out.is_complete is False
    assert out.next_action is not None
    assert out.next_action.startswith("[PLAN]")


def test_soft_block_is_overridable_by_llm_judge():
    """A SOFT block is advisory: the LLM judge can still accept completion."""
    svc = _judge('{"is_complete": true, "reasoning": "good enough"}')
    inp = ReflectionInput(
        task="List 5 experiments",
        final_response="Here are 4 strong experiments...",
        env_feedback=EnvFeedback(soft_blocks=("Need at least 5 candidates.",)),
    )
    out = asyncio.run(svc.judge(inp))
    assert out.is_complete is True
    assert svc._fake_llm.calls == 1


def test_llm_rejection_yields_next_action():
    svc = _judge(
        '{"is_complete": false, "reasoning": "missing data", '
        '"next_action": "gather the missing source"}'
    )
    inp = ReflectionInput(task="t", final_response="r")
    out = asyncio.run(svc.judge(inp))
    assert out.is_complete is False
    assert out.next_action == "gather the missing source"


def test_soft_block_rejection_is_plan_tagged_when_no_next_action():
    """When the judge rejects without a next_action but a SOFT block exists,
    the soft block text is used and [PLAN]-tagged (free of reflection budget)."""
    svc = _judge('{"is_complete": false, "reasoning": "not yet"}')
    inp = ReflectionInput(
        task="t",
        final_response="r",
        env_feedback=EnvFeedback(soft_blocks=("Add a conclusion section.",)),
    )
    out = asyncio.run(svc.judge(inp))
    assert out.is_complete is False
    assert out.next_action is not None
    assert out.next_action.startswith("[PLAN]")
    assert "conclusion" in out.next_action


def test_unparseable_verdict_fails_open_without_hard_block():
    """If the judge response cannot be parsed and there is NO hard block,
    accept (fail open)."""
    svc = _judge("this is not json at all")
    inp = ReflectionInput(task="t", final_response="r")
    out = asyncio.run(svc.judge(inp))
    assert out.is_complete is True


def test_env_feedback_classification_and_helpers():
    hard = EnvFeedback.from_validation_message("HARD BLOCK: missing file")
    assert hard.has_hard_block is True
    assert hard.first_hard_block == "HARD BLOCK: missing file"

    soft = EnvFeedback.from_validation_message("Consider adding citations.")
    assert soft.has_hard_block is False
    assert soft.soft_blocks == ("Consider adding citations.",)

    assert EnvFeedback.from_validation_message("").has_hard_block is False
    assert is_hard_block("HARD BLOCK: x") is True
    assert is_hard_block("soft note") is False
    assert plan_tag("do x") == "[PLAN] do x"
    assert plan_tag("[PLAN] already") == "[PLAN] already"
    assert plan_tag("") is None


def test_adapter_hard_block_rejected_when_judge_agrees():
    """Through the adapter: a HARD validator message is surfaced to the judge;
    when the judge agrees, the verdict is incomplete and the hard-block message
    is recorded for the loop detector."""
    llm = _FakeLLM('{"is_complete": false, "reasoning": "really missing"}')

    class _Signal:
        def to_legacy_dict(self):
            return {
                "check": "skill_validation",
                "message": "HARD BLOCK: paper/paper.pdf was not produced",
            }

    class _Controller:
        def collect_policy_signals(self, **kwargs):
            return [_Signal()]

    class _SkillExec:
        def get_active_skill(self):
            return object()

        def has_history(self):
            return True

        def render_reflection_pipeline_state(self):
            return ""

        def get_completion_criteria(self):
            return ""

        def get_active_workspace_path(self):
            return None

    state = {"hard": None, "mem": None}
    runtime = ReflectionRuntime(
        get_llm_client=lambda: llm,
        get_context=lambda: None,
        get_skill_executor=lambda: _SkillExec(),
        get_memory_manager=lambda: None,
        get_current_plan=lambda: None,
        get_completion_controller=lambda: _Controller(),
        get_max_reflections=lambda: 2,
        get_temperature=lambda: 0.0,
        completion_runtime_facts=lambda: {},
        get_budget_summary=lambda: "",
        is_scoped_followup_answer_task=lambda _t=None: False,
        sanitize_final_response=lambda text: text,
        build_execution_summary=lambda: "",
        get_last_validation_hard_block=lambda: state["hard"],
        set_last_validation_hard_block=lambda v: state.__setitem__("hard", v),
        get_continuation_memory_query=lambda: state["mem"],
        set_continuation_memory_query=lambda v: state.__setitem__("mem", v),
    )
    agent = CompletionReflectionAgent(runtime)
    is_complete, next_action = asyncio.run(
        agent.reflect_on_completion(
            task="write paper",
            response="done",
            step=20,
            reflection_count=0,
            tool_call_count=40,
            force_llm_judge=True,
        )
    )
    assert is_complete is False
    assert next_action is not None and "paper.pdf" in next_action
    # The judge was consulted (final guard), and the hard-block message is
    # surfaced for the loop detector.
    assert llm.calls == 1
    assert state["hard"] is not None and "HARD BLOCK" in state["hard"]


# ──────────────────────────────────────────────────────────────────────
# Agent: repeated completion rejection guard
# ──────────────────────────────────────────────────────────────────────


def test_repeated_completion_rejection_blocks_without_artifact_changes(tmp_path):
    workspace = tmp_path / "workspace"
    deliverables = workspace / "deliverables"
    deliverables.mkdir(parents=True)
    (deliverables / "paper.log").write_text("still failing", encoding="utf-8")

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    agent = _agent_skeleton()
    agent.context = _Context()

    assert agent._record_completion_rejection(
        response="Final draft claims validation passed.",
        next_action="Fix unresolved completion checks.",
    ) is None
    assert agent._record_completion_rejection(
        response="Final draft claims validation passed again.",
        next_action="Fix unresolved completion checks.",
    ) is None
    blocked = agent._record_completion_rejection(
        response="Final draft still claims validation passed.",
        next_action="Fix unresolved completion checks.",
    )

    assert blocked is not None
    assert "without any artifact changes" in blocked


def test_rejections_without_policy_blockers_remain_action_specific(tmp_path):
    workspace = tmp_path / "workspace"
    deliverables = workspace / "deliverables"
    deliverables.mkdir(parents=True)
    (deliverables / "report.md").write_text("unchanged", encoding="utf-8")

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    agent = _agent_skeleton()
    agent.context = _Context()
    runtime = AgentCompletionRuntime(agent)

    for index, next_action in enumerate(
        ("Fix the bibliography.", "Export the PDF.", "Verify the figures."),
        start=1,
    ):
        assert runtime.record_rejection(
            task="finish report",
            response=f"partial response {index}",
            next_action=next_action,
        ) is None


def test_repeated_validator_code_ignores_prose_and_mtime_but_resets_on_content(tmp_path):
    workspace = tmp_path / "workspace"
    deliverables = workspace / "deliverables"
    deliverables.mkdir(parents=True)
    artifact = deliverables / "report.md"
    artifact.write_text("unchanged", encoding="utf-8")

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    class _Signal:
        code = "missing_references"
        blocks_completion = True

    class _Controller:
        def collect_policy_signals(self, **kwargs):
            return [_Signal()]

    agent = _agent_skeleton()
    agent.context = _Context()
    agent._completion_controller = _Controller()
    agent._completion_runtime = AgentCompletionRuntime(agent)

    assert agent._completion_runtime.record_rejection(
        task="write report",
        response="draft one",
        next_action="References heading not found at page 9",
    ) is None
    artifact.write_text("unchanged", encoding="utf-8")
    assert agent._completion_runtime.record_rejection(
        task="write report",
        response="draft two",
        next_action="The generated PDF has no references section",
    ) is None
    blocked = agent._completion_runtime.record_rejection(
        task="write report",
        response="draft three",
        next_action="Bibliography is still absent",
    )
    assert blocked is not None

    artifact.write_text("changed", encoding="utf-8")
    assert agent._completion_runtime.record_rejection(
        task="write report",
        response="draft four",
        next_action="Bibliography is still absent",
    ) is None


def test_plan_guidance_does_not_collapse_into_prior_semantic_rejections(tmp_path):
    workspace = tmp_path / "workspace"
    deliverables = workspace / "deliverables"
    deliverables.mkdir(parents=True)
    (deliverables / "report.md").write_text("unchanged", encoding="utf-8")

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    class _Signal:
        code = "workflow_incomplete"
        blocks_completion = True

    class _Controller:
        def collect_policy_signals(self, **kwargs):
            return [_Signal()]

    agent = _agent_skeleton()
    agent.context = _Context()
    agent._completion_controller = _Controller()
    runtime = AgentCompletionRuntime(agent)

    assert runtime.record_rejection(
        task="finish workflow",
        response="partial one",
        next_action="Revise the active stage.",
    ) is None
    assert runtime.record_rejection(
        task="finish workflow",
        response="partial two",
        next_action="Complete the remaining stages.",
    ) is None
    assert runtime.record_rejection(
        task="finish workflow",
        response="partial three",
        next_action="[PLAN] Activate the next unfinished workflow stage.",
    ) is None


def test_varying_plan_guidance_keeps_unfinished_workflow_running(tmp_path):
    workspace = tmp_path / "workspace"
    deliverables = workspace / "deliverables"
    deliverables.mkdir(parents=True)
    (deliverables / "report.md").write_text("unchanged", encoding="utf-8")

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    class _Signal:
        code = "workflow_incomplete"
        blocks_completion = True

    class _Controller:
        def collect_policy_signals(self, **kwargs):
            return [_Signal()]

    agent = _agent_skeleton()
    agent.context = _Context()
    agent._completion_controller = _Controller()
    runtime = AgentCompletionRuntime(agent)

    for index in range(10):
        assert runtime.record_rejection(
            task="finish workflow",
            response=f"partial {index}",
            next_action=f"[PLAN] Complete remaining stage {index}.",
        ) is None
    blocked = runtime.record_rejection(
        task="finish workflow",
        response="partial final",
        next_action="[PLAN] Validate the final workflow stage.",
    )

    assert blocked is None


def test_repeated_blocker_stops_even_when_validator_artifacts_keep_changing(tmp_path):
    workspace = tmp_path / "workspace"
    private_state = workspace / ".copanion"
    private_state.mkdir(parents=True)
    artifact = private_state / "validation_report.json"

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    class _Signal:
        code = "budget_reconciliation_failed"
        blocks_completion = True

    class _Controller:
        def collect_policy_signals(self, **kwargs):
            return [_Signal()]

    agent = _agent_skeleton()
    agent.context = _Context()
    agent._completion_controller = _Controller()
    agent._completion_runtime = AgentCompletionRuntime(agent)

    blocked = None
    for attempt in range(3):
        artifact.write_text(f'{{"generation": {attempt}}}', encoding="utf-8")
        blocked = agent._completion_runtime.record_rejection(
            task="finish research",
            response=f"draft {attempt}",
            next_action=f"reconcile generated event {attempt}",
        )
        if attempt < 2:
            assert blocked is None

    assert blocked is not None
    assert "producer progress" in blocked


def test_repeated_blocker_history_scales_with_configured_threshold(tmp_path):
    workspace = tmp_path / "workspace"
    private_state = workspace / ".copanion"
    private_state.mkdir(parents=True)
    artifact = private_state / "validation_report.json"

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    class _Signal:
        code = "stable_blocker"
        blocks_completion = True

    class _Controller:
        def collect_policy_signals(self, **kwargs):
            return [_Signal()]

    agent = _agent_skeleton()
    agent.context = _Context()
    agent._completion_controller = _Controller()
    agent._budget_policy = BudgetPolicy(repeated_completion_rejections_before_stop=5)
    runtime = AgentCompletionRuntime(agent)

    for attempt in range(4):
        artifact.write_text(f'{{"generation": {attempt}}}', encoding="utf-8")
        assert runtime.record_rejection(
            task="finish",
            response=f"draft {attempt}",
            next_action=f"retry {attempt}",
        ) is None
    artifact.write_text('{"generation": 5}', encoding="utf-8")
    assert runtime.record_rejection(
        task="finish",
        response="draft 10",
        next_action="retry 10",
    ) is not None


def test_repeated_blocker_allows_meaningful_producer_progress(tmp_path):
    workspace = tmp_path / "workspace"
    experiment = workspace / "experiment"
    experiment.mkdir(parents=True)
    results = experiment / "results.jsonl"

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    class _Signal:
        code = "matrix_incomplete"
        blocks_completion = True

    class _Controller:
        def collect_policy_signals(self, **kwargs):
            return [_Signal()]

    agent = _agent_skeleton()
    agent.context = _Context()
    agent._completion_controller = _Controller()
    runtime = AgentCompletionRuntime(agent)

    for attempt in range(8):
        results.write_text(
            "\n".join(f'{{"row": {row}}}' for row in range(attempt + 1)),
            encoding="utf-8",
        )
        assert runtime.record_rejection(
            task="finish matrix",
            response=f"draft {attempt}",
            next_action=f"matrix now {attempt + 1}/10",
        ) is None


def test_repeated_blocker_allows_code_progress(tmp_path):
    workspace = tmp_path / "workspace"
    code = workspace / "code"
    code.mkdir(parents=True)
    implementation = code / "experiment.py"

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    class _Signal:
        code = "semantic_validation_failed"
        blocks_completion = True

    class _Controller:
        def collect_policy_signals(self, **kwargs):
            return [_Signal()]

    agent = _agent_skeleton()
    agent.context = _Context()
    agent._completion_controller = _Controller()
    runtime = AgentCompletionRuntime(agent)

    for attempt in range(6):
        implementation.write_text(f"print({attempt})\n", encoding="utf-8")
        assert runtime.record_rejection(
            task="fix experiment",
            response=f"draft {attempt}",
            next_action="semantic validation failed",
        ) is None


def test_repeated_blocker_allows_review_progress(tmp_path):
    workspace = tmp_path / "workspace"
    review = workspace / "review"
    review.mkdir(parents=True)
    report = review / "quality_report.md"

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    class _Signal:
        code = "review_incomplete"
        blocks_completion = True

    class _Controller:
        def collect_policy_signals(self, **kwargs):
            return [_Signal()]

    agent = _agent_skeleton()
    agent.context = _Context()
    agent._completion_controller = _Controller()
    runtime = AgentCompletionRuntime(agent)

    for attempt in range(6):
        report.write_text(f"review revision {attempt}\n", encoding="utf-8")
        assert runtime.record_rejection(
            task="finish review",
            response=f"draft {attempt}",
            next_action="review incomplete",
        ) is None


def test_artifact_fingerprint_bounds_large_files_and_skips_symlinks(tmp_path):
    workspace = tmp_path / "workspace"
    experiment = workspace / "experiment"
    experiment.mkdir(parents=True)
    large = experiment / "large.bin"
    large.write_bytes(b"a" * (128 * 1024))
    external = tmp_path / "external.bin"
    external.write_bytes(b"external")
    (experiment / "external-link.bin").symlink_to(external)

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    agent = _agent_skeleton()
    agent.context = _Context()
    runtime = AgentCompletionRuntime(agent)
    first = runtime.artifact_fingerprint()

    with large.open("r+b") as handle:
        handle.seek(-1, 2)
        handle.write(b"b")
    external.write_bytes(b"changed external")
    second = runtime.artifact_fingerprint()

    assert first != second


def test_artifact_fingerprint_detects_same_size_edit_at_arbitrary_offset(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    large = workspace / "large.bin"
    large.write_bytes(b"a" * (256 * 1024))

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    agent = _agent_skeleton()
    agent.context = _Context()
    runtime = AgentCompletionRuntime(agent)
    first = runtime.artifact_fingerprint()

    with large.open("r+b") as handle:
        # This offset was outside the former first/middle/last samples.
        handle.seek(64 * 1024)
        handle.write(b"b")
    second = runtime.artifact_fingerprint()

    assert large.stat().st_size == 256 * 1024
    assert first != second


def test_artifact_fingerprint_samples_across_large_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    early = workspace / "aaa"
    late = workspace / "zzz"
    early.mkdir(parents=True)
    late.mkdir(parents=True)
    for index in range(600):
        (early / f"row-{index:04d}.txt").write_text("stable\n", encoding="utf-8")
    late_file = late / "final-report.md"
    late_file.write_text("first\n", encoding="utf-8")

    class _Context:
        def get_environment_state(self, key):
            return str(workspace) if key == "active_workspace" else None

    agent = _agent_skeleton()
    agent.context = _Context()
    runtime = AgentCompletionRuntime(agent)
    first = runtime.artifact_fingerprint()
    middle_file = early / "row-0333.txt"
    middle_file.write_text("edited\n", encoding="utf-8")
    second = runtime.artifact_fingerprint()

    assert first != second


def test_contract_gate_stands_down_when_reflection_disabled():
    """With completion reflection disabled, the deterministic skill-validator
    gate (`_completion_contract_failure_reason`) must also return None, so a
    HARD-blocking validator cannot block the final answer."""

    class _BlockingSignal:
        message = "HARD BLOCK: paper.pdf missing"
        blocks_completion = True

    class _Controller:
        def __init__(self, disabled):
            self.reflection_disabled = disabled

        def collect_policy_signals(self, **kwargs):
            return [_BlockingSignal()]

    # Enabled (default): the gate reports the contract failure.
    agent = _agent_skeleton()
    agent._completion_controller = _Controller(disabled=False)
    agent._first_step_was_direct = False
    agent._exec_ctx = None
    reason = agent._completion_contract_failure_reason("write the paper")
    assert reason is not None
    assert "paper.pdf missing" in reason

    # Disabled: the gate stands down (no blocking), trusting the LLM.
    agent2 = _agent_skeleton()
    agent2._completion_controller = _Controller(disabled=True)
    agent2._first_step_was_direct = False
    agent2._exec_ctx = None
    assert agent2._completion_contract_failure_reason("write the paper") is None


# ──────────────────────────────────────────────────────────────────────
# Loop detector: validator HARD BLOCK is quoted into recovery hints
# ──────────────────────────────────────────────────────────────────────


def test_loop_hint_for_deactivate_skill_quotes_validator_message():
    agent = _agent_skeleton()
    agent._last_validation_hard_block_msg = (
        "HARD BLOCK: Stage 13 — paper/paper.pdf was not produced"
    )
    # A stage exit is currently validation-blocked; only then do repeated
    # deactivate_skill calls indicate a genuine stuck loop.
    agent.skill_executor = types.SimpleNamespace(
        _last_stage_block={"stage": "stage-13", "hard": True, "message": "HARD BLOCK"}
    )
    # 3 identical deactivate_skill calls → trips REPEAT_THRESHOLD (3).
    tool_calls = [{"name": "deactivate_skill", "input": {}}] * 3
    hint = agent._detect_repetitive_actions(tool_calls)
    assert hint is not None
    assert "Skill Validation Loop Detected" in hint
    assert "HARD BLOCK: Stage 13" in hint
    assert "paper/paper.pdf was not produced" in hint


def test_loop_hint_handles_missing_validator_message_gracefully():
    """When no HARD BLOCK has been captured yet, the hint still fires
    but omits the verbatim quote section."""
    agent = _agent_skeleton()
    agent._last_validation_hard_block_msg = None
    agent.skill_executor = types.SimpleNamespace(
        _last_stage_block={"stage": "stage-13", "hard": True, "message": "HARD BLOCK"}
    )
    tool_calls = [{"name": "deactivate_skill", "input": {}}] * 3
    hint = agent._detect_repetitive_actions(tool_calls)
    assert hint is not None
    assert "Skill Validation Loop Detected" in hint
    # No validator quote when nothing was captured.
    assert "verbatim" not in hint


def test_loop_hint_truncates_very_long_validator_message():
    agent = _agent_skeleton()
    agent._last_validation_hard_block_msg = "HARD BLOCK: " + ("x" * 2000)
    agent.skill_executor = types.SimpleNamespace(
        _last_stage_block={"stage": "stage-13", "hard": True, "message": "HARD BLOCK"}
    )
    tool_calls = [{"name": "deactivate_skill", "input": {}}] * 3
    hint = agent._detect_repetitive_actions(tool_calls)
    assert hint is not None
    # Truncation marker present, raw 2000-char body is not embedded whole.
    assert "…" in hint
    assert hint.count("x") < 2000


def test_loop_hint_for_artifact_validation_requires_file_changes():
    agent = _agent_skeleton()
    tool_calls = [
        {
            "name": "validate_artifacts",
            "input": {"workspace": "/tmp/workspace"},
        }
    ] * 3

    hint = agent._detect_repetitive_actions(tool_calls)

    assert hint is not None
    assert "Artifact Validation Loop Detected" in hint
    assert "STOP retrying" in hint
    assert "build logs have changed" in hint
    assert "Do NOT re-register an unchanged PDF" in hint


def test_loop_hint_for_repeated_artifact_registration_requires_rebuild():
    agent = _agent_skeleton()
    tool_calls = [
        {
            "name": "register_artifact",
            "input": {"path": "/tmp/workspace/deliverables/paper.pdf"},
        }
    ] * 3

    hint = agent._detect_repetitive_actions(tool_calls)

    assert hint is not None
    assert "Artifact Validation Loop Detected" in hint
    assert "registering the same artifact" in hint
    assert "rebuild the final bundle" in hint


def test_loop_hint_for_validation_gated_execute_command_quotes_gate():
    agent = _agent_skeleton()
    agent._last_validation_hard_block_msg = (
        "VALIDATION GATE: this command would execute Python code that most "
        "recently failed validate_experiment_code.\n"
        "Recent validation errors:\n"
        "  - experiment.py: Line 12: external dataset call is not inside try/except."
    )
    tool_calls = [
        {
            "name": "execute_command",
            "input": {"command": "cd experiment && python download_data.py"},
        }
    ] * 3

    hint = agent._detect_repetitive_actions(tool_calls)

    assert hint is not None
    assert "Validation-Gated Execution Loop Detected" in hint
    assert "validate_experiment_code" in hint
    assert "external dataset call" in hint
    assert "Do not retry the blocked command" in hint


def test_loop_hint_for_repeated_same_file_write_requires_state_change():
    agent = _agent_skeleton()
    tool_calls = [
        {
            "name": "write_file",
            "input": {"path": "/tmp/workspace/analysis.md", "content": "draft"},
        }
    ] * 4

    hint = agent._detect_repetitive_actions(tool_calls)

    assert hint is not None
    assert "Repeated Artifact Rewrite Detected" in hint
    assert "STOP polishing the same file" in hint
    assert "activate the earlier workflow step" in hint


def test_loop_detector_allows_paginated_reads_of_same_file():
    agent = _agent_skeleton()
    calls = [
        {
            "name": "read_file",
            "input": {
                "path": "/tmp/tool-result.txt",
                "offset": offset,
                "limit": 5000,
            },
        }
        for offset in (0, 5000, 10000, 15000)
    ]

    assert agent._detect_repetitive_actions(calls) is None


def test_loop_detector_still_blocks_repeated_identical_read_slice():
    agent = _agent_skeleton()
    call = {
        "name": "read_file",
        "input": {
            "path": "/tmp/tool-result.txt",
            "offset": 5000,
            "limit": 5000,
        },
    }

    hint = agent._detect_repetitive_actions([call, call, call])

    assert hint is not None
    assert "Read Loop Detected" in hint


def test_loop_detector_normalizes_default_read_slice_values():
    agent = _agent_skeleton()
    calls = [
        {"name": "read_file", "input": {"path": "/tmp/tool-result.txt"}},
        {
            "name": "read_file",
            "input": {
                "path": "/tmp/tool-result.txt",
                "offset": 0,
                "limit": 0,
            },
        },
        {"name": "read_file", "input": {"path": "/tmp/tool-result.txt"}},
    ]

    hint = agent._detect_repetitive_actions(calls)

    assert hint is not None
    assert "Read Loop Detected" in hint


def test_loop_detector_ignores_unsupported_line_slice_arguments():
    agent = _agent_skeleton()
    calls = [
        {
            "name": "read_file",
            "input": {
                "path": "/tmp/tool-result.txt",
                "start_line": start_line,
            },
        }
        for start_line in (1, 101, 201)
    ]

    hint = agent._detect_repetitive_actions(calls)

    assert hint is not None
    assert "Read Loop Detected" in hint


def test_loop_detector_normalizes_page_number_types():
    agent = _agent_skeleton()
    calls = [
        {
            "name": "read_file",
            "input": {
                "path": "/tmp/paper.pdf",
                "start_page": page,
                "end_page": 2,
            },
        }
        for page in ("1", 1, "1")
    ]

    hint = agent._detect_repetitive_actions(calls)

    assert hint is not None
    assert "Read Loop Detected" in hint


@pytest.mark.parametrize(
    "path",
    ["/tmp/progress.json", "/tmp/run.log", "/tmp/job.watchdog_state.json"],
)
def test_loop_detector_exempts_paginated_live_poll_files(path):
    agent = _agent_skeleton()
    call = {
        "name": "read_file",
        "input": {"path": path, "offset": 0, "limit": 1000},
    }

    assert agent._detect_repetitive_actions([call, call, call]) is None


@pytest.mark.asyncio
async def test_dispatch_preamble_present_for_hard_block():
    """The DeactivateSkillTool returns a string starting with a clear
    HARD BLOCK preamble when the validator HARD-blocks."""
    from copanion.tools.skill_tools import DeactivateSkillTool

    class _StubSkill:
        name = "13-paper-compile"
        path = "/tmp/x"

    class _StubExecutor:
        def __init__(self):
            self._active_skill = _StubSkill()

        def get_active_skill(self):
            return self._active_skill

        def validate_completion(self):
            return "HARD BLOCK: Stage 13 — paper/paper.pdf was not produced"

        def deactivate_skill(self):
            self._active_skill = None

    tool = DeactivateSkillTool(_StubExecutor())
    result = await tool.execute()
    assert isinstance(result, str)
    assert result.startswith("⛔ HARD BLOCK from completion validator")
    # The validator's literal text must still be present below the preamble.
    assert "paper/paper.pdf was not produced" in result


@pytest.mark.asyncio
async def test_unchanged_hard_block_requests_nonterminal_replan():
    from copanion.tools.skill_tools import DeactivateSkillTool

    class _StubSkill:
        name = "research-experiment-run"
        path = "/tmp/x"

    class _StubExecutor:
        def __init__(self):
            self._active_skill = _StubSkill()

        def get_active_skill(self):
            return self._active_skill

        def validate_completion(self):
            return "HARD BLOCK: immutable evidence receipt is stale"

        def is_workflow_step_skill(self, _name):
            return True

        def deactivate_skill(self):
            self._active_skill = None

    executor = _StubExecutor()
    tool = DeactivateSkillTool(executor)

    for _ in range(5):
        result = await tool.execute()

    assert "retry budget exhausted" in result
    assert executor._active_skill is not None
    assert "semantically replan" in result
    assert "run remains active" in result

    tool.reset_task_state()
    result = await tool.execute()
    assert "retry budget exhausted" not in result


@pytest.mark.asyncio
async def test_dispatch_preamble_present_for_soft_block():
    from copanion.tools.skill_tools import DeactivateSkillTool

    class _StubSkill:
        name = "07-experiment-design"
        path = "/tmp/x"

    class _StubExecutor:
        def __init__(self):
            self._active_skill = _StubSkill()

        def get_active_skill(self):
            return self._active_skill

        def validate_completion(self):
            return "Need at least 5 candidate experiments listed."

        def deactivate_skill(self):
            self._active_skill = None

    tool = DeactivateSkillTool(_StubExecutor())
    result = await tool.execute()
    assert isinstance(result, str)
    assert result.startswith("⚠️ SOFT BLOCK from completion validator")
    assert "5 candidate experiments" in result


# ──────────────────────────────────────────────────────────────────────
# OpenAI client: explicit httpx.Timeout on all socket categories
# ──────────────────────────────────────────────────────────────────────


def test_llm_timeout_constructs_explicit_sdk_timeout(monkeypatch):
    """Use the timeout type accepted by the installed OpenAI transport."""
    from openai import Timeout
    from copanion.llm.openai_client import OpenAIClient

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        timeout=120,
    )
    assert isinstance(client._httpx_timeout, Timeout)
    # All four socket categories must be bounded by the requested
    # timeout — never None / inf, never silently shortened.
    assert client._httpx_timeout.connect == pytest.approx(120.0)
    assert client._httpx_timeout.read == pytest.approx(120.0)
    assert client._httpx_timeout.write == pytest.approx(120.0)
    assert client._httpx_timeout.pool == pytest.approx(120.0)


def test_llm_timeout_propagates_short_timeout(monkeypatch):
    """A short user-supplied timeout applies uniformly to every socket
    category."""
    from copanion.llm.openai_client import OpenAIClient

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        timeout=10,
    )
    assert client._httpx_timeout.connect == pytest.approx(10.0)
    assert client._httpx_timeout.read == pytest.approx(10.0)
    assert client._httpx_timeout.write == pytest.approx(10.0)
    assert client._httpx_timeout.pool == pytest.approx(10.0)


def test_openai_sdk_retries_are_disabled_when_copanion_owns_retries(monkeypatch):
    from copanion.llm.openai_client import OpenAIClient

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        timeout=10,
        max_retries=3,
    )

    assert client.max_retries == 3
    assert client.client.max_retries == 0
    assert client.async_client.max_retries == 0


def test_entra_sdk_retries_are_disabled_when_copanion_owns_retries(monkeypatch):
    from copanion.llm.openai_client import OpenAIClient

    monkeypatch.setenv("AZURE_OPENAI_TOKEN", "test-static-token")
    client = OpenAIClient(
        model="gpt-4o-mini",
        base_url="https://example-resource.openai.azure.com/",
        api_type="EntraID",
        timeout=10,
        max_retries=3,
    )

    assert client.max_retries == 3
    assert client.client.max_retries == 0
    assert client.async_client.max_retries == 0


def test_default_timeout_hierarchy_precedes_no_progress_watchdog():
    from copanion.utils.config import Settings

    fields = Settings.model_fields
    completion_timeout = fields["completion_judge_timeout_seconds"].default
    provider_timeout = fields["llm_hard_deadline_seconds"].default
    watchdog_timeout = fields["agent_no_progress_timeout"].default

    assert completion_timeout < provider_timeout < watchdog_timeout


def test_llm_hard_deadline_uses_configured_outer_cap(monkeypatch):
    from types import SimpleNamespace

    from copanion.llm import openai_client as mod
    from copanion.llm.openai_client import OpenAIClient

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    monkeypatch.setattr(
        mod,
        "get_settings",
        lambda: SimpleNamespace(
            agent_temperature=None,
            llm_hard_deadline_seconds=90,
            llm_hard_deadline_max_attempts=1,
        ),
    )
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        timeout=120,
        max_retries=3,
    )

    assert client._hard_deadline_seconds() == pytest.approx(90.0)
    assert client._hard_deadline_attempt_limit() == 1


def test_llm_hard_deadline_default_preserves_historical_timeout(monkeypatch):
    from types import SimpleNamespace

    from copanion.llm import openai_client as mod
    from copanion.llm.openai_client import OpenAIClient

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    monkeypatch.setattr(
        mod,
        "get_settings",
        lambda: SimpleNamespace(
            agent_temperature=None,
            llm_hard_deadline_seconds=0,
            llm_hard_deadline_max_attempts=1,
        ),
    )
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="anthropic/claude-sonnet-4",
        base_url="https://openrouter.ai/api/v1",
        timeout=120,
        max_retries=3,
    )

    assert client._hard_deadline_seconds() == pytest.approx(360.0)
    assert client._hard_deadline_attempt_limit() == 1


def test_openai_client_retries_without_unsupported_temperature(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from copanion.llm.openai_client import (
        OpenAIClient,
        clear_temperature_support_cache,
    )

    clear_temperature_support_cache()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="reasoning-model",
        base_url="https://api.openai.com/v1",
        default_temperature=0.0,
        max_retries=1,
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(
                content="ok",
                tool_calls=None,
                reasoning_content=None,
                reasoning=None,
                model_extra=None,
            ),
            finish_reason="stop",
        )],
        usage=None,
    )
    create = AsyncMock(side_effect=[
        RuntimeError(
            "[unsupported_value] Unsupported value: 'temperature'; "
            "only the default (1) value is supported"
        ),
        chat_stream(response),
        chat_stream(response),
    ])
    client.async_client.chat.completions.create = create

    first = asyncio.run(client.call("system", [{"role": "user", "content": "hi"}]))
    second = asyncio.run(client.call("system", [{"role": "user", "content": "again"}]))

    assert first["content"] == second["content"] == "ok"
    assert create.await_args_list[0].kwargs["temperature"] == 0.0
    assert "temperature" not in create.await_args_list[1].kwargs
    assert "temperature" not in create.await_args_list[2].kwargs
    clear_temperature_support_cache()


def test_openai_client_reuses_temperature_capability_across_clients(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from copanion.llm.openai_client import (
        OpenAIClient,
        clear_temperature_support_cache,
    )

    clear_temperature_support_cache()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(
                content="ok",
                tool_calls=None,
                reasoning_content=None,
                reasoning=None,
                model_extra=None,
            ),
            finish_reason="stop",
        )],
        usage=None,
    )
    first = OpenAIClient(
        api_key="sk-test-dummy",
        model="shared-deployment",
        base_url="https://gateway.example/v1",
        default_temperature=0.0,
        max_retries=1,
    )
    second = OpenAIClient(
        api_key="sk-test-dummy",
        model="shared-deployment",
        base_url="https://gateway.example/v1",
        default_temperature=0.0,
        max_retries=1,
    )
    first_create = AsyncMock(side_effect=[
        RuntimeError("temperature is not supported"),
        chat_stream(response),
    ])
    first.async_client.chat.completions.create = first_create
    asyncio.run(first.call("system", [{"role": "user", "content": "hi"}]))

    second_create = AsyncMock(return_value=chat_stream(response))
    second.async_client.chat.completions.create = second_create
    asyncio.run(second.call("system", [{"role": "user", "content": "again"}]))

    assert "temperature" in first_create.await_args_list[0].kwargs
    assert "temperature" not in first_create.await_args_list[1].kwargs
    assert "temperature" not in second_create.await_args.kwargs
    clear_temperature_support_cache()


def test_invalid_temperature_error_does_not_poison_global_capability(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from copanion.llm.openai_client import (
        OpenAIClient,
        clear_temperature_support_cache,
    )

    clear_temperature_support_cache()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(
                content="ok",
                tool_calls=None,
                reasoning_content=None,
                reasoning=None,
                model_extra=None,
            ),
            finish_reason="stop",
        )],
        usage=None,
    )
    first = OpenAIClient(
        api_key="sk-test-dummy",
        model="shared-deployment",
        base_url="https://gateway.example/v1",
        default_temperature=3.0,
        max_retries=1,
    )
    first_create = AsyncMock(side_effect=[
        RuntimeError("temperature is an invalid parameter: must be <= 2"),
        chat_stream(response),
    ])
    first.async_client.chat.completions.create = first_create
    asyncio.run(first.call("system", [{"role": "user", "content": "hi"}]))

    second = OpenAIClient(
        api_key="sk-test-dummy",
        model="shared-deployment",
        base_url="https://gateway.example/v1",
        default_temperature=0.5,
        max_retries=1,
    )
    second_create = AsyncMock(return_value=chat_stream(response))
    second.async_client.chat.completions.create = second_create
    asyncio.run(second.call("system", [{"role": "user", "content": "again"}]))

    assert "temperature" in second_create.await_args.kwargs
    clear_temperature_support_cache()


def test_temperature_capability_isolated_by_api_version(monkeypatch):
    from copanion.llm.openai_client import (
        OpenAIClient,
        _TEMPERATURE_UNSUPPORTED_ENDPOINTS,
        clear_temperature_support_cache,
    )

    clear_temperature_support_cache()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    first = OpenAIClient(
        api_key="sk-test-dummy",
        model="deployment",
        base_url="https://resource.azure.com",
        azure_api_version="2024-01-01",
        default_temperature=0.0,
    )
    _TEMPERATURE_UNSUPPORTED_ENDPOINTS.add(first._reasoning_capability_key)

    second = OpenAIClient(
        api_key="sk-test-dummy",
        model="deployment",
        base_url="https://resource.azure.com",
        azure_api_version="2025-01-01",
        default_temperature=0.0,
    )

    assert second._supports_custom_temperature is True
    clear_temperature_support_cache()


def test_temperature_error_classifier_rejects_generic_default_message():
    from copanion.llm.openai_client import _temperature_error_kind

    assert _temperature_error_kind(
        RuntimeError(
            "reasoning_effort supports only the default; request also included "
            "temperature=0"
        )
    ) == ""


def test_temperature_error_classifier_treats_range_error_as_invalid():
    from copanion.llm.openai_client import _temperature_error_kind

    assert _temperature_error_kind(
        RuntimeError("Unsupported value: 'temperature'; must be <= 2")
    ) == "invalid"


def test_temperature_error_classifier_does_not_cache_ambiguous_value_error():
    from copanion.llm.openai_client import _temperature_error_kind

    assert _temperature_error_kind(
        RuntimeError("Unsupported value: 'temperature'")
    ) == "invalid"


def test_reasoning_compatibility_downgrades_xhigh_value_only():
    from types import SimpleNamespace
    from copanion.llm.openai_client import OpenAIClient

    attempts = []

    class _Completions:
        async def create(self, **kwargs):
            attempts.append(dict(kwargs))
            if len(attempts) == 1:
                raise ValueError(
                    "Unsupported value 'xhigh' for reasoning_effort; "
                    "supported values are low, medium, high"
                )
            return chat_stream(SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]))

    client = object.__new__(OpenAIClient)
    client.model = "deployment"
    client.async_client = SimpleNamespace(
        chat=SimpleNamespace(completions=_Completions())
    )
    client.max_retries = 0
    client._reasoning_capability_key = "test|deployment"

    async def direct(factory, *, label):
        return await factory()

    client._call_with_retry = direct

    result = asyncio.run(client._call_with_compatibility(
        {"model": "deployment", "reasoning_effort": "xhigh"},
        label="test",
    ))

    assert result.choices[0].message.content == "ok"
    assert attempts[-1]["reasoning_effort"] == "high"


def test_reasoning_compatibility_can_remove_after_xhigh_downgrade():
    from types import SimpleNamespace
    from copanion.llm.openai_client import OpenAIClient

    attempts = []

    class _Completions:
        async def create(self, **kwargs):
            attempts.append(dict(kwargs))
            if len(attempts) == 1:
                raise ValueError(
                    "Unsupported value 'xhigh' for reasoning_effort; "
                    "supported values are high"
                )
            if len(attempts) == 2:
                raise ValueError("reasoning_effort is not supported")
            return chat_stream(SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))]))

    client = object.__new__(OpenAIClient)
    client.model = "deployment"
    client.async_client = SimpleNamespace(
        chat=SimpleNamespace(completions=_Completions())
    )
    client._reasoning_capability_key = "test|deployment"

    async def direct(factory, *, label):
        return await factory()

    client._call_with_retry = direct

    result = asyncio.run(client._call_with_compatibility(
        {"model": "deployment", "reasoning_effort": "xhigh"},
        label="test",
    ))

    assert result.choices[0].message.content == "ok"
    assert attempts[0]["reasoning_effort"] == "xhigh"
    assert attempts[1]["reasoning_effort"] == "high"
    assert "reasoning_effort" not in attempts[2]


def test_forced_reasoning_rejection_does_not_fallback():
    from types import SimpleNamespace
    from copanion.llm.openai_client import OpenAIClient

    class _Completions:
        async def create(self, **kwargs):
            raise ValueError("reasoning_effort is not supported")

    client = object.__new__(OpenAIClient)
    client.model = "deployment"
    client.async_client = SimpleNamespace(
        chat=SimpleNamespace(completions=_Completions())
    )
    client.max_retries = 0
    client._reasoning_capability_key = "test|deployment"

    async def direct(factory, *, label):
        return await factory()

    client._call_with_retry = direct

    with pytest.raises(ValueError, match="not supported"):
        asyncio.run(client._call_with_compatibility(
            {"model": "deployment", "reasoning_effort": "xhigh"},
            label="test",
            allow_reasoning_fallback=False,
        ))


def test_temperature_error_classifier_recognizes_intrinsic_unsupported():
    from copanion.llm.openai_client import _temperature_error_kind

    assert _temperature_error_kind(
        RuntimeError(
            "Unsupported value: 'temperature' does not support 0.0; "
            "only the default (1) value is supported"
        )
    ) == "unsupported"


def test_openai_client_handles_sequential_optional_parameter_rejections(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from copanion.llm.openai_client import (
        OpenAIClient,
        clear_temperature_support_cache,
    )
    from copanion.llm.thinking import (
        ThinkingPolicy,
        clear_reasoning_support_cache,
    )

    clear_reasoning_support_cache()
    clear_temperature_support_cache()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="openai/gpt-5.4",
        base_url="https://openrouter.ai/api/v1",
        default_temperature=0.0,
        max_retries=1,
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(
                content="ok",
                tool_calls=None,
                reasoning_content=None,
                reasoning=None,
                reasoning_details=None,
                model_extra=None,
            ),
            finish_reason="stop",
        )],
        usage=None,
    )
    create = AsyncMock(side_effect=[
        RuntimeError("temperature is not supported"),
        RuntimeError("reasoning is an unsupported parameter"),
        chat_stream(response),
        chat_stream(response),
    ])
    client.async_client.chat.completions.create = create
    policy = ThinkingPolicy(mode="enabled", openai_reasoning_effort="medium")

    first = asyncio.run(client.call(
        "system",
        [{"role": "user", "content": "hi"}],
        thinking_policy=policy,
    ))
    second = asyncio.run(client.call(
        "system",
        [{"role": "user", "content": "again"}],
        thinking_policy=policy,
    ))

    assert first["content"] == second["content"] == "ok"
    first_kwargs, second_kwargs, third_kwargs, fourth_kwargs = [
        call.kwargs for call in create.await_args_list
    ]
    assert "temperature" in first_kwargs and "extra_body" in first_kwargs
    assert "temperature" not in second_kwargs and "extra_body" in second_kwargs
    assert "temperature" not in third_kwargs and "extra_body" not in third_kwargs
    assert "temperature" not in fourth_kwargs and "extra_body" not in fourth_kwargs
    clear_reasoning_support_cache()
    clear_temperature_support_cache()


def test_openai_client_normalizes_multipart_assistant_content(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from copanion.llm.openai_client import OpenAIClient

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="provider/model",
        base_url="https://openrouter.ai/api/v1",
        default_temperature=None,
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(
                content=[{"type": "text", "text": "first"}, {"text": "second"}],
                tool_calls=None,
                reasoning_content="private reasoning",
                reasoning=None,
                model_extra=None,
            ),
            finish_reason="stop",
        )],
        usage=None,
    )
    client.async_client.chat.completions.create = AsyncMock(return_value=chat_stream(response))

    result = asyncio.run(client.call("system", [{"role": "user", "content": "hi"}]))

    assert result["content"] == "first\nsecond"
    assert result["reasoning_content"] == "private reasoning"


def test_openai_vision_preserves_typed_unsupported_error(monkeypatch):
    from unittest.mock import AsyncMock

    from copanion.core.exceptions import VisionNotSupportedError
    from copanion.llm.openai_client import OpenAIClient

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="z-ai/glm-5.2",
        base_url="https://openrouter.ai/api/v1",
        default_temperature=None,
        max_retries=1,
    )
    client.async_client.chat.completions.create = AsyncMock(
        side_effect=RuntimeError("This model does not support image input")
    )

    with pytest.raises(VisionNotSupportedError):
        asyncio.run(client.call_with_vision(
            "system",
            [{"role": "user", "content": "describe"}],
            image_url="https://example.com/image.png",
        ))


@pytest.mark.parametrize(
    ("model", "content", "reasoning", "expected"),
    [
        ("openai/gpt-5.4", "gpt", None, "gpt"),
        (
            "anthropic/claude-opus-5",
            [{"type": "text", "text": "claude"}],
            [{"type": "reasoning", "text": "claude thought"}],
            "claude",
        ),
        (
            "google/gemini-3.1-pro-preview",
            [{"text": "gemini"}],
            "gemini thought",
            "gemini",
        ),
        ("z-ai/glm-5.2", "glm", "glm thought", "glm"),
    ],
)
def test_openrouter_advanced_model_protocol_shapes(
    monkeypatch, model, content, reasoning, expected
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from copanion.llm.openai_client import OpenAIClient
    from copanion.llm.thinking import ThinkingPolicy

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model=model,
        base_url="https://openrouter.ai/api/v1",
        default_temperature=None,
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(
                content=content,
                tool_calls=None,
                reasoning_content=reasoning,
                reasoning=None,
                model_extra=None,
            ),
            finish_reason="stop",
        )],
        usage=None,
    )
    create = AsyncMock(return_value=chat_stream(response))
    client.async_client.chat.completions.create = create

    result = asyncio.run(client.call(
        "system",
        [{"role": "user", "content": "Respond briefly."}],
        thinking_policy=ThinkingPolicy(
            mode="enabled", openai_reasoning_effort="medium"
        ),
    ))

    assert result["content"] == expected
    assert create.await_args.kwargs["extra_body"] == {
        "reasoning": {"effort": "medium"}
    }


def test_non_openrouter_slash_deployment_uses_native_reasoning_parameter(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from copanion.llm.openai_client import OpenAIClient
    from copanion.llm.thinking import ThinkingPolicy

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="team/gpt-deployment",
        base_url="https://gateway.example.com/v1",
        default_temperature=None,
    )
    response = SimpleNamespace(
        choices=[SimpleNamespace(
            message=SimpleNamespace(
                content="ok",
                tool_calls=None,
                reasoning_content=None,
                reasoning=None,
                reasoning_details=None,
                model_extra=None,
            ),
            finish_reason="stop",
        )],
        usage=None,
    )
    create = AsyncMock(return_value=chat_stream(response))
    client.async_client.chat.completions.create = create

    asyncio.run(client.call(
        "system",
        [{"role": "user", "content": "hi"}],
        thinking_policy=ThinkingPolicy(
            mode="enabled", openai_reasoning_effort="medium"
        ),
    ))

    assert create.await_args.kwargs["reasoning_effort"] == "medium"
    assert "extra_body" not in create.await_args.kwargs


def test_entra_preflight_failure_is_clear(monkeypatch):
    from types import SimpleNamespace

    from copanion.core.exceptions import LLMError
    from copanion.llm import openai_client as mod
    from copanion.llm.openai_client import OpenAIClient

    class FailingCredential:
        def get_token(self, *_args):
            raise RuntimeError("credential expired")

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    monkeypatch.setattr(
        mod,
        "get_settings",
        lambda: SimpleNamespace(
            agent_temperature=None,
            llm_auth_preflight_interval_seconds=0,
        ),
    )
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
    )
    client.api_type = "EntraID"
    client._entra_credential = FailingCredential()

    with pytest.raises(LLMError, match="credential preflight failed"):
        client._ensure_auth_ready_sync(force=True)


def test_entra_preflight_timeout_is_retryable():
    from copanion.core.exceptions import LLMError
    from copanion.llm.openai_client import OpenAIClient

    assert OpenAIClient._is_retryable(
        LLMError("Entra ID credential preflight timed out after 15s")
    )
    assert not OpenAIClient._is_retryable(
        LLMError("Entra ID credential preflight failed: credential expired")
    )


def test_open_plan_keeps_semantic_rejections_nonterminal():
    agent = _agent_skeleton()
    agent._current_plan = types.SimpleNamespace(has_incomplete_steps=lambda: True)
    runtime = AgentCompletionRuntime(agent)
    for _ in range(10):
        assert runtime.record_rejection(
            task="finish research", response="incomplete handoff",
            next_action="Resume evaluation setup and complete the remaining stages.",
        ) is None
