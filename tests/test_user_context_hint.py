"""Regression tests for the UserContext hint injection in
``Agent._prepare_llm_messages`` — specifically around the predicate
that decides which messages qualify as framework-only scaffolding.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict

import pytest

from copanion.core import agent_prompt_mixin
from copanion.core.agent import Agent
from copanion.core.context import MessageRole
from copanion.core.plan import PlanStep, TaskPlan
from copanion.core.prompt_composer import PromptComposer


class _Stub:
    async def call(self, **_: Any) -> Dict[str, Any]:  # pragma: no cover
        return {"content": "", "tool_calls": None, "usage": {}}

    async def call_with_vision(self, **_: Any) -> Dict[str, Any]:  # pragma: no cover
        return {"content": "", "tool_calls": None, "usage": {}}

    def validate_config(self) -> bool:
        return True


class _FakeSkillExecutor:
    skill_name = "demo-skill"
    workflow_status = "doing"
    required = None
    workspace = None
    history = True

    def get_active_skill(self) -> Any:
        return SimpleNamespace(name=self.skill_name)

    def get_skills_for_prompt(self) -> str:
        return "## Available Skills\n\n### demo-skill\n**Description:** demo"

    def render_authoritative_pipeline_state(self) -> str:
        return f"## Authoritative Pipeline State\nactive_skill: {self.skill_name}"

    def get_active_workflow_context(self) -> str:
        return f"## Active Orchestrator Workflow\n[{self.workflow_status}] {self.skill_name}"

    def get_active_skill_context(self, *, include_workflow=True) -> str:
        body = f"LONG ACTIVE SKILL INSTRUCTIONS for {self.skill_name}"
        return self.get_active_workflow_context() + "\n" + body if include_workflow else body

    def get_stage_required_deliverables(self):
        return self.required

    def get_active_workspace_path(self):
        return self.workspace

    def has_history(self) -> bool:
        return self.history

    def get_evidence_hints(self):
        return {"prior-stage": [{"exists": True, "path": "prior.json", "size": 123}]}


def test_azure_blob_zero_capacity_is_treated_as_sufficient(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "shutil.disk_usage",
        lambda _: SimpleNamespace(total=0, used=0, free=0),
    )
    monkeypatch.setattr(agent_prompt_mixin, "_is_azure_blob_mount", lambda _: True)

    hint = Agent(_Stub(), tools=[], debug=False, persist_context=False)._build_user_context_hint()

    assert "disk_policy: CLUSTER AZURE BLOB STORAGE" in hint
    assert "Assume storage is sufficient" in hint
    assert "UNKNOWN" not in hint
    assert "LOW DISK" not in hint


def test_non_blob_zero_capacity_still_triggers_low_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "shutil.disk_usage",
        lambda _: SimpleNamespace(total=0, used=0, free=0),
    )
    monkeypatch.setattr(agent_prompt_mixin, "_is_azure_blob_mount", lambda _: False)

    hint = Agent(_Stub(), tools=[], debug=False, persist_context=False)._build_user_context_hint()

    assert "disk_free: 0.0 GiB of 0.0 GiB" in hint
    assert "disk_policy: LOW DISK" in hint


# ── Predicate ───────────────────────────────────────────────────────────


def test_is_framework_hint_only_pure_scaffold() -> None:
    """A standalone hint block is framework-only."""
    content = "[[AGENT_HINT: Plan Status]]\n1. do X\n2. do Y\n[[/AGENT_HINT]]"
    assert Agent._is_framework_hint_only(content)


def test_is_framework_hint_only_plain_user_text() -> None:
    """Plain user text with no hint prefix is not framework-only."""
    assert not Agent._is_framework_hint_only("find top 5 ML conferences")
    assert not Agent._is_framework_hint_only("")


def test_is_framework_hint_only_hint_prepended_user_message() -> None:
    """A hint block followed by real user text is NOT framework-only —
    this is the exact shape produced by the UserContext injection, and
    it must not be misclassified as scaffolding."""
    content = (
        "[[AGENT_HINT: UserContext]]\n"
        "now: 2026-04-23T00:00:00\n"
        "date: 2026-04-23\n"
        "[[/AGENT_HINT]]\n\n"
        "find top 5 ML conferences"
    )
    assert not Agent._is_framework_hint_only(content)


def test_is_framework_hint_only_malformed_hint_conservative() -> None:
    """An unterminated hint block is treated as framework-only to be
    safe — users wouldn't realistically type this."""
    content = "[[AGENT_HINT: Abort]]\nuser aborted"
    assert Agent._is_framework_hint_only(content)


