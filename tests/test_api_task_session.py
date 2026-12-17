from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

import copanion.api.server as server
from copanion.api.server import (
    _active_workflow_event,
    _cancel_task_session,
    _finish_task_session,
    _TaskSession,
    _validate_progress_action_authorization,
)
from copanion.core.side_channel import OrderedSideChannel


class _WebSocket:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def send_json(self, event: dict) -> None:
        self.events.append(event)


class _FailingWebSocket:
    async def send_json(self, event: dict) -> None:
        raise RuntimeError("closed")


def test_cancel_task_session_aborts_owned_run_and_waits_for_exit() -> None:
    async def exercise() -> None:
        cancelled = asyncio.Event()

        async def worker() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()

        session = _TaskSession("session-test")
        session.task = asyncio.create_task(worker())
        await asyncio.sleep(0)
        agent = SimpleNamespace(
            _run_lock_owner=session.task,
            abort=lambda: None,
        )

        assert await _cancel_task_session(
            session,
            agent,
            reason="test timeout",
        )
        assert cancelled.is_set()
        assert session.watchdog_reason == "test timeout"
        assert not session.is_active()

    asyncio.run(exercise())


def _progress_action_card() -> dict:
    revision = 4
    progress_id = "progress:session-test:T001:4"
    return {
        "id": progress_id,
        "revision": revision,
        "task_id": "T001",
        "iai": {
            "widget_contract": {
                "widget_id": progress_id,
                "actions": [
                    {
                        "id": action,
                        "task_id": "T001",
                        "snapshot_revision": revision,
                    }
                    for action in ("abort", "suggest", "request_details")
                ],
            },
        },
    }


def _session_progress_card(revision: int, *, detail: bool = False) -> dict:
    progress_id = (
        f"progress-detail:progress:session-test:T001:4:4:focus-{revision}"
        if detail
        else f"progress:session-test:T001:{revision}"
    )
    return {
        "id": progress_id,
        "revision": revision,
        "iai": {
            "widget_contract": {
                "widget_type": (
                    "progress_detail_report" if detail else "progress_timeline"
                ),
            },
        },
    }


def _append_progress_card(session: _TaskSession, card: dict) -> None:
    session.append_event({
        "type": "human_response",
        "content": "Progress",
        "progress_card": card,
    })


def _progress_action_return(action: str, values: dict) -> dict:
    return {
        "progress_id": "progress:session-test:T001:4",
        "task_id": "T001",
        "snapshot_revision": 4,
        "action": action,
        "values": values,
    }


def test_progress_action_authorization_accepts_confirmed_abort() -> None:
    error = _validate_progress_action_authorization(
        _progress_action_card(),
        _progress_action_return("abort", {"confirmed": True}),
        {"action": "abort", "confirmed": True},
    )

    assert error is None


@pytest.mark.parametrize(
    ("action", "values", "host_action"),
    [
        (
            "suggest",
            {"message": "Continue"},
            {"action": "suggest", "message": "Continue"},
        ),
        (
            "request_details",
            {"selected_option": {"value": "milestone-evidence"}},
            {"action": "request_details", "focus": "achievement"},
        ),
    ],
)
def test_progress_action_authorization_accepts_matching_non_destructive_action(
    action: str,
    values: dict,
    host_action: dict,
) -> None:
    error = _validate_progress_action_authorization(
        _progress_action_card(),
        _progress_action_return(action, values),
        host_action,
    )

    assert error is None


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("progress_id", "progress:other", "identity does not match"),
        ("task_id", "T999", "task identity does not match"),
        ("snapshot_revision", 3, "revision does not match"),
    ],
)
def test_progress_action_authorization_rejects_stale_identity(
    field: str,
    value: object,
    expected: str,
) -> None:
    action_return = _progress_action_return("suggest", {"message": "Continue"})
    action_return[field] = value

    error = _validate_progress_action_authorization(
        _progress_action_card(),
        action_return,
    )

    assert expected in str(error)


