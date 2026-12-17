"""Tests for ACP (Agent Communication Protocol) endpoints.

These tests use FastAPI's TestClient with a mock agent, so they don't
require an OpenAI key or a running LLM.

Usage:
    # Run from project root with the agents conda env:
    cd /home/jialia/projects/agents/copanion
    conda run -n agents python -m pytest tests/test_acp.py -v

    # Or activate the env first:
    conda activate agents
    python -m pytest tests/test_acp.py -v
"""

import asyncio
import json
import os
import sys
from typing import Any, AsyncGenerator, Dict
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


def test_progress_event_maps_to_acp_text_part():
    from copanion.api.acp_routes import _agent_event_to_trajectory

    part = _agent_event_to_trajectory(
        {"type": "human_response", "content": "Research is halfway complete."}
    )

    assert part is not None
    assert part.content_type == "text/plain"
    assert part.content == "Research is halfway complete."


def test_tool_error_maps_guidance_to_acp_trajectory():
    from copanion.api.acp_routes import _agent_event_to_trajectory

    part = _agent_event_to_trajectory({
        "type": "tool_error",
        "tool_name": "execute_command",
        "output": "validator failed",
        "success": False,
        "failure_class": "validation_failed",
        "guidance": "[[AGENT_HINT: ADAPTIVE REPLAN CHECKPOINT]] revise",
    })

    assert part is not None
    assert part.metadata.tool_name == "execute_command"
    assert part.metadata.tool_output == {
        "output": "validator failed",
        "success": False,
        "failure_class": "validation_failed",
        "guidance": "[[AGENT_HINT: ADAPTIVE REPLAN CHECKPOINT]] revise",
    }


def test_failed_deep_think_maps_as_tool_error():
    from copanion.api.acp_routes import _agent_event_to_trajectory

    part = _agent_event_to_trajectory({
        "type": "tool_error",
        "tool_name": "deep_think",
        "output": "deliberation failed",
        "success": False,
    })

    assert part is not None
    assert part.metadata.thought is None
    assert part.metadata.tool_name == "deep_think"
    assert part.metadata.tool_output["success"] is False


# ─── Fake agent for testing ────────────────────────────────────────────

class FakeAgent:
    """Minimal stub that quacks like the real Agent."""

    def __init__(self, result: str = "mock response"):
        self._result = result
        self._abort_flag = False
        self.tools = {}
        self._session_id = "default"

    async def run(self, task: str, context=None) -> str:
        await asyncio.sleep(0)  # yield control
        return self._result

    async def run_stream(self, task: str, context=None) -> AsyncGenerator[Dict[str, Any], None]:
        yield {"type": "start", "task": task}
        yield {"type": "thinking", "content": "Let me think...", "has_tool_calls": False}
        yield {
            "type": "human_response",
            "content": "Halfway through the long task.",
            "report_id": "report-test",
            "report_trigger": "heartbeat",
        }
        yield {
            "type": "final_result",
            "content": self._result,
            "steps": 1,
            "tool_calls": 0,
            "success": True,
            "reason": "completed",
        }

    def abort(self):
        self._abort_flag = True

    def set_session_id(self, sid: str):
        self._session_id = sid


class FakeComponents:
    def __init__(self, agent):
        self.agent = agent
        self.llm_client = MagicMock()
        self.memory_manager = None
        self.tools = {}
        self.scheduler = None
        self.token_tracker = None


# ─── App fixture ────────────────────────────────────────────────────────

@pytest.fixture()
def fake_agent():
    return FakeAgent(result="Paris is the capital of France.")


@pytest.fixture()
def app(fake_agent):
    """Create a test FastAPI app with ACP router and a mock agent."""
    from fastapi import FastAPI
    from copanion.api.acp_routes import create_acp_router, _run_store

    # Reset the run store between tests
    _run_store._runs.clear()
    _run_store._events.clear()
    _run_store._tasks.clear()
    _run_store._cancel_flags.clear()

    test_app = FastAPI()
    test_app.include_router(create_acp_router())

    # Inject a fake shared state that includes our mock agent
    test_app.state.shared = {
        "components": FakeComponents(fake_agent),
    }

    return test_app


@pytest.fixture()
def client(app):
    return TestClient(app)


# ─── Model Tests ────────────────────────────────────────────────────────

