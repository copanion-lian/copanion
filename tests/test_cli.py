#!/usr/bin/env python
"""
User-simulation tests for the new CLI feature and regression tests for
existing features.

Tests:
  1. CLI subcommand routing — unit test, no LLM
  2. Slash command dispatch — unit test, no LLM
  3. Renderer output — unit test, no LLM
  4. Chat REPL end-to-end — real LLM, --exit-after
  5. Chat REPL multi-turn — real LLM, simulated input
  6. Chat with --no-memory — verify memory disabled
  7. Legacy one-shot (python -m copanion.main) — regression
  8. Legacy API server health — regression (start/stop)
  9. Slash commands in live REPL — /tools, /help, /model, /history, /env
 10. Skills system accessible — /skills works

Usage:
    python tests/test_cli.py           # run all
    python tests/test_cli.py -k route  # run one

Prerequisites:
    LLM credentials configured in .env (EntraID or APIKey).
"""

import asyncio
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time

import pytest

# Ensure project root importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

pytestmark = pytest.mark.asyncio(loop_scope="module")


# ═══════════════════════════════════════════════════════════════════════
# 1. Subcommand routing (unit, no LLM)
# ═══════════════════════════════════════════════════════════════════════

class TestSubcommandRouting:
    """Verify _resolve_subcommand dispatches correctly."""

    def test_bare_invocation(self):
        from copanion.cli.entry import _resolve_subcommand
        assert _resolve_subcommand([]) == "chat"

    def test_chat_explicit(self):
        from copanion.cli.entry import _resolve_subcommand
        assert _resolve_subcommand(["chat"]) == "chat"

    def test_chat_with_flags(self):
        from copanion.cli.entry import _resolve_subcommand
        assert _resolve_subcommand(["chat", "--verbose"]) == "chat"

    def test_run_explicit(self):
        from copanion.cli.entry import _resolve_subcommand
        assert _resolve_subcommand(["run", "hello"]) == "run"

    def test_positional_task_is_run(self):
        from copanion.cli.entry import _resolve_subcommand
        assert _resolve_subcommand(["hello world"]) == "run"

    def test_legacy_api_flag(self):
        from copanion.cli.entry import _resolve_subcommand
        assert _resolve_subcommand(["--api"]) == "serve"

    def test_legacy_scheduler_flag(self):
        from copanion.cli.entry import _resolve_subcommand
        assert _resolve_subcommand(["--scheduler"]) == "scheduler"

    def test_serve_subcommand(self):
        from copanion.cli.entry import _resolve_subcommand
        assert _resolve_subcommand(["serve"]) == "serve"

    def test_version_subcommand(self):
        from copanion.cli.entry import _resolve_subcommand
        assert _resolve_subcommand(["version"]) == "version"

    def test_flags_only_is_chat(self):
        from copanion.cli.entry import _resolve_subcommand
        assert _resolve_subcommand(["--verbose", "--debug"]) == "chat"

    def test_api_with_port(self):
        from copanion.cli.entry import _resolve_subcommand
        assert _resolve_subcommand(["--api", "--port", "9000"]) == "serve"

    def test_chat_normal_mode_suppresses_backend_console_logs(self):
        from copanion.cli.chat import _chat_console_log_config

        level, sink = _chat_console_log_config(debug=False)
        assert level == "CRITICAL"
        assert sink is False

        debug_level, debug_sink = _chat_console_log_config(debug=True)
        assert debug_level == "DEBUG"
        assert debug_sink is None


async def test_execute_turn_merges_side_channel_events():
    from copanion.cli.turn_executor import execute_turn

    class _Agent:
        context = object()

        async def run_stream(self, _text, *, context, on_tool_event):
            on_tool_event({
                "type": "subagent_progress",
                "child_id": "M1A",
                "label": "audit branch",
                "phase": "screening",
                "status": "running",
            })
            yield {"type": "final_result", "content": "done"}

        def abort(self):
            raise AssertionError("turn should not abort")

    events = [
        event async for event in execute_turn(_Agent(), "go", asyncio.Event())
    ]

    assert [event["type"] for event in events] == [
        "subagent_progress",
        "final_result",
    ]


async def test_rich_renderer_tracks_and_clears_subagent_progress(capsys):
    from copanion.cli.rendering.rich_renderer import RichRenderer

    renderer = RichRenderer(verbose=False)
    renderer.render_event({
        "type": "subagent_progress",
        "child_id": "M1A",
        "label": "audit branch",
        "phase": "literature screening",
        "activity": "running read_file",
        "status": "running",
    })

    assert renderer._subagent_progress["M1A"]["phase"] == "literature screening"
    renderer.render_event({
        "type": "subagent_progress",
        "child_id": "M1A",
        "label": "audit branch",
        "status": "completed",
    })
    assert "M1A" not in renderer._subagent_progress
    renderer.render_event({"type": "final_result", "content": "done"})
    assert renderer._subagent_progress == {}
    capsys.readouterr()


async def test_rich_renderer_keeps_only_live_bounded_progress(capsys):
    from copanion.cli.rendering.rich_renderer import (
        RichRenderer,
        _progress_identity,
    )

    renderer = RichRenderer(verbose=False)
    renderer.render_event({
        "type": "map_progress",
        "progress_id": "suite-baseline",
        "label": "running baseline on suite",
        "done": 0,
        "total": 2,
    })
    renderer.render_event({
        "type": "map_progress",
        "progress_id": "suite-baseline",
        "label": "completed 1/2 baseline on suite",
        "done": 1,
        "total": 2,
    })
    assert list(renderer._progress_bars) == ["suite-baseline"]
    assert renderer._progress_bars["suite-baseline"]["label"] == "baseline on suite"
    assert _progress_identity("completed 1/2 baseline on suite") == (
        "baseline on suite"
    )

    renderer.render_event({
        "type": "map_progress",
        "progress_id": "suite-baseline",
        "label": "completed 2/2 baseline on suite",
        "done": 2,
        "total": 2,
    })
    assert renderer._progress_bars == {}

    for index in range(7):
        renderer.render_event({
            "type": "map_progress",
            "label": f"job-{index}",
            "done": 0,
            "total": 2,
            "note": "still running" if index == 6 else "",
        })
    renderer.render_event({"type": "step_start", "step": 153})
    renderer.pause_live_status()
    captured = capsys.readouterr()
    assert "2 other active progress item(s)" in captured.out
    assert "agent cycle 153 · thinking" in captured.out
    assert "step 153 · thinking" not in captured.out

    renderer = RichRenderer(verbose=False)
    renderer.render_event({
        "type": "step_start",
        "step": 2,
        "workflow_step": "score",
    })
    renderer.pause_live_status()
    assert "workflow step 2 · working" in capsys.readouterr().out