def test_progress_action_authorization_rejects_unconfirmed_abort() -> None:
    error = _validate_progress_action_authorization(
        _progress_action_card(),
        _progress_action_return("abort", {}),
    )

    assert error == "abort action requires explicit confirmation"


def test_progress_action_authorization_rejects_l2_action_switch() -> None:
    error = _validate_progress_action_authorization(
        _progress_action_card(),
        _progress_action_return("suggest", {"message": "Continue"}),
        {"action": "abort", "confirmed": True},
    )

    assert error == "resolved host action does not match the submitted action"


def test_progress_action_authorization_requires_l2_abort_confirmation() -> None:
    error = _validate_progress_action_authorization(
        _progress_action_card(),
        _progress_action_return("abort", {"confirmed": True}),
        {"action": "abort"},
    )

    assert error == "resolved abort action requires explicit confirmation"


def test_superseded_overview_rejects_abort_but_allows_suggest_and_details() -> None:
    session = _TaskSession("session-test")
    old_card = _session_progress_card(4)
    latest_card = _session_progress_card(5)
    _append_progress_card(session, old_card)
    _append_progress_card(session, latest_card)

    assert session.progress_overview_action_is_superseded(old_card["id"], "abort")
    assert not session.progress_overview_action_is_superseded(old_card["id"], "suggest")
    assert not session.progress_overview_action_is_superseded(
        old_card["id"],
        "request_details",
    )
    assert not session.progress_overview_action_is_superseded(
        latest_card["id"],
        "suggest",
    )


def test_late_older_overview_does_not_supersede_newer_revision() -> None:
    session = _TaskSession("session-test")
    latest_card = _session_progress_card(6)
    late_card = _session_progress_card(5)
    _append_progress_card(session, latest_card)
    _append_progress_card(session, late_card)

    assert session.progress_overview_action_is_superseded(late_card["id"], "abort")
    assert not session.progress_overview_action_is_superseded(late_card["id"], "suggest")
    assert not session.progress_overview_action_is_superseded(
        latest_card["id"],
        "suggest",
    )


def test_suggestion_queues_original_text_and_selected_frozen_current(tmp_path) -> None:
    from copanion.tools.progress import ResearchProgressSnapshotBuilder

    agent = SimpleNamespace(
        _session_id="session-test",
        _exec_ctx=SimpleNamespace(workspace_root=str(tmp_path), task_id="T001"),
    )
    queued = []
    agent.steer = lambda message, **kwargs: queued.append((message, kwargs))
    builder = ResearchProgressSnapshotBuilder(agent)
    progress = tmp_path / "progress"
    progress.mkdir()
    report = {"stage": "research-result-analysis", "milestone": {"description": "old finding"}}
    (progress / "current.json").write_text(json.dumps(report))
    snapshot = builder.build(task="research", step=1, elapsed=600, milestone="", revision=4)
    (progress / "current.json").write_text(json.dumps({"stage": "research-paper-draft"}))
    builder.build(task="research", step=2, elapsed=1200, milestone="", revision=5)
    reporter = SimpleNamespace(progress_manager=SimpleNamespace(snapshot_builder=builder))
    raw = "  请比较这个 baseline。\n保留原设定。  "
    card = _progress_action_card()
    card["source_snapshot_id"] = snapshot["snapshot_id"]
    card["iai"]["report_text"] = "## Milestone\nSelected report's full Markdown."
    card["iai"]["generated_widget"] = {"title": "Selected findings"}
    action = _progress_action_return("suggest", {"message": raw})
    ack = server._queue_progress_suggestion(agent, reporter, card, action)
    payload = json.loads(queued[0][0].split("\n\n", 1)[1])
    assert payload["user_message"] == raw
    assert payload["current"] == report
    assert payload["source_snapshot_id"] == snapshot["snapshot_id"]
    assert payload["snapshot_created_at"]
    assert queued[0][1] == {"source": "iai_progress"}
    assert payload["report"]["text"] == card["iai"]["report_text"]
    assert payload["report"]["id"] == card["id"]
    assert ack["message"] == raw
    assert ack["report_reference"] == {"id": card["id"], "title": "Selected findings"}
    assert ack["steering_id"]
    # Detail cards keep the same source snapshot, too.
    card["id"] = action["progress_id"] = "detail-card"
    card["iai"]["report_text"] = "Specific detail answer, not the original overview."
    server._queue_progress_suggestion(agent, reporter, card, action)
    assert json.loads(queued[1][0].split("\n\n", 1)[1])["current"] == report
    assert json.loads(queued[1][0].split("\n\n", 1)[1])["report"]["text"] == card["iai"]["report_text"]
    card["source_snapshot_id"] = "missing-snapshot"
    with pytest.raises(ValueError, match="original snapshot is unavailable"):
        server._queue_progress_suggestion(agent, reporter, card, action)
    assert len(queued) == 2