def test_is_framework_hint_only_rejects_non_string() -> None:
    """Vision-message content (a list of parts) isn't framework-only."""
    assert not Agent._is_framework_hint_only(None)
    assert not Agent._is_framework_hint_only([{"type": "text", "text": "x"}])


# ── _prepare_llm_messages injection behaviour ─────────────────────────


async def test_injection_targets_latest_real_user_message() -> None:
    """Framework-only scaffolding stays distinguishable from real user turns.

    UserContext is now emitted through the dynamic trailing hint rather than
    prepended into conversation history, so preparing messages should preserve
    both the latest real user turn and the later framework scaffold unchanged.
    """
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    agent.context.add_message(MessageRole.USER, "real research task")
    agent.context.add_message(MessageRole.ASSISTANT, "on it")
    # Simulate a persisted framework hint in conversation_history
    # (Abort, Compact Boundary, etc.) as the *most recent* user turn.
    agent.context.add_message(
        MessageRole.USER,
        "[[AGENT_HINT: Abort]]\nuser requested stop\n[[/AGENT_HINT]]",
    )

    msgs = agent._prepare_llm_messages()
    assert any(m.get("content") == "real research task" for m in msgs)
    assert any(
        isinstance(m.get("content"), str)
        and m["content"].startswith("[[AGENT_HINT: Abort]]")
        for m in msgs
    )

    dynamic_hint = agent._build_dynamic_context_hint()
    assert dynamic_hint is not None
    assert "UserContext" in dynamic_hint["content"]


async def test_injection_does_not_mutate_conversation_history() -> None:
    """Prepending the hint on the per-turn dict copy must never bleed
    back into the pristine Message objects held by Context."""
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    agent.context.add_message(MessageRole.USER, "find top 5 ML conferences")
    agent.context.add_message(MessageRole.ASSISTANT, "results")

    # Two successive calls to prepare messages.
    agent._prepare_llm_messages()
    agent._prepare_llm_messages()

    # Every Message in conversation_history stays pristine.
    for m in agent.context.conversation_history:
        assert not m.content.startswith("[[AGENT_HINT: UserContext]]"), (
            f"UserContext hint leaked into conversation_history: {m.content[:80]!r}"
        )


async def test_active_skill_instructions_live_in_cached_frame_not_tail() -> None:
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    agent.context.add_message(MessageRole.USER, "use the demo skill")
    agent.skill_executor = _FakeSkillExecutor()

    agent._refresh_dynamic_context_frames(step=1)
    frames = [
        m for m in agent.context.conversation_history
        if m.metadata.get("source") == "dynamic_context_frame"
    ]
    skill_frames = [
        m for m in frames
        if m.metadata.get("dynamic_context_frame_key") == "skill"
    ]
    assert len(skill_frames) == 1
    assert "LONG ACTIVE SKILL INSTRUCTIONS" in skill_frames[0].content
    assert "Authoritative Pipeline State" not in skill_frames[0].content
    assert "Active Orchestrator Workflow" not in skill_frames[0].content

    hint = agent._build_dynamic_context_hint()
    assert hint is not None
    assert "LONG ACTIVE SKILL INSTRUCTIONS" not in hint["content"]
    assert "active_skill: demo-skill" in hint["content"]
    assert "Authoritative Pipeline State" in hint["content"]
    assert "Active Orchestrator Workflow" in hint["content"]