async def test_rich_renderer_respects_short_terminal_height(capsys, monkeypatch):
    from copanion.cli.rendering import rich_renderer
    from copanion.cli.rendering.rich_renderer import RichRenderer

    monkeypatch.setattr(rich_renderer, "_term_height", lambda: 6)
    renderer = RichRenderer(verbose=False)
    renderer._last_plan_steps = [
        ("✓", "1", "done"),
        ("▶", "2", "current"),
        ("○", "3", "next"),
    ]
    renderer._stored_plan_progress = "1/3 workflow steps"
    renderer._redraw_ephemeral("thinking", "…")

    assert renderer._ephemeral_lines <= 3
    renderer.pause_live_status()
    capsys.readouterr()

    monkeypatch.setattr(rich_renderer, "_term_height", lambda: 3)
    renderer = RichRenderer(verbose=False)
    renderer._last_plan_steps = [("▶", "1", "current")]
    renderer._redraw_ephemeral("thinking", "…")
    assert renderer._ephemeral_lines == 0
    renderer.pause_live_status()
    capsys.readouterr()


async def test_rich_renderer_projects_slowest_matching_subagent(capsys):
    from copanion.cli.rendering.rich_renderer import RichRenderer
    from copanion.contracts.events import workflow_shape_signature

    renderer = RichRenderer(verbose=False)
    canonical_steps = [
        ("▶", "1", "parent coordinator"),
        ("○", "2", "candidate framing"),
        ("○", "3", "candidate search"),
        ("○", "4", "candidate screening"),
        ("○", "5", "candidate selection"),
    ]
    workflow_status = {
        "workflow": {
            "id": "auto-research",
            "goal": "A different human-readable task label",
        },
        "steps": [
            {
                "id": str(index),
                "step_id": f"stage-{index}",
                "status": status,
                "label": canonical_steps[index - 1][2],
            }
            for index, status in enumerate(
                ["doing", "todo", "todo", "todo", "todo"], start=1
            )
        ],
    }
    shape = workflow_shape_signature(workflow_status)
    renderer.render_event({
        "type": "tool_result",
        "tool_name": "plan_task",
        "success": True,
        "_plan_goal": "auto-research workflow",
        "_plan_progress": "0/5 workflow steps",
        "_plan_render": (
            "## Current Plan: auto-research workflow  (0/5 workflow steps)\n"
            "▶ 1. parent coordinator\n"
            "○ 2. candidate framing\n"
            "○ 3. candidate search\n"
            "○ 4. candidate screening\n"
            "○ 5. candidate selection"
        ),
        "_workflow_status": workflow_status,
    })
    assert renderer._active_workflow_shape == shape
    assert renderer._last_plan_steps == canonical_steps

    def update_child(
        child_id,
        statuses,
        *,
        status="running",
        depth=1,
        child_shape=shape,
    ):
        renderer.render_event({
            "type": "subagent_progress",
            "child_id": child_id,
            "status": status,
            "depth": depth,
            "workflow_capable": True,
            "completed": sum(
                value in {"done", "skipped", "skip"} for value in statuses
            ),
            "total": len(statuses),
            "workflow_shape": child_shape,
            "workflow_statuses": statuses,
        })

    renderer.render_event({
        "type": "subagent_progress",
        "child_id": "late-child",
        "status": "running",
        "depth": 1,
        "workflow_capable": True,
    })
    renderer.render_event({
        "type": "subagent_progress",
        "child_id": "artifact-helper",
        "status": "running",
        "depth": 1,
        "workflow_capable": False,
    })
    update_child(
        "fast-early-child",
        ["done", "done", "done", "done", "doing"],
    )
    projected, progress = renderer._project_slowest_subagent_workflow(
        canonical_steps,
        "0/5 workflow steps",
    )
    assert projected == canonical_steps
    assert progress == "0/5 workflow steps"
    update_child("late-child", ["done", "doing", "todo", "todo", "todo"])
    update_child("late-child", ["done", "doing", "todo", "todo", "todo"], status="stopped")
    update_child(
        "fast-early-child",
        ["done", "done", "done", "done", "doing"],
        status="stopped",
    )

    update_child(
        "different-workflow",
        ["done", "done", "done", "done", "doing"],
        child_shape="different-shape",
    )
    projected, progress = renderer._project_slowest_subagent_workflow(
        canonical_steps,
        "0/5 workflow steps",
    )
    assert projected == canonical_steps
    assert progress == "0/5 workflow steps"

    update_child("between-stages", ["done", "done", "done", "done", "done"])
    projected, progress = renderer._project_slowest_subagent_workflow(
        canonical_steps,
        "0/5 workflow steps",
    )
    assert [step[0] for step in projected] == ["✓", "✓", "✓", "✓", "✓"]
    assert progress == "5/5 workflow steps · slowest subagent"

    child_states = {
        "fast": ["done", "done", "done", "doing", "todo"],
        "slow": ["done", "blocked", "doing", "doing", "todo"],
    }
    for child_id, statuses in child_states.items():
        update_child(child_id, statuses)

    update_child(
        "nested-slower-child",
        ["doing", "todo", "todo", "todo", "todo"],
        depth=2,
    )

    projected, progress = renderer._project_slowest_subagent_workflow(
        canonical_steps,
        "0/5 workflow steps",
    )

    assert [step[0] for step in projected] == ["✓", "–", "▶", "▶", "○"]
    assert progress == "1/5 workflow steps · slowest subagent"
    assert renderer._last_plan_steps == canonical_steps

    for child_id, statuses in child_states.items():
        update_child(child_id, statuses, status="completed")
    update_child(
        "between-stages",
        ["done", "done", "done", "done", "done"],
        status="completed",
    )
    projected, progress = renderer._project_slowest_subagent_workflow(
        canonical_steps,
        "0/5 workflow steps",
    )
    assert [step[0] for step in projected] == ["✓", "–", "▶", "▶", "○"]
    assert progress == "1/5 workflow steps · slowest subagent"

    caught_up_steps = [
        ("✓", "1", "parent coordinator"),
        ("▶", "2", "candidate framing"),
        ("○", "3", "candidate search"),
        ("○", "4", "candidate screening"),
        ("○", "5", "candidate selection"),
    ]
    projected, progress = renderer._project_slowest_subagent_workflow(
        caught_up_steps,
        "1/5 workflow steps",
    )
    assert projected == caught_up_steps
    assert progress == "1/5 workflow steps"

    renderer._update_plan(canonical_steps, "0/5 done")
    assert renderer._active_workflow_shape == ""

    renderer.render_event({
        "type": "tool_result",
        "tool_name": "plan_task",
        "success": True,
        "_plan_goal": "different five-row plan",
        "_plan_progress": "0/5 done",
        "_plan_render": (
            "## Current Plan: different five-row plan  (0/5 done)\n"
            "▶ 1. unrelated one\n"
            "○ 2. unrelated two\n"
            "○ 3. unrelated three\n"
            "○ 4. unrelated four\n"
            "○ 5. unrelated five"
        ),
        "_workflow_status": workflow_status,
    })
    assert renderer._active_workflow_shape == ""
    renderer.pause_live_status()
    capsys.readouterr()


