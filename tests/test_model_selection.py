"""Per-run model / reasoning-effort selection; no external API calls."""

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import AsyncAzureOpenAI, AsyncOpenAI, OpenAI

from copanion.api import server
from copanion.cli.commands.agent_cmds import ModelCommand
from copanion.core.agent import Agent
from copanion.core.context import MessageRole
from copanion.core.model_usage import AccountedModelClient
from copanion.core.runtime.model import ToolCallBatch
from copanion.llm import model_catalog, openai_client
from copanion.llm.model_catalog import ModelCatalog, ModelSelectionError
from copanion.llm.model_selection import (
    ModelSelection,
    bind_model_selection,
    current_model_selection,
    known_token_limits,
    match_reasoning_effort,
    normalize_reasoning_effort,
    provider_reasoning_efforts,
)
from copanion.llm.thinking import (
    ThinkingPolicy,
    clear_reasoning_support_cache,
    mark_model_reasoning_unsupported,
)

API_KEY = "sk-test-secret-0123456789"
BASE_URL = "https://llm.example.test/v1"
# In the bundled rates table: context 1047576, max output 32768.
DEFAULT_MODEL = "gpt-4.1"
OTHER_MODEL = "gpt-4.1-mini"
UNKNOWN_MODEL = "house-model-x"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in (
        "WEBUI_MODELS", "AGENT_REASONING_EFFORT", "AGENT_REASONING_EFFORT_SUPPORTED",
        "LLM_MAX_CONTEXT_TOKENS", "LLM_MAX_OUTPUT_TOKENS", "OPENAI_USE_RESPONSES_API",
        "OPENAI_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("AGENT_CACHE_POLICY_ENABLED", "false")
    clear_reasoning_support_cache()
    yield
    clear_reasoning_support_cache()


# ── Offline provider: the real SDK over a mock transport ────────────────


def sse(*chunks):
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def chat_reply(model):
    base = {"id": "chatcmpl-test", "object": "chat.completion.chunk", "created": 0, "model": model}
    return sse(
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {**base, "choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}},
    )


class Provider:
    """Mock OpenAI-compatible endpoint; records what the SDK sent."""

    def __init__(self, models=()):
        self.models = list(models)
        self.list_calls = 0
        self.list_response = None  # callable(request) -> httpx.Response, or an exception
        self.chats = []
        self.auth = []

    def __call__(self, request):
        self.auth.append(request.headers.get("authorization"))
        if request.url.path.endswith("/models"):
            self.list_calls += 1
            if isinstance(self.list_response, Exception):
                raise self.list_response
            if self.list_response is not None:
                return self.list_response(request)
            return httpx.Response(200, json={
                "object": "list",
                "data": [{"id": model_id, "object": "model"} for model_id in self.models],
            })
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content)
            self.chats.append(body)
            return chat_reply(body["model"])
        return httpx.Response(404, json={"error": {"message": "not found"}})


def real_client(monkeypatch, provider, model=DEFAULT_MODEL, **kwargs):
    monkeypatch.setattr(openai_client, "OpenAI", lambda **kw: OpenAI(
        **kw, http_client=httpx.Client(transport=httpx.MockTransport(provider))))
    monkeypatch.setattr(openai_client, "AsyncOpenAI", lambda **kw: AsyncOpenAI(
        **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider))))
    limits = known_token_limits(model)
    return openai_client.OpenAIClient(
        api_key=API_KEY, model=model, base_url=BASE_URL,
        max_context_tokens=limits[0] or 128_000, max_output_tokens=limits[1] or 4_096,
        **kwargs,
    )


# ── Effort names ────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw, expected", [
    ("disabled", "disabled"), ("off", "disabled"), ("none", "disabled"), ("", "disabled"),
    (None, "disabled"), (" High ", "high"), ("xhigh", "xhigh"), ("extra high", "xhigh"),
    ("extra-high", "xhigh"), ("extra_high", "xhigh"), ("adaptive", "adaptive"),
    ("max", None), ("turbo", None),
])
def test_normalize_reasoning_effort(raw, expected):
    assert normalize_reasoning_effort(raw) == expected


def test_every_selectable_effort_is_one_thinking_policy_accepts():
    settings = SimpleNamespace(agent_reasoning_effort="disabled")
    for effort in ("low", "medium", "high", "xhigh"):
        policy = ThinkingPolicy.from_config(settings, effort=effort)
        assert (policy.mode, policy.openai_reasoning_effort) == ("enabled", effort)
    assert ThinkingPolicy.from_config(settings, effort="adaptive").mode == "adaptive"
    assert ThinkingPolicy.from_config(settings, effort="disabled").mode == "disabled"


def test_a_run_can_ask_for_a_level_only_its_model_offers():
    settings = SimpleNamespace(agent_reasoning_effort="disabled")
    for effort in ("none", "minimal", "max", "turbo-2"):
        policy = ThinkingPolicy.from_config(settings, effort=effort)
        assert (policy.mode, policy.openai_reasoning_effort) == ("enabled", effort)
    # Not something that could be sent as an effort.
    assert ThinkingPolicy.from_config(settings, effort="Not OK!").mode == "disabled"
    assert ThinkingPolicy.from_config(settings, effort="off").mode == "disabled"
    # The setting keeps its meaning: "none" sends nothing, "max" is unknown.
    for configured in ("none", "max"):
        assert ThinkingPolicy.from_config(SimpleNamespace(agent_reasoning_effort=configured)).mode == "disabled"


@pytest.mark.parametrize("reported, expected", [
    (["low", "medium", "high"], ("low", "medium", "high")),
    (["max", "none", " High ", "low", "low", 7, None, "turbo-2", "not ok!", "disabled", "adaptive"],
     ("none", "low", "high", "max", "turbo-2")),
    ([], ()),
    (None, None), ("high", None), ({"low": True}, None),
])
def test_provider_reasoning_efforts(reported, expected):
    assert provider_reasoning_efforts(reported) == expected


def test_match_reasoning_effort():
    general = ["disabled", "low", "medium", "high", "xhigh"]
    assert match_reasoning_effort(" High ", general) == "high"
    assert match_reasoning_effort("extra high", general) == "xhigh"
    assert match_reasoning_effort("off", general) == "disabled"
    # "none" is the old alias, unless the model has a level of that name.
    assert match_reasoning_effort("none", general) == "disabled"
    assert match_reasoning_effort("none", ["disabled", "none", "low"]) == "none"
    assert match_reasoning_effort("max", general) is None
    assert match_reasoning_effort("xhigh", ["disabled", "low"]) is None
    assert match_reasoning_effort("adaptive", general) is None


def test_thinking_policy_effort_argument_overrides_configured_effort():
    settings = SimpleNamespace(
        agent_reasoning_effort="high",
        agent_thinking_max_tokens=2048,
        agent_reasoning_effort_supported="true",
    )
    assert ThinkingPolicy.from_config(settings).openai_reasoning_effort == "high"
    low = ThinkingPolicy.from_config(settings, effort="low")
    assert low.openai_reasoning_effort == "low"
    # The other settings still apply to a per-run effort.
    assert (low.max_thinking_tokens, low.support_override) == (2048, True)
    assert ThinkingPolicy.from_config(settings, effort="disabled").mode == "disabled"


# ── Per-model client view ───────────────────────────────────────────────


def test_for_model_changes_only_what_depends_on_the_model(monkeypatch):
    client = real_client(monkeypatch, Provider())
    view = client.for_model(OTHER_MODEL)

    assert (client.model, view.model) == (DEFAULT_MODEL, OTHER_MODEL)
    assert view.async_client is client.async_client and view.client is client.client
    assert (view.base_url, view.api_key, view._on_usage) == (client.base_url, client.api_key, client._on_usage)
    assert (view.max_context_tokens, view.max_output_tokens) == known_token_limits(OTHER_MODEL)
    assert OTHER_MODEL in view._reasoning_capability_key
    assert view._reasoning_capability_key != client._reasoning_capability_key
    assert API_KEY not in view._reasoning_capability_key

    unknown = client.for_model(UNKNOWN_MODEL)
    assert (unknown.max_context_tokens, unknown.max_output_tokens) == (128_000, 4_096)


