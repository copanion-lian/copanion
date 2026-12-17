"""Evaluation records preserve mode, repetition coverage and scorer versions."""
import importlib.util
import json
import subprocess
from pathlib import Path
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/m2_skills/4-research-method-evaluation/scripts/validate_completion.py'
spec = importlib.util.spec_from_file_location('draft_eval', SCRIPT)
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)
ANALYSIS_SCRIPT = SCRIPT.parents[2] / '5-research-result-analysis/scripts/validate_completion.py'
analysis_spec = importlib.util.spec_from_file_location('draft_analysis', ANALYSIS_SCRIPT)
analysis_validator = importlib.util.module_from_spec(analysis_spec)
analysis_spec.loader.exec_module(analysis_validator)



def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root.parents[1]), *args], text=True).strip()


@pytest.fixture
def evaluation(tmp_path):
    root = tmp_path / 'attempts/A1/experiment/E1'
    root.mkdir(parents=True)
    write(tmp_path / 'attempts/attempts.json', {'active_attempt_id': 'A1'})
    write(root.parent / 'experiment_plan.json', {'experiments': [{'experiment_id': 'E1', 'status': 'active'}]})
    scorer = root.parents[1] / 'code/metrics/registry.py'
    scorer.parent.mkdir(parents=True)
    scorer.write_text("import json\ndef score(path):\n    return json.load(open(path))['score']\nMETRICS={'Q1':score}\n")
    method = root.parents[1] / 'code/methods/m1.py'
    method.parent.mkdir()
    method.write_text('version = 1\n')
    git(root, 'init', '-q')
    git(root, 'add', 'code')
    git(root, '-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'evaluation')
    evaluator_commit = git(root, 'rev-parse', 'HEAD')
    method.write_text('version = 2\n')
    git(root, 'add', 'code')
    git(root, '-c', 'user.name=Test', '-c', 'user.email=test@example.com', 'commit', '-qm', 'method')
    method_commit = git(root, 'rev-parse', 'HEAD')
    config = {'device': 'cpu', 'repitition_time': 2, 'data_scale': 'fixed dev subset'}
    metric = {'metric_id': 'Q1', 'metric_name': 'quality'}
    write(root / 'design/experiments.json', {'experiment_id': 'E1', 'methods': [{'method_id': 'M1'}], 'datasets': [{'dataset_id': 'D1', 'dataset_name': 'data', 'metrics': [metric]}], 'implementation': {'status': 'success', 'implementation_paths': ['attempts/A1/code/metrics/registry.py']}, 'configuration': {'evaluation_git_commit': evaluator_commit, 'iteration': config, 'full': dict(config, repitition_time=3)}})
    write(root / 'design/methods.json', {'methods': [{'method_id': 'M1', 'method_name': 'method', 'status': 'active'}]})
    for kind, key, identity, commit in [('methods', 'method_id', 'M1', method_commit)]:
        write(root / f'implementation/{kind}.json', {kind: [{key: identity, 'status': 'success'}]})
    write(root / 'design/method/M1/M1.json', {'method_id': 'M1', 'versions': [{'version_id': 'M1-V1', 'status': 'active', 'version_git_commit': method_commit, 'parent_run_id': None}]})
    evidence = []
    for i in (1, 2):
        directory = f'attempts/A1/runs/{root.name}/M1/iteration/R001/D1/repeat_{i}'
        write(root.parents[3] / directory / 'result.json', {'score': i})
        evidence.append(directory)
    record = {'runs': [{'run_id': 'R001', 'version_id': 'M1-V1',
        'evaluation_type': 'iteration', 'version_git_commit': method_commit,
        'evaluation_git_commit': evaluator_commit,
        'evaluation_result': {'D1': {'Q1': [1, 2], 'evidence': evidence}}}]}
    write(root / 'run/M1.json', record)
    return root, record


def test_historical_scorer_and_distinct_commits(evaluation):
    root, _ = evaluation
    (root.parents[1] / 'code/metrics/registry.py').write_text('raise RuntimeError("mutable code must not be loaded")')
    assert validator.validate_workspace(root) == []


@pytest.mark.parametrize('mutation, expected', [
    ('missing', 'required datasets'),
    ('mode', 'arrays must match'), ('value', 'finite numbers'),
    ('commit', 'current implementation'),
    ('run_id', 'unique stable ID')])
def test_invalid_evaluations(evaluation, mutation, expected):
    root, record = evaluation
    run = record['runs'][0]
    result = run['evaluation_result']['D1']
    if mutation == 'missing': run['evaluation_result'].pop('D1')
    if mutation == 'duplicate': result['evidence'][1] = result['evidence'][0]
    if mutation == 'mode': run['evaluation_type'] = 'full'
    if mutation == 'value': result['Q1'][0] = 'invalid'
    if mutation == 'commit': run['evaluation_git_commit'] = '0' * 40
    if mutation == 'evidence': result['evidence'].pop()
    if mutation == 'run_id': record['runs'].append(dict(run))
    write(root / 'run/M1.json', record)
    assert any(expected in error for error in validator.validate_workspace(root))


def test_selected_results_resolve_method_and_mode(evaluation):
    root, _ = evaluation
    write(root / 'selected_results.json', selection(root))
    assert analysis_validator.validate_selected_results(root) == []
    write(root / 'selected_results.json', selection(root, 'R001'))
    assert any('evaluation_type full' in e for e in analysis_validator.validate_selected_results(root))
    write(root / 'selected_results.json', selection(root, 'R999'))
    assert analysis_validator.validate_selected_results(root)


def test_cli_current_experiment_resolution(evaluation):
    root, _ = evaluation
    result = subprocess.run(['python', str(SCRIPT), str(root.parents[3])], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_pointer_selects_eid_without_directory_guessing(evaluation):
    root, _ = evaluation
    other = root.parent / 'E2'
    other.mkdir()
    write(root.parent / 'experiment_plan.json', {'experiments': [{'experiment_id': 'E2', 'status': 'active'}]})
    errors = []
    assert validator._resolve_active_attempt_root(root.parents[3], errors) == other
    assert errors == []
    (root.parent / 'experiment_plan.json').unlink()
    errors = []
    assert validator._resolve_active_attempt_root(root.parents[3], errors) is None
    assert errors


def test_selection_is_owned_and_required_by_analysis(evaluation):
    root, _ = evaluation
    assert validator.validate_workspace(root) == []
    assert 'missing required file: selected_results.json' in analysis_validator.validate_workspace(root)
    (root / 'analysis').mkdir()
    (root / 'analysis/M1').mkdir()
    (root / 'analysis/M1/M1-V1.md').write_text('# Analysis M1-V1\nReview of results.\n')
    write(root / 'analysis/analysis.json', {'analyses': [{'version_id': 'M1-V1',
          'markdown_path': 'analysis/M1/M1-V1.md'}]})
    write(root / 'selected_results.json', selection(root))
    assert analysis_validator.validate_workspace(root) == []
    write(root / 'selected_results.json', selection(root, 'R999'))
    assert validator.validate_workspace(root) == []
    assert analysis_validator.validate_workspace(root)


@pytest.mark.parametrize('version', ['M1-V999', 'M2-V1', 3])
def test_run_must_identify_a_registered_method_version(evaluation, version):
    root, record = evaluation
    record['runs'][0]['version_id'] = version
    write(root / 'run/M1.json', record)
    assert any('version_id' in error for error in validator.validate_workspace(root))


@pytest.mark.parametrize('field', ['version_git_commit', 'evaluation_git_commit'])
def test_latest_run_must_match_canonical_version(evaluation, field):
    root, record = evaluation
    other = (record['runs'][0]['evaluation_git_commit'] if field == 'version_git_commit'
             else record['runs'][0]['version_git_commit'])
    if field == 'version_git_commit':
        path = root / 'design/method/M1/M1.json'
        document = json.loads(path.read_text())
        document['versions'][-1][field] = other
    else:
        path = root / 'design/experiments.json'
        document = json.loads(path.read_text())
        document['configuration'][field] = other
    write(path, document)
    assert any(field in e and 'current implementation' in e
               for e in validator.validate_workspace(root))


def test_experiment_registry_selects_only_active_entry(evaluation):
    root, _ = evaluation
    path = root.parent / 'experiment_plan.json'
    rows = [
        {'experiment_id': 'E2', 'status': 'pending'},
        {'experiment_id': 'E1', 'status': 'active'},
        {'experiment_id': 'E3', 'status': 'completed'},
    ]
    write(path, {'experiments': rows})
    errors = []
    assert validator._resolve_active_attempt_root(root.parents[3], errors) == root
    assert errors == []
    rows[0]['status'] = 'active'
    write(path, {'experiments': rows})
    errors = []
    assert validator._resolve_active_attempt_root(root.parents[3], errors) is None
    assert any('exactly one active experiment' in e for e in errors)


def test_evaluation_rejects_unready_framework(evaluation):
    root, _ = evaluation
    path = root / 'design/experiments.json'
    document = json.loads(path.read_text())
    document['implementation']['status'] = 'pending'
    write(path, document)
    assert any('successful experiment implementation' in e
               for e in validator.validate_workspace(root))


def test_existing_workspace_evidence_is_accepted(evaluation):
    root, record = evaluation
    path = 'attempts/A1/runs/E2/M1/results'
    write(root.parents[3] / path / 'result.json', {'score': 1})
    record['runs'][0]['evaluation_result']['D1']['evidence'][0] = path
    write(root / 'run/M1.json', record)
    assert validator.validate_workspace(root) == []


@pytest.mark.parametrize('count', [0, 1, 2, 3])
def test_evidence_count_and_duplicates_are_not_checked(evaluation, count):
    root, record = evaluation
    result = record['runs'][0]['evaluation_result']['D1']
    directory = result['evidence'][0]
    (root.parents[3] / directory / 'result.json').unlink()
    result['evidence'] = [directory] * count
    write(root / 'run/M1.json', record)
    assert validator.validate_workspace(root) == []


@pytest.mark.parametrize('path', ['missing-results', '../outside', '/tmp', 42])
def test_evidence_requires_existing_workspace_directory(evaluation, path):
    root, record = evaluation
    record['runs'][0]['evaluation_result']['D1']['evidence'] = [path]
    write(root / 'run/M1.json', record)
    assert any('evidence' in error for error in validator.validate_workspace(root))


@pytest.mark.parametrize('mutation', ['none', 'unknown_version', 'wrong_method', 'duplicate_path'])
def test_version_analysis_index(evaluation, mutation):
    root, _ = evaluation
    write(root / 'selected_results.json', selection(root))
    reports = root / 'analysis/M1'
    reports.mkdir(parents=True)
    records = []
    for name in ['M1-V1.md']:
        (reports / name).write_text('# Analysis M1-V1\nRecommendations and evidence.\n')
        records.append({'version_id': 'M1-V1', 'markdown_path': f'analysis/M1/{name}'})
    if mutation == 'unknown_version': records[0]['version_id'] = 'M1-V999'
    if mutation == 'wrong_method': records[0]['markdown_path'] = 'analysis/M2/M1-V1.md'
    if mutation == 'duplicate_path': records.append(dict(records[0]))
    write(root / 'analysis/analysis.json', {'analyses': records})
    errors = analysis_validator.validate_workspace(root)
    assert bool(errors) == (mutation != 'none'), errors


def selection(root, rid=None):
    runs = json.loads((root / 'run/M1.json').read_text())['runs']
    results = None if rid is None else next((run['evaluation_result'] for run in runs if run['run_id'] == rid), {})
    if results is not None:
        results = {did: {key: value for key, value in values.items() if key != 'evidence'}
                   for did, values in results.items()}
    return {'methods': [{'method_id': 'M1', 'run_id': rid, 'evaluation_result': results}]}


@pytest.mark.parametrize('mutation', ['value', 'evidence', 'duplicate_method'])
def test_selected_result_copy_must_match_source(evaluation, mutation):
    root, _ = evaluation
    run_path = root / 'run/M1.json'
    runs = json.loads(run_path.read_text())
    runs['runs'][0]['evaluation_type'] = 'full'
    write(run_path, runs)
    document = selection(root, 'R001')
    write(root / 'selected_results.json', document)
    assert analysis_validator.validate_selected_results(root) == []
    entry = document['methods'][0]
    if mutation == 'value': entry['evaluation_result']['D1']['Q1'][0] = 99
    if mutation == 'evidence': entry['evaluation_result']['D1']['evidence'] = []
    if mutation == 'duplicate_method': document['methods'].append(entry)
    write(root / 'selected_results.json', document)
    assert analysis_validator.validate_selected_results(root)


@pytest.mark.parametrize('value', [True, '1.0', None, float('inf')])
def test_selected_metric_values_require_numbers(evaluation, value):
    root, record = evaluation
    record['runs'][0]['evaluation_type'] = 'full'
    record['runs'][0]['evaluation_result']['D1']['Q1'][0] = value
    write(root / 'run/M1.json', record)
    write(root / 'selected_results.json', selection(root, 'R001'))
    assert any('finite numbers' in error for error in analysis_validator.validate_selected_results(root))


@pytest.mark.parametrize('kind', ['missing', 'directory'])
def test_analysis_path_must_be_a_real_file(evaluation, kind):
    root, _ = evaluation
    reports = root / 'analysis/M1'
    reports.mkdir(parents=True)
    if kind == 'directory':
        (reports / 'M1-V1.md').mkdir()
    write(root / 'selected_results.json', selection(root))
    write(root / 'analysis/analysis.json', {'analyses': [
        {'version_id': 'M1-V1', 'markdown_path': 'analysis/M1/M1-V1.md'}]})
    assert any('existing report file' in error for error in analysis_validator.validate_workspace(root))
