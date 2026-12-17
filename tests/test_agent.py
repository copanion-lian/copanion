#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
Test: Agent Core — End-to-End Tests with Real LLM

Tests the Agent class by bootstrapping a real agent and verifying
core mechanics: tool registration, simple runs, tool calls,
tool errors, and max-step behaviour.

Each test uses a temporary ``file_base_path`` for isolation.

Prerequisites:
    Set OPENAI_API_KEY (or configure Azure) in your .env file.

Usage:
    pytest tests/test_agent.py -v
    python tests/test_agent.py
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time

import pytest
import pytest_asyncio

# All async tests and fixtures in this module share one event loop
pytestmark = pytest.mark.asyncio(loop_scope="module")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


# ─── Fixtures ───────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def tmp_base_dir():
    tmpdir = tempfile.mkdtemp(prefix="copanion_core_test_")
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

    from copanion.core.bootstrap import bootstrap_agent
    comps = await bootstrap_agent(
        settings=settings,
        debug=False,
        include_search_tools=False,
        validate_llm=False,
    )
    assert comps.agent is not None, "Agent failed to bootstrap — check LLM config."
    return comps


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def agent(components):
    return components.agent


# ─── 1. Tool Registration ──────────────────────────────────────────────

async def test_agent_creation(agent):
    """Agent bootstraps with tools registered."""
    assert agent is not None
    assert len(agent.tools) > 0


async def test_register_and_unregister_tool(agent):
    """Agent can dynamically add and remove a tool."""
    from copanion.tools.base import BaseTool

    class DummyTool(BaseTool):
        @property
        def name(self): return "dummy_test_tool"
        @property
        def description(self): return "A dummy tool"
        @property
        def input_schema(self): return {"type": "object", "properties": {}}
        async def execute(self, **kwargs): return "ok"

    tool = DummyTool()
    agent.register_tool(tool)
    assert "dummy_test_tool" in agent.tools

    agent.unregister_tool("dummy_test_tool")
    assert "dummy_test_tool" not in agent.tools


# ─── 2. Simple Run ─────────────────────────────────────────────────────

async def test_agent_run_simple(agent):
    """Agent answers a simple question without tools."""
    result = await agent.run("What is 2 + 2? Reply with just the number.")
    assert "4" in result


# ─── 3. Run with Tool Call ──────────────────────────────────────────────

async def test_agent_run_with_tool_call(agent, tmp_base_dir):
    """Agent uses the write_file tool to complete a task."""
    fname = "agent_tool_test.txt"
    task = f"Write the text 'tool call works' to a file named '{fname}'."
    result = await agent.run(task)

    # Verify the tool was actually invoked
    used_write = any(
        a.tool_name == "write_file" for a in agent.context.action_history
    )
    assert used_write, f"Agent didn't call write_file. Result: {result[:300]}"

    # Verify file on disk in the task workspace advertised to tools.
    workspace = agent.context.get_environment_state("active_workspace")
    assert workspace, "Agent did not resolve an active workspace"
    fpath = os.path.join(workspace, fname)
    assert os.path.isfile(fpath), f"File not created at {fpath}"
    with open(fpath) as f:
        assert "tool call works" in f.read()


# ─── 4. Run with Tool Error ────────────────────────────────────────────

async def test_agent_handles_tool_error(agent):
    """Agent gracefully handles a tool that raises an error."""
    result = await agent.run(
        "Read the file '/nonexistent_path_that_does_not_exist_12345.txt'."
    )
    # Agent should finish without crashing and mention the error
    assert result is not None
    lower = result.lower()
    assert any(w in lower for w in ("not found", "error", "does not exist", "no such", "couldn't", "cannot", "unable")), (
        f"Expected error mention in result: {result[:300]}"
    )


# ─── 5. Max Steps ──────────────────────────────────────────────────────

async def test_agent_max_steps(components):
    """Agent respects max_steps and still returns a result."""
    from copanion.core.agent import Agent

    # Create a separate agent with very low max_steps
    ag = Agent(
        llm_client=components.llm_client,
        tools=list(components.agent.tools.values()),
        max_steps=2,
    )
    result = await ag.run(
        "Search the web for the top 10 most populated countries, "
        "then find their GDP, then compare them. This is a huge task."
    )
    # Should return something (not crash) even with only 2 steps
    assert result is not None
    assert len(result) > 0


