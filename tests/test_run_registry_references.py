"""Completed run IDs must reference the active Attempt's design registries."""
import json

import pytest

import importlib.util
from pathlib import Path
import subprocess

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/research-experiment-run/scripts/validate_completion.py'
spec = importlib.util.spec_from_file_location('run_registry_validator', SCRIPT)
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def active(root):
    return root / 'attempts/A1'


@pytest.fixture
def setup(tmp_path):
    attempt = active(tmp_path)
    code = attempt / 'code'
    (code / 'metrics').mkdir(parents=True)
    (code / 'metrics/registry.py').write_text("import json\ndef quality(path): return json.load(open(path))['quality']\nMETRICS={'quality': quality}\n")
    subprocess.run(['git', 'init', '-q', str(code)], check=True)
    subprocess.run(['git', '-C', str(code), '-c', 'user.name=Test', '-c',
                    'user.email=test@example.com', 'commit', '--allow-empty', '-qm', 'init'], check=True)
    commit = subprocess.check_output(['git', '-C', str(code), 'rev-parse', 'HEAD'], text=True).strip()
    write(attempt / 'experiment/design/datasets.json', {'datasets': [{'dataset_id': 'D1'}]})
    write(attempt / 'experiment/design/methods.json', {'methods': [{'method_id': 'M1'}]})
    write(attempt / 'experiment/implementation/methods.json',
          {'methods': [{'method_id': 'M1', 'status': 'success', 'git_commit': commit}]})
    write(attempt / 'runs/result.json', {'quality': .7})
    (attempt / 'runs/result.log').write_text('Completed successfully.')
    row = {'run_name': 'one', 'dataset_id': 'D1', 'dataset_name': 'data',
           'method_id': 'M1', 'method_name': 'method', 'run_index': 1,
           'status': 'success', 'method_git_commit': commit, 'description': 'Completed',
           'result_path': 'runs/result.json', 'log_path': 'runs/result.log',
           'metrics': [{'metric_id': 'quality', 'metric_name': 'quality', 'reported_value': .7}]}
    write(attempt / 'experiment/run/E1.json', {'schema_version': 2, 'experiment_id': 'E1',
                                             'experiment_name': 'main', 'runs': [row]})
    return tmp_path


def validate(root):
    return validator.validate_workspace(active(root))


@pytest.mark.parametrize('field', ['dataset_id', 'method_id'])
def test_run_requires_registered_id(setup, field):
    root = setup
    assert validate(root) == []
    path = active(root) / 'experiment/run/E1.json'
    document = json.loads(path.read_text())
    document['runs'][0][field] = 'UNKNOWN'
    write(path, document)
    assert any(field in error and 'not registered' in error for error in validate(root))


@pytest.mark.parametrize('collection', ['datasets', 'methods'])
@pytest.mark.parametrize('case', ['missing', 'invalid_json', 'invalid_list', 'invalid_id', 'empty'])
def test_registry_errors_block_completion(setup, collection, case):
    root = setup
    path = active(root) / f'experiment/design/{collection}.json'
    if case == 'missing':
        path.unlink()
    elif case == 'invalid_json':
        path.write_text('{broken')
    else:
        write(path, {collection: {} if case == 'invalid_list' else ([{}] if case == 'invalid_id' else [])})
    assert any(f'{collection}.json' in error for error in validate(root))


@pytest.mark.parametrize('status', ['fail', 'incomplete', 'running', None])
def test_only_successful_runs_can_be_registered(setup, status):
    root = setup
    assert validate(root) == []
    path = active(root) / 'experiment/run/E1.json'
    document = json.loads(path.read_text())
    document['runs'][0]['status'] = status
    write(path, document)
    errors = validate(root)
    assert any('Run records only accept successful experiments' in error and
               'Keep unsuccessful experiments in logs; do not register them as runs.' in error for error in errors)


def test_metric_values_are_recomputed_from_results(setup):
    root = setup
    path = active(root) / 'experiment/run/E1.json'
    document = json.loads(path.read_text())
    document['runs'][0]['metrics'][0]['reported_value'] = .9
    write(path, document)
    assert any('reported_value mismatch' in error for error in validate(root))


def test_method_version_can_differ_from_execution_head(setup):
    attempt = active(setup)
    code = attempt / 'code'
    original = subprocess.check_output(['git', '-C', str(code), 'rev-parse', 'HEAD'], text=True).strip()
    subprocess.run(['git', '-C', str(code), '-c', 'user.name=Test', '-c',
                    'user.email=test@example.com', 'commit', '--allow-empty', '-qm', 'other changes'], check=True)
    assert subprocess.check_output(['git', '-C', str(code), 'rev-parse', 'HEAD'], text=True).strip() != original
    assert validate(setup) == []


def test_method_version_must_match_implementation(setup):
    path = active(setup) / 'experiment/implementation/methods.json'
    document = json.loads(path.read_text())
    document['methods'][0]['git_commit'] = 'a' * 40
    write(path, document)
    assert any('must match the successful method implementation' in error for error in validate(setup))


def test_missing_method_implementation_is_rejected(setup):
    (active(setup) / 'experiment/implementation/methods.json').unlink()
    assert any('cannot read experiment/implementation/methods.json' in error for error in validate(setup))


def test_legacy_execution_commit_does_not_replace_method_version(setup):
    path = active(setup) / 'experiment/run/E1.json'
    document = json.loads(path.read_text())
    row = document['runs'][0]
    row['git_commit'] = row.pop('method_git_commit')
    write(path, document)
    assert any('method_git_commit' in error for error in validate(setup))


def test_artifacts_need_not_exist_at_method_commit(setup):
    attempt = active(setup)
    code = attempt / 'code'
    # Artifacts may be tracked after the method implementation was committed.
    write(code / 'results/result.json', {'quality': .7})
    (code / 'results/result.log').write_text('Completed successfully.')
    subprocess.run(['git', '-C', str(code), 'add', 'results'], check=True)
    subprocess.run(['git', '-C', str(code), '-c', 'user.name=Test', '-c',
                    'user.email=test@example.com', 'commit', '-qm', 'record results'], check=True)
    path = attempt / 'experiment/run/E1.json'
    document = json.loads(path.read_text())
    document['runs'][0].update(result_path='code/results/result.json', log_path='code/results/result.log')
    write(path, document)
    assert validate(setup) == []