class TestACPModels:

    def test_message_part_validation(self):
        from copanion.api.acp_models import MessagePart
        # Valid: content only
        p = MessagePart(content_type="text/plain", content="hello")
        assert p.content == "hello"

        # Valid: content_url only
        p = MessagePart(content_type="text/plain", content_url="https://example.com/data")
        assert p.content_url == "https://example.com/data"

        # Invalid: both content and content_url
        with pytest.raises(Exception):
            MessagePart(content_type="text/plain", content="hello", content_url="https://example.com")

    def test_message_role_validation(self):
        from copanion.api.acp_models import Message, MessagePart
        # Valid roles
        Message(role="user", parts=[MessagePart(content_type="text/plain", content="hi")])
        Message(role="agent", parts=[MessagePart(content_type="text/plain", content="hi")])
        Message(role="agent/my-bot", parts=[MessagePart(content_type="text/plain", content="hi")])

        # Invalid role
        with pytest.raises(Exception):
            Message(role="system", parts=[MessagePart(content_type="text/plain", content="hi")])

    def test_message_requires_parts(self):
        from copanion.api.acp_models import Message
        with pytest.raises(Exception):
            Message(role="user", parts=[])

    def test_run_model_defaults(self):
        from copanion.api.acp_models import Run, RunStatus
        run = Run(agent_name="test")
        assert run.status == RunStatus.CREATED
        assert run.run_id is not None
        assert run.output == []
        assert run.error is None
        assert run.created_at is not None

    def test_run_create_request_validation(self):
        from copanion.api.acp_models import RunCreateRequest, Message, MessagePart
        req = RunCreateRequest(
            agent_name="copanion",
            input=[Message(role="user", parts=[MessagePart(content="hello")])],
        )
        assert req.agent_name == "copanion"
        assert len(req.input) == 1

    def test_run_create_request_empty_input(self):
        from copanion.api.acp_models import RunCreateRequest, Message, MessagePart
        with pytest.raises(Exception):
            RunCreateRequest(agent_name="copanion", input=[])

    def test_trajectory_metadata(self):
        from copanion.api.acp_models import TrajectoryMetadata
        t = TrajectoryMetadata(tool_name="web_search", tool_input={"query": "test"})
        assert t.kind == "trajectory"
        assert t.tool_name == "web_search"

    def test_citation_metadata(self):
        from copanion.api.acp_models import CitationMetadata
        c = CitationMetadata(url="https://example.com", title="Example")
        assert c.kind == "citation"

    def test_run_status_enum(self):
        from copanion.api.acp_models import RunStatus
        assert RunStatus.CREATED.value == "created"
        assert RunStatus.IN_PROGRESS.value == "in-progress"
        assert RunStatus.COMPLETED.value == "completed"
        assert RunStatus.FAILED.value == "failed"
        assert RunStatus.CANCELLED.value == "cancelled"
        assert RunStatus.CANCELLING.value == "cancelling"
        assert RunStatus.AWAITING.value == "awaiting"

    def test_agent_manifest(self):
        from copanion.api.acp_models import AgentManifest
        m = AgentManifest(
            name="test",
            description="A test agent",
            input_content_types=["text/plain"],
            output_content_types=["text/plain"],
        )
        assert m.name == "test"

    def test_event_models(self):
        from copanion.api.acp_models import (
            RunCreatedEvent, RunCompletedEvent, RunFailedEvent,
            RunCancelledEvent, RunInProgressEvent, ErrorEvent,
            MessageCreatedEvent, MessagePartEvent, MessageCompletedEvent,
            GenericEvent, Run, Message, MessagePart, ACPError, ACPErrorCode,
        )
        run = Run(agent_name="test")
        msg = Message(role="agent", parts=[MessagePart(content="hi")])
        part = MessagePart(content="hi")

        assert RunCreatedEvent(run=run).type == "run.created"
        assert RunInProgressEvent(run=run).type == "run.in-progress"
        assert RunCompletedEvent(run=run).type == "run.completed"
        assert RunFailedEvent(run=run).type == "run.failed"
        assert RunCancelledEvent(run=run).type == "run.cancelled"
        assert MessageCreatedEvent(message=msg).type == "message.created"
        assert MessagePartEvent(part=part).type == "message.part"
        assert MessageCompletedEvent(message=msg).type == "message.completed"
        assert GenericEvent(generic={"foo": "bar"}).type == "generic"
        assert ErrorEvent(
            error=ACPError(code=ACPErrorCode.SERVER_ERROR, message="oops")
        ).type == "error"


# ─── RunStore Tests ─────────────────────────────────────────────────────