@pytest.mark.parametrize("message", ["", "  ", None, 123, "x" * 2001])
def test_suggestion_rejects_invalid_raw_text(message) -> None:
    assert _validate_progress_action_authorization(
        _progress_action_card(), _progress_action_return("suggest", {"message": message})
    )


def test_detail_card_actions_are_not_superseded_by_newer_overview() -> None:
    session = _TaskSession("session-test")
    detail_card = _session_progress_card(1, detail=True)
    _append_progress_card(session, detail_card)
    _append_progress_card(session, _session_progress_card(8))

    assert not session.progress_overview_action_is_superseded(
        detail_card["id"],
        "abort",
    )
    assert not session.progress_overview_action_is_superseded(
        detail_card["id"],
        "suggest",
    )


def test_task_session_broadcast_reports_buffered_without_subscribers() -> None:
    session = _TaskSession("session-test")

    outcome = asyncio.run(session.broadcast({"type": "human_response"}))

    assert outcome == {
        "buffered": True,
        "subscriber_count": 0,
        "delivered_count": 0,
        "failed_count": 0,
    }
    assert len(session.events) == 1


def test_task_session_broadcast_reports_live_delivery() -> None:
    session = _TaskSession("session-test")
    websocket = _WebSocket()
    session.subscribers.add(websocket)

    outcome = asyncio.run(session.broadcast({"type": "human_response"}))

    assert outcome == {
        "buffered": True,
        "subscriber_count": 1,
        "delivered_count": 1,
        "failed_count": 0,
    }
    assert websocket.events[0]["session_id"] == "session-test"
    assert websocket.events[0]["seq"] == 1


def test_task_session_distinguishes_terminal_delivery_from_active_work() -> None:
    session = _TaskSession("session-test")
    asyncio.run(session.broadcast({"type": "thinking"}))
    assert session.terminal_event_delivered() is False

    asyncio.run(session.broadcast({"type": "final_result", "content": "done"}))
    assert session.terminal_event_delivered() is True


def test_budget_exhausted_result_is_terminal_and_replayable(tmp_path) -> None:
    session = _TaskSession("session-test", stream_id="stable-stream")
    asyncio.run(session.broadcast({
        "type": "final_result",
        "reason": "time_budget_exhausted_incomplete",
        "success": False,
        "content": "Required stages remain unfinished.",
    }))

    server._persist_terminal_session_sync(session, session.events[-1], tmp_path)
    restored = server._load_terminal_session_sync("session-test", tmp_path)

    assert session.terminal_event_delivered() is True
    assert restored is not None
    assert restored.events[-1]["type"] == "final_result"
    assert restored.events[-1]["success"] is False
    assert restored.events[-1]["reason"] == "time_budget_exhausted_incomplete"


def test_task_session_broadcast_reports_failed_delivery() -> None:
    session = _TaskSession("session-test")
    session.subscribers.add(_FailingWebSocket())

    outcome = asyncio.run(session.broadcast({"type": "human_response"}))

    assert outcome == {
        "buffered": True,
        "subscriber_count": 1,
        "delivered_count": 0,
        "failed_count": 1,
    }
    assert session.subscribers == set()