# ─── 6. Abort ───────────────────────────────────────────────────────────

async def test_agent_abort_and_recover(agent):
    """Agent can be aborted, then works normally on the next run."""
    import asyncio

    async def abort_soon():
        await asyncio.sleep(0.5)
        agent.abort()

    task = asyncio.create_task(abort_soon())
    await agent.run("Count from 1 to 1000, saying each number out loud.")
    await task

    # Recover
    agent.reset_abort()
    result = await agent.run("What is 3 + 5? Reply with just the number.")
    assert "8" in result


# ─── 7. Final response artifact rendering ─────────────────────────────

async def test_final_response_includes_screenshot_artifact():
    """Final response should include generated screenshot markdown when available."""
    from unittest.mock import patch
    from copanion.core.agent import Agent
    from copanion.core.context import ToolCall

    ag = Agent(llm_client=object(), tools=[])
    ag.context._task_action_start_index = 0
    ag.context.action_history = [
        ToolCall(
            tool_name="screenshot",
            tool_input={"filename": "google_news_business.png"},
            tool_output=(
                "Screenshot captured successfully. The image is displayed below:\n\n"
                "![Screenshot](/agent-files/google_news_business.png)"
            ),
        )
    ]

    # The host's .env may set AGENT_AUTO_APPEND_ARTIFACTS=false (typical
    # for programmatic deployments). The behavior under test is the
    # ``True`` branch, so force it on for hermeticity.
    with patch("copanion.core.agent.get_settings") as mock_settings:
        mock_settings.return_value.agent_auto_append_artifacts = True
        final = ag._attach_renderable_artifacts_to_response("Task finished.")

    assert "Here are the generated deliverables:" in final
    assert "![Generated output](/agent-files/google_news_business.png)" in final


async def test_list_workspaces_tool_finds_workspaces(tmp_path):
    """list_workspaces tool should find existing research workspaces."""
    from copanion.tools.workspace_tool import ListWorkspacesTool

    log_dir = tmp_path / "run"
    ws_a = log_dir / "research" / "topic-a" / "workspace"
    ws_b = log_dir / "research" / "topic-b" / "workspace"
    ws_a.mkdir(parents=True)
    ws_b.mkdir(parents=True)
    (ws_a / "goal.md").write_text("# Goal\nResearch on topic A", encoding="utf-8")
    (ws_b / "goal.md").write_text("# Goal\nResearch on topic B", encoding="utf-8")

    tool = ListWorkspacesTool(log_dir=str(log_dir))
    result = await tool.execute()

    assert "topic-a" in result
    assert "topic-b" in result
    assert "most recent" in result
    assert "Research on topic" in result


async def test_list_workspaces_tool_caps_results(tmp_path):
    """list_workspaces tool should cap at max_results."""
    from copanion.tools.workspace_tool import ListWorkspacesTool
    import time

    log_dir = tmp_path / "run"
    for i in range(8):
        ws = log_dir / "research" / f"topic-{i}" / "workspace"
        ws.mkdir(parents=True)
        (ws / "goal.md").write_text(f"# Goal\nTopic {i}", encoding="utf-8")
        import os
        os.utime(ws / "goal.md", (time.time() + i, time.time() + i))

    tool = ListWorkspacesTool(log_dir=str(log_dir))
    result = await tool.execute(max_results=3)

    assert "8 workspace(s)" in result
    assert "5 older" in result


async def test_list_workspaces_tool_filter(tmp_path):
    """list_workspaces tool should filter by keyword."""
    from copanion.tools.workspace_tool import ListWorkspacesTool

    log_dir = tmp_path / "run"
    ws_a = log_dir / "research" / "llm-reasoning" / "workspace"
    ws_b = log_dir / "research" / "climate-change" / "workspace"
    ws_a.mkdir(parents=True)
    ws_b.mkdir(parents=True)

    tool = ListWorkspacesTool(log_dir=str(log_dir))
    result = await tool.execute(filter="llm")

    assert "llm-reasoning" in result
    assert "climate-change" not in result


async def test_list_workspaces_tool_empty(tmp_path):
    """list_workspaces tool should return message when no workspaces exist."""
    from copanion.tools.workspace_tool import ListWorkspacesTool

    log_dir = tmp_path / "run"
    log_dir.mkdir(parents=True)

    tool = ListWorkspacesTool(log_dir=str(log_dir))
    result = await tool.execute()

    assert "No workspaces found" in result