def test_for_model_keeps_runtime_capability_probes_per_model(monkeypatch):
    client = real_client(monkeypatch, Provider())
    view = client.for_model(OTHER_MODEL)
    try:
        openai_client._TEMPERATURE_UNSUPPORTED_ENDPOINTS.add(view._reasoning_capability_key)
        assert client.for_model(OTHER_MODEL)._supports_custom_temperature is False
        assert client.for_model(UNKNOWN_MODEL)._supports_custom_temperature is True
        assert client._supports_custom_temperature is True
    finally:
        openai_client.clear_temperature_support_cache()


def test_explicit_token_limits_cap_other_models(monkeypatch):
    # The explicit limits were sized for the configured model: for another
    # model they are a ceiling, never a raise.
    assert known_token_limits(OTHER_MODEL, 200_000, 8_000) == (200_000, 8_000)
    assert known_token_limits(OTHER_MODEL, 2_000_000, 64_000) == known_token_limits(OTHER_MODEL)
    assert known_token_limits(UNKNOWN_MODEL, 200_000, 0) == (200_000, None)
    assert known_token_limits(UNKNOWN_MODEL) == (None, None)

    monkeypatch.setenv("LLM_MAX_CONTEXT_TOKENS", "200000")
    view = real_client(monkeypatch, Provider()).for_model(OTHER_MODEL)
    assert view.max_context_tokens == 200_000


# ── Proxy routing and usage attribution ─────────────────────────────────


class FakeClient:
    """Model client double with the same per-model view contract."""

    def __init__(self, model=DEFAULT_MODEL, log=None):
        self.model = model
        self.max_context_tokens = 1000 if model == DEFAULT_MODEL else 500
        self.log = log if log is not None else []
        self.auxiliary = None

    def for_model(self, model):
        view = FakeClient(model, self.log)
        view.auxiliary = self.auxiliary
        return view

    def set_auxiliary_usage_callback(self, callback):
        self.auxiliary = callback

    def validate_config(self):
        return True

    async def call(self, **kwargs):
        policy = kwargs.get("thinking_policy")
        self.log.append((self.model, policy.openai_reasoning_effort if policy else None))
        return {"content": f"from {self.model}", "tool_calls": None, "usage": {"input_tokens": 1}}


def test_proxy_follows_the_bound_model_and_restores():
    proxy = AccountedModelClient(FakeClient())
    assert (proxy.model, proxy.max_context_tokens) == (DEFAULT_MODEL, 1000)

    with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
        assert (proxy.model, proxy.max_context_tokens) == (OTHER_MODEL, 500)
        first_view = proxy._active_delegate()
        # A nested run without a choice of its own keeps the outer one.
        with bind_model_selection(ModelSelection()):
            assert proxy.model == OTHER_MODEL
        with bind_model_selection(None):
            assert proxy.model == OTHER_MODEL
    assert proxy.model == DEFAULT_MODEL

    with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
        assert proxy._active_delegate() is first_view  # one view per model
    with bind_model_selection(ModelSelection(model=DEFAULT_MODEL)):
        assert proxy._active_delegate() is proxy.delegate
    with bind_model_selection(ModelSelection(reasoning_effort="high")):
        assert proxy.model == DEFAULT_MODEL

    with pytest.raises(RuntimeError):
        with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
            raise RuntimeError("boom")
    assert proxy.model == DEFAULT_MODEL and current_model_selection() is None


def test_proxy_without_model_views_stays_on_the_default():
    class Plain:
        model = DEFAULT_MODEL

    proxy = AccountedModelClient(Plain())
    with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
        assert proxy.model == DEFAULT_MODEL
    assert proxy.use_model(OTHER_MODEL) is False


async def test_hosted_web_search_follows_the_run_model():
    from copanion.core.bootstrap import initialize_tools

    class SearchingClient(FakeClient):
        def for_model(self, model):
            return SearchingClient(model, self.log)

        async def hosted_web_search(self, query, max_results=5):
            return f"{query} via {self.model}"

    settings = SimpleNamespace(
        serper_api_key="", web_search_backend="hosted", s2_api_key="", openalex_email="",
        text2image_enabled=False, image2text_enabled=False, artifact_registry_enabled=False,
    )
    tools = initialize_tools(
        settings=settings, include_browser_tools=False, include_shell_tools=False,
        include_file_tools=False, include_search_tools=True,
        llm_client=AccountedModelClient(SearchingClient()),
    )
    search = next(tool for tool in tools if tool.name == "web_search")

    assert await search.execute(query="q") == f"q via {DEFAULT_MODEL}"
    with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
        assert await search.execute(query="q") == f"q via {OTHER_MODEL}"
    assert await search.execute(query="q") == f"q via {DEFAULT_MODEL}"


def test_auxiliary_usage_callback_reaches_every_model_view():
    proxy = AccountedModelClient(FakeClient())
    with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
        early_view = proxy._active_delegate()

    def callback(usage):
        return None

    proxy.set_auxiliary_usage_callback(callback)
    with bind_model_selection(ModelSelection(model=UNKNOWN_MODEL)):
        late_view = proxy._active_delegate()
    assert proxy.delegate.auxiliary is early_view.auxiliary is late_view.auxiliary is callback


@pytest.mark.asyncio
async def test_selection_is_task_local():
    proxy = AccountedModelClient(FakeClient())
    inside, release = asyncio.Event(), asyncio.Event()
    seen = {}

    async def selected_run():
        with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
            child = asyncio.create_task(asyncio.sleep(0, result=None))
            await child
            seen["spawned"] = await asyncio.create_task(read_model())
            seen["thread"] = await asyncio.to_thread(lambda: proxy.model)
            inside.set()
            await release.wait()
            seen["run"] = proxy.model

    async def read_model():
        return proxy.model

    task = asyncio.create_task(selected_run())
    await inside.wait()
    # Another task (a channel, the scheduler) is unaffected mid-run.
    seen["other"] = await asyncio.create_task(read_model())
    seen["caller"] = proxy.model
    release.set()
    await task

    assert seen == {
        "spawned": OTHER_MODEL, "thread": OTHER_MODEL, "run": OTHER_MODEL,
        "other": DEFAULT_MODEL, "caller": DEFAULT_MODEL,
    }


@pytest.mark.asyncio
async def test_usage_is_priced_by_the_model_that_answered(monkeypatch):
    priced = []
    monkeypatch.setattr(
        "copanion.core.budget.cost_of_usage",
        lambda usage, model="": priced.append(model) or 0.0,
    )
    agent = Agent(FakeClient(), tools=[], debug=False)

    with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
        response = await agent.llm_client.call()
    assert response["_model"] == OTHER_MODEL
    # Accounted after the selection is gone: still the model that answered.
    agent._account_llm_cost(response)
    agent._account_llm_cost({"usage": {"input_tokens": 1}})
    assert priced == [OTHER_MODEL, DEFAULT_MODEL]


# ── Agent runs ──────────────────────────────────────────────────────────


def scripted_agent(script, client=None):
    """Real ``Agent`` whose loop is replaced by ``script(agent)``."""
    agent = Agent(client or FakeClient(), tools=[], debug=False)

    async def run_events(text, context, images=None):
        async for event in script(agent):
            yield event

    agent._agent_loop = SimpleNamespace(run_events=run_events)
    agent.save_context_snapshot = lambda: None
    return agent


def snapshot(agent):
    policy = agent._build_thinking_policy()
    return (agent.llm_client.model, policy.openai_reasoning_effort if policy else None)


@pytest.mark.asyncio
async def test_run_applies_selection_inside_and_releases_it_between_events():
    inside = []

    async def script(agent):
        inside.append(snapshot(agent))
        await agent._call_llm("system", [{"role": "user", "content": "hi"}])
        yield {"type": "step_start"}
        inside.append(snapshot(agent))
        yield {"type": "final_result", "content": "done"}

    agent = scripted_agent(script)
    between = []
    async for event in agent.run_stream("task", model=OTHER_MODEL, reasoning_effort="high"):
        between.append((event["type"], snapshot(agent), current_model_selection()))

    assert inside == [(OTHER_MODEL, "high"), (OTHER_MODEL, "high")]
    assert agent.llm_client.log == [(OTHER_MODEL, "high")]
    # While the caller holds an event, and after the run, nothing is selected.
    assert between == [
        ("step_start", (DEFAULT_MODEL, None), None),
        ("final_result", (DEFAULT_MODEL, None), None),
    ]
    assert snapshot(agent) == (DEFAULT_MODEL, None)
    assert not agent._run_lock.locked()

    # A later run without the fields is back on the server defaults.
    inside.clear()
    assert await agent.run("again") == "done"
    assert inside == [(DEFAULT_MODEL, None), (DEFAULT_MODEL, None)]
    assert agent.llm_client.log[-1] == (DEFAULT_MODEL, None)