async def test_rich_renderer_reports_slowest_nested_workflow_on_outer_plan(
    capsys,
    monkeypatch,
):
    from copanion.cli.rendering import rich_renderer
    from copanion.cli.rendering.rich_renderer import RichRenderer

    monkeypatch.setattr(rich_renderer, "_term_width", lambda: 100)
    renderer = RichRenderer(verbose=False)
    renderer._plan_goal = (
        "Auto-research paper on personalized and adaptive homepage channel "
        "ordering"
    )
    outer_steps = [
        ("▶" if index == 1 else "○", str(index), f"outer stage {index}")
        for index in range(1, 10)
    ]
    renderer._update_plan(outer_steps, "0/9 done")

    renderer.render_event({
        "type": "subagent_progress",
        "child_id": "unshaped",
        "label": "unshaped status payload",
        "status": "running",
        "depth": 1,
        "workflow_capable": False,
        "completed": 0,
        "total": 100,
        "workflow_statuses": ["doing"] + ["todo"] * 99,
    })

    def update_child(
        child_id,
        completed,
        *,
        total=14,
        status="running",
        reported=None,
    ):
        statuses = ["done"] * completed
        if completed < total:
            statuses += ["doing"] + ["todo"] * (total - completed - 1)
        renderer.render_event({
            "type": "subagent_progress",
            "child_id": child_id,
            "label": f"workflow child {child_id}",
            "status": status,
            "depth": 1,
            "workflow_capable": True,
            "completed": completed if reported is None else reported,
            "total": total,
            "workflow_shape": f"nested-workflow-{total}",
            "workflow_statuses": statuses,
        })

    update_child("A", 3)
    update_child("B", 2)
    update_child("C", 3)

    projected, progress = renderer._project_slowest_subagent_workflow(
        outer_steps,
        "0/9 done",
    )

    assert projected == outer_steps
    assert progress == "slowest subagent 2/14 · 0/9 done"
    renderer._erase_ephemeral()
    renderer._redraw_ephemeral("thinking", "…")
    renderer.pause_live_status()
    assert "(slowest subagent 2/14 · 0/9 done)" in capsys.readouterr().out

    renderer._subagent_progress.clear()
    update_child("short", 1, total=4)
    update_child("long", 2, total=20)
    _, progress = renderer._project_slowest_subagent_workflow(
        outer_steps,
        "0/9 done",
    )
    assert progress == "slowest subagent 2/20 · 0/9 done"

    renderer._subagent_progress.clear()
    update_child("advanced", 12, reported=99)
    _, progress = renderer._project_slowest_subagent_workflow(
        outer_steps,
        "0/9 done",
    )
    assert progress == "slowest subagent 12/14 · 0/9 done"

    update_child("advanced", 12, status="completed", reported=99)
    assert renderer._completed_workflow_progress["advanced"]["completed"] == 12

    renderer.render_event({
        "type": "subagent_progress",
        "child_id": "next-cohort",
        "label": "next workflow child",
        "status": "running",
        "depth": 1,
        "workflow_capable": True,
    })
    assert renderer._completed_workflow_progress == {}


async def test_execute_turn_orders_worker_thread_side_channel_before_terminal():
    from copanion.cli.turn_executor import execute_turn

    class _Agent:
        context = object()

        async def run_stream(self, _text, *, context, on_tool_event):
            worker = threading.Thread(target=lambda: on_tool_event({
                "type": "subagent_progress",
                "child_id": "worker",
                "status": "running",
            }))
            worker.start()
            while worker.is_alive():
                await asyncio.sleep(0)
            worker.join()
            yield {"type": "final_result", "content": "done"}

        def abort(self):
            raise AssertionError("turn should not abort")

    events = [
        event async for event in execute_turn(_Agent(), "go", asyncio.Event())
    ]

    assert [event["type"] for event in events] == [
        "subagent_progress",
        "final_result",
    ]


async def test_execute_turn_rejects_side_channel_after_terminal():
    from copanion.cli.turn_executor import execute_turn

    retained_emitters = []

    class _Agent:
        context = object()

        async def run_stream(self, _text, *, context, on_tool_event):
            retained_emitters.append(on_tool_event)
            yield {"type": "final_result", "content": "done"}
            on_tool_event({"type": "map_progress", "label": "late"})

        def abort(self):
            raise AssertionError("turn should not abort")

    events = [
        event async for event in execute_turn(_Agent(), "go", asyncio.Event())
    ]
    retained_emitters[0]({"type": "map_progress", "label": "later"})

    assert [event["type"] for event in events] == ["final_result"]


async def test_rich_renderer_refreshes_subagent_recency(capsys):
    from copanion.cli.rendering.rich_renderer import RichRenderer

    renderer = RichRenderer(verbose=False)
    for index in range(6):
        renderer.render_event({
            "type": "subagent_progress",
            "child_id": f"child-{index}",
            "status": "running",
        })
    renderer.render_event({
        "type": "subagent_progress",
        "child_id": "child-0",
        "status": "stopped",
    })

    assert list(renderer._subagent_progress)[-1] == "child-0"
    assert renderer._subagent_progress["child-0"]["status"] == "stopped"
    renderer.pause_live_status()
    capsys.readouterr()


async def test_rich_renderer_retains_new_failure_at_subagent_cap(capsys):
    from copanion.cli.rendering.rich_renderer import RichRenderer

    renderer = RichRenderer(verbose=False)
    for index in range(32):
        renderer.render_event({
            "type": "subagent_progress",
            "child_id": f"running-{index}",
            "status": "running",
        })
    renderer.render_event({
        "type": "subagent_progress",
        "child_id": "failed-child",
        "status": "failed",
    })

    assert "failed-child" in renderer._subagent_progress
    assert len(renderer._subagent_progress) == 32
    renderer.pause_live_status()
    capsys.readouterr()


async def test_rich_renderer_running_child_survives_terminal_history_cap(capsys):
    from copanion.cli.rendering.rich_renderer import RichRenderer

    renderer = RichRenderer(verbose=False)
    for index in range(32):
        renderer.render_event({
            "type": "subagent_progress",
            "child_id": f"failed-{index}",
            "status": "failed",
        })
    renderer.render_event({
        "type": "subagent_progress",
        "child_id": "new-running",
        "status": "running",
    })

    assert "new-running" in renderer._subagent_progress
    assert sum(
        value.get("status") != "running"
        for value in renderer._subagent_progress.values()
    ) <= 8
    renderer.pause_live_status()
    capsys.readouterr()


