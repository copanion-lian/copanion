"""Integration tests for ACP endpoints with a real bootstrapped agent.

These tests exercise the ACP protocol layer end-to-end against the real
agent (including real LLM calls).  They require a configured LLM
(OPENAI_API_KEY or Azure credentials in .env).

Usage:
    # Run from project root with the agents conda env:
    cd /home/jialia/projects/agents/copanion
    conda run -n agents python -m pytest tests/test_acp_integration.py -v

    # Or activate the env first:
    conda activate agents
    python -m pytest tests/test_acp_integration.py -v
"""

import json
import os
import shutil
import sys
import tempfile

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

# All async tests and fixtures share one event loop
pytestmark = pytest.mark.asyncio(loop_scope="module")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


# ─── Fixtures ───────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def tmp_base_dir():
    tmpdir = tempfile.mkdtemp(prefix="copanion_acp_integ_")
    yield tmpdir
    shutil.rmtree(tmpdir, ignore_errors=True)
    if "FILE_BASE_PATH" in os.environ:
        del os.environ["FILE_BASE_PATH"]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def components(tmp_base_dir):
    os.environ["FILE_BASE_PATH"] = tmp_base_dir

    from copanion.utils.config import get_settings
    settings = get_settings()
    settings.file_base_path = tmp_base_dir
    settings.resolve_paths()
    settings.memory_enabled = False
    settings.scheduler_enabled = False

    from copanion.core.bootstrap import bootstrap_agent, create_browser_context, cleanup_browser

    playwright, browser, browser_context = await create_browser_context(headless=True)

    comps = await bootstrap_agent(
        settings=settings,
        browser_context=browser_context,
        debug=False,
        include_search_tools=False,
        validate_llm=False,
    )
    assert comps.agent is not None, "Agent failed to bootstrap — check LLM config."

    yield comps

    await cleanup_browser(playwright, browser, browser_context)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def app(components):
    """Build a minimal FastAPI app with the ACP router wired to the real agent."""
    from fastapi import FastAPI
    from copanion.api.acp_routes import create_acp_router, _run_store

    _run_store._runs.clear()
    _run_store._events.clear()
    _run_store._tasks.clear()
    _run_store._cancel_flags.clear()

    test_app = FastAPI()
    test_app.include_router(create_acp_router())

    # Wire in the real agent via shared state
    test_app.state.shared = {"components": components}
    return test_app


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# ─── Tests ──────────────────────────────────────────────────────────────

async def test_ping(client):
    resp = await client.get("/ping")
    assert resp.status_code == 200


async def test_agent_discovery(client):
    resp = await client.get("/agents")
    assert resp.status_code == 200
    agents = resp.json()["agents"]
    assert len(agents) == 1
    assert agents[0]["name"] == "copanion"


async def test_get_agent_manifest(client):
    resp = await client.get("/agents/copanion")
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "copanion"
    assert "text/plain" in data["input_content_types"]
    assert data["metadata"]["programming_language"] == "Python"


async def test_sync_run_with_real_agent(client):
    """End-to-end: send a simple question, verify ACP response structure."""
    resp = await client.post("/runs", json={
        "agent_name": "copanion",
        "input": [ 
            {
                "role": "user",
                "parts": [{"content": "What is 2 + 2? Reply only the number.", "content_type": "text/plain"}],
            }
        ],
    })
    assert resp.status_code == 200
    data = resp.json()

    # Verify ACP Run structure
    assert data["status"] == "completed"
    assert data["agent_name"] == "copanion"
    assert data["run_id"] is not None
    assert data["created_at"] is not None
    assert data["finished_at"] is not None

    # Verify output message structure
    assert len(data["output"]) == 1
    msg = data["output"][0]
    assert msg["role"] == "agent/copanion"
    assert len(msg["parts"]) >= 1
    assert msg["parts"][0]["content_type"] == "text/plain"
    # The answer should contain "4"
    assert "4" in msg["parts"][0]["content"]


async def test_sync_run_events_recorded(client):
    """After a sync run completes, events should be retrievable."""
    resp = await client.post("/runs", json={
        "agent_name": "copanion",
        "input": [
            {"role": "user", "parts": [{"content": "Say hello", "content_type": "text/plain"}]},
        ],
    })
    run_id = resp.json()["run_id"]

    events_resp = await client.get(f"/runs/{run_id}/events")
    assert events_resp.status_code == 200
    events = events_resp.json()["events"]
    assert len(events) >= 1
    event_types = [e["type"] for e in events]
    assert "run.completed" in event_types or "run.in-progress" in event_types


async def test_async_run_with_real_agent(client):
    """Async mode: fire, poll, and verify completion."""
    resp = await client.post("/runs", json={
        "agent_name": "copanion",
        "mode": "async",
        "input": [
            {"role": "user", "parts": [{"content": "What color is the sky? Reply one word.", "content_type": "text/plain"}]},
        ],
    })
    assert resp.status_code == 202
    run_id = resp.json()["run_id"]
    assert resp.json()["status"] == "created"

    # Poll until terminal (allow up to 120s for real LLM)
    import asyncio
    for _ in range(60):
        poll = await client.get(f"/runs/{run_id}")
        status = poll.json()["status"]
        if status in ("completed", "failed"):
            break
        await asyncio.sleep(2)
    else:
        pytest.fail("Async run did not complete within timeout")

    final = await client.get(f"/runs/{run_id}")
    data = final.json()
    assert data["status"] == "completed"
    assert len(data["output"]) > 0
    assert data["output"][0]["parts"][0]["content"]  # non-empty response


async def test_stream_run_with_real_agent(client):
    """Stream mode: verify SSE event types from real agent execution."""

    # Use httpx stream directly
    resp = await client.post(
        "/runs",
        json={
            "agent_name": "copanion",
            "mode": "stream",
            "input": [
                {"role": "user", "parts": [{"content": "What is 1+1? Reply only the number.", "content_type": "text/plain"}]},
            ],
        },
    )
    # For SSE, the response comes back as a single body in test client
    assert resp.status_code == 200

    # Parse SSE events from the response text
    events = []
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            payload = line[len("data:"):].strip()
            if payload:
                try:
                    events.append(json.loads(payload))
                except json.JSONDecodeError:
                    pass

    event_types = [e.get("type") for e in events]
    assert "run.created" in event_types
    assert "run.in-progress" in event_types
    assert "run.completed" in event_types or "run.failed" in event_types


async def test_get_run_after_completion(client):
    """GET /runs/{id} returns correct state after run completes."""
    resp = await client.post("/runs", json={
        "agent_name": "copanion",
        "input": [
            {"role": "user", "parts": [{"content": "Hi", "content_type": "text/plain"}]},
        ],
    })
    run_id = resp.json()["run_id"]

    get_resp = await client.get(f"/runs/{run_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["status"] == "completed"
    assert get_resp.json()["run_id"] == run_id