@pytest.mark.asyncio
async def test_run_selects_model_and_effort_independently(monkeypatch):
    monkeypatch.setenv("AGENT_REASONING_EFFORT", "medium")
    inside = []

    async def script(agent):
        inside.append(snapshot(agent))
        yield {"type": "final_result", "content": "done"}

    agent = scripted_agent(script)
    await agent.run("a", model=OTHER_MODEL)
    await agent.run("b", reasoning_effort="xhigh")
    await agent.run("c", reasoning_effort="disabled")
    await agent.run("d")
    assert inside == [
        (OTHER_MODEL, "medium"), (DEFAULT_MODEL, "xhigh"),
        (DEFAULT_MODEL, None), (DEFAULT_MODEL, "medium"),
    ]


@pytest.mark.asyncio
async def test_selection_is_restored_after_error_abort_and_abandoned_stream():
    async def failing(agent):
        assert agent.llm_client.model == OTHER_MODEL
        yield {"type": "step_start"}
        raise RuntimeError("loop crashed")

    agent = scripted_agent(failing)
    with pytest.raises(RuntimeError, match="loop crashed"):
        await agent.run("task", model=OTHER_MODEL, reasoning_effort="high")
    assert snapshot(agent) == (DEFAULT_MODEL, None)
    assert current_model_selection() is None and not agent._run_lock.locked()

    async def aborted(agent):
        assert agent.llm_client.model == OTHER_MODEL
        yield {"type": "aborted", "message": "Task aborted."}

    agent = scripted_agent(aborted)
    assert await agent.run("task", model=OTHER_MODEL) == "Task aborted."
    assert snapshot(agent) == (DEFAULT_MODEL, None) and not agent._run_lock.locked()

    async def long(agent):
        yield {"type": "step_start"}
        yield {"type": "step_start"}

    agent = scripted_agent(long)
    stream = agent.run_stream("task", model=OTHER_MODEL, reasoning_effort="high")
    assert (await stream.__anext__())["type"] == "step_start"
    await stream.aclose()
    assert snapshot(agent) == (DEFAULT_MODEL, None)
    assert current_model_selection() is None
    # The run lock of an abandoned stream is released by the event loop's
    # generator finalizer, a few turns later (unchanged behaviour).
    for _ in range(5):
        await asyncio.sleep(0)
    assert not agent._run_lock.locked()


@pytest.mark.asyncio
async def test_cancelled_run_leaves_no_selection_behind():
    started = asyncio.Event()

    async def hanging(agent):
        started.set()
        await asyncio.Event().wait()
        yield {"type": "final_result", "content": "never"}

    agent = scripted_agent(hanging)
    task = asyncio.create_task(agent.run("task", model=OTHER_MODEL))
    await started.wait()
    assert agent.llm_client.model == DEFAULT_MODEL  # the caller's own context
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert snapshot(agent) == (DEFAULT_MODEL, None) and not agent._run_lock.locked()

    async def fine(agent):
        yield {"type": "final_result", "content": agent.llm_client.model}

    agent._agent_loop = SimpleNamespace(
        run_events=lambda text, context, images=None: fine(agent)
    )
    assert await agent.run("next") == DEFAULT_MODEL


@pytest.mark.asyncio
async def test_sub_agent_follows_the_run_that_spawned_it():
    seen = {}

    async def child_script(child):
        seen["child"] = snapshot(child)
        await child._call_llm("system", [{"role": "user", "content": "sub"}])
        yield {"type": "final_result", "content": "child done"}

    async def parent_script(parent):
        # Same wiring as ``clone_for_subagent``: the child shares the proxy.
        child = scripted_agent(child_script, client=parent.llm_client)
        assert child.llm_client is parent.llm_client
        seen["result"] = await child.run("sub task")
        seen["parent_after_child"] = snapshot(parent)
        yield {"type": "final_result", "content": "done"}

    parent = scripted_agent(parent_script)
    await parent.run("task", model=OTHER_MODEL, reasoning_effort="low")
    assert seen == {
        "child": (OTHER_MODEL, "low"),
        "result": "child done",
        "parent_after_child": (OTHER_MODEL, "low"),
    }
    assert parent.llm_client.log == [(OTHER_MODEL, "low")]


@pytest.mark.asyncio
async def test_real_client_sends_the_per_run_model_and_effort(monkeypatch):
    provider = Provider()
    recorded = []
    priced = []
    monkeypatch.setattr(
        "copanion.core.budget.cost_of_usage",
        lambda usage, model="": priced.append(model) or 0.0,
    )
    client = real_client(
        monkeypatch, provider,
        on_usage=lambda *args, **kwargs: recorded.append(kwargs.get("model")),
    )
    agent = Agent(client, tools=[], debug=False)
    messages = [{"role": "user", "content": "hi"}]

    with bind_model_selection(ModelSelection(model=OTHER_MODEL, reasoning_effort="high")):
        text, _ = await agent._call_llm("system", messages)
    assert text == "ok"
    await agent._call_llm("system", messages)

    selected, default = provider.chats
    assert (selected["model"], selected.get("reasoning_effort")) == (OTHER_MODEL, "high")
    assert default["model"] == DEFAULT_MODEL and "reasoning_effort" not in default
    # Same credentials for both models; token usage and cost by actual model.
    assert set(provider.auth) == {f"Bearer {API_KEY}"}
    assert recorded == [OTHER_MODEL, DEFAULT_MODEL]
    assert priced == [OTHER_MODEL, DEFAULT_MODEL]


# ── Per-model state on the agent ────────────────────────────────────────


def test_vision_verdict_is_kept_per_model():
    agent = Agent(FakeClient(), tools=[], debug=False)
    assert agent._model_vision_unsupported is False

    with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
        agent._model_vision_unsupported = True
        assert agent._model_vision_unsupported is True
    # The text-only verdict belongs to the other model only.
    assert agent._model_vision_unsupported is False
    with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
        assert agent._model_vision_unsupported is True
        agent._model_vision_unsupported = False
        assert agent._model_vision_unsupported is False


def test_reasoning_payload_is_replayed_only_to_the_model_that_produced_it():
    from copanion.core.agent_loop import ReActLoop
    from copanion.core.execution_context import ExecutionContext
    from copanion.core.runtime import LoopServices, RunRequest, RunState

    agent = Agent(FakeClient(), tools=[], debug=False)
    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    loop = ReActLoop(object())
    loop.bind_runtime(request, state, LoopServices())
    details = [{"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque"}]
    agent.context.add_message(MessageRole.USER, "do it")
    # The turn is recorded the way the loop records it.
    loop._add_assistant_tool_turn(state, "", ToolCallBatch(
        [{"id": "call_1", "name": "noop", "input": {}}],
        reasoning_details=details,
        reasoning_content="thinking",
        model=OTHER_MODEL,
    ))
    recorded = agent.context.conversation_history[-1].metadata
    assert recorded["reasoning_model"] == OTHER_MODEL

    def assistant_turn():
        return next(m for m in agent._prepare_llm_messages() if m["role"] == "assistant")

    with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
        same_model = assistant_turn()
    other_model = assistant_turn()

    assert same_model["reasoning_details"] == details
    assert same_model["reasoning"] == "thinking"
    assert "reasoning_details" not in other_model and "reasoning" not in other_model
    assert other_model["tool_calls"][0]["function"]["name"] == "noop"

    # A turn recorded before this change carries no model tag: replayed as before.
    del recorded["reasoning_model"]
    assert assistant_turn()["reasoning_details"] == details


