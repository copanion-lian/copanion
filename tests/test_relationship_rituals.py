"""Tests for the Pillar-5 relationship rituals: progress reports and the
conflict→apology→repair tool. Pure-unit, no LLM / network."""

from __future__ import annotations

import asyncio
import glob
import os
import time
from types import SimpleNamespace

import pytest

from copanion.core import progress_report as pr_mod
from copanion.core.progress_report import (
    ProgressReporter,
    format_duration,
    slugify_task,
)
from copanion.tools.progress import ReportProgressTool
from copanion.tools.repair import AcknowledgeAndRepairTool


# ── helpers / fakes ──────────────────────────────────────────────────


class _Step:
    def __init__(self, description: str, status: str, result: str = "") -> None:
        self.description = description
        self.status = status
        self.result = result


class _Plan:
    def __init__(self, steps):
        self.steps = [_Step(d, s) for d, s in steps]

    def has_incomplete_steps(self) -> bool:
        return any(s.status in ("todo", "doing") for s in self.steps)

    def progress_summary(self) -> str:
        done = sum(1 for s in self.steps if s.status in ("done", "skipped"))
        return f"{done}/{len(self.steps)} done"


class _Agent:
    def __init__(self, plan=None, spent=None, task="Big research task", subagent_depth=0):
        self._current_plan = plan
        self.skill_executor = None
        budget = SimpleNamespace(spent_usd=spent) if spent is not None else None
        self._exec_ctx = SimpleNamespace(
            budget=budget,
            subagent_depth=subagent_depth,
            workspace_root=None,
            on_tool_event=None,
            session_id="session-test",
            task_id="T001",
        )
        self.context = SimpleNamespace(state=SimpleNamespace(current_task=task))


def _settings(**over):
    base = dict(
        progress_reports_enabled=True,
        progress_report_auto_enabled=True,
        progress_report_min_task_seconds=3600,
        progress_report_min_interval_seconds=1200,
        progress_report_heartbeat_seconds=60,
        progress_report_dir=None,
        file_base_path="",
    )
    base.update(over)
    return SimpleNamespace(**base)


@pytest.fixture
def patch_settings(monkeypatch):
    def _apply(**over):
        monkeypatch.setattr(pr_mod, "get_settings", lambda: _settings(**over))

    return _apply


# ── ProgressReporter ─────────────────────────────────────────────────


def test_slug_and_duration_helpers():
    assert slugify_task("Research: Ternary Scaling!!") == "research-ternary-scaling"
    assert slugify_task("") == "task"
    assert format_duration(75) == "1m 15s"
    assert format_duration(3720) == "1h 2m"


def test_disabled_emits_nothing(patch_settings):
    patch_settings(progress_reports_enabled=False)
    r = ProgressReporter(_Agent())
    assert r.maybe_auto_report(task="t", step=3, start_time=0.0) == []


def test_short_task_not_long_horizon(patch_settings, tmp_path):
    patch_settings(progress_report_dir=str(tmp_path))
    import time

    r = ProgressReporter(_Agent(plan=None))
    # 5s elapsed, no plan, min_task=3600 → not long-horizon → nothing.
    out = r.maybe_auto_report(task="quick", step=2, start_time=time.time() - 5)
    assert out == []


def test_long_horizon_by_elapsed_reports_then_throttles(patch_settings, tmp_path):
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        progress_report_dir=str(tmp_path),
    )
    import time

    agent = _Agent(spent=1.23)
    r = ProgressReporter(agent)
    start = time.time() - 20  # elapsed ~20s ≥ min_task(10) and ≥ interval(5)
    first = r.maybe_auto_report(task="Long research", step=7, start_time=start)
    assert len(first) == 1
    assert first[0]["type"] == "human_response"
    assert "Progress update" in first[0]["content"]
    # file written
    files = glob.glob(str(tmp_path / "*" / "long-research" / "[0-9][0-9][0-9]-*.md"))
    assert files, "expected a report file on disk"
    body = open(files[0], encoding="utf-8").read()
    assert "Long research" in body and "$1.23" in body

    # immediate second call → throttled
    assert r.maybe_auto_report(task="Long research", step=8, start_time=start) == []


def test_per_task_throttle_reset(patch_settings, tmp_path):
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        progress_report_dir=str(tmp_path),
    )
    import time

    r = ProgressReporter(_Agent())
    now = time.time()
    assert len(r.maybe_auto_report(task="A", step=1, start_time=now - 20)) == 1
    # different start_time = a new task → throttle resets even though < interval
    assert len(r.maybe_auto_report(task="B", step=1, start_time=now - 21)) == 1


