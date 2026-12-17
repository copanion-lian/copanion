"""Round analysis reports replace the per-hypothesis output contract."""
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


V = load('analysis_record_validator', 'skills/research-result-analysis/scripts/validate_completion.py')


@pytest.fixture
def study(tmp_path):
    subprocess.run(['git', 'init', '-q', str(tmp_path)], check=True)
    subprocess.run(['git', '-C', str(tmp_path), '-c', 'user.name=Test',
                    '-c', 'user.email=test@example.com', 'commit', '--allow-empty', '-qm', 'init'], check=True)
    commit = subprocess.check_output(['git', '-C', str(tmp_path), 'rev-parse', 'HEAD'], text=True).strip()
    attempt = tmp_path / 'attempts/A1'
    (attempt / 'experiment/analysis').mkdir(parents=True)
    (attempt / 'analysis').mkdir()
    (attempt / 'experiment/design').mkdir()
    (attempt / 'experiment/design/experiment_contract.json').write_text(json.dumps({'hypotheses': [{'id': 'H1', 'hypothesis': 'A useful question'}]}))
    (tmp_path / 'attempts/attempts.json').write_text(json.dumps({'active_attempt_id': 'A1'}))
    (attempt / 'analysis/AN001.md').write_text('# Analysis AN001\n\nE1 gives a negative result. Try a controlled comparison.\n')
    record = {'schema_version': 2, 'analysis_id': 'AN001',
              'markdown_path': 'analysis/AN001.md', 'git_commit': commit}
    (attempt / 'experiment/analysis/analysis.json').write_text(json.dumps({"analyses": [record]}))
    return tmp_path, attempt, record


def test_record_and_report_pass_without_old_hypothesis_json(study):
    _, attempt, _ = study
    assert V.validate_workspace(attempt) == []


@pytest.mark.parametrize('field,value', [
    ('analysis_id', '../escape'), ('analysis_id', []),
    ('markdown_path', '/tmp/report.md'), ('markdown_path', 'analysis/missing.md'),
    ('git_commit', 'HEAD'), ('git_commit', '0' * 40),
])
def test_invalid_record_is_rejected(study, field, value):
    _, attempt, record = study
    record[field] = value
    (attempt / 'experiment/analysis/analysis.json').write_text(json.dumps({"analyses": [record]}))
    assert V.validate_workspace(attempt)


@pytest.mark.parametrize('damage', ['missing', 'empty', 'heading', 'escape'])
def test_report_is_required_and_bound_to_identity(study, damage):
    root, attempt, _ = study
    report = attempt / 'analysis/AN001.md'
    if damage == 'missing':
        report.unlink()
    elif damage == 'empty':
        report.write_text('')
    elif damage == 'heading':
        report.write_text('# Analysis AN002\nWrong identity')
    else:
        report.unlink()
        outside = root / 'outside.md'
        outside.write_text('# Analysis AN001\nOutside attempt')
        report.symlink_to(outside)
    assert V.validate_workspace(attempt)






def test_registry_preserves_multiple_rounds_and_rejects_duplicate_ids(study):
    root, attempt, record = study
    second = {**record, 'analysis_id': 'AN002', 'markdown_path': 'analysis/AN002.md'}
    (attempt / 'analysis/AN002.md').write_text('# Analysis AN002\n\nReassess AN001 using E2.')
    path = attempt / 'experiment/analysis/analysis.json'
    path.write_text(json.dumps({'schema_version': 2, 'analyses': [record, second]}))
    assert V.validate_workspace(attempt) == []
    path.write_text(json.dumps({'schema_version': 2, 'analyses': [record, record]}))
    assert any('duplicate analysis_id' in error for error in V.validate_workspace(attempt))


@pytest.mark.parametrize('records', [[], {}, None, [None]])
def test_registry_requires_analysis_objects(study, records):
    _, attempt, _ = study
    (attempt / 'experiment/analysis/analysis.json').write_text(json.dumps({'schema_version': 2, 'analyses': records}))
    assert V.validate_workspace(attempt)