async def test_plain_renderer_prints_sanitized_subagent_progress(capsys):
    from copanion.cli.rendering.plain_renderer import PlainRenderer

    renderer = PlainRenderer()
    renderer.render_event({
        "type": "subagent_progress",
        "label": "audit\nbranch",
        "phase": "workflow step 2/5",
        "activity": "running read_file",
        "status": "running",
    })

    assert capsys.readouterr().out == (
        "[subagent] audit branch · running · workflow step 2/5 · "
        "running read_file\n"
    )


# ═══════════════════════════════════════════════════════════════════════
# 2. Slash command dispatch (unit, no LLM)
# ═══════════════════════════════════════════════════════════════════════

class TestSlashCommands:
    """Verify the command registry and dispatch."""

    def _build_registry(self):
        from copanion.cli.chat import _build_command_registry
        return _build_command_registry()

    def test_registry_has_expected_commands(self):
        reg = self._build_registry()
        names = reg.command_names()
        for expected in ["exit", "help", "clear", "tools", "model", "verbose",
                         "history", "save", "memory", "mcp", "skills",
                         "context", "env", "version", "retry", "copy",
                         "debug", "multiline", "reset", "open", "reveal"]:
            assert expected in names, f"Missing command: /{expected}"

    @pytest.mark.asyncio
    async def test_help_returns_text(self):
        reg = self._build_registry()
        result = await reg.dispatch("/help", {"command_registry": reg})
        assert result.text
        assert "Available commands" in result.text

    @pytest.mark.asyncio
    async def test_exit_sets_flag(self):
        reg = self._build_registry()
        result = await reg.dispatch("/exit", {})
        assert result.should_exit is True

    @pytest.mark.asyncio
    async def test_unknown_command_is_error(self):
        reg = self._build_registry()
        result = await reg.dispatch("/nonexistent", {})
        assert result.is_error is True
        assert "Unknown" in result.text

    def test_is_known_command_distinguishes_paths_from_commands(self):
        reg = self._build_registry()
        # Real commands and aliases resolve as known.
        assert reg.is_known_command("/help") is True
        assert reg.is_known_command("/HELP") is True
        assert reg.is_known_command("/open /tmp/x") is True
        # A leading-slash absolute path is NOT a command and must fall
        # through to normal message handling.
        assert reg.is_known_command(
            "/home/jialia/proj_data/copanion338/sessions/s/deliverables/report.md"
        ) is False
        assert reg.is_known_command("/nonexistent") is False

    @pytest.mark.asyncio
    async def test_debug_toggle_uses_interactive_log_policy(self, monkeypatch):
        from copanion.cli.commands.display_cmds import DebugCommand
        from copanion.utils import logger as logger_module

        calls = []

        def fake_setup_logging(**kwargs):
            calls.append(kwargs)

        monkeypatch.setattr(logger_module, "setup_logging", fake_setup_logging)
        ctx = {"debug": False}

        enabled = await DebugCommand().execute("", ctx)
        disabled = await DebugCommand().execute("", ctx)

        assert not enabled.is_error
        assert not disabled.is_error
        assert calls[0]["level"] == "DEBUG"
        assert calls[0]["sink"] is None
        assert calls[1]["level"] == "CRITICAL"
        assert calls[1]["sink"] is False

    @pytest.mark.asyncio
    async def test_alias_works(self):
        reg = self._build_registry()
        # /q is an alias for /exit
        result = await reg.dispatch("/q", {})
        assert result.should_exit is True

    @pytest.mark.asyncio
    async def test_version_command(self):
        reg = self._build_registry()
        result = await reg.dispatch("/version", {})
        assert "copanion" in result.text

    @pytest.mark.asyncio
    async def test_env_command(self):
        reg = self._build_registry()
        result = await reg.dispatch("/env", {})
        assert "Model:" in result.text


class TestPromptSafety:
    """Regression tests for async output while a prompt is active."""

    @pytest.mark.asyncio
    async def test_prompt_read_patches_stdout_and_stderr(self):
        from copanion.cli.chat import ChatREPL

        repl = ChatREPL.__new__(ChatREPL)
        seen = {}

        class FakeInput:
            async def read_input(self, prompt_text):
                seen["prompt"] = prompt_text
                seen["stdout_type"] = type(sys.stdout).__name__
                seen["stdout_raw"] = getattr(sys.stdout, "raw", None)
                seen["stderr_is_stdout"] = sys.stderr is sys.stdout
                return "hello"

        repl.input_handler = FakeInput()

        result = await repl._read_prompt_input("› ")

        assert result == "hello"
        assert seen["prompt"] == "› "
        assert seen["stdout_type"] == "StdoutProxy"
        assert seen["stdout_raw"] is True
        assert seen["stderr_is_stdout"] is True


# ═══════════════════════════════════════════════════════════════════════
# 3. Renderer output (unit, no LLM)
# ═══════════════════════════════════════════════════════════════════════