def test_subagent_never_auto_reports(patch_settings, tmp_path):
    # A long-horizon task in a SUB-agent (depth > 0) must not push to the user.
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        progress_report_dir=str(tmp_path),
    )
    import time

    r = ProgressReporter(_Agent(subagent_depth=1))
    assert r.maybe_auto_report(task="Sub work", step=9, start_time=time.time() - 20) == []


def test_active_plan_does_not_bypass_first_report_floor(patch_settings, tmp_path):
    patch_settings(
        progress_report_min_task_seconds=100000,
        progress_report_min_interval_seconds=5,
        progress_report_dir=str(tmp_path),
    )
    import time

    plan = _Plan([("draft", "done"), ("review", "doing"), ("ship", "todo")])
    r = ProgressReporter(_Agent(plan=plan))
    out = r.maybe_auto_report(task="Pipeline task", step=4, start_time=time.time() - 20)
    assert out == []
    assert not glob.glob(str(tmp_path / "*" / "pipeline-task" / "*.md"))


# ── ReportProgressTool ───────────────────────────────────────────────


def test_report_progress_tool_stream_and_execute(patch_settings, tmp_path):
    patch_settings(progress_report_dir=str(tmp_path))
    import asyncio

    agent = _Agent(task="Long milestone task")
    agent._progress_reporter = ProgressReporter(agent)
    agent._progress_reporter.start_task(
        task="Long milestone task",
        start_time=time.time() - 4000,
    )
    tool = ReportProgressTool(agent)

    assert list(tool.stream_events({"milestone": "Finished stage 2"}, "")) == []

    out = asyncio.run(
        tool.execute_with_context(None, milestone="Finished stage 2")
    )
    events = list(tool.stream_events({"milestone": "Finished stage 2"}, out))
    assert len(events) == 1
    assert events[0]["type"] == "human_response"
    assert "Completed since the last update" in events[0]["content"]
    assert "queued" in out
    # a file was written
    assert glob.glob(str(tmp_path / "*" / "long-milestone-task" / "[0-9][0-9][0-9]-*.md"))


def test_manual_report_delays_opt_in_timed_report(patch_settings, tmp_path):
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=100,
        progress_report_dir=str(tmp_path),
    )
    start = time.time() - 20
    agent = _Agent()
    reporter = ProgressReporter(agent)
    reporter.start_task(task="Long task", start_time=start)

    manual = reporter.record_manual_report(task="Long task", milestone="Stage 1 done")
    assert manual.emitted is True
    assert reporter.maybe_auto_report(task="Long task", step=2, start_time=start) == []


def test_new_milestone_bypasses_floor_and_cooldown(patch_settings, tmp_path):
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        progress_report_dir=str(tmp_path),
    )
    start = time.time()
    reporter = ProgressReporter(_Agent())
    reporter.start_task(task="Long task", start_time=start)
    first = reporter.record_manual_report(task="Long task", milestone="Stage 1 done")
    assert first.emitted is True
    repeated = reporter.record_manual_report(task="Long task", milestone="Stage 2 done")
    assert repeated.emitted is True


def test_unchanged_timed_report_emits_after_cooldown(patch_settings, tmp_path):
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        progress_report_dir=str(tmp_path),
    )
    start = time.time() - 20
    reporter = ProgressReporter(_Agent())
    first = reporter.maybe_auto_report(task="Long task", step=4, start_time=start)
    assert len(first) == 1
    reporter._last_report_at -= 6

    assert len(reporter.maybe_auto_report(task="Long task", step=4, start_time=start)) == 1


def test_stalled_timed_report_repeats_after_two_cooldowns(patch_settings, tmp_path):
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        progress_report_dir=str(tmp_path),
    )
    start = time.time() - 20
    reporter = ProgressReporter(_Agent())
    assert reporter.maybe_auto_report(task="Long task", step=4, start_time=start)
    reporter._last_report_at -= 11

    assert reporter.maybe_auto_report(task="Long task", step=4, start_time=start)


def test_completed_plan_allows_explicit_report_until_finalizing(patch_settings, tmp_path):
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        progress_report_dir=str(tmp_path),
    )
    plan = _Plan([("draft", "done"), ("review", "done")])
    start = time.time() - 20
    reporter = ProgressReporter(_Agent(plan=plan))
    reporter.start_task(task="Long task", start_time=start)

    result = reporter.record_manual_report(
        task="Long task",
        milestone="Everything is complete",
    )
    assert result.emitted is True
    reporter.mark_finalizing()
    result = reporter.record_manual_report(
        task="Long task", milestone="Everything is complete",
    )
    assert result.emitted is False
    assert result.reason == "finalizing"


