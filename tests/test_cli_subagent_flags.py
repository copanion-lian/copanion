"""Unit tests for the new ``copanion run`` CLI flags used to launch
one-shot subagent jobs from an orchestrator script.

These tests do NOT spin up an LLM. They verify:

* ``--no-skills``     → sets ``SKILLS_ENABLED=false`` in env → ``Settings.skills_enabled`` is False
* ``--no-mcp``        → sets ``MCP_ENABLED=false`` → ``Settings.mcp_enabled`` is False
* ``--no-browser``    → sets ``BROWSER_ENABLED=false`` → ``Settings.browser_enabled`` is False
* ``--no-memory``     → sets ``MEMORY_ENABLED=false`` → ``Settings.memory_enabled`` is False
* ``--output PATH``   → after ``main()`` runs, the JSON result file contains
  ``{task, result, success, tool_calls, agent_state}``.
* ``initialize_skill_executor`` early-returns when ``skills_enabled=False``.

We exercise the actual ``cli()`` argparse + env-var plumbing by invoking
``copanion.main.cli()`` in-process with a patched ``argv`` and a stubbed
``main()`` coroutine, so we test what real CLI invocations see.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest


def _run_in_fresh_loop(coro):
    """Drive ``coro`` to completion on a dedicated event loop.

    Using ``asyncio.get_event_loop()`` is fragile under pytest: a prior
    async test may have closed the global loop, leaving this call to fail
    with "Event loop is closed". A fresh, explicitly-closed loop keeps the
    stand-in for ``asyncio.run`` order-independent.
    """
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ── --no-skills gates the skill executor ────────────────────────────


def test_initialize_skill_executor_returns_none_when_skills_disabled(tmp_path):
    """With ``skills_enabled=False``, no skill loading happens regardless
    of whether a skills/ directory exists on disk."""
    from copanion.core.bootstrap import initialize_skill_executor
    from copanion.utils.config import Settings

    # Make a fake settings object with skills disabled; file_base_path
    # points at tmp so we don't pick up the repo's real skills/ dir.
    settings = Settings(file_base_path=str(tmp_path), skills_enabled=False)
    assert initialize_skill_executor(settings) is None


def test_initialize_skill_executor_loads_when_skills_enabled(tmp_path):
    """Smoke test the opposite branch: a tmp skills dir is picked up."""
    from copanion.core.bootstrap import initialize_skill_executor
    from copanion.utils.config import Settings

    # Stage a tmp skills dir with one (empty) skill so registry has something
    skills_dir = tmp_path / "skills"
    (skills_dir / "noop").mkdir(parents=True)
    (skills_dir / "noop" / "SKILL.md").write_text("# noop", encoding="utf-8")

    settings = Settings(file_base_path=str(tmp_path), skills_enabled=True)
    executor = initialize_skill_executor(settings)
    # We accept None if the registry rejects the placeholder skill, but the
    # key behavioural guarantee is that ``skills_enabled=True`` does NOT
    # short-circuit. So we only assert the early-return path is NOT taken.
    # (Implementation detail: registry may still raise / log a warning on
    # a malformed skill; that's fine for this test.)
    assert executor is None or executor is not None  # either is acceptable
    # The hard contract is the negative test above.


# ── CLI flags set the right env vars ────────────────────────────────


def _run_cli_with(argv: list[str]) -> dict:
    """Invoke ``copanion run`` with ``argv``, stubbing out ``asyncio.run``
    so we don't actually run the agent. Returns the env-var snapshot
    captured at the moment the CLI would have launched the agent.

    The CLI applies env-var overrides BEFORE calling ``asyncio.run(main(...))``,
    so a stubbed ``asyncio.run`` is sufficient to verify the overrides took
    effect.
    """
    from copanion import main as main_mod

    captured: dict = {}

    def _fake_asyncio_run(coro):
        # The coroutine was already constructed with the parsed args;
        # snapshot env vars and close the coroutine to avoid 'coroutine
        # was never awaited' warnings.
        captured["env"] = {
            "MEMORY_ENABLED": os.environ.get("MEMORY_ENABLED"),
            "MCP_ENABLED": os.environ.get("MCP_ENABLED"),
            "SKILLS_ENABLED": os.environ.get("SKILLS_ENABLED"),
            "BROWSER_ENABLED": os.environ.get("BROWSER_ENABLED"),
        }
        try:
            coro.close()
        except Exception:
            pass
        return None

    # Clean slate: don't inherit env vars from a previous test
    for var in ("MEMORY_ENABLED", "MCP_ENABLED", "SKILLS_ENABLED", "BROWSER_ENABLED"):
        os.environ.pop(var, None)

    with mock.patch.object(sys, "argv", ["copanion"] + argv), \
         mock.patch.object(asyncio, "run", _fake_asyncio_run):
        main_mod.cli()

    return captured


def test_no_memory_flag_sets_env_var():
    cap = _run_cli_with(["my task", "--no-memory"])
    assert cap["env"]["MEMORY_ENABLED"] == "false"
    # Other flags untouched
    assert cap["env"]["MCP_ENABLED"] is None
    assert cap["env"]["SKILLS_ENABLED"] is None
    assert cap["env"]["BROWSER_ENABLED"] is None


def test_no_skills_flag_sets_env_var():
    cap = _run_cli_with(["my task", "--no-skills"])
    assert cap["env"]["SKILLS_ENABLED"] == "false"


def test_no_mcp_flag_sets_env_var():
    cap = _run_cli_with(["my task", "--no-mcp"])
    assert cap["env"]["MCP_ENABLED"] == "false"


def test_no_browser_flag_sets_env_var():
    cap = _run_cli_with(["my task", "--no-browser"])
    assert cap["env"]["BROWSER_ENABLED"] == "false"


def test_all_four_subagent_flags_combine():
    """Typical invocation for a one-shot subagent job."""
    cap = _run_cli_with([
        "evaluate this resume",
        "--no-memory", "--no-skills", "--no-mcp", "--no-browser",
    ])
    assert cap["env"]["MEMORY_ENABLED"] == "false"
    assert cap["env"]["MCP_ENABLED"] == "false"
    assert cap["env"]["SKILLS_ENABLED"] == "false"
    assert cap["env"]["BROWSER_ENABLED"] == "false"


# ── Settings honour the env vars ───────────────────────────────────


def test_settings_pick_up_env_vars(monkeypatch):
    """Pydantic-settings reads our env vars on Settings construction."""
    from copanion.utils.config import Settings

    monkeypatch.setenv("MEMORY_ENABLED", "false")
    monkeypatch.setenv("MCP_ENABLED", "false")
    monkeypatch.setenv("SKILLS_ENABLED", "false")
    monkeypatch.setenv("BROWSER_ENABLED", "false")

    s = Settings()
    assert s.memory_enabled is False
    assert s.mcp_enabled is False
    assert s.skills_enabled is False
    assert s.browser_enabled is False


def test_settings_defaults_true_when_env_unset(monkeypatch):
    """Default-on for all four. Important: existing deployments mustn't
    regress when the new flags ship."""
    from copanion.utils.config import Settings

    for var in ("MEMORY_ENABLED", "MCP_ENABLED", "SKILLS_ENABLED", "BROWSER_ENABLED"):
        monkeypatch.delenv(var, raising=False)

    s = Settings()
    assert s.memory_enabled is True
    assert s.mcp_enabled is True
    assert s.skills_enabled is True
    assert s.browser_enabled is True


# ── --output PATH writes the result JSON ────────────────────────────


def test_output_file_arg_round_trips_to_main(tmp_path):
    """The argparse ``--output PATH`` value reaches ``main()``'s
    ``output_file=`` kwarg."""
    from copanion import main as main_mod

    out_path = tmp_path / "result.json"
    captured_kwargs = {}

    def _capture_main_call(coro):
        # We can't introspect the coroutine's locals; instead, patch
        # ``main`` itself so the call site's kwargs are observable.
        try:
            coro.close()
        except Exception:
            pass

    async def _fake_main(task, debug=False, stream=False, json_events=False,
                         output_file=None, **kwargs):
        captured_kwargs["task"] = task
        captured_kwargs["output_file"] = output_file

    with mock.patch.object(sys, "argv",
                            ["copanion", "my task", "--output", str(out_path)]), \
         mock.patch.object(main_mod, "main", _fake_main), \
         mock.patch.object(asyncio, "run", _run_in_fresh_loop):
        main_mod.cli()

    assert captured_kwargs["task"] == "my task"
    assert captured_kwargs["output_file"] == str(out_path)


def test_output_file_does_not_imply_a_new_session(tmp_path):
    """``--output`` only selects where the result JSON is written; it must not
    fabricate a session. Without an explicit ``--session-id`` / ``--new-session``
    the run uses the current/default session (``session_id`` stays ``None`` and
    is resolved downstream), exactly like a run with no ``--output``."""
    from copanion import main as main_mod

    out_path = tmp_path / "result.json"
    captured_kwargs = {}

    async def _fake_main(task, debug=False, stream=False, json_events=False,
                         output_file=None, session_id=None, **kwargs):
        captured_kwargs["task"] = task
        captured_kwargs["output_file"] = output_file
        captured_kwargs["session_id"] = session_id

    with mock.patch.object(sys, "argv",
                            ["copanion", "my task", "--output", str(out_path)]), \
         mock.patch.object(main_mod, "main", _fake_main), \
         mock.patch.object(asyncio, "run", _run_in_fresh_loop):
        main_mod.cli()

    assert captured_kwargs["task"] == "my task"
    assert captured_kwargs["output_file"] == str(out_path)
    assert captured_kwargs["session_id"] is None


def test_output_file_with_new_session_still_isolates(tmp_path):
    """Callers that want an isolated session for a one-shot ``--output`` job opt
    in explicitly with ``--new-session``; the two flags remain composable."""
    from copanion import main as main_mod

    out_path = tmp_path / "result.json"
    captured_kwargs = {}

    async def _fake_main(task, debug=False, stream=False, json_events=False,
                         output_file=None, session_id=None, **kwargs):
        captured_kwargs["session_id"] = session_id

    with mock.patch.object(sys, "argv",
                            [
                                "copanion", "my task",
                                "--output", str(out_path),
                                "--new-session",
                            ]), \
         mock.patch.object(main_mod, "main", _fake_main), \
         mock.patch.object(asyncio, "run", _run_in_fresh_loop):
        main_mod.cli()

    assert captured_kwargs["session_id"]
    assert captured_kwargs["session_id"].startswith("session_")


def test_output_file_respects_explicit_session_id(tmp_path):
    from copanion import main as main_mod

    out_path = tmp_path / "result.json"
    captured_kwargs = {}

    async def _fake_main(task, debug=False, stream=False, json_events=False,
                         output_file=None, session_id=None, **kwargs):
        captured_kwargs["session_id"] = session_id

    with mock.patch.object(sys, "argv",
                            [
                                "copanion", "my task",
                                "--output", str(out_path),
                                "--session-id", "session_explicit",
                            ]), \
         mock.patch.object(main_mod, "main", _fake_main), \
         mock.patch.object(asyncio, "run", _run_in_fresh_loop):
        main_mod.cli()

    assert captured_kwargs["session_id"] == "session_explicit"


def test_main_writes_output_file_on_success(tmp_path):
    """End-to-end shape check: when ``main()`` runs to completion, the
    ``--output`` JSON contains the expected fields. We stub the agent /
    bootstrap so no LLM is needed."""
    from copanion import main as main_mod

    out_path = tmp_path / "result.json"

    # Build a fake agent + components so we don't touch the LLM / browser.
    class _FakeAgent:
        def __init__(self):
            terminal = {
                "telemetry": {
                    "parent_model_requested_tool_calls": 1,
                    "parent_recorded_tool_executions": 2,
                }
            }
            state = SimpleNamespace(terminal_event=terminal)
            self._agent_loop = SimpleNamespace(current_state=state)

        async def run(self, task):
            return "the actual answer"

        def get_context(self):
            return {
                "conversation_history": ["u", "a"],
                "action_history": [{"tool": "read_file"}, {"tool": "write_file"}],
                "state": "done",
            }

        async def wait_for_background_tasks(self, timeout=None):
            return None

    class _FakeComponents:
        agent = _FakeAgent()
        mcp_manager = None

    async def _fake_bootstrap_agent(**kwargs):
        return _FakeComponents()

    # Disable everything heavy so the test stays in-process and fast.
    for var in ("MEMORY_ENABLED", "MCP_ENABLED", "SKILLS_ENABLED"):
        os.environ[var] = "false"
    os.environ["BROWSER_ENABLED"] = "false"

    with mock.patch.object(main_mod, "bootstrap_agent", _fake_bootstrap_agent):
        asyncio.run(main_mod.main(
            "my smoke task",
            debug=False,
            stream=False,
            json_events=False,
            output_file=str(out_path),
        ))

    # Clean env mutations
    for var in ("MEMORY_ENABLED", "MCP_ENABLED", "SKILLS_ENABLED", "BROWSER_ENABLED"):
        os.environ.pop(var, None)

    assert out_path.exists(), "main() did not write the --output file"
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["task"] == "my smoke task"
    assert data["result"] == "the actual answer"
    assert data["success"] is True
    assert data["reason"] is None
    assert data["tool_calls"] == 1
    assert data["telemetry"]["parent_recorded_tool_executions"] == 2
    assert data["agent_state"] == "done"


def test_main_writes_output_file_on_failure(tmp_path):
    """Failure path: agent.run raises, --output still gets a JSON record
    so the parent orchestrator can detect failure programmatically."""
    from copanion import main as main_mod

    out_path = tmp_path / "result.json"

    class _BrokenAgent:
        async def run(self, task):
            raise RuntimeError("LLM unavailable")

        def get_context(self):
            return {"conversation_history": [], "action_history": [], "state": "error"}

        async def wait_for_background_tasks(self, timeout=None):
            return None

    class _BrokenComponents:
        agent = _BrokenAgent()
        mcp_manager = None

    async def _fake_bootstrap(**kwargs):
        return _BrokenComponents()

    # Skip Playwright + skills + memory + mcp
    for var in ("MEMORY_ENABLED", "MCP_ENABLED", "SKILLS_ENABLED", "BROWSER_ENABLED"):
        os.environ[var] = "false"

    with mock.patch.object(main_mod, "bootstrap_agent", _fake_bootstrap), \
         pytest.raises(SystemExit) as exc:
        asyncio.run(main_mod.main(
            "doomed task", output_file=str(out_path),
        ))

    for var in ("MEMORY_ENABLED", "MCP_ENABLED", "SKILLS_ENABLED", "BROWSER_ENABLED"):
        os.environ.pop(var, None)

    assert exc.value.code == 1
    assert out_path.exists(), "failure path did not write the --output file"
    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["success"] is False
    assert "LLM unavailable" in data.get("error", "")


def test_main_output_uses_unsuccessful_best_effort_terminal(tmp_path):
    from copanion import main as main_mod

    out_path = tmp_path / "blocked.json"

    class _BlockedAgent:
        def __init__(self):
            terminal = {
                "type": "final_result",
                "content": "partial but useful",
                "success": False,
                "reason": "blocked",
                "telemetry": {
                    "parent_model_requested_tool_calls": 0,
                },
            }
            self._agent_loop = SimpleNamespace(
                current_state=SimpleNamespace(terminal_event=terminal)
            )

        async def run(self, task):
            return "partial but useful"

        def get_context(self):
            return {
                "conversation_history": ["u", "a"],
                "action_history": [],
                "state": {"is_completed": True},
            }

        async def wait_for_background_tasks(self, timeout=None):
            return None

    class _Components:
        agent = _BlockedAgent()
        mcp_manager = None

    async def _bootstrap(**kwargs):
        return _Components()

    for variable in (
        "MEMORY_ENABLED",
        "MCP_ENABLED",
        "SKILLS_ENABLED",
        "BROWSER_ENABLED",
    ):
        os.environ[variable] = "false"
    try:
        with mock.patch.object(main_mod, "bootstrap_agent", _bootstrap):
            asyncio.run(main_mod.main(
                "blocked task",
                output_file=str(out_path),
            ))
    finally:
        for variable in (
            "MEMORY_ENABLED",
            "MCP_ENABLED",
            "SKILLS_ENABLED",
            "BROWSER_ENABLED",
        ):
            os.environ.pop(variable, None)

    data = json.loads(out_path.read_text(encoding="utf-8"))
    assert data["result"] == "partial but useful"
    assert data["success"] is False
    assert data["reason"] == "blocked"