def test_tool_call_batch_without_reasoning_records_no_model():
    from copanion.core.agent_loop import ReActLoop
    from copanion.core.context import Context
    from copanion.core.execution_context import ExecutionContext
    from copanion.core.runtime import LoopServices, RunRequest, RunState

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    loop = ReActLoop(object())
    loop.bind_runtime(request, state, LoopServices())
    loop._add_assistant_tool_turn(
        state, "", ToolCallBatch([{"id": "1", "name": "noop", "input": {}}], model=OTHER_MODEL)
    )
    assert "reasoning_model" not in state.context.conversation_history[-1].metadata


# ── CLI /model ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_cli_model_command_switches_the_live_client(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", DEFAULT_MODEL)
    agent = Agent(FakeClient(), tools=[], debug=False)
    command = ModelCommand()
    ctx = {"agent": agent}

    assert (await command.execute("", ctx)).text == f"Current model: {DEFAULT_MODEL}"
    result = await command.execute(f" {OTHER_MODEL} ", ctx)
    assert not result.is_error and OTHER_MODEL in result.text
    assert agent.llm_client.model == OTHER_MODEL
    assert (await command.execute("", ctx)).text == f"Current model: {OTHER_MODEL}"
    await agent.llm_client.call()
    assert agent.llm_client.log[-1][0] == OTHER_MODEL

    # Switching back reuses the configured client itself.
    original = agent.llm_client._model_views[DEFAULT_MODEL]
    await command.execute(DEFAULT_MODEL, ctx)
    assert agent.llm_client.delegate is original

    failed = await command.execute(OTHER_MODEL, {"agent": None})
    assert failed.is_error


# ── CLI /model list, /effort and completion ─────────────────────────────


def described_models(request):
    """An endpoint that names the effort levels of each model."""
    levels = {DEFAULT_MODEL: ["low", "high", "max"], OTHER_MODEL: ["low"], UNKNOWN_MODEL: []}
    return httpx.Response(200, json={"object": "list", "data": [
        {"id": name, "object": "model",
         "capabilities": {"supportedEfforts": efforts}}
        for name, efforts in levels.items()
    ]})


def chat_commands(monkeypatch, provider):
    from copanion.cli.chat import _build_command_registry
    from copanion.cli.model_choice import ModelChoice

    monkeypatch.setenv("OPENAI_MODEL", DEFAULT_MODEL)
    client = AccountedModelClient(real_client(monkeypatch, provider))
    registry = _build_command_registry()
    context = {"agent": SimpleNamespace(llm_client=client), "model_choice": ModelChoice(client)}

    async def completions(line):
        from prompt_toolkit.document import Document
        from copanion.cli.completers import build_completer

        completer = build_completer(registry, lambda: context)
        return [c.text async for c in completer.get_completions_async(Document(line), None)]

    return registry, context, completions


@pytest.mark.asyncio
async def test_cli_model_lists_the_models_and_notes_an_unlisted_name(monkeypatch):
    provider = Provider(LISTED)
    registry, context, _ = chat_commands(monkeypatch, provider)

    text = (await registry.dispatch("/model", context)).text
    assert text.splitlines()[:2] == [f"Current model: {DEFAULT_MODEL}", "Reasoning effort: auto"]
    assert f"  ● {DEFAULT_MODEL}" in text and f"    {OTHER_MODEL}" in text
    # One listed model has no known size, so no row shows one.
    assert UNKNOWN_MODEL in text and "context" not in text and "whisper-1" not in text

    # The listed spelling is used; no note for a listed name.
    switched = await registry.dispatch(f"/model {OTHER_MODEL.upper()}", context)
    assert switched.text == f"✓ Model switched to {OTHER_MODEL} (takes effect on next turn)."
    assert context["agent"].llm_client.model == OTHER_MODEL

    # An unlisted one still works, as it did before there was a list.
    typo = await registry.dispatch(f"/model {DEFAULT_MODEL}x", context)
    assert not typo.is_error and f"Did you mean {DEFAULT_MODEL}?" in typo.text
    assert context["agent"].llm_client.model == f"{DEFAULT_MODEL}x"


@pytest.mark.asyncio
async def test_cli_model_works_without_a_list(monkeypatch):
    provider = Provider()
    provider.list_response = lambda request: httpx.Response(404, json={})
    registry, context, completions = chat_commands(monkeypatch, provider)

    text = (await registry.dispatch("/model", context)).text
    assert text.startswith(f"Current model: {DEFAULT_MODEL}") and "does not offer a model list" in text
    switched = await registry.dispatch("/model anything", context)
    assert switched.text == "✓ Model switched to anything (takes effect on next turn)."
    known = Provider([DEFAULT_MODEL, OTHER_MODEL])
    listed, known_context, _ = chat_commands(monkeypatch, known)
    assert (await listed.dispatch("/model", known_context)).text.count("1M context") == 2

    # Levels nobody described: the general ones.
    assert await completions("/effort ") == ["auto", "low", "medium", "high", "xhigh"]


@pytest.mark.asyncio
async def test_cli_effort_follows_the_levels_of_the_model(monkeypatch):
    provider = Provider()
    provider.list_response = described_models
    registry, context, _ = chat_commands(monkeypatch, provider)
    choice = context["model_choice"]

    text = (await registry.dispatch("/effort", context)).text
    assert text.startswith(f"Reasoning effort: auto ({DEFAULT_MODEL})")
    assert "● auto" in text and "max" in text and "medium" not in text

    refused = await registry.dispatch("/effort medium", context)
    assert refused.is_error and "auto, low, high, max" in refused.text and choice.run_effort() is None
    assert not (await registry.dispatch("/effort HIGH", context)).is_error
    assert choice.run_effort() == "high"

    # Kept for a model that offers it, not sent to one that does not.
    switched = await registry.dispatch(f"/model {OTHER_MODEL}", context)
    assert "does not offer reasoning effort high, so it runs at auto" in switched.text
    assert choice.run_effort() is None
    unsupported = await registry.dispatch(f"/model {UNKNOWN_MODEL}", context)
    assert not unsupported.is_error
    assert "does not take a reasoning effort" in (await registry.dispatch("/effort", context)).text
    await registry.dispatch(f"/model {DEFAULT_MODEL}", context)
    assert choice.run_effort() == "high"
    await registry.dispatch("/effort auto", context)
    assert choice.run_effort() is None


@pytest.mark.asyncio
async def test_cli_completes_models_and_levels(monkeypatch):
    provider = Provider()
    provider.list_response = described_models
    registry, _, completions = chat_commands(monkeypatch, provider)

    assert set(await completions("/model ")) == {DEFAULT_MODEL, OTHER_MODEL, UNKNOWN_MODEL}
    assert await completions(f"/m {OTHER_MODEL[2:]}") == [OTHER_MODEL]
    assert await completions("/effort h") == ["high"]
    assert await completions("/eff") == ["/effort"]
    assert await completions("/help mod") == [] and await completions("use /model g") == []
    assert registry.completes_argument("/model g") and not registry.completes_argument("/model")
    assert not registry.completes_argument("/help m") and not registry.completes_argument("/model a b")


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", ["high", None])
async def test_cli_turn_runs_at_the_picked_effort(effort):
    from copanion.cli.turn_executor import execute_turn

    agent = Agent(FakeClient(), tools=[], debug=False)
    async for _ in execute_turn(agent, "hello", asyncio.Event(), reasoning_effort=effort):
        pass
    # The last call is the answer; the planner's own call before it takes no effort.
    assert agent.llm_client.log[-1] == (DEFAULT_MODEL, effort)


# ── Model catalogue (GET /api/models payload) ───────────────────────────

LISTED = [
    "zeta-chat", OTHER_MODEL, DEFAULT_MODEL, UNKNOWN_MODEL, "claude-opus-4.6",
    "text-embedding-3-large", "whisper-1", "gpt-4o-mini-tts", "gpt-4o-transcribe",
    "gpt-image-1", "dall-e-3", "omni-moderation-latest", "gpt-4o-realtime-preview",
    "gpt-4o-audio-preview", "rerank-v3", "davinci-002",
]