def test_skill_state_changes_leave_static_prefix_and_history_unchanged(tmp_path):
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    executor = _FakeSkillExecutor()
    executor.required = ["results.json"]
    executor.workspace = str(tmp_path)
    executor.history = False
    agent.skill_executor = executor
    agent.context.add_message(MessageRole.USER, "run the research task")
    agent._refresh_dynamic_context_frames(step=1)
    before = agent._prepare_llm_messages()
    static = next(m['content'] for m in before
                  if m['_source_msg'].metadata.get('dynamic_context_frame_key') == 'skill')
    assert "LONG ACTIVE SKILL INSTRUCTIONS" in static
    assert "results.json" in static
    assert "MISSING" not in static and "[ok]" not in static
    assert "[MISSING] `results.json`" in agent._build_dynamic_context_hint()["content"]
    assert "Prior Workspace Artifacts Detected" in agent._build_dynamic_context_hint()["content"]

    history_len = len(agent.context.conversation_history)
    executor.workflow_status = "done"
    executor.history = True
    (tmp_path / "results.json").write_text("{}")
    agent._refresh_dynamic_context_frames(step=2)
    assert len(agent.context.conversation_history) == history_len
    assert agent._prepare_llm_messages() == before
    hint = agent._build_dynamic_context_hint()["content"]
    assert "[done] demo-skill" in hint
    assert "[ok] `results.json`" in hint
    assert "[MISSING]" not in hint
    assert "Prior Workspace Artifacts Detected" not in hint
    assert "LONG ACTIVE SKILL INSTRUCTIONS" not in hint
    assert not any("[done] demo-skill" in message.content for message in agent.context.conversation_history)

    agent.context.add_message(MessageRole.ASSISTANT, "Collected the evidence.")
    agent._refresh_dynamic_context_frames(step=3)
    after = agent._prepare_llm_messages()
    assert after[:len(before)] == before


def test_skill_switch_appends_new_instructions_after_unchanged_history():
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    executor = _FakeSkillExecutor()
    agent.skill_executor = executor
    agent.context.add_message(MessageRole.USER, "run the research task")
    agent._refresh_dynamic_context_frames(step=1)
    before = agent._prepare_llm_messages()
    executor.skill_name = "next-skill"
    agent._refresh_dynamic_context_frames(step=2)
    messages = agent._prepare_llm_messages()
    assert messages[0]["_source_msg"].metadata["dynamic_context_frame_key"] == "skills_registry"
    assert messages[:len(before)] == before
    assert messages[-1]["_source_msg"].metadata["dynamic_context_frame_key"] == "skill"
    text = "\n".join(message["content"] for message in messages)
    assert text.count("LONG ACTIVE SKILL INSTRUCTIONS") == 2
    assert "LONG ACTIVE SKILL INSTRUCTIONS for next-skill" in text
    assert "LONG ACTIVE SKILL INSTRUCTIONS for demo-skill" in text


def test_long_workflow_does_not_truncate_deliverable_or_recovery_state(tmp_path):
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    executor = _FakeSkillExecutor()
    executor.workspace = str(tmp_path)
    executor.required = ["final.pdf"]
    executor.history = False
    executor.get_active_workflow_context = lambda: "## Workflow\n" + "evidence " * 12_000
    agent.skill_executor = executor
    hint = agent._build_dynamic_context_hint()["content"]
    assert "[MISSING] `final.pdf`" in hint
    assert "Prior Workspace Artifacts Detected" in hint
    assert "mark_stages_completed" in hint


@pytest.mark.parametrize("dedupe", [True, False])
def test_subagent_reminder_updates_and_clears_only_in_live_tail(monkeypatch, dedupe):
    monkeypatch.setattr("copanion.utils.config.get_settings", lambda: SimpleNamespace(
        prompt_frame_dedupe_enabled=dedupe))
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    agent.context.add_message(MessageRole.USER, "Compare the reports")
    # Restored old sessions must not send stale reminders or clear markers.
    agent._persist_dynamic_context_frame("subagent_outputs", "Old reports", "STALE REPORTS")
    agent._clear_dynamic_context_frame("subagent_outputs")
    meta = {"subagent_report_paths": ["/reports/a.md"]}
    agent._exec_ctx = SimpleNamespace(metadata=meta)
    agent._refresh_dynamic_context_frames()
    before = agent._prepare_llm_messages()
    assert not any("subagent_outputs" in m["content"] or "STALE REPORTS" in m["content"]
                   for m in before)
    assert "Subagent Outputs Awaiting Synthesis" not in agent._build_dynamic_context_hint()["content"]

    meta["subagent_report_paths"].append("/reports/b.md")
    agent._refresh_dynamic_context_frames()
    active = agent._build_dynamic_context_hint()["content"]
    assert active.count("## Subagent Outputs Awaiting Synthesis") == 1
    assert "integrate_subagent_reports" in active
    assert "/reports/a.md" in active and "/reports/b.md" in active
    assert "Cached Context Frame: Subagent" not in active
    assert agent._prepare_llm_messages() == before
    frames = PromptComposer(agent).build_prompt_frames()
    assert not any(f.name == "dynamic_context:subagent_outputs" for f in frames)
    assert any(f.placement == "trailing_hint" and "Awaiting Synthesis" in f.content for f in frames)

    # Tool calls/results remain chronological and are never replaced by status.
    agent.context.add_message(MessageRole.ASSISTANT, "", metadata={"tool_calls": [
        {"id": "call_integrate", "name": "integrate_subagent_reports", "input": {}}
    ]})
    agent.context.add_message(MessageRole.TOOL, "Reports integrated: /reports/summary.md",
                              metadata={"tool_call_id": "call_integrate", "tool_name": "integrate_subagent_reports"})
    meta["subagent_reports_synthesized_paths"] = ["/reports/a.md", "/reports/b.md"]
    agent._refresh_dynamic_context_frames()
    after = agent._prepare_llm_messages()
    assert after[:len(before)] == before
    assert after[-1]["content"] == "Reports integrated: /reports/summary.md"
    assert "Awaiting Synthesis" not in agent._build_dynamic_context_hint()["content"]

    # A new batch updates only the live reminder and excludes integrated paths.
    meta["subagent_report_paths"].extend(["/reports/c.md", "/reports/d.md"])
    agent._refresh_dynamic_context_frames()
    updated = agent._build_dynamic_context_hint()["content"]
    assert "/reports/c.md" in updated and "/reports/d.md" in updated
    assert "/reports/a.md" not in updated and "/reports/b.md" not in updated
    assert agent._prepare_llm_messages() == after
    assert sum(m.metadata.get("dynamic_context_frame_key") == "subagent_outputs"
               for m in agent.context.conversation_history) == 2  # legacy only