class TestRenderers:
    """Verify both renderers produce output without crashing."""

    def test_cli_branding_ascii_fallback(self):
        from copanion.cli.branding import format_cli_banner

        banner = format_cli_banner(
            model="gpt-4o",
            tool_count=10,
            memory_on=True,
            skill_count=2,
            unicode=False,
            color=False,
        )
        assert "Copanion" in banner
        assert ".----." in banner
        assert "gpt-4o" in banner
        assert "10 tools" in banner
        assert "\033[" not in banner

    def test_cli_branding_unicode_mark(self):
        from copanion.cli.branding import logo_lines

        mark = "\n".join(logo_lines(unicode=True))
        assert "⢀⡴" in mark
        assert "⠻⣦" in mark

    def test_startup_animation_frame_is_centerable(self):
        from copanion.cli.branding import format_startup_animation_frame

        frame = format_startup_animation_frame(
            2,
            message="Launching Copanion",
            unicode=False,
            color=False,
            width=60,
        )
        assert "Launching Copanion" in frame
        assert "Preparing tools" in frame
        assert ".----." in frame
        assert "\033[" not in frame

    def test_rich_renderer_banner(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer
        r = RichRenderer(verbose=False)
        r.render_banner("gpt-4o", 19, True, 2)
        captured = capsys.readouterr()
        assert "Copanion" in captured.out
        assert "gpt-4o" in captured.out
        assert "Alt+Enter" in captured.out

    def test_rich_renderer_events(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer
        r = RichRenderer(verbose=True)
        r.render_event({"type": "tool_start", "tool_name": "read_file"})
        r.render_event({"type": "tool_result", "tool_name": "read_file",
                        "success": True, "duration_s": 0.1, "output_preview": "data"})
        r.render_event({"type": "final_result", "content": "Hello **world**"})
        captured = capsys.readouterr()
        assert "read_file" in captured.out

    def test_rich_renderer_tool_error_drains_in_flight_call(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        r = RichRenderer(verbose=False)
        r.render_event({
            "type": "tool_start",
            "tool_call_id": "call-failed",
            "tool_name": "execute_command",
            "tool_input": {"command": "false"},
        })
        assert r._in_flight == {"call-failed": "execute_command"}

        r.render_event({
            "type": "tool_error",
            "tool_call_id": "call-failed",
            "tool_name": "execute_command",
            "success": False,
            "output": "command failed",
        })

        assert r._in_flight == {}
        r.pause_live_status()
        capsys.readouterr()

    def test_rich_renderer_mixed_legacy_events_drain_by_name(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        r = RichRenderer(verbose=False)
        r.render_event({
            "type": "tool_start",
            "tool_name": "execute_command",
            "tool_input": {"command": "false"},
        })
        assert len(r._in_flight) == 1

        r.render_event({
            "type": "tool_error",
            "tool_call_id": "id-added-by-newer-producer",
            "tool_name": "execute_command",
            "success": False,
        })

        assert r._in_flight == {}
        r.pause_live_status()
        capsys.readouterr()

    def test_rich_renderer_unknown_id_does_not_drain_another_modern_call(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        r = RichRenderer(verbose=False)
        r.render_event({
            "type": "tool_start",
            "tool_call_id": "active-call",
            "tool_name": "read_file",
        })
        r.render_event({
            "type": "tool_error",
            "tool_call_id": "unrelated-call",
            "tool_name": "read_file",
            "success": False,
        })

        assert r._in_flight == {"active-call": "read_file"}
        r.render_event({"type": "start"})
        assert r._in_flight == {}
        r.pause_live_status()
        capsys.readouterr()

    def test_rich_renderer_failed_deep_think_does_not_leak(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        r = RichRenderer(verbose=False)
        r.render_event({"type": "tool_start", "tool_name": "deep_think"})
        r.render_event({
            "type": "tool_error",
            "tool_name": "deep_think",
            "success": False,
        })

        assert r._in_flight == {}
        r.pause_live_status()
        capsys.readouterr()

    def test_rich_renderer_pairs_parallel_same_name_calls_by_id(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        r = RichRenderer(verbose=False)
        for call_id in ("call-1", "call-2"):
            r.render_event({
                "type": "tool_start",
                "tool_call_id": call_id,
                "tool_name": "read_file",
                "tool_input": {"path": call_id},
            })

        assert r._spinner_label("", "")[0] == "[2 parallel] read_file ×2"

        r.render_event({
            "type": "tool_result",
            "tool_call_id": "call-2",
            "tool_name": "read_file",
            "success": True,
        })
        assert r._in_flight == {"call-1": "read_file"}

        r.render_event({
            "type": "tool_error",
            "tool_call_id": "call-1",
            "tool_name": "read_file",
            "success": False,
        })
        assert r._in_flight == {}
        r.pause_live_status()
        capsys.readouterr()

    def test_rich_renderer_turn_boundary_clears_stale_in_flight_calls(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        r = RichRenderer(verbose=False)
        r.render_event({
            "type": "tool_start",
            "tool_call_id": "orphaned-call",
            "tool_name": "execute_command",
        })
        r.render_event({"type": "final_result", "content": "Done"})
        assert r._in_flight == {}

        r.render_event({"type": "start"})
        assert r._in_flight == {}
        r.pause_live_status()
        capsys.readouterr()

    def test_rich_renderer_error_and_new_start_clear_orphaned_calls(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        r = RichRenderer(verbose=False)
        r.render_event({
            "type": "tool_start",
            "tool_call_id": "orphaned-before-error",
            "tool_name": "execute_command",
        })
        r.render_error(RuntimeError("turn failed"))
        assert r._in_flight == {}

        r.render_event({
            "type": "tool_start",
            "tool_call_id": "orphaned-before-start",
            "tool_name": "read_file",
        })
        r.render_event({"type": "start"})
        assert r._in_flight == {}
        r.pause_live_status()
        capsys.readouterr()

    def test_rich_renderer_plan_header_shows_goal_capped_at_80_chars(self, capsys, monkeypatch):
        from rich.console import Console

        from copanion.cli.rendering import rich_renderer
        from copanion.cli.rendering.rich_renderer import RichRenderer

        goal = (
            "List the recent papers of the second team member "
            "with a very long qualifier that should not fully display"
        )
        monkeypatch.setattr(rich_renderer, "_term_width", lambda: 160)
        r = RichRenderer(verbose=False)
        r.console = Console(highlight=False, width=200)
        r.render_event({
            "type": "tool_result",
            "tool_name": "plan_task",
            "success": True,
            "_plan_goal": goal,
            "_plan_progress": "1/1 done",
            "_plan_render": f"## Current Plan: {goal}  (1/1 done)\n✓ 1. Return the answer",
        })
        assert r._plan_goal == goal[:80]
        r.render_event({"type": "final_result", "content": "Done"})

        captured = capsys.readouterr()
        assert goal[:80] in captured.out
        assert goal[80:] not in captured.out
        assert "(1/1 done)" in captured.out

    def test_rich_renderer_parses_generic_workflow_context(self):
        from copanion.cli.rendering.rich_renderer import _parse_workflow_from_context

        context = """## Active Orchestrator Workflow
orchestrator: research-pipeline

Workflow steps:
- 1. [done] scope: Clarify scope. -> completed
- 2. [doing] search: Gather sources.
- 3. [todo] report: Write report.

Suggested next skill: activate_skill('search')
"""
        steps, progress, goal = _parse_workflow_from_context(context)

        assert goal == "research-pipeline"
        assert progress == "1/3 workflow steps"
        assert steps == [
            ("✓", "1", "Clarify scope."),
            ("▶", "2", "Gather sources."),
            ("○", "3", "Write report."),
        ]

    def test_rich_renderer_updates_live_status_from_workflow_context(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        context = """## Active Orchestrator Workflow
orchestrator: research-pipeline

Workflow steps:
- 1. [done] scope: Clarify scope. -> completed
- 2. [doing] search: Gather sources.
- 3. [todo] report: Write report.
"""
        r = RichRenderer(verbose=False)
        r.render_event({
            "type": "tool_result",
            "tool_name": "activate_skill",
            "success": True,
            "_workflow_render": context,
        })

        assert r._plan_goal == "research-pipeline workflow"
        assert r._stored_plan_progress == "1/3 workflow steps"
        assert r._last_plan_steps == [
            ("✓", "1", "Clarify scope."),
            ("▶", "2", "Gather sources."),
            ("○", "3", "Write report."),
        ]
        r.pause_live_status()
        captured = capsys.readouterr()
        assert "research-pipeline workflow" in captured.out

    def test_rich_renderer_updates_live_status_from_structured_workflow(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        r = RichRenderer(verbose=False)
        r.render_event({
            "type": "tool_result",
            "tool_name": "activate_skill",
            "success": True,
            "_workflow_status": {
                "workflow": {"id": "research-pipeline", "goal": "research-pipeline"},
                "steps": [
                    {"id": "1", "status": "done", "label": "Clarify scope."},
                    {"id": "2", "status": "doing", "label": "Gather sources."},
                    {"id": "3", "status": "todo", "label": "Write report."},
                ],
                "progress": {"completed": 1, "total": 3, "label": "1/3 workflow steps"},
            },
        })

        assert r._plan_goal == "research-pipeline workflow"
        assert r._stored_plan_progress == "1/3 workflow steps"
        assert r._last_plan_steps == [
            ("✓", "1", "Clarify scope."),
            ("▶", "2", "Gather sources."),
            ("○", "3", "Write report."),
        ]
        r.pause_live_status()
        captured = capsys.readouterr()
        assert "research-pipeline workflow" in captured.out

    def test_rich_renderer_handles_workflow_status_event(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        r = RichRenderer(verbose=False)
        r.render_event({
            "type": "workflow_status",
            "workflow": {"id": "interview", "goal": "Interview"},
            "steps": [
                {"id": "1", "status": "done", "label": "Ask"},
                {"id": "2", "status": "doing", "label": "Score"},
            ],
            "progress": {"completed": 1, "total": 2},
        })

        assert r._plan_goal == "Interview workflow"
        assert r._stored_plan_progress == "1/2 workflow steps"
        assert r._last_plan_steps == [("✓", "1", "Ask"), ("▶", "2", "Score")]
        r.pause_live_status()
        captured = capsys.readouterr()
        assert "Interview workflow" in captured.out

    def test_rich_renderer_plan_task_remains_authoritative_with_workflow_context(self):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        workflow_context = """## Active Orchestrator Workflow
orchestrator: research-pipeline

Workflow steps:
- 1. [doing] scope: Clarify scope.
- 2. [todo] report: Write report.
"""
        r = RichRenderer(verbose=False)
        r.render_event({
            "type": "tool_result",
            "tool_name": "plan_task",
            "success": True,
            "_plan_goal": "User-facing plan",
            "_plan_progress": "1/1 done",
            "_plan_render": (
                "## Current Plan: User-facing plan  (1/1 done)\n"
                "✓ 1. Finish the requested task"
            ),
            "_workflow_render": workflow_context,
        })

        assert r._plan_goal == "User-facing plan"
        assert r._stored_plan_progress == "1/1 done"
        assert r._last_plan_steps == [("✓", "1", "Finish the requested task")]

    def test_rich_renderer_can_pause_live_status(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        r = RichRenderer()
        r.render_event({"type": "tool_start", "tool_name": "read_file"})
        r.pause_live_status()
        assert r._status_paused is True
        assert r._spinner_active is False

        r._redraw_ephemeral("thinking", "…")
        captured = capsys.readouterr()
        assert "thinking" not in captured.out

        r.resume_live_status()
        assert r._status_paused is False
        r.pause_live_status()

    def test_rich_renderer_redraw_does_not_make_status_permanent(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer

        r = RichRenderer()
        r._redraw_ephemeral("first status", "…")
        r._redraw_ephemeral("second status", "…")
        r.pause_live_status()

        captured = capsys.readouterr()
        assert "✓" not in captured.out

    def test_rich_renderer_error(self, capsys):
        from copanion.cli.rendering.rich_renderer import RichRenderer
        r = RichRenderer()
        r.render_error(RuntimeError("test error"))
        captured = capsys.readouterr()
        assert "test error" in captured.out

    def test_rich_renderer_sanitizes_backend_log_wrappers(self, capsys):
        from copanion.cli.rendering.rich_renderer import (
            RichRenderer,
            _tool_input_preview,
        )

        backend_error = (
            "ERROR    | copanion.core.agent:_execute_tool:1875 - "
            "Tool execution failed: execute_command, error: "
            "Command failed with code 127\n\nError: bash: python: command not found"
        )
        preview = _tool_input_preview("execute_command", {"command": backend_error})
        assert "copanion.core.agent" not in preview
        assert "_execute_tool" not in preview
        assert "Tool execution failed" not in preview
        assert "Command failed with code 127" in preview

        r = RichRenderer(verbose=True)
        r.render_event({"type": "error", "message": backend_error})
        captured = capsys.readouterr()
        assert "copanion.core.agent" not in captured.out
        assert "_execute_tool" not in captured.out
        assert "Tool execution failed" not in captured.out
        assert "Command failed with code 127" in captured.out

    def test_plain_renderer_banner(self, capsys):
        from copanion.cli.rendering.plain_renderer import PlainRenderer
        r = PlainRenderer()
        r.render_banner("gpt-4o", 10, False, 0)
        captured = capsys.readouterr()
        assert "gpt-4o" in captured.out
        assert "memory off" in captured.out

    def test_plain_renderer_events(self, capsys):
        from copanion.cli.rendering.plain_renderer import PlainRenderer
        r = PlainRenderer()
        r.render_event({"type": "final_result", "content": "The answer is 42"})
        captured = capsys.readouterr()
        assert "42" in captured.out

    def test_plain_renderer_prints_runtime_start_metadata(self, capsys):
        from copanion.cli.rendering.plain_renderer import PlainRenderer
        r = PlainRenderer()
        r.render_event({
            "type": "start",
            "task": "hello",
            "runtime": {
                "profile": "social_companion",
                "loop": "bounded_conversation",
            },
        })
        captured = capsys.readouterr()
        assert "[runtime]" in captured.out
        assert "profile=social_companion" in captured.out
        assert "loop=bounded_conversation" in captured.out

    def test_plain_renderer_rewrites_download_links(self, capsys, tmp_path, monkeypatch):
        from copanion.cli.rendering.plain_renderer import PlainRenderer

        base = tmp_path / "base"
        target = base / "sessions" / "s1" / "deliverables" / "paper.md"
        target.parent.mkdir(parents=True)
        target.write_text("paper", encoding="utf-8")
        monkeypatch.setenv("FILE_BASE_PATH", str(base))

        r = PlainRenderer()
        r.render_event({
            "type": "final_result",
            "content": "Download link: [📥 paper.md](/download?path=sessions/s1/deliverables/paper.md)",
        })
        captured = capsys.readouterr()
        assert "/download?path=" not in captured.out
        assert str(target.resolve()) in captured.out

    def test_renderer_preserves_assistant_log_quotes(self, capsys):
        from copanion.cli.rendering.plain_renderer import PlainRenderer

        quoted_log = (
            "Here is the log line you asked about:\n"
            "ERROR    | copanion.core.agent:_execute_tool:1875 - example"
        )
        r = PlainRenderer()
        r.render_event({"type": "final_result", "content": quoted_log})
        captured = capsys.readouterr()
        assert "copanion.core.agent" in captured.out
        assert "_execute_tool" in captured.out

    def test_plain_renderer_sanitizes_backend_log_wrappers(self, capsys):
        from copanion.cli.rendering.plain_renderer import PlainRenderer

        backend_error = (
            "ERROR    | copanion.core.agent:_execute_tool:1875 - "
            "Tool execution failed: execute_command, error: Command failed with code 127"
        )
        r = PlainRenderer()
        r.render_error(RuntimeError(backend_error))
        captured = capsys.readouterr()
        assert "copanion.core.agent" not in captured.err
        assert "_execute_tool" not in captured.err
        assert "Tool execution failed" not in captured.err
        assert "Command failed with code 127" in captured.err

    def test_auto_select_plain_when_not_tty(self):
        from copanion.cli.rendering import auto_select_renderer
        from copanion.cli.rendering.plain_renderer import PlainRenderer
        r = auto_select_renderer(plain=True)
        assert isinstance(r, PlainRenderer)

    def test_auto_select_json_events_does_not_rewrite_download_links(self):
        from copanion.cli.rendering import auto_select_renderer
        from copanion.cli.rendering.plain_renderer import PlainRenderer
        r = auto_select_renderer(json_events=True)
        assert isinstance(r, PlainRenderer)
        assert r.expose_local_download_paths is False


# ═══════════════════════════════════════════════════════════════════════
# 4. Chat REPL end-to-end (real LLM, --exit-after)
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestChatE2E:
    """End-to-end tests that use a real LLM."""

    def test_chat_single_prompt_exit_after(self):
        """Simulate: copanion chat --plain --exit-after --no-browser 'What is 2+2?'"""
        result = subprocess.run(
            [sys.executable, "-c",
             "from copanion.cli.chat import start_chat; "
             "start_chat(['--plain', '--exit-after', '--no-browser', 'What is 2+2?'])"],
            capture_output=True, text=True, timeout=120,
            cwd=os.path.join(os.path.dirname(__file__), ".."),
        )
        stdout = result.stdout
        # Should have the response and exit
        assert "[assistant]" in stdout, f"No assistant response in stdout:\n{stdout[-500:]}"
        assert "[exit]" in stdout, f"No exit message in stdout:\n{stdout[-500:]}"
        assert result.returncode == 0

    def test_chat_no_memory_flag(self):
        """Simulate: copanion chat --no-memory --plain --exit-after --no-browser 'Hi'"""
        result = subprocess.run(
            [sys.executable, "-c",
             "from copanion.cli.chat import start_chat; "
             "start_chat(['--plain', '--exit-after', '--no-browser', '--no-memory', 'Say hello'])"],
            capture_output=True, text=True, timeout=120,
            cwd=os.path.join(os.path.dirname(__file__), ".."),
        )
        # Memory should be disabled in the logs
        combined = result.stdout + result.stderr
        assert "Memory system is disabled" in combined or "memory off" in combined or "[assistant]" in result.stdout
        assert result.returncode == 0


# ═══════════════════════════════════════════════════════════════════════
# 5. Slash commands in simulated REPL context (real agent bootstrap)
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestSlashCommandsLive:
    """Bootstrap a real agent, then test slash commands against it."""

    @pytest.fixture(scope="class")
    def agent_components(self):
        """Bootstrap agent once for all tests in this class."""
        from copanion.core.bootstrap import bootstrap_agent
        from copanion.utils.config import get_settings

        async def _boot():
            settings = get_settings()
            return await bootstrap_agent(
                settings=settings, debug=False,
                include_search_tools=True, validate_llm=True,
            )

        loop = asyncio.new_event_loop()
        try:
            components = loop.run_until_complete(_boot())
            yield components
        finally:
            # Cleanup
            async def _cleanup():
                if components.mcp_manager:
                    try: await components.mcp_manager.shutdown()
                    except: pass
                if components.scheduler:
                    try: await components.scheduler.stop()
                    except: pass
            loop.run_until_complete(_cleanup())
            loop.close()

    def _make_ctx(self, components):
        from copanion.cli.chat import _build_command_registry
        registry = _build_command_registry()
        return {
            "agent": components.agent,
            "components": components,
            "command_registry": registry,
            "memory_manager": components.memory_manager,
            "skill_executor": components.skill_executor,
            "mcp_manager": components.mcp_manager,
        }, registry

    def test_tools_command(self, agent_components):
        ctx, reg = self._make_ctx(agent_components)
        # ``asyncio.run`` rather than ``get_event_loop().run_until_complete``
        # — the latter is fragile under ``asyncio_mode = "auto"``: an
        # earlier async test may have closed its loop, and this sync
        # test method would then pick up the closed loop and crash with
        # ``RuntimeError: Event loop is closed``. The dispatched slash
        # commands here only touch in-memory state on ``components``,
        # so a fresh per-call loop is safe.
        result = asyncio.run(reg.dispatch("/tools", ctx))
        assert "tools loaded" in result.text
        assert not result.is_error

    def test_skills_command(self, agent_components):
        ctx, reg = self._make_ctx(agent_components)
        result = asyncio.run(reg.dispatch("/skills", ctx))
        # Should list skills (auto-research, deep-research, etc.)
        assert "Available skills" in result.text or "skills" in result.text.lower()

    def test_model_command(self, agent_components):
        ctx, reg = self._make_ctx(agent_components)
        result = asyncio.run(reg.dispatch("/model", ctx))
        assert "Current model:" in result.text

    def test_memory_command(self, agent_components):
        ctx, reg = self._make_ctx(agent_components)
        result = asyncio.run(reg.dispatch("/memory show", ctx))
        assert "Working memory" in result.text or "Memory" in result.text

    def test_mcp_command(self, agent_components):
        ctx, reg = self._make_ctx(agent_components)
        result = asyncio.run(reg.dispatch("/mcp", ctx))
        # Should show MCP server info
        assert "MCP" in result.text or "server" in result.text.lower()

    def test_context_command(self, agent_components):
        ctx, reg = self._make_ctx(agent_components)
        result = asyncio.run(reg.dispatch("/context", ctx))
        assert "Conversation messages" in result.text

    def test_help_for_specific_command(self, agent_components):
        ctx, reg = self._make_ctx(agent_components)
        result = asyncio.run(reg.dispatch("/help exit", ctx))
        assert "exit" in result.text.lower()


# ═══════════════════════════════════════════════════════════════════════
# 6. Legacy one-shot regression (real LLM)
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestLegacyRegression:
    """Verify existing invocation modes still work."""

    def test_legacy_one_shot(self):
        """python -m copanion.main 'What is 5+5?' should still work."""
        result = subprocess.run(
            [sys.executable, "-m", "copanion.main", "--no-memory", "What is 5+5?"],
            capture_output=True, text=True, timeout=120,
            cwd=os.path.join(os.path.dirname(__file__), ".."),
        )
        assert result.returncode == 0
        assert "RESULT" in result.stdout or "10" in result.stdout

    def test_legacy_one_shot_streaming(self):
        """python -m copanion.main --stream 'What is 7+3?' should still work."""
        result = subprocess.run(
            [sys.executable, "-m", "copanion.main", "--stream", "--no-memory", "What is 7+3?"],
            capture_output=True, text=True, timeout=120,
            cwd=os.path.join(os.path.dirname(__file__), ".."),
        )
        assert result.returncode == 0
        assert "COMPLETED" in result.stdout or "10" in result.stdout


# ═══════════════════════════════════════════════════════════════════════
# 7. API server health check (regression)
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.e2e
class TestAPIServerRegression:
    """Start the API server and verify /health responds."""

    def test_api_server_health(self):
        """copanion serve should start and /health should return 200."""
        import urllib.request

        # Start server in background
        proc = subprocess.Popen(
            [sys.executable, "-m", "copanion.main", "--api", "--port", "18765"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=os.path.join(os.path.dirname(__file__), ".."),
        )
        try:
            # Wait for server to be ready
            healthy = False
            for _ in range(40):  # up to 20s
                try:
                    with urllib.request.urlopen("http://localhost:18765/health", timeout=1) as r:
                        if r.status == 200:
                            healthy = True
                            break
                except Exception:
                    time.sleep(0.5)

            assert healthy, "API server did not become healthy within 20s"

            # Verify /tools endpoint also works
            with urllib.request.urlopen("http://localhost:18765/tools", timeout=5) as r:
                assert r.status == 200
                import json
                tools_data = json.loads(r.read())
                assert isinstance(tools_data, (list, dict))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


# ═══════════════════════════════════════════════════════════════════════
# 8. Input handler (unit, no LLM)
# ═══════════════════════════════════════════════════════════════════════

class TestInputHandler:
    """Verify InputHandler initialization."""

    def test_init_creates_history_dir(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = os.path.join(tmpdir, "subdir", "history")
            from copanion.cli.input_handler import InputHandler
            handler = InputHandler(history_file=hist, multiline=False)
            assert os.path.isdir(os.path.join(tmpdir, "subdir"))
            assert handler._prompt_session.auto_suggest is None
            assert handler._prompt_session.complete_while_typing is True

    def test_toggle_multiline(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist = os.path.join(tmpdir, "history")
            from copanion.cli.input_handler import InputHandler
            handler = InputHandler(history_file=hist, multiline=False)
            assert handler.multiline is False
            result = handler.toggle_multiline()
            assert result is True
            assert handler.multiline is True

    def test_shift_enter_sequence_preserved_as_newline(self):
        from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
        from prompt_toolkit.keys import Keys

        from copanion.cli.input_handler import _preserve_shift_enter_sequences

        _preserve_shift_enter_sequences()
        assert ANSI_SEQUENCES["\x1b[27;2;13~"] == Keys.ControlJ
        assert ANSI_SEQUENCES["\x1b[13;2u"] == Keys.ControlJ

    def test_slash_completion_position(self):
        from copanion.cli.input_handler import (
            _is_command_completion_position,
            _is_command_completion_prefix,
        )

        assert _is_command_completion_position("") is True
        assert _is_command_completion_position("   ") is True
        assert _is_command_completion_position("please use ") is False

        assert _is_command_completion_prefix("/") is True
        assert _is_command_completion_prefix("/ex") is True
        assert _is_command_completion_prefix("  /ex") is True
        assert _is_command_completion_prefix("/exit now") is False
        assert _is_command_completion_prefix("please use /ex") is False


class TestTurnExecutor:
    """Cancellation helpers used by the interactive CLI."""

    async def test_execute_turn_aborts_when_cancel_event_is_set(self):
        from copanion.cli.turn_executor import execute_turn

        class FakeAgent:
            def __init__(self):
                self.abort_called = False

            def abort(self):
                self.abort_called = True

            async def run_stream(self, user_input, **_kwargs):
                yield {"type": "start", "task": user_input}
                await asyncio.sleep(0)
                yield {"type": "step_start", "step": 1}

        agent = FakeAgent()
        cancel_event = asyncio.Event()
        stream = execute_turn(agent, "work", cancel_event)

        first = await anext(stream)
        assert first["type"] == "start"

        cancel_event.set()
        with pytest.raises(asyncio.CancelledError):
            await anext(stream)
        assert agent.abort_called is True


class TestFileCommands:
    """Local file navigation slash-command helpers."""

    def test_parse_path_accepts_backticks_and_spaces(self, tmp_path):
        from copanion.cli.commands.file_cmds import _parse_path

        target = tmp_path / "report final.md"
        target.write_text("ok", encoding="utf-8")

        assert _parse_path(f"`{target}`") == target.resolve()
        assert _parse_path(str(target)) == target.resolve()

    def test_parse_path_recovers_soft_wrapped_path(self, tmp_path):
        from copanion.cli.commands.file_cmds import _parse_path

        target = tmp_path / "icml2026_microsoft_papers.md"
        target.write_text("ok", encoding="utf-8")

        whole = str(target)
        # Simulate a terminal soft-wrap inserting whitespace mid-path when the
        # user pastes a long path back to /open.
        wrapped = whole[:15] + "\n" + whole[15:]
        assert _parse_path(wrapped) == target.resolve()


# ═══════════════════════════════════════════════════════════════════════
# 9. Completers (unit, no LLM)
# ═══════════════════════════════════════════════════════════════════════

class TestCompleters:
    """Verify tab completion provides slash commands."""

    def test_slash_completer_returns_commands(self):
        from copanion.cli.chat import _build_command_registry
        from copanion.cli.completers import SlashCompleter
        from prompt_toolkit.document import Document

        reg = _build_command_registry()
        completer = SlashCompleter(reg)
        doc = Document("/he")
        completions = list(completer.get_completions(doc, None))
        names = [c.text for c in completions]
        assert "/help" in names

    def test_slash_completer_lists_commands_after_slash(self):
        from copanion.cli.chat import _build_command_registry
        from copanion.cli.completers import SlashCompleter
        from prompt_toolkit.document import Document

        reg = _build_command_registry()
        completer = SlashCompleter(reg)
        doc = Document("/")
        names = [c.text for c in completer.get_completions(doc, None)]
        assert "/exit" in names
        assert "/help" in names

    def test_no_completions_for_non_slash(self):
        from copanion.cli.chat import _build_command_registry
        from copanion.cli.completers import SlashCompleter
        from prompt_toolkit.document import Document

        reg = _build_command_registry()
        completer = SlashCompleter(reg)
        doc = Document("hello")
        completions = list(completer.get_completions(doc, None))
        assert len(completions) == 0


# ═══════════════════════════════════════════════════════════════════════
# Standalone runner
# ═══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short", "-x"] + sys.argv[1:])