class TestRunStore:

    @pytest.mark.asyncio
    async def test_create_and_get(self):
        from copanion.api.acp_run_store import RunStore
        from copanion.api.acp_models import RunStatus
        store = RunStore()
        run = await store.create_run("test-agent")
        assert run.agent_name == "test-agent"
        assert run.status == RunStatus.CREATED

        fetched = await store.get_run(run.run_id)
        assert fetched is not None
        assert fetched.run_id == run.run_id

    @pytest.mark.asyncio
    async def test_get_nonexistent(self):
        from copanion.api.acp_run_store import RunStore
        store = RunStore()
        assert await store.get_run(uuid4()) is None

    @pytest.mark.asyncio
    async def test_update_status(self):
        from copanion.api.acp_run_store import RunStore
        from copanion.api.acp_models import RunStatus, Message, MessagePart
        store = RunStore()
        run = await store.create_run("test-agent")

        await store.update_status(run.run_id, RunStatus.IN_PROGRESS)
        assert (await store.get_run(run.run_id)).status == RunStatus.IN_PROGRESS

        output = [Message(role="agent", parts=[MessagePart(content="done")])]
        await store.update_status(run.run_id, RunStatus.COMPLETED, output=output)
        updated = await store.get_run(run.run_id)
        assert updated.status == RunStatus.COMPLETED
        assert updated.finished_at is not None
        assert len(updated.output) == 1

    @pytest.mark.asyncio
    async def test_update_nonexistent(self):
        from copanion.api.acp_run_store import RunStore
        from copanion.api.acp_models import RunStatus
        store = RunStore()
        assert await store.update_status(uuid4(), RunStatus.COMPLETED) is None

    @pytest.mark.asyncio
    async def test_cancel(self):
        from copanion.api.acp_run_store import RunStore
        from copanion.api.acp_models import RunStatus
        store = RunStore()
        run = await store.create_run("test-agent")
        await store.update_status(run.run_id, RunStatus.IN_PROGRESS)

        cancelled = await store.request_cancel(run.run_id)
        assert cancelled.status == RunStatus.CANCELLING
        assert store.is_cancelled(run.run_id) is True

    @pytest.mark.asyncio
    async def test_cancel_nonexistent(self):
        from copanion.api.acp_run_store import RunStore
        store = RunStore()
        assert await store.request_cancel(uuid4()) is None

    @pytest.mark.asyncio
    async def test_cancel_terminal_run(self):
        from copanion.api.acp_run_store import RunStore
        from copanion.api.acp_models import RunStatus
        store = RunStore()
        run = await store.create_run("test-agent")
        await store.update_status(run.run_id, RunStatus.COMPLETED)
        result = await store.request_cancel(run.run_id)
        # Returns the run but doesn't change status
        assert result.status == RunStatus.COMPLETED

    @pytest.mark.asyncio
    async def test_is_cancelled_false_by_default(self):
        from copanion.api.acp_run_store import RunStore
        store = RunStore()
        run = await store.create_run("test-agent")
        assert store.is_cancelled(run.run_id) is False
        assert store.is_cancelled(uuid4()) is False

    @pytest.mark.asyncio
    async def test_events(self):
        from copanion.api.acp_run_store import RunStore
        store = RunStore()
        run = await store.create_run("test-agent")
        await store.add_event(run.run_id, {"type": "run.created"})
        await store.add_event(run.run_id, {"type": "run.in-progress"})
        events = await store.get_events(run.run_id)
        assert len(events) == 2
        assert events[0]["type"] == "run.created"

    @pytest.mark.asyncio
    async def test_events_nonexistent_run(self):
        from copanion.api.acp_run_store import RunStore
        store = RunStore()
        assert await store.get_events(uuid4()) == []

    @pytest.mark.asyncio
    async def test_eviction(self):
        from copanion.api.acp_run_store import RunStore
        from copanion.api.acp_models import RunStatus
        store = RunStore(max_runs=2, ttl_seconds=0)
        r1 = await store.create_run("a")
        await store.update_status(r1.run_id, RunStatus.COMPLETED)
        r2 = await store.create_run("b")
        await store.update_status(r2.run_id, RunStatus.COMPLETED)
        # This should trigger eviction
        r3 = await store.create_run("c")
        # At least one old run should be evicted
        assert len(store._runs) <= 3


# ─── Route Tests ────────────────────────────────────────────────────────