def test_replacement_task_session_continues_event_sequence() -> None:
    first = _TaskSession("session-test")
    asyncio.run(first.broadcast({"type": "final_result"}))
    replacement = _TaskSession("session-test", next_seq=first._next_seq)

    asyncio.run(replacement.broadcast({"type": "task_started"}))

    assert replacement.events[0]["seq"] == 2


def test_active_workflow_event_promotes_react_executor_status() -> None:
    status = {
        "workflow": {"id": "auto-research", "goal": "research"},
        "steps": [
            {"step_id": "scope", "status": "done", "label": "Scope"},
            {"step_id": "search", "status": "doing", "label": "Search"},
        ],
        "progress": {"completed": 1, "total": 2},
    }
    agent = SimpleNamespace(
        skill_executor=SimpleNamespace(get_active_workflow_status=lambda: status)
    )

    available, event = _active_workflow_event(agent)

    assert available is True
    assert event is not None
    assert event["type"] == "workflow_status"
    assert event["steps"] == status["steps"]
    assert event["workflow_shape"]


def test_active_workflow_event_distinguishes_empty_from_unavailable() -> None:
    empty_agent = SimpleNamespace(
        skill_executor=SimpleNamespace(get_active_workflow_status=lambda: {})
    )
    failing_agent = SimpleNamespace(
        skill_executor=SimpleNamespace(
            get_active_workflow_status=lambda: (_ for _ in ()).throw(
                RuntimeError("transient lookup failure")
            )
        )
    )
    malformed_agent = SimpleNamespace(
        skill_executor=SimpleNamespace(
            get_active_workflow_status=lambda: {"workflow": {"id": "bad"}, "steps": "bad"}
        )
    )
    non_mapping_agent = SimpleNamespace(
        skill_executor=SimpleNamespace(get_active_workflow_status=lambda: [])
    )

    assert _active_workflow_event(empty_agent) == (True, None)
    assert _active_workflow_event(failing_agent) == (False, None)
    assert _active_workflow_event(malformed_agent) == (False, None)
    assert _active_workflow_event(non_mapping_agent) == (False, None)


def test_task_session_status_snapshot_reports_truncated_running_children() -> None:
    session = _TaskSession("session-test")
    session.workspace_path = "sessions/session-test/workspaces/T001"
    session.append_event({
        "type": "plan_update",
        "plan": {"goal": "research", "steps": [{"status": "doing"}]},
    })
    for index in range(40):
        session.append_event({
            "type": "subagent_progress",
            "child_id": f"child-{index}",
            "label": f"branch {index}",
            "phase": "searching",
            "status": "running",
        })
    session.append_event({
        "type": "workflow_status",
        "workflow": {"id": "auto-research", "goal": "research"},
        "steps": [
            {"step_id": "scope", "status": "done", "label": "Scope"},
            {"step_id": "search", "status": "doing", "label": "Search"},
        ],
        "progress": {"completed": 1, "total": 2},
    })
    workflow_shape = session._latest_workflow["workflow_shape"]
    session.append_event({
        "type": "subagent_progress",
        "child_id": "workflow-child",
        "label": "workflow branch",
        "phase": "searching",
        "status": "running",
        "depth": 1,
        "workflow_capable": True,
        "workflow_shape": workflow_shape,
        "workflow_statuses": ["done", "doing"],
        "completed": 1,
        "total": 2,
    })
    session.append_event({
        "type": "subagent_progress",
        "child_id": "child-1",
        "label": "branch 1",
        "phase": "screening",
        "status": "running",
    })
    for index in range(40):
        session.append_event({
            "type": "subagent_progress",
            "child_id": f"done-{index}",
            "label": f"done branch {index}",
            "phase": "complete",
            "status": "completed",
            "depth": 1,
            "workflow_shape": workflow_shape,
            "workflow_statuses": ["done", "done"],
            "completed": 2,
            "total": 2,
        })

    snapshot = session.status_snapshot()

    assert snapshot["plan"]["goal"] == "research"
    assert snapshot["workspace_path"] == "sessions/session-test/workspaces/T001"
    assert snapshot["workflow"]["workflow_shape"] == workflow_shape
    assert snapshot["workflow"]["steps"][1]["step_id"] == "search"
    assert len(snapshot["subagents"]) == 32
    assert len(snapshot["completed_workflows"]) == 32
    assert snapshot["completed_workflows"][-1]["child_id"] == "done-39"
    assert snapshot["subagents_truncated"] is True
    running = {
        item["child_id"]: item
        for item in snapshot["subagents"]
        if item["status"] == "running"
    }
    assert set(running) == {
        "child-1",
        "workflow-child",
        *(f"child-{index}" for index in range(10, 40)),
    }
    assert running["child-1"]["phase"] == "screening"
    assert running["workflow-child"]["workflow_statuses"] == ["done", "doing"]
    assert running["workflow-child"]["workflow_shape"] == workflow_shape
    assert all("seq" not in item and "session_id" not in item for item in snapshot["subagents"])


