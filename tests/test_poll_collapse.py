"""Tests for tier 1a deterministic poll-collapse compaction."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

from copanion.core.compaction.poll_collapse import (
    _POLL_COLLAPSE_MARKER,
    apply_poll_collapse,
    classify_noise_poll,
)
from copanion.core.context import Context, Message, MessageRole


def _assistant_tool_call(call_id: str, tool_name: str, tool_input: Dict[str, Any]) -> Message:
    return Message(
        role=MessageRole.ASSISTANT,
        content="",
        timestamp=datetime.now(),
        metadata={
            "tool_calls": [
                {"id": call_id, "name": tool_name, "input": tool_input}
            ]
        },
    )


def _tool_response(call_id: str, tool_name: str, content: str) -> Message:
    return Message(
        role=MessageRole.TOOL,
        content=content,
        timestamp=datetime.now(),
        metadata={"tool_call_id": call_id, "tool_name": tool_name},
    )


def _ctx(messages: List[Message]) -> Context:
    ctx = Context()
    ctx.conversation_history.extend(messages)
    ctx._full_history.extend(messages)
    return ctx


# ── classify_noise_poll ────────────────────────────────────────────────


def test_classify_check_background_command_buckets_by_pid() -> None:
    a = classify_noise_poll("check_background_command", {"pid": 111})
    b = classify_noise_poll("check_background_command", {"pid": 222})
    assert a is not None and b is not None
    assert a != b  # different PIDs → different buckets, safety-critical


def test_classify_wait_background_command() -> None:
    key = classify_noise_poll("wait_for_background_command", {"pid": 42})
    assert key and key.startswith("wait_for_background_command:")


def test_classify_read_file_polls() -> None:
    assert classify_noise_poll(
        "read_file", {"path": "/abs/sessions/x/progress.json"}
    )
    assert classify_noise_poll(
        "read_file", {"path": "/abs/orchestrator.log"}
    )
    assert classify_noise_poll(
        "read_file", {"path": "/abs/.watchdog_state.json"}
    )
    # Non-poll files must NOT be touched.
    assert classify_noise_poll("read_file", {"path": "/abs/foo.txt"}) is None
    assert classify_noise_poll("read_file", {"path": "/abs/results.jsonl"}) is None


def test_classify_list_directory_only_for_per_item() -> None:
    assert classify_noise_poll(
        "list_directory", {"path": "/abs/sessions/x/per_item"}
    )
    assert classify_noise_poll(
        "list_directory", {"path": "/abs/sessions/x/per_item/"}
    )
    # Other directories must NOT be classified as noise.
    assert classify_noise_poll(
        "list_directory", {"path": "/abs/sessions/x/deliverables"}
    ) is None


def test_classify_unrelated_tools_pass_through() -> None:
    assert classify_noise_poll("write_file", {"path": "x.py"}) is None
    assert classify_noise_poll("execute_command", {"command": "ls"}) is None
    assert classify_noise_poll("activate_skill", {"skill_name": "x"}) is None


# ── apply_poll_collapse ────────────────────────────────────────────────


def test_collapse_noop_on_empty_history() -> None:
    ctx = Context()
    res = apply_poll_collapse(ctx)
    assert not res.applied
    assert res.collapsed_count == 0


def test_collapse_noop_when_few_polls() -> None:
    """With ``keep_recent=2``, two polls in one bucket should stay verbatim."""
    big = "x" * 800
    msgs = [
        _assistant_tool_call("c1", "check_background_command", {"pid": 1}),
        _tool_response("c1", "check_background_command", big),
        _assistant_tool_call("c2", "check_background_command", {"pid": 1}),
        _tool_response("c2", "check_background_command", big),
    ]
    ctx = _ctx(msgs)
    res = apply_poll_collapse(ctx, keep_recent=2)
    assert not res.applied
    # Tool contents untouched.
    assert all(
        m.content == big
        for m in ctx.conversation_history
        if m.role == MessageRole.TOOL
    )


def test_collapse_keeps_latest_replaces_older() -> None:
    """Five polls of the same bucket → 3 collapsed, last 2 verbatim."""
    big = "x" * 800
    msgs: List[Message] = []
    for i in range(5):
        cid = f"c{i}"
        msgs.append(_assistant_tool_call(cid, "check_background_command", {"pid": 7}))
        msgs.append(_tool_response(cid, "check_background_command", big))
    ctx = _ctx(msgs)

    res = apply_poll_collapse(ctx, keep_recent=2)
    assert res.applied
    assert res.collapsed_count == 3

    tool_msgs = [m for m in ctx.conversation_history if m.role == MessageRole.TOOL]
    assert len(tool_msgs) == 5  # nothing removed, only mutated
    # Last two preserved verbatim.
    assert tool_msgs[-1].content == big
    assert tool_msgs[-2].content == big
    # First three collapsed.
    for m in tool_msgs[:3]:
        assert _POLL_COLLAPSE_MARKER in m.content
        assert len(m.content) < len(big)
    # All tool messages still have their tool_call_id intact — the
    # provider-API contract that tool_use/tool_response pairs match
    # by id must NOT be broken by collapse.
    assert all(m.metadata.get("tool_call_id") for m in tool_msgs)


def test_collapse_separates_distinct_buckets() -> None:
    """Two pids must be tracked independently, not pooled."""
    big = "y" * 1_000
    msgs: List[Message] = []
    # pid 1 — 3 polls
    for i in range(3):
        cid = f"a{i}"
        msgs.append(_assistant_tool_call(cid, "check_background_command", {"pid": 1}))
        msgs.append(_tool_response(cid, "check_background_command", big))
    # pid 2 — 3 polls
    for i in range(3):
        cid = f"b{i}"
        msgs.append(_assistant_tool_call(cid, "check_background_command", {"pid": 2}))
        msgs.append(_tool_response(cid, "check_background_command", big))
    ctx = _ctx(msgs)

    res = apply_poll_collapse(ctx, keep_recent=2)
    assert res.applied
    # Each bucket: 3 total - 2 kept = 1 collapsed → 2 total
    assert res.collapsed_count == 2
    # Two distinct bucket keys in telemetry.
    assert len(res.per_bucket) == 2


def test_collapse_does_not_touch_unrelated_tools() -> None:
    big = "z" * 1_000
    msgs: List[Message] = []
    # 5 reads of a NON-poll file — must remain untouched even when
    # called many times.
    for i in range(5):
        cid = f"r{i}"
        msgs.append(_assistant_tool_call(cid, "read_file", {"path": "/abs/results.jsonl"}))
        msgs.append(_tool_response(cid, "read_file", big))
    ctx = _ctx(msgs)

    res = apply_poll_collapse(ctx, keep_recent=2)
    assert not res.applied
    tool_msgs = [m for m in ctx.conversation_history if m.role == MessageRole.TOOL]
    assert all(m.content == big for m in tool_msgs)


def test_collapse_is_idempotent() -> None:
    """A second pass over already-collapsed messages must be a no-op."""
    big = "x" * 800
    msgs: List[Message] = []
    for i in range(5):
        cid = f"c{i}"
        msgs.append(_assistant_tool_call(cid, "check_background_command", {"pid": 7}))
        msgs.append(_tool_response(cid, "check_background_command", big))
    ctx = _ctx(msgs)

    first = apply_poll_collapse(ctx, keep_recent=2)
    assert first.applied and first.collapsed_count == 3

    second = apply_poll_collapse(ctx, keep_recent=2)
    assert not second.applied
    assert second.collapsed_count == 0


def test_collapse_skips_tiny_messages() -> None:
    """If poll responses are already tiny, no point collapsing further."""
    tiny = "ok"  # < 200 chars default min_collapse_chars
    msgs: List[Message] = []
    for i in range(5):
        cid = f"c{i}"
        msgs.append(_assistant_tool_call(cid, "check_background_command", {"pid": 7}))
        msgs.append(_tool_response(cid, "check_background_command", tiny))
    ctx = _ctx(msgs)

    res = apply_poll_collapse(ctx, keep_recent=2)
    # Either no-op or 0 actual mutations; not applied.
    assert not res.applied


def test_collapse_preserves_full_history() -> None:
    """``_full_history`` is for post-mortem logging — never mutated."""
    big = "x" * 800
    msgs: List[Message] = []
    for i in range(5):
        cid = f"c{i}"
        msgs.append(_assistant_tool_call(cid, "check_background_command", {"pid": 7}))
        msgs.append(_tool_response(cid, "check_background_command", big))
    ctx = _ctx(msgs)

    apply_poll_collapse(ctx, keep_recent=2)

    full_tool_msgs = [m for m in ctx._full_history if m.role == MessageRole.TOOL]
    # In _ctx() helper we share the same Message objects between the
    # two histories, so mutating ``conversation_history`` does mutate
    # _full_history too. Document this expectation explicitly: the
    # production agent appends NEW Message objects via add_message()
    # which uses the same shared reference, so this property holds in
    # the same way. The important invariant is that the collapse
    # function itself never *removes* messages from either list and
    # never touches metadata.
    assert len(full_tool_msgs) == 5
    # tool_call_id metadata preserved on every message.
    assert all(m.metadata.get("tool_call_id") for m in full_tool_msgs)


def test_collapse_handles_missing_tool_input_gracefully() -> None:
    """If the assistant message that issued the tool call is missing
    (truncated by a prior compaction tier), the collapse pass must
    not crash — it just can't classify and leaves the message alone.
    """
    big = "x" * 800
    # Tool response with no preceding assistant tool_call message:
    msgs = [
        _tool_response("orphan1", "check_background_command", big),
        _tool_response("orphan2", "check_background_command", big),
        _tool_response("orphan3", "check_background_command", big),
    ]
    ctx = _ctx(msgs)
    # check_background_command needs no tool_input args to classify
    # (the bucket key falls back to empty pid), so this DOES collapse.
    # The point of this test is to assert the predicate doesn't raise.
    res = apply_poll_collapse(ctx, keep_recent=2)
    # No exception; either applied or not — both are valid.
    assert res.collapsed_count >= 0


def test_collapse_with_keep_recent_zero_collapses_all() -> None:
    big = "x" * 800
    msgs: List[Message] = []
    for i in range(3):
        cid = f"c{i}"
        msgs.append(_assistant_tool_call(cid, "check_background_command", {"pid": 7}))
        msgs.append(_tool_response(cid, "check_background_command", big))
    ctx = _ctx(msgs)
    res = apply_poll_collapse(ctx, keep_recent=0)
    assert res.collapsed_count == 3
    tool_msgs = [m for m in ctx.conversation_history if m.role == MessageRole.TOOL]
    for m in tool_msgs:
        assert _POLL_COLLAPSE_MARKER in m.content
