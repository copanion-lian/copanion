"""POST /context/clear must not empty the context a running task is using."""

from types import SimpleNamespace

from fastapi.testclient import TestClient

from copanion.api import server


def _app_with_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "get_settings", lambda: SimpleNamespace(file_base_path=str(tmp_path)))
    app = server.create_app()
    cleared = []
    app.state.shared["components"] = SimpleNamespace(
        agent=SimpleNamespace(clear_context=lambda: cleared.append(True))
    )
    return app, cleared


def test_clear_is_refused_while_a_task_runs(tmp_path, monkeypatch):
    app, cleared = _app_with_agent(tmp_path, monkeypatch)
    session = server._TaskSession("busy")
    session.task = SimpleNamespace(done=lambda: False)
    app.state.shared["task_sessions"]["busy"] = session

    response = TestClient(app).post("/context/clear")

    assert response.status_code == 409
    assert "running" in response.json()["detail"]
    assert cleared == []


def test_clear_works_once_the_task_has_ended(tmp_path, monkeypatch):
    app, cleared = _app_with_agent(tmp_path, monkeypatch)
    session = server._TaskSession("done")
    session.task = SimpleNamespace(done=lambda: True)
    app.state.shared["task_sessions"]["done"] = session

    response = TestClient(app).post("/context/clear")

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert cleared == [True]
