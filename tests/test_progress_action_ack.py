"""Exercise the nested WebSocket action handler without starting a task server."""

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["request_details", "abort", "suggest"])
async def test_action_ack_has_no_obsolete_iai_result(action):
    source = Path(__file__).resolve().parents[1] / "src/copanion/api/server.py"
    tree = ast.parse(source.read_text())
    handler = next(node for node in ast.walk(tree)
                   if isinstance(node, ast.AsyncFunctionDef)
                   and node.name == "resolve_progress_action")
    session = SimpleNamespace(
        broadcast=AsyncMock(), is_active=lambda: True,
        resolve_progress_card=Mock(), _progress_action_tasks={"key": object()},
    )
    manager = SimpleNamespace(
        resolve_action=AsyncMock(return_value={"host_action": {"action": action}}),
        schedule_details=Mock(return_value="detail-1"),
    )
    namespace = {
        "_TaskSession": object, "Any": object,
        "agent": SimpleNamespace(abort=Mock()),
        "_validate_progress_action_authorization": Mock(return_value=None),
        "_persist_progress_card_state": AsyncMock(),
        "logger": Mock(), "shared_state": {"task_sessions": {}},
        "_queue_progress_suggestion": Mock(return_value={
            "steering_id": "steer-1", "message": "Original suggestion",
            "report_reference": {"id": "report-1", "title": "Finding"},
        }),
    }
    exec(compile(ast.Module(body=[handler], type_ignores=[]), str(source), "exec"), namespace)
    await namespace["resolve_progress_action"](
        session, SimpleNamespace(progress_manager=manager), {"id": "report-1"},
        {"action": action, "progress_id": "report-1", "snapshot_revision": 1}, "key",
    )
    expected = {
        "type": "progress_action_received", "action": action, "progress_id": "report-1",
    }
    if action == "request_details":
        expected["detail_progress_id"] = "detail-1"
        manager.schedule_details.assert_called_once()
    elif action == "abort":
        namespace["agent"].abort.assert_called_once()
    else:
        namespace["_queue_progress_suggestion"].assert_called_once()
        expected.update(namespace["_queue_progress_suggestion"].return_value)
        manager.resolve_action.assert_not_awaited()
    session.broadcast.assert_awaited_once_with(expected)
    assert session._progress_action_tasks == {}
