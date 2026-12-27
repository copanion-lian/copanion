"""What fills the context window: measured at the model call, reported to the
interface, kept with the conversation and shown by /context."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from copanion.core.compaction import runner
from copanion.core.context import Context
from copanion.core.context_usage import PARTS, measure_context
from copanion.llm.model_selection import ModelSelection, bind_model_selection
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


def test_window_and_compaction_point(settings):
    usage = _measure(_agent())
    assert (usage["window"], usage["window_source"], usage["compact_at"]) == (1000, "assumed", 850)

    assert _measure(_agent(model="gpt-5.4"))["window_source"] == "known"
    settings.llm_max_context_tokens = 1000
    assert _measure(_agent())["window_source"] == "known"
    settings.agent_compaction_enabled = False
    assert _measure(_agent())["compact_at"] is None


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
