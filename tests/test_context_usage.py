"""What fills the context window: measured at the model call, reported to the
interface, kept with the conversation and shown by /context."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from copanion.cli.commands.display_cmds import ContextCommand
from copanion.cli.model_choice import ModelChoice
from copanion.core.compaction import runner
from copanion.core.context import Context, MessageRole
from copanion.core.context_usage import PARTS, measure_context
from copanion.core.runtime.model import AgentBackboneModelRuntime
from copanion.core.model_usage import AccountedModelClient
from copanion.llm.model_selection import (
    COMPACT_AT_RANGE,
    ModelSelection,
    bind_model_selection,
    token_setting,
)
from copanion.mcp.proxy_tool import MCPProxyTool
from tests.test_ask_human_session import ask_app, receive_json  # noqa: F401


def _tool(name, description):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {}}}


def _agent(model="some-new-model", window=1000):
    return SimpleNamespace(
        context=Context(),
        llm_client=SimpleNamespace(model=model, max_context_tokens=window, estimate_tokens=len),
        tools={"look_up": MCPProxyTool("srv", "look_up", "", {}, None), "read_file": object()},
        _exec_ctx=SimpleNamespace(on_tool_event=None, subagent_depth=0),
    )


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    values = SimpleNamespace(llm_max_context_tokens=0)
    monkeypatch.setattr(runner, "get_settings", lambda: values)
    monkeypatch.setattr("copanion.utils.config.get_settings", lambda: values)
    monkeypatch.setattr("copanion.llm.model_selection.get_settings", lambda: values)
    return values


def _messages():
    def frame(key):
        return SimpleNamespace(metadata={"source": "dynamic_context_frame", "dynamic_context_frame_key": key})

    return [
        {"role": "user", "content": "s" * 100, "_source_msg": frame("skills_registry")},
        {"role": "user", "content": "m" * 200, "_source_msg": frame("task_memory")},
        {"role": "user", "content": "f" * 300, "_source_msg": frame("uploaded_files")},
        {"role": "tool", "name": "activate_skill", "content": "i" * 400},
        {"role": "user", "content": "q" * 500},
    ]


def _measure(agent, input_tokens=600, messages=None):
    return measure_context(
        agent,
        system_prompt="p" * 700,
        messages=messages or _messages(),
        tools=[_tool("read_file", "r" * 50), _tool("look_up", "l" * 250)],
        input_tokens=input_tokens,
    )


def _parts(usage):
    return {part["id"]: part["tokens"] for part in usage["parts"]}


def test_parts_add_up_to_what_the_provider_counted():
    usage = _measure(_agent())
    parts = _parts(usage)

    assert tuple(parts) == PARTS
    assert sum(parts.values()) == usage["used"] == 600
    assert parts["system_prompt"] == round(700 / 4.5)
    # The skill list and the activated instructions; what was remembered.
    assert parts["skills"] == round(100 / 4.5) + round(400 / 4.5)
    assert parts["memory"] == round(200 / 4.5)
    assert parts["mcp_tools"] > parts["tools"]


def test_a_growing_conversation_changes_only_the_messages():
    agent = _agent()
    before = _parts(_measure(agent))
    # Encrypted reasoning is long but takes few tokens.
    longer = _messages() + [{"role": "assistant", "content": "a" * 4500, "reasoning_details": "x" * 90_000}]
    after = _parts(_measure(agent, input_tokens=1700, messages=longer))

    assert after.pop("messages") == before.pop("messages") + 1100
    assert after == before


def test_estimates_above_the_total_are_scaled_down():
    parts = _parts(_measure(_agent(), input_tokens=100))
    assert sum(parts.values()) == 100
    assert min(parts.values()) > 0


def test_window_and_compaction_point(settings):
    usage = _measure(_agent())
    assert (usage["window"], usage["window_source"], usage["compact_at"]) == (1000, "assumed", 850)

    assert _measure(_agent(model="gpt-5.4"))["window_source"] == "known"
    settings.llm_max_context_tokens = 1000
    assert _measure(_agent())["window_source"] == "known"
    settings.agent_compaction_enabled = False
    assert _measure(_agent())["compact_at"] is None


def test_a_priced_model_compacts_at_the_replay_cost(monkeypatch, settings):
    settings.agent_compaction_max_replay_cost_usd = 0.35
    monkeypatch.setattr(runner, "cost_of_usage", lambda usage, model: usage["input_tokens"] * 5 / 1e6)
    agent = _agent(window=200_000)
    assert runner.compaction_point(agent) == 70_000


def test_a_picked_point_replaces_the_automatic_one(monkeypatch, settings):
    monkeypatch.setattr(runner, "cost_of_usage", lambda usage, model: usage["input_tokens"] * 5 / 1e6)
    agent = _agent(window=400_000)
    with bind_model_selection(ModelSelection(compact_at=300_000)):
        usage = _measure(agent)
        # A window without room for it keeps the automatic point.
        small = _measure(_agent(window=200_000))
    assert (usage["compact_at"], usage["compact_pick"]) == (300_000, 300_000)
    assert (usage["compact_auto"], usage["compact_max"]) == (70_000, 340_000)
    assert (small["compact_at"], small["compact_pick"]) == (70_000, None)
    assert runner.compaction_point(agent) == 70_000


@pytest.mark.asyncio
async def test_compaction_starts_at_the_picked_point(monkeypatch, settings):
    size = {}

    async def shorten(*args, **kwargs):
        size["now"] -= 10_000
        return SimpleNamespace(applied=True, compressed_count=1, chars_saved=1)

    monkeypatch.setattr(runner, "_estimate_tokens", lambda agent, **_: size["now"])
    monkeypatch.setattr(runner, "apply_microcompact", shorten)

    async def compacted(tokens, pick):
        size["now"] = tokens
        with bind_model_selection(ModelSelection(compact_at=pick)):
            return (await runner.apply_compaction(_agent(window=400_000))).tokens_after

    assert await compacted(120_000, None) == 120_000
    assert await compacted(90_000, 100_000) == 90_000
    # Down to the share of the point that the default ratios leave, 60 of 85.
    assert await compacted(120_000, 100_000) == 70_000


def test_a_window_size_is_used_only_when_the_real_one_is_unknown():
    def window(model):
        client = AccountedModelClient(SimpleNamespace(model=model, max_context_tokens=128_000))
        agent = _agent()
        agent.llm_client = client
        return _measure(agent)["window"], _measure(agent)["window_source"]

    with bind_model_selection(ModelSelection(context_window=400_000)):
        assert window("some-new-model") == (400_000, "chosen")
        assert window("gpt-5.4")[1] == "known"
        assert window("gpt-5.4")[0] != 400_000
    assert window("some-new-model") == (128_000, "assumed")


def test_only_sensible_token_counts_are_accepted():
    assert token_setting("compact_at", None, COMPACT_AT_RANGE) is None
    assert token_setting("compact_at", 80_000, COMPACT_AT_RANGE) == 80_000
    for value in (0, 79_999, True, "100000", 1e5, 10**9):
        with pytest.raises(ValueError, match="80,000"):
            token_setting("compact_at", value, COMPACT_AT_RANGE)


def _report(agent, usage):
    AgentBackboneModelRuntime(agent)._report_context_usage(
        response={"usage": usage}, system_prompt="p", messages=_messages(), tools=[]
    )


def test_only_the_conversation_on_screen_is_reported():
    agent, events = _agent(), []
    agent._exec_ctx.on_tool_event = events.append

    _report(agent, {})
    assert events == [] and agent.context.usage is None

    _report(agent, {"prompt_tokens": 600})
    assert [event["type"] for event in events] == ["context_usage"]
    assert events[0]["used"] == agent.context.usage["used"] == 600

    agent._exec_ctx.subagent_depth = 1
    _report(agent, {"input_tokens": 700})
    assert len(events) == 1 and agent.context.usage["used"] == 700


def test_usage_survives_a_resume_but_not_a_clear():
    context = Context()
    context.add_message(MessageRole.USER, "hello")
    context.usage = _measure(_agent())
    snapshot = context.to_snapshot()

    assert Context.from_snapshot(snapshot).usage == context.usage
    del snapshot["usage"]   # saved by an earlier version
    assert Context.from_snapshot(snapshot).usage is None
    context.clear_history()
    assert context.usage is None


@pytest.mark.asyncio
async def test_context_command_lists_the_parts():
    agent = _agent()
    text = (await ContextCommand().execute("", {"agent": agent})).text
    assert "Estimated tokens" in text

    agent.context.usage = _measure(agent)
    text = (await ContextCommand().execute("", {"agent": agent})).text
    assert "600 of 1,000 tokens, 60% used (assumed" in text
    assert "MCP tools" in text and "Free space" in text and "850 tokens" in text


@pytest.mark.asyncio
async def test_context_command_sets_the_limits():
    client = SimpleNamespace(model="some-new-model", reasoning_effort=None)
    choice = ModelChoice(client)
    context = {"agent": _agent(), "model_choice": choice}

    async def run(args):
        return await ContextCommand().execute(args, context)

    assert "200,000 tokens" in (await run("compact 200k")).text
    assert "1,000,000 tokens" in (await run("window 1M")).text
    assert choice.run_context() == {"context_window": 1_000_000, "compact_at": 200_000}
    assert "Auto-compact point set to 200,000" in (await run("")).text
    for wrong in ("compact", "compact 5k", "compact lots", "size 200k"):
        assert (await run(wrong)).is_error, wrong
    assert choice.compact_at == 200_000

    # The size belongs to the model it was given for.
    client.model = "gpt-5.4"
    assert choice.run_context() == {"compact_at": 200_000}
    assert (await run("window 200k")).is_error
    assert not any(value.startswith("window") for value, _ in await ContextCommand().argument_choices(context))
    await run("compact auto")
    assert choice.run_context() == {}


def test_the_limits_sent_with_a_message_reach_the_run(ask_app, monkeypatch):  # noqa: F811
    received = []

    async def run_stream(task, **kwargs):
        received.append({name: kwargs.get(name) for name in ("context_window", "compact_at")})
        yield {"type": "final_result", "content": "Done.", "steps": 1, "tool_calls": 0}

    monkeypatch.setattr(ask_app.agent, "run_stream", run_stream)

    def send(session, **limits):
        with ask_app.client.websocket_connect("/ws") as websocket:
            websocket.send_json({"task": "hello", "session_id": session, **limits})
            while True:
                event = receive_json(websocket)
                if event["type"] in ("final_result", "error"):
                    return event

    assert send("one", context_window=400_000, compact_at=200_000)["type"] == "final_result"
    assert send("two")["type"] == "final_result"
    refused = send("three", compact_at=5)
    assert refused["type"] == "error" and "compact_at" in refused["message"]
    assert received == [
        {"context_window": 400_000, "compact_at": 200_000},
        {"context_window": None, "compact_at": None},
    ]