def test_report_progress_tool_empty_milestone(patch_settings, tmp_path):
    patch_settings(progress_report_dir=str(tmp_path))
    import asyncio

    tool = ReportProgressTool(_Agent())
    out = asyncio.run(
        tool.execute_with_context(None, milestone="   ")
    )
    assert "no update sent" in out
    assert list(tool.stream_events({"milestone": ""}, "")) == []


def test_manual_report_respects_disabled_setting(patch_settings, tmp_path):
    patch_settings(
        progress_reports_enabled=False,
        progress_report_dir=str(tmp_path),
    )
    reporter = ProgressReporter(_Agent())
    reporter.start_task(task="Long task", start_time=time.time() - 5000)

    result = reporter.record_manual_report(task="Long task", milestone="Stage done")

    assert result.emitted is False
    assert result.reason == "disabled"


def test_report_progress_tool_suppresses_subagent_context(patch_settings, tmp_path):
    patch_settings(progress_report_dir=str(tmp_path))
    agent = _Agent()
    tool = ReportProgressTool(agent)
    child_context = SimpleNamespace(subagent_depth=1)

    out = asyncio.run(
        tool.execute_with_context(child_context, milestone="Child stage done")
    )

    assert "subagent update suppressed" in out
    assert list(tool.stream_events({"milestone": "Child stage done"}, out)) == []


# ── AcknowledgeAndRepairTool ─────────────────────────────────────────


class _FakeMemory:
    def __init__(self):
        self.calls = []

    async def store_insight(self, **kwargs):
        self.calls.append(kwargs)
        return "mem_1"


class _FakeSoul:
    def __init__(self, directness="balanced"):
        self._d = directness

    def get_directness(self) -> str:
        return self._d


def test_repair_severity_normalization():
    tool = AcknowledgeAndRepairTool()
    assert tool._normalize_severity("PRINCIPLE") == "principle"
    assert tool._normalize_severity("bogus") == "task"
    assert tool._normalize_severity(None) == "task"


def test_repair_apology_is_specific_and_proportionate():
    blunt = AcknowledgeAndRepairTool(soul_manager=_FakeSoul("blunt"))
    gentle = AcknowledgeAndRepairTool(soul_manager=_FakeSoul("gentle"))
    # specific: echoes what went wrong; not generic "sorry"
    msg = blunt._compose_apology("I ignored your no-emoji rule", "drop the emojis", "task")
    assert "ignored your no-emoji rule" in msg
    assert "drop the emojis" in msg
    # principle severity gets the serious opener regardless of directness
    pmsg = gentle._compose_apology("I shared a private detail", "", "principle")
    assert "take it seriously" in pmsg
    # blunt is terser (no "I'm sorry" groveling)
    assert "I'm sorry" not in blunt._compose_apology("x", "", "task")


def test_repair_apology_is_length_bounded():
    tool = AcknowledgeAndRepairTool()
    huge = "x" * 1000
    msg = tool._compose_apology(huge, huge, "task")
    # both fragments are clipped, so the message can't balloon unboundedly
    assert "..." in msg
    assert len(msg) < 700



def test_repair_stores_lesson_and_emits_apology():
    import asyncio

    mem = _FakeMemory()
    tool = AcknowledgeAndRepairTool(memory_manager=mem, soul_manager=_FakeSoul("balanced"))

    result = asyncio.run(
        tool.execute_with_context(
            None,
            what_went_wrong="I used the wrong dataset",
            correction="rerun on the 2024 data",
            severity="task",
        )
    )
    assert "Apology delivered" in result
    assert "rerun on the 2024 data" in result
    # lesson stored as relationship memory with repair tags
    assert len(mem.calls) == 1
    call = mem.calls[0]
    assert call["category"] == "relationship"
    assert "repair" in call["tags"] and "task" in call["tags"]
    assert "wrong dataset" in call["insight"]

    # apology surfaced to user via stream_events
    events = list(
        tool.stream_events(
            {
                "what_went_wrong": "I used the wrong dataset",
                "correction": "rerun on the 2024 data",
                "severity": "task",
            },
            result,
        )
    )
    assert len(events) == 1 and events[0]["type"] == "human_response"
    assert "wrong dataset" in events[0]["content"]


def test_repair_no_memory_is_safe():
    import asyncio

    tool = AcknowledgeAndRepairTool(memory_manager=None)
    out = asyncio.run(
        tool.execute_with_context(None, what_went_wrong="oops")
    )
    assert "Apology delivered" in out  # still works without a memory backend


def test_repair_empty_input_is_noop():
    import asyncio

    tool = AcknowledgeAndRepairTool()
    out = asyncio.run(
        tool.execute_with_context(None, what_went_wrong="  ")
    )
    assert "no action taken" in out
