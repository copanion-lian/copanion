"""Agent-controlled report invocation, independent of progress-file writes."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from copanion.core import progress_report as pr_mod
from copanion.core.agent_loop import AgentLoop, ReActLoop
from copanion.core.progress_report import ProgressReporter
from copanion.tools.progress import ReportProgressTool
from copanion.utils.config import Settings


@pytest.fixture
def reporting(monkeypatch, tmp_path):
    settings = SimpleNamespace(
        progress_reports_enabled=True,
        progress_report_auto_enabled=False,
        progress_report_min_task_seconds=7200,
        progress_report_min_interval_seconds=3600,
        progress_report_dir=None,
        file_base_path=str(tmp_path),
    )
    monkeypatch.setattr(pr_mod, "get_settings", lambda: settings)
    agent = SimpleNamespace(
        _current_plan=None,
        skill_executor=None,
        context=SimpleNamespace(state=SimpleNamespace(current_task="Research")),
        _exec_ctx=SimpleNamespace(
            workspace_root=str(tmp_path), subagent_depth=0,
            session_id="test", task_id="T001", on_tool_event=None,
        ),
    )
    reporter = ProgressReporter(agent)
    agent._progress_reporter = reporter
    reporter.start_task(task="Research", start_time=time.time())
    return agent, reporter, settings


def _save_progress(workspace, description, *, blocked=False):
    path = workspace / "progress/current.json"
    path.parent.mkdir(exist_ok=True)
    current = {
        "stage": "research-method-optimization",
        "status": "blocked" if blocked else "in_progress",
        "milestone": {
            "description": description, "evidence_paths": ["evidence.txt"],
        },
        "barriers": {
            "description": "Critical bug persists after sustained attempts" if blocked else "",
            "evidence_paths": ["evidence.txt"] if blocked else [],
        },
        "next_steps": {"description": "Investigate the failed validation"},
    }
    path.write_text(json.dumps(current))
    return current


@pytest.mark.asyncio
async def test_incremental_registration_does_not_invoke_report_agent(reporting, tmp_path):
    agent, reporter, settings = reporting
    assert Settings.model_fields["progress_report_auto_enabled"].default is False
    settings.progress_report_min_task_seconds = 0
    settings.progress_report_min_interval_seconds = 0
    calls = []

    async def publish(context):
        calls.append(context)

    reporter.progress_manager.sidecar.publish = publish
    strategy = ReActLoop(agent)
    loop = AgentLoop(agent, strategy=strategy)

    async def work(*args, **kwargs):
        for description in ("Initial measurements", "More measurements"):
            _save_progress(tmp_path, description)
            await asyncio.sleep(0.06)
            yield {"type": "tool_result", "content": description}
        yield {"type": "final_result", "content": "Done"}

    strategy.run_events = work
    events = [event async for event in loop._strategy_events_with_progress(
        task="Research", state=SimpleNamespace(current_step=1, started_at=time.time() - 10000),
        context=None, images=None,
    )]
    assert [event["type"] for event in events] == ["tool_result", "tool_result", "final_result"]
    assert reporter.maybe_auto_report(
        task="Research", step=1, start_time=time.time() - 10000,
    ) == []
    assert calls == []
    assert not (tmp_path / ".copanion/progress-reports").exists()


@pytest.mark.asyncio
async def test_explicit_milestone_and_barrier_return_before_publication(reporting, tmp_path):
    agent, reporter, _ = reporting
    tool = ReportProgressTool(agent)
    emitted = []
    agent._exec_ctx.on_tool_event = emitted.append
    release = asyncio.Event()
    captured = []

    async def publish(context):
        captured.append(context)
        await release.wait()
        return {"content": "Generated report", "progress_card": {
            "id": context["widget_id"], "revision": context["revision"],
        }}

    reporter.progress_manager.sidecar.publish = publish
    (tmp_path / "evidence.txt").write_text("Verified result")
    first = _save_progress(tmp_path, "Verified improvement")
    # Neither the two-hour floor nor a recent report may defer an explicit call.
    for trigger in ("milestone", "barrier"):
        if trigger == "barrier":
            (tmp_path / "evidence.txt").write_text("Critical bug failure log")
            second = _save_progress(tmp_path, "Verified improvement", blocked=True)
        output = await asyncio.wait_for(
            tool.execute(milestone="Verified improvement" if trigger == "milestone"
                         else "Bug unresolved after sustained attempts", trigger=trigger),
            timeout=1,
        )
        assert "Report agent scheduled" in output
        assert list(tool.stream_events({}, output)) == []
        assert emitted == []
    assert len(reporter.progress_manager._background_tasks) == 2
    # Primary-agent work can continue and mutate files before either publication.
    (tmp_path / "evidence.txt").write_text("Later primary-agent work")
    _save_progress(tmp_path, "Later primary-agent work")
    release.set()
    await asyncio.gather(*reporter.progress_manager._background_tasks)
    assert [context["current"] for context in captured] == [first, second]
    builder = reporter.progress_manager.snapshot_builder
    assert [
        (builder.snapshot_artifact_root(context["snapshot_id"]) / "evidence.txt").read_text()
        for context in captured
    ] == ["Verified result", "Critical bug failure log"]
    assert [event["report_trigger"] for event in emitted] == ["milestone", "barrier"]
    assert all("progress_card" in event for event in emitted)


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["timer", "", None, ["barrier"]])
async def test_invalid_trigger_does_not_schedule(reporting, trigger):
    agent, reporter, _ = reporting
    output = await ReportProgressTool(agent).execute(milestone="Update", trigger=trigger)
    assert "'trigger' must be" in output
    assert not reporter.progress_manager._background_tasks