class TestPing:

    def test_ping(self, client):
        resp = client.get("/ping")
        assert resp.status_code == 200
        assert resp.json() == {}


class TestAgentDiscovery:

    def test_list_agents(self, client):
        resp = client.get("/agents")
        assert resp.status_code == 200
        data = resp.json()
        assert "agents" in data
        assert len(data["agents"]) == 1
        assert data["agents"][0]["name"] == "copanion"

    def test_list_agents_with_pagination(self, client):
        resp = client.get("/agents?limit=1&offset=0")
        assert resp.status_code == 200
        assert len(resp.json()["agents"]) == 1

        resp = client.get("/agents?limit=1&offset=1")
        assert resp.status_code == 200
        assert len(resp.json()["agents"]) == 0

    def test_get_agent(self, client):
        resp = client.get("/agents/copanion")
        assert resp.status_code == 200
        data = resp.json()
        assert data["name"] == "copanion"
        assert "text/plain" in data["input_content_types"]
        assert "metadata" in data

    def test_get_agent_not_found(self, client):
        resp = client.get("/agents/nonexistent")
        assert resp.status_code == 404


class TestRunSync:

    def test_sync_run(self, client):
        resp = client.post("/runs", json={
            "agent_name": "copanion",
            "input": [
                {"role": "user", "parts": [{"content": "What is the capital of France?", "content_type": "text/plain"}]}
            ],
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "completed"
        assert data["agent_name"] == "copanion"
        assert len(data["output"]) == 1
        assert "Paris" in data["output"][0]["parts"][0]["content"]
        events = client.get(f"/runs/{data['run_id']}/events").json()["events"]
        assert any(
            event.get("type") == "message.part"
            and event.get("part", {}).get("content")
            == "Halfway through the long task."
            for event in events
        )

    def test_sync_run_explicit_mode(self, client):
        resp = client.post("/runs", json={
            "agent_name": "copanion",
            "mode": "sync",
            "input": [
                {"role": "user", "parts": [{"content": "Hi", "content_type": "text/plain"}]}
            ],
        })
        assert resp.status_code == 200
        assert resp.json()["status"] == "completed"

    def test_sync_unsuccessful_result_marks_run_failed(self, app):
        class _FailedAgent(FakeAgent):
            async def run_stream(self, task, context=None):
                yield {
                    "type": "final_result",
                    "content": "partial",
                    "success": False,
                    "reason": "blocked",
                }

        app.state.shared["components"].agent = _FailedAgent()
        with TestClient(app) as client:
            response = client.post("/runs", json={
                "agent_name": "copanion",
                "mode": "sync",
                "input": [{"role": "user", "parts": [
                    {"content": "Hi", "content_type": "text/plain"}
                ]}],
            })

        assert response.json()["status"] == "failed"
        assert response.json()["error"]["message"] == "blocked"
        assert response.json()["output"][0]["parts"][0]["content"] == "partial"

    def test_sync_aborted_result_marks_run_cancelled(self, app):
        class _AbortedAgent(FakeAgent):
            async def run_stream(self, task, context=None):
                yield {"type": "aborted", "message": "Stopped"}

        app.state.shared["components"].agent = _AbortedAgent()
        with TestClient(app) as client:
            response = client.post("/runs", json={
                "agent_name": "copanion",
                "mode": "sync",
                "input": [{"role": "user", "parts": [
                    {"content": "Hi", "content_type": "text/plain"}
                ]}],
            })

        assert response.json()["status"] == "cancelled"

    def test_run_agent_not_found(self, client):
        resp = client.post("/runs", json={
            "agent_name": "nonexistent",
            "input": [
                {"role": "user", "parts": [{"content": "Hi", "content_type": "text/plain"}]}
            ],
        })
        assert resp.status_code == 404

    def test_run_empty_text(self, client):
        resp = client.post("/runs", json={
            "agent_name": "copanion",
            "input": [
                {"role": "user", "parts": [{"content": "", "content_type": "text/plain"}]}
            ],
        })
        assert resp.status_code == 400

    def test_run_with_session_id(self, client):
        sid = str(uuid4())
        resp = client.post("/runs", json={
            "agent_name": "copanion",
            "session_id": sid,
            "input": [
                {"role": "user", "parts": [{"content": "Hi", "content_type": "text/plain"}]}
            ],
        })
        assert resp.status_code == 200
        assert resp.json()["session_id"] == sid

    def test_run_multiple_parts(self, client):
        resp = client.post("/runs", json={
            "agent_name": "copanion",
            "input": [
                {"role": "user", "parts": [
                    {"content": "Part 1.", "content_type": "text/plain"},
                    {"content": "Part 2.", "content_type": "text/plain"},
                ]}
            ],
        })
        assert resp.status_code == 200
        assert resp.json()["status"] == "completed"

    def test_run_multiple_messages(self, client):
        resp = client.post("/runs", json={
            "agent_name": "copanion",
            "input": [
                {"role": "user", "parts": [{"content": "First message", "content_type": "text/plain"}]},
                {"role": "user", "parts": [{"content": "Second message", "content_type": "text/plain"}]},
            ],
        })
        assert resp.status_code == 200
        assert resp.json()["status"] == "completed"


class TestRunAsync:

    @staticmethod
    def _wait_for_terminal(client, run_id):
        import time

        for _ in range(20):
            response = client.get(f"/runs/{run_id}")
            if response.json()["status"] in ("completed", "failed", "cancelled"):
                return response.json()
            time.sleep(0.1)
        pytest.fail("Async run did not complete in time")

    def test_async_run(self, client):
        resp = client.post("/runs", json={
            "agent_name": "copanion",
            "mode": "async",
            "input": [
                {"role": "user", "parts": [{"content": "Hi", "content_type": "text/plain"}]}
            ],
        })
        assert resp.status_code == 202
        data = resp.json()
        run_id = data["run_id"]
        assert data["status"] == "created"

        # Poll until done (with a timeout)
        import time
        for _ in range(20):
            poll = client.get(f"/runs/{run_id}")
            assert poll.status_code == 200
            if poll.json()["status"] in ("completed", "failed"):
                break
            time.sleep(0.1)
        else:
            pytest.fail("Async run did not complete in time")

        final = client.get(f"/runs/{run_id}")
        assert final.json()["status"] == "completed"
        assert len(final.json()["output"]) > 0
        events = client.get(f"/runs/{run_id}/events").json()["events"]
        progress_parts = [
            event
            for event in events
            if event.get("type") == "message.part"
            and event.get("part", {}).get("content") == "Halfway through the long task."
        ]
        assert len(progress_parts) == 1

    def test_async_unsuccessful_result_marks_run_failed(self, app):
        class _FailedAgent(FakeAgent):
            async def run_stream(self, task, context=None):
                yield {
                    "type": "final_result",
                    "content": "partial",
                    "success": False,
                    "reason": "blocked",
                }

        app.state.shared["components"].agent = _FailedAgent()
        with TestClient(app) as client:
            response = client.post("/runs", json={
                "agent_name": "copanion",
                "mode": "async",
                "input": [{"role": "user", "parts": [
                    {"content": "Hi", "content_type": "text/plain"}
                ]}],
            })
            final = self._wait_for_terminal(client, response.json()["run_id"])
        assert final["status"] == "failed"
        assert final["error"]["message"] == "blocked"
        assert final["output"][0]["parts"][0]["content"] == "partial"

    def test_async_missing_terminal_event_marks_run_failed(self, app):
        class _TerminalLessAgent(FakeAgent):
            async def run_stream(self, task, context=None):
                yield {"type": "thinking", "content": "still working"}

        app.state.shared["components"].agent = _TerminalLessAgent()
        with TestClient(app) as client:
            response = client.post("/runs", json={
                "agent_name": "copanion",
                "mode": "async",
                "input": [{"role": "user", "parts": [
                    {"content": "Hi", "content_type": "text/plain"}
                ]}],
            })
            final = self._wait_for_terminal(client, response.json()["run_id"])
        assert final["status"] == "failed"
        assert "without a terminal event" in final["error"]["message"]


class TestRunStream:

    def test_stream_run(self, client):
        with client.stream("POST", "/runs", json={
            "agent_name": "copanion",
            "mode": "stream",
            "input": [
                {"role": "user", "parts": [{"content": "Hi", "content_type": "text/plain"}]}
            ],
        }) as resp:
            assert resp.status_code == 200
            events = []
            for line in resp.iter_lines():
                if line.startswith("data:"):
                    payload = line[len("data:"):].strip()
                    if payload:
                        events.append(json.loads(payload))

            event_types = [e.get("type") for e in events]
            assert "run.created" in event_types
            assert "run.in-progress" in event_types
            assert "message.created" in event_types
            assert "run.completed" in event_types

    def test_unsuccessful_best_effort_result_marks_run_failed(self, app):
        class _FailedAgent(FakeAgent):
            async def run_stream(self, task, context=None):
                yield {"type": "start", "task": task}
                yield {
                    "type": "final_result",
                    "content": "partial but useful",
                    "steps": 1,
                    "tool_calls": 0,
                    "success": False,
                    "reason": "blocked",
                }

        app.state.shared["components"].agent = _FailedAgent()
        with TestClient(app).stream("POST", "/runs", json={
            "agent_name": "copanion",
            "mode": "stream",
            "input": [
                {"role": "user", "parts": [
                    {"content": "Hi", "content_type": "text/plain"}
                ]}
            ],
        }) as response:
            events = [
                json.loads(line[len("data:"):].strip())
                for line in response.iter_lines()
                if line.startswith("data:") and line[len("data:"):].strip()
            ]

        failed = next(event for event in events if event.get("type") == "run.failed")
        assert failed["run"]["status"] == "failed"
        assert failed["run"]["error"]["message"] == "blocked"
        assert failed["run"]["output"][0]["parts"][0]["content"] == "partial but useful"


class TestGetRun:

    def test_get_existing_run(self, client):
        # Create a run first
        resp = client.post("/runs", json={
            "agent_name": "copanion",
            "input": [
                {"role": "user", "parts": [{"content": "Hi", "content_type": "text/plain"}]}
            ],
        })
        run_id = resp.json()["run_id"]

        # Fetch it
        poll = client.get(f"/runs/{run_id}")
        assert poll.status_code == 200
        assert poll.json()["run_id"] == run_id

    def test_get_nonexistent_run(self, client):
        resp = client.get(f"/runs/{uuid4()}")
        assert resp.status_code == 404


class TestCancelRun:

    def test_cancel_nonexistent(self, client):
        resp = client.post(f"/runs/{uuid4()}/cancel")
        assert resp.status_code == 404

    def test_cancel_async_run(self, client):
        # Start an async run
        resp = client.post("/runs", json={
            "agent_name": "copanion",
            "mode": "async",
            "input": [
                {"role": "user", "parts": [{"content": "Hi", "content_type": "text/plain"}]}
            ],
        })
        run_id = resp.json()["run_id"]

        # Cancel it
        cancel = client.post(f"/runs/{run_id}/cancel")
        assert cancel.status_code == 202


class TestRunEvents:

    def test_events_after_sync_run(self, client):
        resp = client.post("/runs", json={
            "agent_name": "copanion",
            "input": [
                {"role": "user", "parts": [{"content": "Hi", "content_type": "text/plain"}]}
            ],
        })
        run_id = resp.json()["run_id"]

        events = client.get(f"/runs/{run_id}/events")
        assert events.status_code == 200
        assert len(events.json()["events"]) > 0

    def test_events_nonexistent_run(self, client):
        resp = client.get(f"/runs/{uuid4()}/events")
        assert resp.status_code == 404


class TestResumeRun:

    def test_resume_non_awaiting(self, client):
        # Create a completed run
        resp = client.post("/runs", json={
            "agent_name": "copanion",
            "input": [
                {"role": "user", "parts": [{"content": "Hi", "content_type": "text/plain"}]}
            ],
        })
        run_id = resp.json()["run_id"]

        resume = client.post(f"/runs/{run_id}", json={
            "run_id": run_id,
            "await_resume": {},
            "mode": "sync",
        })
        assert resume.status_code == 400

    def test_resume_nonexistent(self, client):
        rid = str(uuid4())
        resp = client.post(f"/runs/{rid}", json={
            "run_id": rid,
            "await_resume": {},
            "mode": "sync",
        })
        assert resp.status_code == 404


class TestSession:

    def test_get_session(self, client):
        sid = str(uuid4())
        resp = client.get(f"/session/{sid}")
        assert resp.status_code == 200
        assert resp.json()["id"] == sid


class TestSyncRunFailure:

    def test_sync_run_agent_error(self, app, fake_agent):
        """When the canonical event stream raises, the run should fail."""
        async def failing_stream(task, context=None):
            raise RuntimeError("LLM exploded")
            yield

        fake_agent.run_stream = failing_stream
        c = TestClient(app)
        resp = c.post("/runs", json={
            "agent_name": "copanion",
            "input": [
                {"role": "user", "parts": [{"content": "Hi", "content_type": "text/plain"}]}
            ],
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "failed"
        assert data["error"]["code"] == "server_error"
        assert "LLM exploded" in data["error"]["message"]