async def test_list_workspaces_tool_registered(tmp_path):
    """list_workspaces tool should be auto-registered when log_dir is set."""
    from copanion.core.agent import Agent

    log_dir = tmp_path / "run"
    log_dir.mkdir(parents=True)

    ag = Agent(llm_client=object(), tools=[], log_dir=str(log_dir))
    assert "list_workspaces" in ag.tools


async def test_finalize_task_defers_heavy_post_final_work(tmp_path, monkeypatch):
    """Finalization should update state immediately and drain heavy work later."""
    from copanion.core.agent import Agent
    from copanion.core.context import MessageRole, ToolCall
    import copanion.core.jobs as jobs

    class SlowMemoryManager:
        def __init__(self):
            self.called = False
            self.kwargs = None

        async def store_episode(self, **kwargs):
            await asyncio.sleep(0.2)
            self.called = True
            self.kwargs = kwargs

    async def slow_experience_update(self):
        await asyncio.sleep(0.2)

    reaped_sessions = []

    def noop_reap(file_base, session_id, **kwargs):
        reaped_sessions.append((file_base, session_id, kwargs))
        return None

    monkeypatch.setattr(Agent, "_maybe_trigger_experience_batch", slow_experience_update)
    monkeypatch.setattr(jobs, "reap_session_bg_jobs", noop_reap)

    memory = SlowMemoryManager()
    ag = Agent(
        llm_client=object(),
        tools=[],
        memory_manager=memory,
        log_dir=str(tmp_path),
    )
    original_session_id = ag._session_id
    ag.context.mark_task_start()
    ag.context.add_message(MessageRole.USER, "please do the task")
    ag.context.add_tool_call(
        ToolCall(
            tool_name="example_tool",
            tool_input={"query": "value"},
            tool_output="ok",
        )
    )
    ag.context.add_message(MessageRole.ASSISTANT, "done")

    start = time.perf_counter()
    await ag._finalize_task(
        task="please do the task",
        outcome="done",
        step=1,
        tool_call_count=1,
        start_time=time.time(),
        success=True,
    )
    finalize_elapsed = time.perf_counter() - start

    assert finalize_elapsed < 0.5
    assert ag.context.state.is_completed is True
    assert ag.context.state.is_running is False
    assert ag._last_log_path is not None
    assert os.path.exists(ag._last_log_path)
    assert memory.called is False
    assert reaped_sessions
    assert reaped_sessions[0][1] == original_session_id
    assert reaped_sessions[0][2]["grace_seconds"] == 0.0
    ag._session_id = "different_session_before_background_reap"

    with open(ag._last_log_path, encoding="utf-8") as f:
        log_entry = json.load(f)
    assert log_entry["task"] == "please do the task"
    assert log_entry["outcome"] == "done"
    assert log_entry["total_messages"] == 2
    assert [m["role"] for m in log_entry["messages"]] == ["user", "assistant"]
    assert log_entry["action_history"][0]["tool_name"] == "example_tool"

    await ag.wait_for_background_tasks(timeout=2)

    assert memory.called is True
    assert memory.kwargs["actions"] == ["example_tool"]


async def test_finalize_task_clears_last_log_path_when_log_write_fails(tmp_path, monkeypatch):
    """A failed foreground log write should not expose a stale readable path."""
    from copanion.core.agent import Agent
    from copanion.core.context import MessageRole
    import copanion.core.jobs as jobs

    async def noop_experience_update(self):
        return None

    monkeypatch.setattr(Agent, "_maybe_trigger_experience_batch", noop_experience_update)
    monkeypatch.setattr(jobs, "reap_session_bg_jobs", lambda *args, **kwargs: None)

    ag = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path))
    ag._last_log_path = "/tmp/stale-task-log.json"
    ag.context.mark_task_start()
    ag.context.add_message(MessageRole.USER, "task")
    ag.context.add_message(MessageRole.ASSISTANT, "done")
    monkeypatch.setattr(
        ag.context,
        "write_task_log_entry",
        lambda log_file, log_entry: None,
    )

    await ag._finalize_task(
        task="task",
        outcome="done",
        step=1,
        tool_call_count=0,
        start_time=time.time(),
        success=True,
    )
    await ag.wait_for_background_tasks(timeout=2)

    assert ag._last_log_path is None