@pytest.mark.asyncio
async def test_catalog_lists_endpoint_models(monkeypatch):
    provider = Provider(LISTED)
    catalog = ModelCatalog(AccountedModelClient(real_client(monkeypatch, provider)))
    payload = await catalog.get()

    assert set(payload) == {
        "models", "default_model", "reasoning_efforts",
        "default_reasoning_effort", "source", "error",
    }
    assert [m["id"] for m in payload["models"]] == [
        DEFAULT_MODEL, "claude-opus-4.6", OTHER_MODEL, UNKNOWN_MODEL, "zeta-chat",
    ]
    assert payload["default_model"] == DEFAULT_MODEL
    assert payload["reasoning_efforts"] == ["disabled", "low", "medium", "high", "xhigh"]
    assert payload["default_reasoning_effort"] == "disabled"
    assert (payload["source"], payload["error"]) == ("endpoint", None)

    by_id = {m["id"]: m for m in payload["models"]}
    assert set(by_id[DEFAULT_MODEL]) == {
        "id", "context_window", "max_output_tokens", "reasoning", "reasoning_efforts",
    }
    # This endpoint lists ids only, so no model has levels of its own.
    assert {m["reasoning_efforts"] for m in payload["models"]} == {None}
    assert by_id[DEFAULT_MODEL]["context_window"] == 1_047_576
    assert by_id[DEFAULT_MODEL]["max_output_tokens"] == 32_768
    assert by_id[OTHER_MODEL]["context_window"] == 1_047_576
    assert by_id[UNKNOWN_MODEL]["context_window"] is None
    assert by_id[UNKNOWN_MODEL]["max_output_tokens"] is None
    assert {m["reasoning"] for m in payload["models"]} == {"unknown"}
    # Listed with the main client's own credentials.
    assert provider.auth == [f"Bearer {API_KEY}"]


@pytest.mark.asyncio
async def test_catalog_keeps_a_default_model_the_endpoint_does_not_list(monkeypatch):
    provider = Provider(["zeta-chat", "text-embedding-3-large"])
    client = real_client(monkeypatch, provider, model="whisper-house-default")
    payload = await ModelCatalog(client).get()
    assert [m["id"] for m in payload["models"]] == ["whisper-house-default", "zeta-chat"]
    assert payload["default_model"] == "whisper-house-default"


@pytest.mark.asyncio
async def test_catalog_filter_setting(monkeypatch):
    monkeypatch.setenv("WEBUI_MODELS", " claude-*, ZETA-chat ,gpt-*, text-embedding-3-large ,not-listed")
    provider = Provider(LISTED)
    payload = await ModelCatalog(real_client(monkeypatch, provider)).get()
    # Default first, then by the order of the setting; globs skip non-chat
    # ids, and an id spelled out in full is taken at its word, even where the
    # endpoint does not list it.
    assert [m["id"] for m in payload["models"]] == [
        DEFAULT_MODEL, "claude-opus-4.6", "zeta-chat", OTHER_MODEL, "text-embedding-3-large",
        "not-listed",
    ]
    assert payload["source"] == "endpoint"

    monkeypatch.setenv("WEBUI_MODELS", "claude-*")
    payload = await ModelCatalog(real_client(monkeypatch, provider)).get()
    assert [m["id"] for m in payload["models"]] == [DEFAULT_MODEL, "claude-opus-4.6"]


@pytest.mark.parametrize("failure, expected", [
    (lambda request: httpx.Response(404, json={"error": {"message": f"no route for key {API_KEY}"}}),
     "Endpoint does not offer a model list (HTTP 404)"),
    (lambda request: httpx.Response(401, json={"error": {"message": f"bad key {API_KEY}"}}),
     "Endpoint rejected the credentials or denied access to its model list"),
    (lambda request: httpx.Response(500, json={"error": {"message": f"boom https://user:{API_KEY}@host/v1"}}),
     "Endpoint returned HTTP 500 for its model list"),
    (httpx.ConnectError(f"cannot connect to https://user:{API_KEY}@llm.example.test"),
     "Could not reach the endpoint to list models"),
    (httpx.ReadTimeout("slow"), "Timed out listing models after 10s"),
])
@pytest.mark.asyncio
async def test_catalog_falls_back_without_leaking_credentials(monkeypatch, failure, expected):
    provider = Provider(LISTED)
    provider.list_response = failure
    payload = await ModelCatalog(real_client(monkeypatch, provider)).get()

    assert [m["id"] for m in payload["models"]] == [DEFAULT_MODEL]
    assert payload["default_model"] == DEFAULT_MODEL
    assert (payload["source"], payload["error"]) == ("fallback", expected)
    assert API_KEY not in json.dumps(payload) and "example.test" not in json.dumps(payload)


@pytest.mark.asyncio
async def test_catalog_uses_configured_ids_when_the_endpoint_cannot_list(monkeypatch):
    monkeypatch.setenv("WEBUI_MODELS", f"house-a, claude-*, {DEFAULT_MODEL}, house-b, house-a")
    provider = Provider()
    provider.list_response = lambda request: httpx.Response(404, json={})
    payload = await ModelCatalog(real_client(monkeypatch, provider)).get()
    assert [m["id"] for m in payload["models"]] == [DEFAULT_MODEL, "house-a", "house-b"]
    assert payload["source"] == "configured"
    assert payload["error"] == "Endpoint does not offer a model list (HTTP 404)"

    # Only globs configured: nothing can be offered beyond the default.
    monkeypatch.setenv("WEBUI_MODELS", "claude-*")
    payload = await ModelCatalog(real_client(monkeypatch, provider)).get()
    assert [m["id"] for m in payload["models"]] == [DEFAULT_MODEL]
    assert payload["source"] == "fallback"


@pytest.mark.asyncio
async def test_catalog_times_out_a_hanging_listing():
    class Hanging:
        model = DEFAULT_MODEL
        max_context_tokens = 1000
        max_output_tokens = 100

        def __init__(self):
            async def list_models(timeout=None):
                await asyncio.Event().wait()

            self.async_client = SimpleNamespace(models=SimpleNamespace(list=list_models))

    started = time.monotonic()
    payload = await ModelCatalog(Hanging(), timeout_seconds=0.05).get()
    assert time.monotonic() - started < 2
    assert (payload["source"], payload["error"]) == ("fallback", "Timed out listing models after 0.05s")
    assert payload["models"] == [{
        "id": DEFAULT_MODEL, "context_window": 1000, "max_output_tokens": 100, "reasoning": "unknown",
        "reasoning_efforts": None,
    }]


@pytest.mark.asyncio
async def test_catalog_without_a_listing_api():
    payload = await ModelCatalog(FakeClient()).get()
    assert [m["id"] for m in payload["models"]] == [DEFAULT_MODEL]
    assert (payload["source"], payload["error"]) == ("fallback", "The model client cannot list models")


@pytest.mark.parametrize("sdk_client", [
    AsyncAzureOpenAI(api_key="x", api_version="2025-01-01", azure_endpoint="https://house.openai.azure.com"),
    AsyncOpenAI(api_key="x", base_url="https://house.openai.azure.com/openai/v1/"),
])
@pytest.mark.asyncio
async def test_catalog_offers_azure_deployments_from_the_setting(monkeypatch, sdk_client):
    # Azure lists base models; a request names a deployment. Asking for the
    # list would offer names that no request can use.
    client = FakeClient()
    client.async_client = sdk_client
    monkeypatch.setattr(sdk_client.models, "list", lambda **kwargs: pytest.fail("asked for the list"))

    payload = await ModelCatalog(client).get()
    assert [m["id"] for m in payload["models"]] == [DEFAULT_MODEL]
    assert payload["source"] == "fallback" and "WEBUI_MODELS" in payload["error"]

    monkeypatch.setenv("WEBUI_MODELS", "team-large, team-small")
    catalog = ModelCatalog(client)
    payload = await catalog.get()
    assert [m["id"] for m in payload["models"]] == [DEFAULT_MODEL, "team-large", "team-small"]
    assert (payload["source"], payload["error"]) == ("configured", None)
    assert (await catalog.resolve("team-small")).model == "team-small"