def test_workflow_clear_reveals_latest_ordinary_plan() -> None:
    session = _TaskSession("session-test")
    session.append_event({
        "type": "workflow_status",
        "workflow": {"id": "auto-research"},
        "steps": [{"step_id": "scope", "status": "doing"}],
    })
    assert session.status_snapshot()["workflow"] is not None

    session.append_event({
        "type": "plan_update",
        "plan": {"goal": "new ordinary plan", "steps": [{"status": "doing"}]},
    })
    assert session.status_snapshot()["workflow"] is not None
    shape = session.status_snapshot()["workflow"]["workflow_shape"]
    session.append_event({
        "type": "subagent_progress",
        "child_id": "completed-child",
        "status": "completed",
        "depth": 1,
        "workflow_shape": shape,
        "workflow_statuses": ["done"],
        "completed": 1,
    })
    assert session.status_snapshot()["completed_workflows"]

    session.append_event({"type": "workflow_status", "clear": True})

    assert session.status_snapshot()["workflow"] is None
    assert session.status_snapshot()["completed_workflows"] == []
    assert session.status_snapshot()["plan"]["goal"] == "new ordinary plan"


def test_ordered_side_channel_drains_worker_event_before_terminal() -> None:
    async def exercise() -> list[str]:
        delivered = []

        async def deliver(event: dict) -> None:
            delivered.append(event["type"])

        channel = OrderedSideChannel(deliver)
        worker = threading.Thread(
            target=lambda: channel.emit({"type": "subagent_progress"})
        )
        worker.start()
        while worker.is_alive():
            await asyncio.sleep(0)
        worker.join()
        await channel.close()
        delivered.append("aborted")
        return delivered

    assert asyncio.run(exercise()) == ["subagent_progress", "aborted"]


def test_ordered_side_channel_close_survives_caller_cancellation() -> None:
    async def exercise() -> None:
        delivery_started = asyncio.Event()
        release_delivery = asyncio.Event()

        async def deliver(_event: dict) -> None:
            delivery_started.set()
            await release_delivery.wait()

        channel = OrderedSideChannel(deliver)
        channel.emit({"type": "subagent_progress"})
        first_close = asyncio.create_task(channel.close())
        await delivery_started.wait()
        first_close.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first_close

        release_delivery.set()
        await channel.close()

        assert channel._worker.done()
        assert channel._queue.empty()
        assert channel._queue._unfinished_tasks == 0

    asyncio.run(exercise())


def test_finish_task_session_orders_progress_before_terminal() -> None:
    async def exercise() -> tuple[list[str], bool]:
        session = _TaskSession("session-test")

        async def deliver(event: dict) -> None:
            await session.broadcast(event)

        channel = OrderedSideChannel(deliver)
        channel.emit({"type": "subagent_progress", "child_id": "child"})
        await _finish_task_session(
            session,
            channel,
            {"type": "aborted", "message": "stopped"},
            persist_terminal=False,
        )
        return [event["type"] for event in session.events], session.completed

    assert asyncio.run(exercise()) == (
        ["subagent_progress", "aborted"],
        True,
    )


