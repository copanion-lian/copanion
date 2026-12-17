from __future__ import annotations

from types import SimpleNamespace

from copanion.core.compaction.transition import apply_transition_compaction
from copanion.core.context import Context, MessageRole, ToolCall


def _add_turns(context: Context, prefix: str) -> None:
    for index in range(6):
        context.add_message(MessageRole.USER, f"{prefix} question {index}")
        context.add_message(MessageRole.ASSISTANT, f"{prefix} answer {index}")


def test_latest_prose_handoff_and_activation_call_survive_transition(monkeypatch) -> None:
    monkeypatch.setattr(
        "copanion.core.compaction.transition.get_settings",
        lambda: SimpleNamespace(agent_compaction_transition_keep_tail_turns=1),
    )
    context = Context()
    _add_turns(context, "prior stage")
    handoff = "The measurements are ready. Next, analyze the variance using runs/E1.json."
    calls = [{"id": "activate-next", "name": "activate_skill", "input": {
        "skill_name": "research-result-analysis",
    }}]
    context.add_message(MessageRole.ASSISTANT, handoff, metadata={"tool_calls": calls})
    result = apply_transition_compaction(SimpleNamespace(context=context), "research-experiment-run")
    assert result.applied
    assert context.conversation_history[-1].content == handoff
    assert context.conversation_history[-1].metadata["tool_calls"] == calls


def test_transition_compaction_preserves_cumulative_stage_artifacts() -> None:
    context = Context()
    context.state.current_task = "research task"
    _add_turns(context, "first")
    context.action_history.append(ToolCall(
        tool_name="write_file",
        tool_input={
            "output_format": "json",
            "output_path": "artifacts/first.json",
        },
        artifacts=["paper/first.md"],
    ))
    agent = SimpleNamespace(context=context)

    first = apply_transition_compaction(agent, "research-topic-init")
    assert first.applied

    _add_turns(context, "second")
    context.action_history.append(ToolCall(
        tool_name="write_file",
        tool_input={"file_path": "paper/second.md"},
        artifacts=["figures/result.png"],
    ))
    second = apply_transition_compaction(agent, "research-problem-decompose")

    assert second.applied
    boundary = next(
        message
        for message in context.conversation_history
        if message.metadata.get("compact_marker") == "skill_transition"
    )
    assert boundary.metadata["transition_stages"] == [
        "research-topic-init",
        "research-problem-decompose",
    ]
    assert boundary.metadata["transition_artifacts"] == [
        "paper/first.md",
        "artifacts/first.json",
        "figures/result.png",
        "paper/second.md",
    ]
    assert "json" not in boundary.metadata["transition_artifacts"]
    assert "research-topic-init -> research-problem-decompose" in boundary.content


def test_transition_compaction_artifact_cap_keeps_newest_stage(
    monkeypatch,
) -> None:
    from copanion.core.compaction import transition

    monkeypatch.setattr(transition, "get_settings", lambda: SimpleNamespace(
        agent_compaction_on_skill_transition=True,
        agent_compaction_transition_keep_tail_turns=4,
        agent_compaction_transition_artifact_limit=2,
    ))
    context = Context()
    _add_turns(context, "first")
    context.action_history.append(ToolCall(
        tool_name="write_file",
        tool_input={},
        artifacts=["old/one.txt", "old/two.txt"],
    ))
    agent = SimpleNamespace(context=context)
    assert apply_transition_compaction(agent, "stage-one").applied

    _add_turns(context, "second")
    context.action_history.append(ToolCall(
        tool_name="write_file",
        tool_input={},
        artifacts=["old/one.txt", "new/result.json"],
    ))
    assert apply_transition_compaction(agent, "stage-two").applied

    boundary = next(
        message
        for message in context.conversation_history
        if message.metadata.get("compact_marker") == "skill_transition"
    )
    assert boundary.metadata["transition_artifacts"] == [
        "old/one.txt",
        "new/result.json",
    ]


def test_transition_compaction_inferred_paths_keep_action_recency(
    monkeypatch,
) -> None:
    from copanion.core.compaction import transition

    monkeypatch.setattr(transition, "get_settings", lambda: SimpleNamespace(
        agent_compaction_on_skill_transition=True,
        agent_compaction_transition_keep_tail_turns=4,
        agent_compaction_transition_artifact_limit=1,
    ))
    context = Context()
    _add_turns(context, "stage")
    context.action_history.extend([
        ToolCall(
            tool_name="read_file",
            tool_input={"file_path": "z-old.json"},
        ),
        ToolCall(
            tool_name="write_file",
            tool_input={"file_path": "a-new.json"},
        ),
    ])

    assert apply_transition_compaction(
        SimpleNamespace(context=context), "stage"
    ).applied
    boundary = next(
        message
        for message in context.conversation_history
        if message.metadata.get("compact_marker") == "skill_transition"
    )
    assert boundary.metadata["transition_artifacts"] == ["a-new.json"]
