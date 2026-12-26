"""Per-run model / reasoning-effort selection; no external API calls."""

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import AsyncOpenAI, OpenAI

from copanion.api import server
from copanion.cli.commands.agent_cmds import ModelCommand
from copanion.core.agent import Agent
from copanion.core.context import MessageRole
from copanion.core.model_usage import AccountedModelClient
from copanion.core.runtime.model import ToolCallBatch
from copanion.llm import openai_client
from copanion.llm.model_catalog import ModelCatalog, ModelSelectionError
from copanion.llm.model_selection import (
    ModelSelection,
    bind_model_selection,
    current_model_selection,
    known_token_limits,
    match_reasoning_effort,
)
from copanion.llm.thinking import clear_reasoning_support_cache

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


# ── Per-model client view ───────────────────────────────────────────────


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


# ── Per-model state on the agent ────────────────────────────────────────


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


# ── Model catalogue (GET /api/models payload) ───────────────────────────

LISTED = [
    "zeta-chat", OTHER_MODEL, DEFAULT_MODEL, UNKNOWN_MODEL, "claude-opus-4.6",
    "text-embedding-3-large", "whisper-1", "gpt-4o-mini-tts", "gpt-4o-transcribe",
    "gpt-image-1", "dall-e-3", "omni-moderation-latest", "gpt-4o-realtime-preview",
    "gpt-4o-audio-preview", "rerank-v3", "davinci-002",
]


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


async def test_the_event_that_ends_a_run_says_when_it_began_and_ended():
    session = server._TaskSession("s1")
    session.run_started_at = 1000.0
    await session.broadcast({"type": "tool_result", "tool_name": "read_file"})
    await session.broadcast({"type": "final_result", "content": "done"})
    # Delivered later, by no run of this conversation (a scheduled task).
    await session.broadcast({"type": "final_result", "content": "scheduled"})
    tool, final, scheduled = session.events
    assert final["started_at"] == 1000.0 and final["finished_at"] > 1000.0
    assert "finished_at" not in tool and "finished_at" not in scheduled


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
