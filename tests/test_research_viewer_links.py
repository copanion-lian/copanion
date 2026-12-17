"""Task/link integration without training, model calls, signals or host PID probes."""
import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.request import urlopen

import httpx
import pytest

from copanion.research import live_viewer as links


def study(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "study.json").write_text(json.dumps({"goal": "Link test", "objectives": {"accuracy": "higher"}}))
    return path.resolve()


class Context:
    def __init__(self, workspace):
        self.workspace = str(workspace)
        self.conversation_history = []

    def get_environment_state(self, key):
        return self.workspace if key == "active_workspace" else None

    def add_message(self, role, content, metadata=None):
        self.conversation_history.append(SimpleNamespace(role=role, content=content))

    def to_dict(self):
        return {"conversation_history": [], "action_history": [], "state": {}}


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    for name in ("SSH_CONNECTION", "SSH_CLIENT"):
        monkeypatch.delenv(name, raising=False)
    module = links.viewer_module()
    viewer = module.Viewer
    monkeypatch.setattr(module, "Viewer", lambda source: viewer(source, tmp_path / "display" / Path(source).name))
    manager = links.ResearchViews()
    agent = SimpleNamespace(context=Context(tmp_path / "workspace"), _exec_ctx=SimpleNamespace(subagent_depth=0))
    token = links.public_base.set("http://forwarded.example:41234/prefix/")
    try:
        yield manager, agent
    finally:
        links.public_base.reset(token)
        manager.close()


def test_discovery_prefers_embedded_light_and_preserves_distinct_experiments(tmp_path):
    root = tmp_path / "workspace"
    embedded = study(root / "p1/experiments/e1/mltrainer")
    (embedded.parent / "experiment_contract.json").write_text("{}")
    separate = study(root / "p1/experiments/e2")
    study(root / "data/do-not-traverse/study")
    assert links.sources(root) == sorted([embedded, separate])


def test_links_announce_once_reuse_and_reappear_on_resume(runtime):
    manager, agent = runtime
    study(Path(agent.context.workspace) / "study")
    first = manager.update(agent, {"type": "step_start"})
    url = first["research_views"][0]["url"]
    assert url.startswith("http://forwarded.example:41234/prefix/research-view/")
    assert url in agent.context.conversation_history[-1].content
    assert manager.update(agent, {"type": "tool_result"}) is None
    assert not manager.servers  # API mode needs no listener or polling thread.
    manager.begin_turn()
    assert manager.update(agent, {"type": "step_start"})["research_views"][0]["url"] == url
    assert len(manager.views) == 1


def test_late_study_final_link_and_workspace_switch(runtime, tmp_path):
    manager, agent = runtime
    assert manager.update(agent, {"type": "step_start"}) is None
    study(Path(agent.context.workspace) / "study")
    agent.context.add_message("assistant", "Measured result")
    final = {"type": "final_result", "content": "Measured result"}
    notice = manager.update(agent, final)
    url = notice["research_views"][0]["url"]
    assert final["content"].count(url) == 1
    assert agent.context.conversation_history[-2].content == final["content"]
    manager.update(agent, final)
    assert final["content"].count(url) == 1
    agent.context.workspace = str(tmp_path / "unrelated-task")
    unrelated = {"type": "final_result", "content": "Unrelated result"}
    assert manager.update(agent, unrelated) is None
    assert unrelated["content"] == "Unrelated result"


def test_cli_listener_is_reused_and_remote_shell_is_labelled(runtime, monkeypatch):
    manager, agent = runtime
    study(Path(agent.context.workspace) / "study")
    token = links.public_base.set(None)
    try:
        first = manager.update(agent, {"type": "step_start"})
        url = first["research_views"][0]["url"]
        with urlopen(url + "api/snapshot", timeout=3) as response:
            assert json.load(response)["data"]["meta"]["title"] == "Link test"
        manager.begin_turn()
        monkeypatch.setenv("SSH_CONNECTION", "client server")
        second = manager.update(agent, {"type": "step_start"})
        assert second["research_views"][0]["url"] == url
        assert "server-local" in second["content"]
        assert len(manager.servers) == 1
    finally:
        links.public_base.reset(token)


def test_missing_assets_cannot_stop_research(runtime, monkeypatch):
    manager, agent = runtime
    study(Path(agent.context.workspace) / "study")
    def unavailable():
        raise FileNotFoundError("viewer not bundled")
    monkeypatch.setattr(links, "viewer_module", unavailable)
    final = {"type": "final_result", "content": "Research result"}
    assert manager.update(agent, final) is None
    assert final["content"] == "Research result"


@pytest.mark.parametrize("prefix", ["", "/proxy"])
def test_native_http_origin_assets_etag_and_allowlist(runtime, tmp_path, monkeypatch, prefix):
    from copanion.api import server
    manager, agent = runtime
    study(Path(agent.context.workspace) / "study")
    monkeypatch.setattr(server, "get_settings", lambda: SimpleNamespace(file_base_path=str(tmp_path / "api")))
    async def run(task, **kwargs):
        manager.begin_turn()
        manager.update(agent, {"type": "step_start"})
        event = {"type": "final_result", "content": "Done"}
        manager.update(agent, event)
        return event["content"]
    agent.run, agent._research_views = run, manager
    app = server.create_app()
    app.state.shared["components"] = SimpleNamespace(agent=agent)
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, root_path=prefix), base_url="http://client.example:43210" + prefix + "/") as client:
            result = await client.post("run", json={"task": "Continue research"})
            assert result.status_code == 200
            url = manager.links[0]["url"]
            assert url.startswith("http://client.example:43210" + prefix + "/research-view/")
            assert url in result.json()["result"]
            page = await client.get(url)
            assert page.status_code == 200
            assert 'href="styles.css"' in page.text and 'src="app.js"' in page.text
            assert (await client.get(url + "app.js")).status_code == 200
            snapshot = await client.get(url + "api/snapshot")
            assert snapshot.json()["data"]["meta"]["title"] == "Link test"
            assert (await client.get(url + "api/snapshot", headers={"If-None-Match": snapshot.headers["etag"]})).status_code == 304
            for path in ("study.json", "events.jsonl", "%2e%2e/study.json"):
                assert (await client.get(url + path)).status_code == 404
            assert (await client.get(prefix + "/research-view/unknown/")).status_code == 404
    asyncio.run(exercise())


def test_canonical_agent_stream_announces_before_model_and_keeps_final(runtime):
    from copanion.core.agent import Agent
    manager, agent = runtime
    study(Path(agent.context.workspace) / "study")
    @asynccontextmanager
    async def scope():
        yield
    async def loop(*args, **kwargs):
        yield {"type": "start"}
        yield {"type": "step_start"}
        assert "ResearchViewer" in agent.context.conversation_history[-1].content
        agent.context.add_message("assistant", "Measured results")
        yield {"type": "final_result", "content": "Measured results"}
    observed = []
    agent._research_views, agent._agent_loop = manager, SimpleNamespace(run_events=loop)
    agent._run_scope, agent._notify_event_observers = scope, observed.append
    agent.save_context_snapshot = lambda: None
    async def exercise():
        agent._run_lock_owner = asyncio.current_task()
        events = [event async for event in Agent.run_events(agent, "Continue")]
        assert [e["type"] for e in events] == ["start", "human_response", "step_start", "final_result"]
        assert events == observed
        assert manager.links[0]["url"] in events[-1]["content"]
    asyncio.run(exercise())