def described_listing(request):
    """A listing that says more than ids, as Copilot-style proxies do."""
    def model(model_id, **capabilities):
        entry = {"id": model_id, "object": "model"}
        if capabilities:
            entry["capabilities"] = capabilities
        return entry

    return httpx.Response(200, json={"object": "list", "data": [
        model(DEFAULT_MODEL, supportedEfforts=["low", "medium", "high", "xhigh", "max"],
              supportedEndpoints=["/responses", "ws:/responses"], maxOutputTokens=128_000),
        model(OTHER_MODEL, supportedEfforts=["max", "none", "High", "low", "low", 7, "turbo-2", "not ok!"],
              supportedEndpoints=["/chat/completions"]),
        model("plain-chat", supportedEfforts=[]),
        model(UNKNOWN_MODEL),
        model("house-decisions", supportedEndpoints=["/decisions"]),
        # The endpoint's own word beats what the name suggests.
        model("gpt-image-chat", supportedEndpoints=["/responses"], supportedEfforts=["low"]),
    ]})


@pytest.mark.asyncio
async def test_catalog_offers_each_model_its_own_efforts(monkeypatch):
    provider = Provider()
    provider.list_response = described_listing
    catalog = ModelCatalog(real_client(monkeypatch, provider))
    payload = await catalog.get()
    by_id = {m["id"]: m for m in payload["models"]}

    # A model that serves no chat endpoint is not offered.
    assert list(by_id) == [DEFAULT_MODEL, OTHER_MODEL, "gpt-image-chat", UNKNOWN_MODEL, "plain-chat"]
    assert payload["reasoning_efforts"] == ["disabled", "low", "medium", "high", "xhigh"]

    assert by_id[DEFAULT_MODEL]["reasoning_efforts"] == ["disabled", "low", "medium", "high", "xhigh", "max"]
    assert by_id[DEFAULT_MODEL]["reasoning"] == "supported"
    # Lowest first whatever order the endpoint used; unusable entries dropped.
    assert by_id[OTHER_MODEL]["reasoning_efforts"] == ["disabled", "none", "low", "high", "max", "turbo-2"]
    # Listed as taking no effort: only "send nothing" is left.
    assert (by_id["plain-chat"]["reasoning"], by_id["plain-chat"]["reasoning_efforts"]) == ("unsupported", ["disabled"])
    # Not described: the general list applies.
    assert (by_id[UNKNOWN_MODEL]["reasoning"], by_id[UNKNOWN_MODEL]["reasoning_efforts"]) == ("unknown", None)

    assert catalog.reasoning_efforts_for(DEFAULT_MODEL)[-1] == "max"
    assert catalog.reasoning_efforts_for(UNKNOWN_MODEL) == payload["reasoning_efforts"]

    # An explicit id in WEBUI_MODELS is taken at its word, as before.
    monkeypatch.setenv("WEBUI_MODELS", "house-decisions, plain-*")
    narrowed = await catalog.get(refresh=True)
    assert [m["id"] for m in narrowed["models"]] == [DEFAULT_MODEL, "house-decisions", "plain-chat"]

    monkeypatch.setenv("AGENT_REASONING_EFFORT", "adaptive")
    adaptive = {m["id"]: m for m in (await catalog.get())["models"]}
    assert adaptive["plain-chat"]["reasoning_efforts"] == ["disabled", "adaptive"]


@pytest.mark.asyncio
async def test_resolve_checks_the_effort_against_the_models_own_levels(monkeypatch):
    provider = Provider()
    provider.list_response = described_listing
    catalog = ModelCatalog(real_client(monkeypatch, provider))

    # No /api/models call came first: the levels are loaded for the check.
    top = await catalog.resolve(None, "max")
    assert (top.reasoning_effort, top.effective_reasoning_effort) == ("max", "max")
    assert provider.list_calls == 1

    # "none" is that model's own level; elsewhere it stays the alias.
    assert (await catalog.resolve(OTHER_MODEL, "none")).reasoning_effort == "none"
    assert (await catalog.resolve(DEFAULT_MODEL, "none")).reasoning_effort == "disabled"
    assert (await catalog.resolve(OTHER_MODEL, "TURBO-2")).reasoning_effort == "turbo-2"
    assert (await catalog.resolve(UNKNOWN_MODEL, "xhigh")).reasoning_effort == "xhigh"

    with pytest.raises(ModelSelectionError) as wrong_level:
        await catalog.resolve(OTHER_MODEL, "medium")
    assert str(wrong_level.value) == (
        f"Invalid reasoning_effort 'medium' for {OTHER_MODEL}. "
        "Expected one of: disabled, none, low, high, max, turbo-2."
    )
    with pytest.raises(ModelSelectionError) as no_levels:
        await catalog.resolve("plain-chat", "low")
    assert str(no_levels.value) == "Invalid reasoning_effort 'low' for plain-chat. Expected one of: disabled."
    with pytest.raises(ModelSelectionError) as general:
        await catalog.resolve(UNKNOWN_MODEL, "max")
    assert str(general.value) == (
        "Invalid reasoning_effort 'max'. Expected one of: disabled, low, medium, high, xhigh."
    )
    with pytest.raises(ModelSelectionError, match="Unknown model 'house-decisions'"):
        await catalog.resolve("house-decisions")
    assert provider.list_calls == 1

    # A failed refresh keeps the levels the picker was showing.
    provider.list_response = lambda request: httpx.Response(503, json={})
    assert (await catalog.get(refresh=True))["source"] == "fallback"
    assert (await catalog.resolve(None, "max")).reasoning_effort == "max"


@pytest.mark.asyncio
async def test_a_models_own_level_reaches_the_provider(monkeypatch):
    provider = Provider()
    agent = Agent(real_client(monkeypatch, provider), tools=[], debug=False)
    for effort in ("max", "none"):
        with bind_model_selection(ModelSelection(reasoning_effort=effort)):
            await agent._call_llm("system", [{"role": "user", "content": "hi"}])
        assert provider.chats[-1]["reasoning_effort"] == effort


@pytest.mark.asyncio
async def test_catalog_leaves_out_the_generic_fallback_size(monkeypatch):
    class Unsized:
        """A configured model nobody gave a size for: the client's fallback."""

        model = UNKNOWN_MODEL
        max_context_tokens = 128_000
        max_output_tokens = 4_096

    entry = (await ModelCatalog(Unsized()).get())["models"][0]
    assert (entry["id"], entry["context_window"], entry["max_output_tokens"]) == (UNKNOWN_MODEL, None, None)

    # LLM_MAX_CONTEXT_TOKENS is a real source: what the client runs with is reported.
    monkeypatch.setenv("LLM_MAX_CONTEXT_TOKENS", "200000")
    Unsized.max_context_tokens = 200_000
    entry = (await ModelCatalog(Unsized()).get())["models"][0]
    assert (entry["context_window"], entry["max_output_tokens"]) == (200_000, None)


@pytest.mark.asyncio
async def test_catalog_cache_refresh_and_expiry(monkeypatch):
    provider = Provider([OTHER_MODEL])
    now = [1000.0]
    catalog = ModelCatalog(real_client(monkeypatch, provider), clock=lambda: now[0])

    await catalog.get()
    provider.models.append("zeta-chat")
    cached = await catalog.get()
    assert provider.list_calls == 1
    assert "zeta-chat" not in [m["id"] for m in cached["models"]]

    refreshed = await catalog.get(refresh=True)
    assert provider.list_calls == 2
    assert "zeta-chat" in [m["id"] for m in refreshed["models"]]

    now[0] += 299
    await catalog.get()
    assert provider.list_calls == 2
    now[0] += 2
    await catalog.get()
    assert provider.list_calls == 3

    # A failed listing is cached too, but retried sooner.
    provider.list_response = lambda request: httpx.Response(503, json={})
    assert (await catalog.get(refresh=True))["source"] == "fallback"
    assert provider.list_calls == 4
    now[0] += 29
    await catalog.get()
    assert provider.list_calls == 4
    now[0] += 2
    provider.list_response = None
    assert (await catalog.get())["source"] == "endpoint"
    assert provider.list_calls == 5