def test_plan_updates_only_change_tail_and_filter_restored_plan_frames():
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    agent.context.add_message(MessageRole.USER, "Complete this task")
    agent._persist_dynamic_context_frame("plan", "Plan", "STALE SAVED PLAN", step=0)
    plan = TaskPlan(goal="CURRENT TASK", steps=[PlanStep(id=1, description="Gather evidence")])
    agent._current_plan = plan
    agent._refresh_dynamic_context_frames(step=1)
    before = agent._prepare_llm_messages()
    hint = agent._build_dynamic_context_hint()["content"]
    assert "## Plan Status" in hint
    assert hint.count(plan.render()) == 1
    assert "STALE SAVED PLAN" not in hint
    assert not any("STALE SAVED PLAN" in message["content"] for message in before)
    frames = PromptComposer(agent).build_prompt_frames()
    assert not any(frame.name == "dynamic_context:plan" for frame in frames)

    plan.steps[0].status = "doing"
    plan.steps[0].result = "CURRENT RESULT"
    agent._refresh_dynamic_context_frames(step=2)
    assert agent._prepare_llm_messages() == before
    updated = agent._build_dynamic_context_hint()["content"]
    assert "CURRENT RESULT" in updated
    assert updated.count("## Current Plan:") == 1
    assert "Cached Context Frame: Plan" not in updated
    # Updating a plan must not persist another plan frame or a trailing hint.
    assert sum(message.metadata.get("dynamic_context_frame_key") == "plan"
               for message in agent.context.conversation_history) == 1

    plan.steps[0].status = "done"
    assert "All steps are complete" in agent._build_dynamic_context_hint()["content"]
    agent._current_plan = None
    agent._refresh_dynamic_context_frames(step=3)
    assert "## Plan Status" not in agent._build_dynamic_context_hint()["content"]
    assert agent._prepare_llm_messages() == before


def test_long_current_plan_is_not_truncated_by_operational_hint_budget():
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    agent._current_plan = TaskPlan(goal="Long plan", steps=[
        PlanStep(id=index, description=f"Step {index}: " + "evidence " * 100)
        for index in range(1, 101)
    ])
    hint = agent._build_dynamic_context_hint()["content"]
    assert "Step 100:" in hint
    assert "step_updates" in hint
    assert hint.count("## Current Plan:") == 1


async def test_compaction_keeps_one_static_skill_prefix():
    from copanion.core.compaction.autocompact import apply_autocompact

    class Summarizer:
        async def call(self, **kwargs):
            return {"content": "<task_context>Earlier evidence collected.</task_context>"}

    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    agent.skill_executor = _FakeSkillExecutor()
    agent.context.add_message(MessageRole.USER, "run the research task")
    agent._refresh_dynamic_context_frames(step=1)
    skill = next(m['content'] for m in agent._prepare_llm_messages()
                 if m['_source_msg'].metadata.get('dynamic_context_frame_key') == 'skill')
    for index in range(12):
        agent.context.add_message(MessageRole.USER, f"Observation {index}: " + "evidence " * 100)
        agent.context.add_message(MessageRole.ASSISTANT, f"Recorded {index}.")
    await apply_autocompact(agent.context, llm_client=Summarizer(), keep_tail_turns=4)
    agent._refresh_dynamic_context_frames(step=2)
    messages = agent._prepare_llm_messages()
    assert any(m['content'] == skill for m in messages)
    assert sum("LONG ACTIVE SKILL INSTRUCTIONS" in message["content"] for message in messages) == 1
    assert "Active Orchestrator Workflow" in agent._build_dynamic_context_hint()["content"]


