from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import copanion.api.server as server


def test_delete_removes_only_selected_session_and_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "get_settings", lambda: SimpleNamespace(file_base_path=str(tmp_path)))
    target = tmp_path / "sessions" / "selected"
    target.mkdir(parents=True)
    (target / "paper.txt").write_text("paper")
    neighbor = tmp_path / "sessions" / "neighbor"
    neighbor.mkdir()
    (neighbor / "keep.txt").write_text("keep")
    (target / "linked-folder").symlink_to(neighbor, target_is_directory=True)
    snapshots = [server._terminal_session_path("selected", tmp_path),
                 server._progress_card_state_path("selected", tmp_path)]
    for path in snapshots:
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}")
    app = server.create_app()
    client = TestClient(app)
    assert client.delete("/sessions/selected").status_code == 400
    assert target.exists()
    response = client.delete("/sessions/selected?confirmed=true")
    assert response.status_code == 200
    assert not target.exists()
    assert (neighbor / "keep.txt").read_text() == "keep"
    assert all(not path.exists() for path in snapshots)
    assert client.delete("/sessions/selected?confirmed=true").status_code == 200


@pytest.mark.parametrize("kind", ["task", "action", "publication", "background"])
def test_delete_rejects_running_work(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(server, "get_settings", lambda: SimpleNamespace(file_base_path=str(tmp_path)))
    app = server.create_app()
    session = server._TaskSession("busy")
    pending = SimpleNamespace(done=lambda: False)
    if kind == "task":
        session.task = pending
    if kind == "action":
        session._progress_action_tasks["action"] = pending
    app.state.shared["task_sessions"]["busy"] = session
    app.state.shared["components"] = SimpleNamespace(agent=SimpleNamespace(
        _session_id="busy", _bg_tasks=[pending] if kind == "background" else [],
        _progress_reporter=SimpleNamespace(progress_manager=SimpleNamespace(
            publication_pending=kind == "publication")),
    ))
    assert TestClient(app).delete("/sessions/busy?confirmed=true").status_code == 409
    assert app.state.shared["task_sessions"]["busy"] is session


@pytest.mark.parametrize("session_id", ["../outside", ".websocket-terminal", "", "a/b"])
def test_delete_rejects_unsafe_ids(tmp_path, session_id):
    with pytest.raises(HTTPException) as error:
        server._delete_session_files(str(tmp_path), session_id)
    assert error.value.status_code == 400


def test_delete_rejects_symlink_target(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (sessions / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(HTTPException):
        server._delete_session_files(str(tmp_path), "linked")
    assert outside.exists()