@pytest.mark.asyncio
async def test_catalog_reasoning_support_and_default_effort(monkeypatch):
    provider = Provider([OTHER_MODEL])
    client = real_client(monkeypatch, provider)
    catalog = ModelCatalog(client)

    mark_model_reasoning_unsupported(client.for_model(OTHER_MODEL)._reasoning_capability_key)
    by_id = {m["id"]: m["reasoning"] for m in (await catalog.get())["models"]}
    assert by_id == {DEFAULT_MODEL: "unknown", OTHER_MODEL: "unsupported"}

    monkeypatch.setenv("AGENT_REASONING_EFFORT_SUPPORTED", "true")
    assert {m["reasoning"] for m in (await catalog.get())["models"]} == {"supported"}
    monkeypatch.setenv("AGENT_REASONING_EFFORT_SUPPORTED", "false")
    assert {m["reasoning"] for m in (await catalog.get())["models"]} == {"unsupported"}

    monkeypatch.setenv("AGENT_REASONING_EFFORT", "Extra High")
    payload = await catalog.get()
    assert payload["default_reasoning_effort"] == "xhigh"
    assert payload["reasoning_efforts"] == ["disabled", "low", "medium", "high", "xhigh"]

    monkeypatch.setenv("AGENT_REASONING_EFFORT", "adaptive")
    payload = await catalog.get()
    assert payload["default_reasoning_effort"] == "adaptive"
    assert payload["reasoning_efforts"] == ["disabled", "low", "medium", "high", "xhigh", "adaptive"]

    monkeypatch.setenv("AGENT_REASONING_EFFORT", "bogus")
    assert (await catalog.get())["default_reasoning_effort"] == "disabled"


@pytest.mark.asyncio
async def test_catalog_reports_the_default_not_a_run_in_progress(monkeypatch):
    proxy = AccountedModelClient(real_client(monkeypatch, Provider([OTHER_MODEL])))
    catalog = ModelCatalog(proxy)
    with bind_model_selection(ModelSelection(model=OTHER_MODEL)):
        payload = await catalog.get()
    assert payload["default_model"] == DEFAULT_MODEL
    assert payload["models"][0]["id"] == DEFAULT_MODEL


# ── Request validation ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_resolve_validates_model_and_effort(monkeypatch):
    provider = Provider([OTHER_MODEL, "text-embedding-3-large"])
    catalog = ModelCatalog(real_client(monkeypatch, provider))

    default = await catalog.resolve()
    assert (default.model, default.reasoning_effort) == (None, None)
    assert (default.effective_model, default.effective_reasoning_effort) == (DEFAULT_MODEL, "disabled")
    assert provider.list_calls == 0  # nothing to check against the endpoint

    blank = await catalog.resolve("  ", "")
    assert (blank.model, blank.reasoning_effort) == (None, None)

    same = await catalog.resolve(DEFAULT_MODEL, "off")
    assert (same.model, same.reasoning_effort) == (DEFAULT_MODEL, "disabled")
    # An effort is checked against the model's own levels, which the list
    # may name: it is loaded once for that and then reused.
    assert provider.list_calls == 1
    await catalog.resolve(DEFAULT_MODEL, "low")
    assert provider.list_calls == 1

    chosen = await catalog.resolve(f" {OTHER_MODEL} ", "Extra High")
    assert (chosen.model, chosen.reasoning_effort) == (OTHER_MODEL, "xhigh")
    assert (chosen.effective_model, chosen.effective_reasoning_effort) == (OTHER_MODEL, "xhigh")

    with pytest.raises(ModelSelectionError) as unknown:
        await catalog.resolve("not-a-model")
    assert str(unknown.value) == (
        "Unknown model 'not-a-model'. Choose one of the models listed by /api/models."
    )
    # Listed by the endpoint but filtered out of the picker: not selectable.
    with pytest.raises(ModelSelectionError):
        await catalog.resolve("text-embedding-3-large")
    with pytest.raises(ModelSelectionError) as effort:
        await catalog.resolve(None, "max")
    assert str(effort.value) == (
        "Invalid reasoning_effort 'max'. Expected one of: disabled, low, medium, high, xhigh."
    )
    with pytest.raises(ModelSelectionError, match="Invalid reasoning_effort 'adaptive'"):
        await catalog.resolve(None, "adaptive")
    with pytest.raises(ModelSelectionError, match="Invalid model: expected a string"):
        await catalog.resolve(42)
    with pytest.raises(ModelSelectionError, match="Invalid reasoning_effort: expected a string"):
        await catalog.resolve(None, 3)

    monkeypatch.setenv("AGENT_REASONING_EFFORT", "adaptive")
    assert (await catalog.resolve(None, "adaptive")).reasoning_effort == "adaptive"
    assert (await catalog.resolve()).effective_reasoning_effort == "adaptive"


@pytest.mark.asyncio
async def test_resolve_survives_a_transient_listing_failure(monkeypatch):
    provider = Provider([OTHER_MODEL])
    now = [0.0]
    catalog = ModelCatalog(real_client(monkeypatch, provider), clock=lambda: now[0])
    assert (await catalog.resolve(OTHER_MODEL)).model == OTHER_MODEL

    now[0] += 1000
    provider.list_response = lambda request: httpx.Response(503, json={})
    # The picker showed this model a moment ago; the outage must not reject it.
    assert (await catalog.resolve(OTHER_MODEL)).model == OTHER_MODEL
    assert (await catalog.get())["source"] == "fallback"
    with pytest.raises(ModelSelectionError):
        await catalog.resolve("never-listed")


@pytest.mark.asyncio
async def test_resolve_does_not_wait_for_a_new_list(monkeypatch):
    provider = Provider([OTHER_MODEL])
    now = [0.0]
    catalog = ModelCatalog(real_client(monkeypatch, provider), clock=lambda: now[0])
    await catalog.get()
    now[0] += 1000
    assert (await catalog.resolve(OTHER_MODEL, "low")).model == OTHER_MODEL
    assert provider.list_calls == 1


@pytest.mark.asyncio
async def test_refusing_one_effort_leaves_the_others(monkeypatch):
    clear_reasoning_support_cache()
    provider = Provider()
    answer = provider.__call__

    def refuses_low(request):
        if request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content)
            if body.get("reasoning_effort") == "low":
                provider.chats.append(body)
                return httpx.Response(400, json={"error": {"message": (
                    "Unsupported value: 'reasoning_effort' does not support 'low' "
                    "with this model. Supported values are: 'medium' and 'high'.")}})
        return answer(request)

    client = real_client(monkeypatch, refuses_low)
    messages = [{"role": "user", "content": "hi"}]
    try:
        for effort in ("low", "low", "high"):
            await client.call("system", messages, tools=None, temperature=0.0, response_format=None,
                              thinking_policy=ThinkingPolicy(mode="enabled", openai_reasoning_effort=effort))
    finally:
        clear_reasoning_support_cache()
    # Refused once, then left out without asking again; "high" still goes.
    assert [chat.get("reasoning_effort") for chat in provider.chats] == ["low", None, None, "high"]


# ── HTTP and WebSocket surface ──────────────────────────────────────────


class ListingClient(FakeClient):
    """``FakeClient`` whose SDK side can list models."""

    def __init__(self, ids, model=DEFAULT_MODEL):
        super().__init__(model)
        self.max_output_tokens = 100
        self.ids = list(ids)
        self.list_calls = 0

        async def list_models(timeout=None):
            self.list_calls += 1
            return SimpleNamespace(data=[SimpleNamespace(id=model_id) for model_id in self.ids])

        self.async_client = SimpleNamespace(models=SimpleNamespace(list=list_models))


class RecordingAgent:
    def __init__(self, llm_client):
        self.llm_client = llm_client
        self.runs = []
        self.aborts = 0
        self.hold = threading.Event()
        self.hold.set()
        self.context = SimpleNamespace(to_dict=lambda: {
            "conversation_history": [], "action_history": [], "state": {},
        })

    async def run_stream(self, task, **kwargs):
        self.runs.append((task, kwargs))
        while not self.hold.is_set():
            await asyncio.sleep(0.01)
        yield {"type": "final_result", "content": f"ran {task}", "steps": 1, "tool_calls": 0}

    async def run(self, task, **kwargs):
        self.runs.append((task, kwargs))
        return f"ran {task}"

    def abort(self, *args, **kwargs):
        self.aborts += 1
        self.hold.set()