async def test_post_finalize_maintenance_is_not_charged_to_finished_task(
    tmp_path, monkeypatch
):
    from copanion.core.agent import Agent
    from copanion.core.model_usage import (
        bind_model_usage_accountant,
        dispatch_model_usage,
    )

    charged = []
    ag = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path))

    async def maintenance(**kwargs):
        assert not dispatch_model_usage({"usage": {"input_tokens": 10}})

    monkeypatch.setattr(ag, "_run_post_finalize_task", maintenance)
    with bind_model_usage_accountant(charged.append):
        await ag._post_finalize_task(
            task="task",
            outcome="done",
            tool_call_count=0,
            duration_seconds=1.0,
            success=True,
            actions=[],
            runtime_inputs=[],
            response_count=0,
        )

    assert charged == []


# ─── Auto-activation from explicit tags ────────────────────────────────

class _FakeSkillMeta:
    def __init__(self, name):
        self.name = name

class _FakeSkill:
    def __init__(self, name):
        self.name = name
        self.metadata = _FakeSkillMeta(name)

class _FakeRegistry:
    def __init__(self, names):
        self._names = set(names)
    def list_skills(self):
        return list(self._names)

class _FakeSkillExecutor:
    def __init__(self, names):
        self.registry = _FakeRegistry(names)
        self._active = None
        self._activated = []
    def get_active_skill(self):
        return self._active
    def activate_skill(self, name):
        self._activated.append(name)
        self._active = _FakeSkill(name)


@pytest.mark.parametrize("task,expected_skill", [
    ("[deep research] What is quantum computing?", "deep-research"),
    ("[deep_research] Compare X vs Y", "deep-research"),
    ("[Deep Research] topic", "deep-research"),
    ("/deep_research analyze impact of remote work", "deep-research"),
    ("[auto research] Write a survey on X", "auto-research"),
    ("[auto_research] Write a paper", "auto-research"),
    ("/auto_research some topic", "auto-research"),
    ("[auto-research] topic", "auto-research"),
])
def test_auto_activate_from_explicit_tag(tmp_path, task, expected_skill):
    """Explicit [skill] or /skill tags should deterministically activate."""
    from copanion.core.agent import Agent
    ag = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path))
    ag.skill_executor = _FakeSkillExecutor(["deep-research", "auto-research"])

    ag._maybe_auto_activate_skill(task)

    assert ag.skill_executor._activated == [expected_skill]


@pytest.mark.parametrize("task", [
    "What is the weather today?",
    "Use deep research to investigate X",
    "deep research mode: find papers",
    "Compare quantum computing approaches",
    "",
])
def test_auto_activate_ignores_non_tag_tasks(tmp_path, task):
    """Natural language mentions should NOT trigger auto-activation."""
    from copanion.core.agent import Agent
    ag = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path))
    ag.skill_executor = _FakeSkillExecutor(["deep-research", "auto-research"])

    ag._maybe_auto_activate_skill(task)

    assert ag.skill_executor._activated == []


def test_auto_activate_skips_unregistered_skill(tmp_path):
    """Tags for non-existent skills should be ignored."""
    from copanion.core.agent import Agent
    ag = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path))
    ag.skill_executor = _FakeSkillExecutor(["deep-research"])

    ag._maybe_auto_activate_skill("[nonexistent-skill] do something")

    assert ag.skill_executor._activated == []


def test_auto_activate_skips_already_active(tmp_path):
    """Should not re-activate if requested skill is already active."""
    from copanion.core.agent import Agent
    ag = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path))
    ag.skill_executor = _FakeSkillExecutor(["deep-research"])
    ag.skill_executor._active = _FakeSkill("deep-research")

    ag._maybe_auto_activate_skill("[deep research] topic")

    assert ag.skill_executor._activated == []


def test_auto_activate_no_skill_executor(tmp_path):
    """Should not crash when skill_executor is None."""
    from copanion.core.agent import Agent
    ag = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path))
    ag.skill_executor = None

    ag._maybe_auto_activate_skill("[deep research] topic")  # should not raise


# ─── Standalone runner ─────────────────────────────────────────────────

if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
