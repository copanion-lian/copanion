"""Draft implementation stages validate only the evidence each stage owns."""
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
STAGES = ROOT / 'skills/m2_skills'


def load(stage):
    path = STAGES / stage / 'scripts/validate_completion.py'
    spec = importlib.util.spec_from_file_location(stage.replace('-', '_'), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root.parents[1]), *args], text=True).strip()


@pytest.fixture
def study(tmp_path):
    root = tmp_path / 'attempts/A1/experiment/E1'
    root.mkdir(parents=True)
    write(tmp_path / 'attempts/A1/experiment/experiment_plan.json', {'experiments': [{'experiment_id': 'E1', 'status': 'active'}]})
    write(tmp_path / 'attempts/attempts.json', {'active_attempt_id': 'A1'})
    code_files = ['code/experiment.py', 'code/data/d1.py', 'code/data/d2.py',
                  'code/metrics/registry.py', 'code/metrics/score.py', 'code/methods/m1.py']
    for relative in code_files:
        path = root.parents[1] / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('# Fixture source for structural validation\n')
    git(root, 'init', '-q')
    git(root, 'add', 'code')
    git(root, '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
        'commit', '-qm', 'implement components')
    commit = git(root, 'rev-parse', 'HEAD')
    experiment = {'experiment_id': 'E1', 'experiment_name': 'comparison',
                  'experiment_type': 'main', 'description': 'compare methods',
                  'methods': [{'method_id': 'M1', 'method_name': 'method', 'status': 'active'}],
                  'datasets': [
                      {'dataset_id': 'D1', 'dataset_name': 'one',
                       'metrics': [{'metric_id': 'Q1', 'metric_name': 'quality'}]},
                      {'dataset_id': 'D2', 'dataset_name': 'two',
                       'metrics': [{'metric_id': 'Q2', 'metric_name': 'error'}]}],
                  'configuration': {mode: {'device': 'cpu', 'repitition_time': 2,
                                          'data_scale': 'Use the provided evaluation splits.'}
                                    for mode in ('iteration', 'full')}}
    experiment['configuration']['evaluation_git_commit'] = commit
    experiment['implementation'] = {'status': 'success', 'implementation_paths': [
        'attempts/A1/' + path for path in code_files if '/methods/' not in path]}
    write(root / 'design/experiments.json', experiment)
    write(root / 'design/method/M1/M1.json', {
        'method_id': 'M1', 'method_name': 'method', 'versions': [{
        'version_id': 'M1-V1', 'status': 'active', 'design_path': 'design/method/M1/M1-V1.md',
        'change_summary': 'Initial design',
        'parent_selection_reason': 'First design; no evaluated parent exists.',
        'parent_run_id': None, 'method_git_commit': commit}]})
    (root / 'design/method/M1/M1-V1.md').write_text('# Method design')
    for kind, entries in [('datasets', [{k: d[k] for k in ('dataset_id', 'dataset_name')}
                                       for d in experiment['datasets']]),
                          ('metrics', [d['metrics'][0] for d in experiment['datasets']]),
                          ('methods', experiment['methods'])]:
        write(root / f'design/{kind}.json', {kind: entries})
    write(root / 'implementation/methods.json', {'methods': [{
        'method_id': 'M1', 'method_name': 'method', 'status': 'success',
        'description': 'Validated fixture', 'implementation_paths': ['code/methods/m1.py']}]})
    (root.parents[1] / 'code/eval_implementation.md').write_text('Command, interface, and validation evidence.')
    return root


def experiment_errors(root):
    return load('1-research-experiment-implementation')._validate_workspace(root)


def method_errors(root):
    return load('3-research-method-implementation')._validate_workspace(root)


def test_framework_does_not_require_method_design_or_implementation(study):
    (study / 'design/methods.json').unlink()
    (study / 'implementation/methods.json').unlink()
    assert experiment_errors(study) == []


def test_method_stage_does_not_revalidate_framework_records(study):
    for kind in ('datasets', 'metrics'):
        (study / f'design/{kind}.json').unlink()
    assert method_errors(study) == []




def test_method_commit_check_does_not_require_implementation_records(study):
    (study / 'implementation/methods.json').unlink()
    (study.parents[1] / 'code/eval_implementation.md').unlink()
    assert method_errors(study) == []


@pytest.mark.parametrize('value', [None, 'invalid', 'f' * 40, 'tree'])
def test_method_commit_must_be_an_existing_commit(study, value):
    path = study / 'design/method/M1/M1.json'
    record = json.loads(path.read_text())
    record['versions'][0]['method_git_commit'] = git(study, 'rev-parse', 'HEAD^{tree}') if value == 'tree' else value
    write(path, record)
    assert any('method_git_commit' in e for e in method_errors(study))


@pytest.mark.parametrize('count', [0, 2])
def test_method_commit_check_requires_one_active_version(study, count):
    path = study / 'design/method/M1/M1.json'
    record = json.loads(path.read_text())
    record['versions'] = [dict(record['versions'][0], version_id=f'M1-V{i+1}') for i in range(count)]
    write(path, record)
    assert any('Exactly one method version' in e for e in method_errors(study))


def test_repeated_metric_across_datasets_needs_one_implementation(study):
    path = study / 'design/experiments.json'
    document = json.loads(path.read_text())
    document['datasets'][1]['metrics'] = document['datasets'][0]['metrics']
    write(path, document)
    path = study / 'design/metrics.json'
    record = json.loads(path.read_text())
    record['metrics'].pop()
    write(path, record)
    assert experiment_errors(study) == []