@pytest.fixture
def web(monkeypatch, tmp_path):
    settings = server.get_settings().model_copy(update={
        "file_base_path": str(tmp_path), "agent_no_progress_timeout": 0,
    })
    monkeypatch.setattr(server, "get_settings", lambda: settings)
    llm_client = ListingClient([OTHER_MODEL, "zeta-chat", "whisper-1"])
    agent = RecordingAgent(AccountedModelClient(llm_client))
    app = server.create_app()
    app.state.shared["components"] = SimpleNamespace(
        agent=agent, scheduler=None, llm_client=agent.llm_client,
    )

    @asynccontextmanager
    async def lifespan(app):
        yield

    app.router.lifespan_context = lifespan
    return SimpleNamespace(app=app, agent=agent, llm_client=llm_client)


def receive_type(websocket, kind):
    for _ in range(30):
        event = websocket.receive_json()
        if event["type"] == kind:
            return event
    pytest.fail(f"Did not receive {kind}")


def test_models_endpoint(web):
    with TestClient(web.app) as client:
        response = client.get("/api/models")
        assert response.status_code == 200
        payload = response.json()
        assert payload == {
            "models": [
                {"id": DEFAULT_MODEL, "context_window": 1000, "max_output_tokens": 100, "reasoning": "unknown",
                 "reasoning_efforts": None},
                {"id": OTHER_MODEL, "context_window": 1_047_576, "max_output_tokens": 32_768, "reasoning": "unknown",
                 "reasoning_efforts": None},
                {"id": "zeta-chat", "context_window": None, "max_output_tokens": None, "reasoning": "unknown",
                 "reasoning_efforts": None},
            ],
            "default_model": DEFAULT_MODEL,
            "reasoning_efforts": ["disabled", "low", "medium", "high", "xhigh"],
            "default_reasoning_effort": "disabled",
            "source": "endpoint",
            "error": None,
        }

        client.get("/api/models")
        assert web.llm_client.list_calls == 1
        web.llm_client.ids.append("new-chat")
        refreshed = client.get("/api/models", params={"refresh": 1}).json()
        assert web.llm_client.list_calls == 2
        assert "new-chat" in [m["id"] for m in refreshed["models"]]


def test_models_endpoint_requires_an_agent(web):
    web.app.state.shared["components"] = None
    with TestClient(web.app) as client:
        response = client.get("/api/models")
    assert response.status_code == 500
    assert response.json() == {"detail": "Agent not initialized"}


def test_websocket_task_carries_model_and_effort(web):
    with TestClient(web.app) as client, client.websocket_connect("/ws") as websocket:
        websocket.send_json({
            "task": "hello", "session_id": "s1",
            "model": OTHER_MODEL, "reasoning_effort": "high",
        })
        started = receive_type(websocket, "task_started")
        assert (started["task"], started["model"], started["reasoning_effort"]) == ("hello", OTHER_MODEL, "high")
        assert receive_type(websocket, "final_result")["content"] == "ran hello"

        # A later task without the fields runs on the server defaults.
        websocket.send_json({"task": "again", "session_id": "s1"})
        started = receive_type(websocket, "task_started")
        assert (started["model"], started["reasoning_effort"]) == (DEFAULT_MODEL, "disabled")
        receive_type(websocket, "final_result")

    (first_task, first), (second_task, second) = web.agent.runs
    assert (first_task, first["model"], first["reasoning_effort"]) == ("hello", OTHER_MODEL, "high")
    assert second_task == "again" and "model" not in second and "reasoning_effort" not in second


def test_client_that_joins_after_the_start_learns_what_the_run_used(web):
    """A page reloaded during a run is not sent the start again; the end says."""
    web.agent.hold.clear()
    with TestClient(web.app) as client, client.websocket_connect("/ws") as first:
        first.send_json({
            "task": "hello", "session_id": "s1",
            "model": OTHER_MODEL, "reasoning_effort": "high",
        })
        started = receive_type(first, "task_started")
        status = receive_type(first, "status")
        with client.websocket_connect("/ws") as second:
            second.send_json({
                "type": "subscribe", "session_id": "s1",
                "stream_id": started["stream_id"], "last_seen_seq": status["seq"],
            })
            subscribed = receive_type(second, "subscribed")
            assert subscribed["active"] is True and subscribed["replay_count"] == 0
            web.agent.hold.set()
            final = receive_type(second, "final_result")
        assert (final["content"], final["model"], final["reasoning_effort"]) == ("ran hello", OTHER_MODEL, "high")
        assert receive_type(first, "final_result")["model"] == OTHER_MODEL

        # The next run of the conversation, on the server defaults, says its own.
        first.send_json({"task": "again", "session_id": "s1"})
        final = receive_type(first, "final_result")
        assert (final["content"], final["model"], final["reasoning_effort"]) == ("ran again", DEFAULT_MODEL, "disabled")


async def test_only_the_events_that_end_a_run_name_its_model():
    session = server._TaskSession("s1")
    await session.broadcast({"type": "final_result", "content": "before any task"})
    session.run_model, session.run_reasoning_effort = OTHER_MODEL, "high"
    await session.broadcast({"type": "tool_result", "tool_name": "read_file"})
    await session.broadcast({"type": "error", "message": "boom"})
    await session.broadcast({"type": "aborted", "message": "stopped"})
    await session.broadcast({"type": "final_result", "content": "done", "model": "said-by-the-run"})
    unknown, tool, error, aborted, final = session.events
    assert "model" not in unknown and "model" not in tool and "model" not in error
    assert (aborted["model"], aborted["reasoning_effort"]) == (OTHER_MODEL, "high")
    assert final["model"] == "said-by-the-run" and "reasoning_effort" not in final


@pytest.mark.parametrize("fields, message", [
    ({"model": "not-a-model"},
     "Unknown model 'not-a-model'. Choose one of the models listed by /api/models."),
    ({"model": "whisper-1"},
     "Unknown model 'whisper-1'. Choose one of the models listed by /api/models."),
    ({"reasoning_effort": "max"},
     "Invalid reasoning_effort 'max'. Expected one of: disabled, low, medium, high, xhigh."),
    ({"model": ["gpt"]}, "Invalid model: expected a string"),
    ({"model": OTHER_MODEL, "reasoning_effort": 5}, "Invalid reasoning_effort: expected a string"),
])
def test_websocket_rejects_invalid_selection_without_starting_a_run(web, fields, message):
    with TestClient(web.app) as client, client.websocket_connect("/ws") as websocket:
        websocket.send_json({"task": "hello", "session_id": "s1", **fields})
        assert websocket.receive_json() == {"type": "error", "message": message}
        assert web.agent.runs == []

        # The connection stays usable.
        websocket.send_json({"task": "hello", "session_id": "s1", "model": OTHER_MODEL})
        assert receive_type(websocket, "task_started")["model"] == OTHER_MODEL
        receive_type(websocket, "final_result")
    assert [kwargs.get("model") for _, kwargs in web.agent.runs] == [OTHER_MODEL]


def test_websocket_invalid_selection_does_not_abort_the_running_task(web):
    web.agent.hold.clear()
    with TestClient(web.app) as client, client.websocket_connect("/ws") as websocket:
        websocket.send_json({"task": "long", "session_id": "s1"})
        receive_type(websocket, "task_started")
        websocket.send_json({"task": "next", "session_id": "s1", "model": "not-a-model"})
        assert receive_type(websocket, "error")["message"].startswith("Unknown model")
        assert web.agent.aborts == 0 and len(web.agent.runs) == 1
        web.agent.hold.set()
        assert receive_type(websocket, "final_result")["content"] == "ran long"


def test_post_run_accepts_and_validates_the_fields(web):
    with TestClient(web.app) as client:
        ok = client.post("/run", json={
            "task": "hello", "model": OTHER_MODEL, "reasoning_effort": "low",
        })
        assert ok.status_code == 200 and ok.json()["result"] == "ran hello"
        plain = client.post("/run", json={"task": "plain"})
        assert plain.status_code == 200

        bad_model = client.post("/run", json={"task": "hello", "model": "not-a-model"})
        assert bad_model.status_code == 400
        assert bad_model.json() == {
            "detail": "Unknown model 'not-a-model'. Choose one of the models listed by /api/models.",
        }
        bad_effort = client.post("/run", json={"task": "hello", "reasoning_effort": "max"})
        assert bad_effort.status_code == 400

    (_, first), (_, second) = web.agent.runs
    assert (first["model"], first["reasoning_effort"]) == (OTHER_MODEL, "low")
    assert "model" not in second and "reasoning_effort" not in second