def test_terminal_session_survives_process_state_loss(tmp_path) -> None:
    original = _TaskSession("session-test", stream_id="stable-stream")
    original.workspace_path = "sessions/session-test/workspaces/T001"
    asyncio.run(original.broadcast({"type": "final_result", "content": "done"}))
    original.mark_completed()

    server._persist_terminal_session_sync(
        original,
        original.events[-1],
        tmp_path,
    )
    restored = server._load_terminal_session_sync("session-test", tmp_path)

    assert restored is not None
    assert restored.stream_id == "stable-stream"
    assert restored._next_seq == original._next_seq
    assert restored.events == original.events[-1:]
    assert restored.workspace_path == "sessions/session-test/workspaces/T001"
    assert restored.completed is True
    assert restored.resolve_replay_cursor("stable-stream", 0) == (0, False)


def test_progress_cards_survive_process_state_loss(tmp_path) -> None:
    original = _TaskSession("session-test", stream_id="old-stream")
    timestamps = {
        "progress:one": "2026-08-24T02:34:00+00:00",
        "progress:two": "2026-08-24T02:35:00+00:00",
    }
    for progress_id, timestamp in timestamps.items():
        asyncio.run(original.broadcast({
            "type": "human_response",
            "content": "Progress",
            "timestamp": timestamp,
            "progress_card": {"id": progress_id, "revision": 1},
        }))
    original.resolve_progress_card("progress:one")
    server._persist_progress_card_state_sync(original, tmp_path)

    restored = _TaskSession("session-test", stream_id="new-stream")
    loaded = server._load_progress_card_state_sync(restored, tmp_path)

    assert loaded == 2
    assert restored.unresolved_progress_card("progress:one") is None
    assert restored.unresolved_progress_card("progress:two")["id"] == "progress:two"
    events = restored.progress_card_restore_events([])
    assert [event["progress_card"]["id"] for event in events] == ["progress:two"]
    assert events[0]["timestamp"] == timestamps["progress:two"]
    assert events[0]["session_id"] == "session-test"
    assert "seq" not in events[0]
    assert "stream_id" not in events[0]


def test_progress_card_persistence_serializes_snapshots(tmp_path, monkeypatch) -> None:
    session = _TaskSession("session-test", stream_id="stable-stream")
    first_started = threading.Event()
    release_first = threading.Event()
    writes: list[list[str]] = []
    original_write = server._persist_progress_card_state_sync

    def delayed_write(target_session, base_path=None):
        writes.append([
            event["progress_card"]["id"]
            for event in target_session._progress_card_history.values()
        ])
        if len(writes) == 1:
            first_started.set()
            assert release_first.wait(timeout=2)
        original_write(target_session, base_path)

    monkeypatch.setattr(server, "_persist_progress_card_state_sync", delayed_write)

    async def exercise() -> None:
        await session.broadcast({
            "type": "human_response",
            "content": "Progress one",
            "progress_card": {"id": "progress:one", "revision": 1},
        })
        first = asyncio.create_task(
            server._persist_progress_card_state(session, tmp_path)
        )
        while not first_started.is_set():
            await asyncio.sleep(0)

        await session.broadcast({
            "type": "human_response",
            "content": "Progress two",
            "progress_card": {"id": "progress:two", "revision": 2},
        })
        session.resolve_progress_card("progress:one")
        second = asyncio.create_task(
            server._persist_progress_card_state(session, tmp_path)
        )
        await asyncio.sleep(0)
        assert writes == [["progress:one"]]

        release_first.set()
        await asyncio.gather(first, second)

    asyncio.run(exercise())

    assert writes == [
        ["progress:one"],
        ["progress:one", "progress:two"],
    ]
    restored = _TaskSession("session-test", stream_id="restored-stream")
    assert server._load_progress_card_state_sync(restored, tmp_path) == 2
    assert restored.unresolved_progress_card("progress:one") is None
    assert restored.unresolved_progress_card("progress:two") is not None