async def test_injection_idempotent_on_reinvocation() -> None:
    """If some future refactor calls _prepare_llm_messages repeatedly
    the predicate must still identify the latest real user turn — not
    be fooled into skipping it just because it carries a hint prefix
    from a prior pass (hypothetical — doesn't happen today but defends
    against regressions)."""
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    agent.context.add_message(MessageRole.USER, "please continue")

    # Craft a synthetic dict that simulates a previously-prepended
    # user message, and verify the predicate treats it as NOT
    # framework-only — i.e. it's still a valid target for injection.
    hint = agent._build_user_context_hint()
    prepended_content = f"{hint}\n\nplease continue"
    assert Agent._is_framework_hint_only(prepended_content) is False, (
        "hint-prepended content must not be classified as framework-only"
    )


@pytest.mark.parametrize("restoring", [False, True])
def test_successful_tool_delivery_does_not_inject_duplicate_skill_frame(restoring):
    from copanion.skills.instructions import instruction_block
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    executor = _FakeSkillExecutor()
    agent.skill_executor = executor
    agent.context.add_message(MessageRole.USER, "continue")
    body = instruction_block(executor.get_active_skill_context(include_workflow=False))
    name = "deactivate_skill" if restoring else "activate_skill"
    agent.context.add_message(MessageRole.ASSISTANT, "", metadata={
        "tool_calls": [{"id": "activation", "name": name, "input": {}}]})
    agent.context.add_message(MessageRole.TOOL, body, metadata={
        "tool_name": name, "tool_call_id": "activation"})
    agent._refresh_dynamic_context_frames()
    agent._refresh_dynamic_context_frames()
    assert not any(m.metadata.get("dynamic_context_frame_key") == "skill"
                   for m in agent.context.conversation_history)
    messages = agent._prepare_llm_messages()
    assert sum(body in str(m.get("content", "")) for m in messages) == 1
    assert "active_skill: demo-skill" in agent._build_skill_state_hint()


def test_missing_instructions_recovered_after_history_replacement():
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    executor = _FakeSkillExecutor()
    agent.skill_executor = executor
    agent.context.add_message(MessageRole.USER, "continue")
    agent._refresh_dynamic_context_frames()
    executor.skill_name = "next-skill"
    # Simulate compacted/restored working history retaining only the old skill.
    agent._refresh_dynamic_context_frames()
    agent._refresh_dynamic_context_frames()
    frames = [m for m in agent.context.conversation_history
              if m.metadata.get("dynamic_context_frame_key") == "skill"]
    assert len(frames) == 2
    assert "for next-skill" in frames[-1].content
    # Whole-history compaction drops the carriers. Rebuild before provider retry.
    agent.context.conversation_history = []
    _, messages = agent._rebuild_provider_input("system")
    body = executor.get_active_skill_context(include_workflow=False)
    assert sum(body in str(m.get("content", "")) for m in messages) == 1
    assert "active_skill: next-skill" in messages[-1]["content"]


def test_legacy_skill_clear_requires_new_recovery_on_auto_reactivation():
    agent = Agent(_Stub(), tools=[], debug=False, persist_context=False)
    agent.skill_executor = _FakeSkillExecutor()
    agent._refresh_dynamic_context_frames()
    agent._clear_dynamic_context_frame("skill")
    agent._refresh_dynamic_context_frames()
    frames = [m for m in agent.context.conversation_history
              if m.metadata.get("dynamic_context_frame_key") == "skill"]
    assert len(frames) == 3
    assert frames[1].metadata["dynamic_context_frame_cleared"] is True
    assert frames[-1].metadata["dynamic_context_frame_cleared"] is False
    assert "LONG ACTIVE SKILL INSTRUCTIONS" in frames[-1].content
    agent._refresh_dynamic_context_frames()
    assert len(agent.context.conversation_history) == len(frames) + 1  # registry
