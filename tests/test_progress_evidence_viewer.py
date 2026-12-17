import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

import copanion.api.server as server
from copanion.tools.progress.context import ResearchProgressSnapshotBuilder


def test_evidence_endpoint_uses_bound_snapshot_and_paginates(tmp_path, monkeypatch):
    monkeypatch.setattr(server, 'get_settings', lambda: SimpleNamespace(file_base_path=str(tmp_path)))
    workspace = tmp_path / 'sessions/s1/workspaces/T001'
    (workspace / 'progress').mkdir(parents=True)
    (workspace / 'result.txt').write_text('frozen evidence ' * 3000)
    (workspace / 'progress/current.json').write_text(json.dumps({
        'schema_version': '2.0', 'stage': 'research-experiment-run',
        'milestone': {'description': 'Result', 'evidence_paths': ['result.txt']},
        'barriers': {'description': ''}, 'next_steps': {'description': ''},
    }))
    builder = ResearchProgressSnapshotBuilder(SimpleNamespace(
        _session_id='s1', _exec_ctx=SimpleNamespace(workspace_root=workspace, task_id='T001'),
    ))
    snapshot = builder.build(task='research', step=1, elapsed=1, milestone='', revision=1)
    (workspace / 'result.txt').write_text('LIVE CONTENT MUST NOT APPEAR')
    session = server._TaskSession('s1')
    session._progress_card_history['detail-card'] = {
        'type': 'human_response', 'progress_card': {
            'id': 'detail-card', 'source_snapshot_id': snapshot['snapshot_id'],
        },
    }
    server._persist_progress_card_state_sync(session, tmp_path)
    client = TestClient(server.create_app())  # Restores historical binding from disk.
    url = '/sessions/s1/progress/detail-card/evidence'
    first = client.get(url, params={'path': 'result.txt'})
    assert first.status_code == 200
    assert first.json()['content'] == ('frozen evidence ' * 3000)[:20000]
    assert first.json()['next_offset'] == 20000
    second = client.get(url, params={'path': 'result.txt', 'offset': 20000})
    assert second.json()['content'] == ('frozen evidence ' * 3000)[20000:40000]
    for path in ['../result.txt', '/etc/passwd', 'not-declared.txt']:
        assert client.get(url, params={'path': path}).status_code == 404
    assert client.get('/sessions/s2/progress/detail-card/evidence', params={'path': 'result.txt'}).status_code == 404
    assert client.get('/sessions/s1/progress/unknown/evidence', params={'path': 'result.txt'}).status_code == 404
    frozen = builder.snapshot_artifact_root(snapshot['snapshot_id']) / 'result.txt'
    frozen.unlink()
    frozen.symlink_to(workspace / 'result.txt')
    assert client.get(url, params={'path': 'result.txt'}).status_code == 404