def test_expired_terminal_session_is_not_restored(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(server._TaskSession, "COMPLETED_TTL_SECONDS", 10)
    original = _TaskSession("session-test", stream_id="stable-stream")
    asyncio.run(original.broadcast({"type": "aborted", "message": "stopped"}))
    server._persist_terminal_session_sync(original, original.events[-1], tmp_path)
    path = server._terminal_session_path("session-test", tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["saved_at"] = time.time() - 11
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert server._load_terminal_session_sync("session-test", tmp_path) is None
    assert not path.exists()


def test_starting_new_task_can_clear_terminal_snapshot(tmp_path) -> None:
    original = _TaskSession("session-test", stream_id="stable-stream")
    asyncio.run(original.broadcast({"type": "final_result", "content": "old"}))
    server._persist_terminal_session_sync(original, original.events[-1], tmp_path)

    server._clear_terminal_session_sync("session-test", tmp_path)

    assert server._load_terminal_session_sync("session-test", tmp_path) is None


def test_api_no_browser_mode_skips_playwright(monkeypatch) -> None:
    async def fail_browser_launch(**_kwargs):
        raise AssertionError("Playwright must not launch when browser tools are disabled")

    monkeypatch.setattr(server, "create_browser_context", fail_browser_launch)
    settings = SimpleNamespace(browser_enabled=False)

    result = asyncio.run(server._initialize_api_browser(settings))

    assert result == (None, None, None)


def test_refresh_session_workspace_records_safe_relative_path(tmp_path) -> None:
    workspace = tmp_path / "sessions" / "session-test" / "workspaces" / "T001"
    workspace.mkdir(parents=True)
    session = _TaskSession("session-test")
    agent = SimpleNamespace(context=SimpleNamespace(
        get_environment_state=lambda key: str(workspace) if key == "active_workspace" else None
    ))

    result = server._refresh_session_workspace(session, agent, tmp_path)

    assert result == "sessions/session-test/workspaces/T001"
    assert session.status_snapshot()["workspace_path"] == result


def test_workspace_relative_to_base_rejects_outside_path(tmp_path) -> None:
    outside = tmp_path.parent / "outside-workspace"

    assert server._workspace_relative_to_base(outside, tmp_path) is None


def test_terminal_snapshot_pruning_bounds_age_and_count(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(server._TaskSession, "COMPLETED_TTL_SECONDS", 10)
    paths = []
    for index in range(3):
        session = _TaskSession(f"session-{index}", stream_id=f"stream-{index}")
        asyncio.run(session.broadcast({"type": "final_result", "content": str(index)}))
        server._persist_terminal_session_sync(session, session.events[-1], tmp_path)
        paths.append(server._terminal_session_path(session.session_id, tmp_path))
    now = time.time()
    paths[0].touch()
    paths[1].touch()
    paths[2].touch()
    os.utime(paths[0], (now - 20, now - 20))
    os.utime(paths[1], (now - 2, now - 2))
    os.utime(paths[2], (now - 1, now - 1))

    removed = server._prune_terminal_sessions_sync(tmp_path, max_snapshots=1)

    assert removed == 2
    assert not paths[0].exists()
    assert not paths[1].exists()
    assert paths[2].exists()


def test_invalid_terminal_snapshot_is_deleted(tmp_path) -> None:
    path = server._terminal_session_path("session-test", tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("{invalid", encoding="utf-8")

    assert server._load_terminal_session_sync("session-test", tmp_path) is None
    assert not path.exists()


def test_terminal_snapshot_directory_cannot_escape_base(tmp_path) -> None:
    sessions = tmp_path / "sessions"
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    sessions.mkdir()
    outside.mkdir()
    (sessions / ".websocket-terminal").symlink_to(outside, target_is_directory=True)

    assert server._terminal_session_path("session-test", tmp_path) is None