def test_both_cli_wrappers_resolve_active_attempt(study):
    for stage in ('1-research-experiment-implementation', '3-research-method-implementation'):
        result = subprocess.run(['python', str(STAGES / stage / 'scripts/validate_completion.py'),
                                 str(study.parents[3])], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr






def test_framework_commit_is_still_required(study):
    path = study / 'design/experiments.json'
    record = json.loads(path.read_text())
    record['configuration']['evaluation_git_commit'] = None
    write(path, record)
    assert any('evaluation_git_commit' in e for e in experiment_errors(study))


def test_new_method_iteration_requires_implementation_commit(study):
    path = study / 'design/method/M1/M1.json'
    record = json.loads(path.read_text())
    record['versions'][-1]['status'] = 'pending'
    record['versions'].append(dict(record['versions'][-1], version_id='M1-V2', status='active',
        design_path='design/method/M1/M1-V2.md',
        method_git_commit=None))
    write(path, record)
    assert any('method_git_commit' in e for e in method_errors(study))
    assert load('2-research-method-design').validate_workspace(study.parents[3]) == []


def test_method_design_checks_iteration_commit_shape(study):
    path = study / 'design/method/M1/M1.json'
    record = json.loads(path.read_text())
    record['versions'][0]['method_git_commit'] = 'invalid'
    write(path, record)
    assert any('method_git_commit' in e for e in
               load('2-research-method-design').validate_workspace(study.parents[3]))


def test_no_separate_evaluator_registries_are_needed(study):
    for kind in ('datasets', 'metrics', 'experiments'):
        assert not (study / f'implementation/{kind}.json').exists()
    assert experiment_errors(study) == []






def test_evaluator_checks_only_commit(study):
    import shutil
    commit = git(study, 'rev-parse', 'HEAD')
    # Other design fields, readiness claims, files, and smoke evidence are not this check's job.
    for path in study.iterdir():
        if path.is_dir():
            shutil.rmtree(path)
    write(study / 'design/experiments.json', {
        'configuration': {'evaluation_git_commit': commit}})
    assert experiment_errors(study) == []


@pytest.mark.parametrize('value', [None, '', 'HEAD', '0' * 40, 123])
def test_evaluator_rejects_invalid_or_missing_commit(study, value):
    write(study / 'design/experiments.json', {
        'configuration': {'evaluation_git_commit': value}})
    assert experiment_errors(study)


def test_evaluator_rejects_git_blob(study):
    blob = git(study, 'rev-parse', 'HEAD:code/experiment.py')
    write(study / 'design/experiments.json', {
        'configuration': {'evaluation_git_commit': blob}})
    assert experiment_errors(study)


@pytest.mark.parametrize('count', [0, 2])
def test_method_design_requires_one_active_method(study, count):
    write(study / 'design/methods.json', {'methods': [
        {'method_id': f'M{i}', 'method_name': 'method', 'status': 'active'}
        for i in range(count)
    ]})
    assert 'Exactly one method must be active' in load('2-research-method-design').validate_workspace(study.parents[3])


@pytest.mark.parametrize('field', ['version_id', 'status', 'design_path', 'change_summary', 'parent_run_id', 'parent_selection_reason', 'method_git_commit'])
def test_method_design_requires_template_fields(study, field):
    path = study / 'design/method/M1/M1.json'
    record = json.loads(path.read_text())
    del record['versions'][0][field]
    write(path, record)
    assert any(f'requires {field}' in error for error in
               load('2-research-method-design').validate_workspace(study.parents[3]))


@pytest.mark.parametrize('parent_mid,exists', [('M1', True), ('M2', True), ('M1', False)])
def test_method_design_parent_must_be_own_recorded_run(study, parent_mid, exists):
    path = study / 'design/method/M1/M1.json'
    record = json.loads(path.read_text())
    record['versions'][0]['parent_run_id'] = 'R1'
    write(path, record)
    write(study / 'run/M1.json', {'runs': [
        {'run_id': 'R1', 'method_id': parent_mid, 'method_git_commit': 'a'*40, 'evaluation_git_commit': 'b'*40}
    ] if exists else []})
    errors = load('2-research-method-design').validate_workspace(study.parents[3])
    assert (not errors) == (parent_mid == 'M1' and exists)


@pytest.mark.parametrize('change', ['duplicate', 'wrong_mid', 'missing_parent', 'bad_type'])
def test_version_structure_rejects_invalid_records(study, change):
    path = study / 'design/method/M1/M1.json'
    record = json.loads(path.read_text())
    version = record['versions'][0]
    if change == 'duplicate':
        record['versions'].append(dict(version))
    elif change == 'wrong_mid':
        version['version_id'] = 'M2-V1'
    elif change == 'missing_parent':
        del version['parent_run_id']
    else:
        version['parent_run_id'] = 42
    write(path, record)
    assert load('2-research-method-design').validate_workspace(study.parents[3])


def test_method_implementation_uses_active_version_not_last(study):
    path = study / 'design/method/M1/M1.json'
    record = json.loads(path.read_text())
    record['versions'].append(dict(record['versions'][0],
        version_id='M1-V2', status='pending',
        design_path='design/method/M1/M1-V2.md', method_git_commit=None))
    write(path, record)
    assert method_errors(study) == []
    assert load('2-research-method-design').validate_workspace(study.parents[3]) == []
