"""Lifecycle selection must isolate current work without hiding active defects."""
import importlib.util
import json
from pathlib import Path
import sys

import pytest

SKILLS = Path(__file__).resolve().parents[1] / 'skills'
sys.path.insert(0, str(SKILLS / 'auto-research/scripts'))
from lifecycle_validation import active_records, active_experiments


def load(relative):
    spec = importlib.util.spec_from_file_location(relative.replace('/', '_').replace('-', '_'), SKILLS / relative / 'scripts/validate_completion.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


M1_STAGES = ['research-problem-formulation', 'research-solution-survey', 'research-readiness-check']
M2_STAGES = ['research-evaluation-setup', 'research-method-optimization', 'research-analysis-experiment']


def write(root, relative, data):
    file = root / relative
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(data) if not isinstance(data, str) else data)
    return file


def m1_fixture(root):
    write(root, 'problems/D1/idea/problem.md', '# Problem')
    write(root, 'problems/D1/idea/literature/paper.json', {'papers': [{
        'id': 'P1', 'title': 'Paper', 'authors': ['Author'], 'year': 2026,
        'venue': 'Venue', 'abstract': 'Evidence', 'url': 'https://example.org/paper',
        'bibtex': None, 'full_text_path': None}]})
    data = {'problems': [
        {'id': 'D1', 'description': 'Current problem', 'problem_path': 'problems/D1/idea/problem.md',
         'survey_path': None, 'review_path': None, 'status': 'active'},
        {'id': 'Dold', 'status': 'completed', 'problem_path': '/obsolete/path'}]}
    write(root, 'problems.json', data)
    write(root, 'problems/Dold/idea/literature/paper.json', '{corrupt history')
    return data


def m2_fixture(root, eid='E1', kind='analysis'):
    base = f'problems/D1/experiments/{eid}'
    prefix = 'research-evaluation-setup/templates/'
    def template(name):
        data = json.loads((SKILLS / prefix / name).read_text())
        data.pop('template', None)
        return data
    contract = template('design/experiment_contract.json')
    contract.update(experiment_id=eid, experiment_type=kind, experiment_name=eid)
    contract['methods'] = [{'method_id': 'M1', 'method_name': 'Test method'}]
    contract['datasets'][0].update(dataset_name='Test dataset')
    contract['datasets'][0]['metrics'][0].update(metric_name='Accuracy')
    write(root, f'{base}/design/experiment_contract.json', contract)
    for name in ('methods', 'datasets', 'metrics'):
        data = template(f'design/{name}.template.json')
        row = data[name][0]
        row['implementation_path'] = []
        if name == 'methods':
            row.update(method_name='Test method', role='proposed', document_path=None)
        elif name == 'datasets':
            row.update(dataset_name='Test dataset')
        else:
            row.update(metric_name='Accuracy')
        write(root, f'{base}/design/{name}.json', data)
    write(root, f'{base}/results.json', {'experiment_id': eid, 'methods': [
        {'method_id': 'M1', 'role': 'proposed', 'selected_results': None, 'run_info': None}]})
    version_dir = f'{base}/our_method/M1/versions/M1-V1'
    write(root, f'{version_dir}/method.md', '# Mechanism')
    write(root, f'{version_dir}/results.json', {
        'method_id': 'M1', 'version_id': 'M1-V1', 'parent_version_id': None,
        'version_git_commit': None, 'selected_run': None, 'runs': []})
    write(root, f'{base}/our_method/M1/M1.json', {
        'method_id': 'M1', 'method_name': 'Test method', 'current_version_id': 'M1-V1',
        'selected_version_id': None, 'versions': [{
            'version_id': 'M1-V1', 'parent_version_id': None, 'version_description': 'Initial',
            'version_path': version_dir, 'version_git_commit': None, 'version_evaluation': None}]})
    write(root, 'problems/D1/code/eval_implementation.md', '# Framework')
    write(root, 'problems/D1/experiments/analysis_experiments.md', '# Analysis')
    return {'experiment_id': eid, 'experiment_name': eid, 'experiment_type': kind, 'status': 'active'}


def registry(root, rows):
    write(root, 'problems/D1/experiments/experiments.json', {'experiments': rows})


@pytest.mark.parametrize('stage', M1_STAGES)
def test_m1_ignores_history_but_checks_current_and_is_read_only(tmp_path, stage):
    data = m1_fixture(tmp_path)
    module = load(stage)
    check = getattr(module, 'validate_workspace', None) or module.validate
    before = (tmp_path / 'problems.json').read_bytes()
    assert check(tmp_path) == []
    assert (tmp_path / 'problems.json').read_bytes() == before
    del data['problems'][0]['description']
    write(tmp_path, 'problems.json', data)
    assert any('description' in e for e in check(tmp_path))


@pytest.mark.parametrize('status', ['pending', 'revise', 'completed', 'discarded'])
def test_m1_no_active_fails_for_all_inactive_statuses(tmp_path, status):
    data = m1_fixture(tmp_path)
    data['problems'][0]['status'] = status
    write(tmp_path, 'problems.json', data)
    assert any('exactly one active' in e for e in load(M1_STAGES[0]).validate_workspace(tmp_path))


def test_m1_multiple_active_fails(tmp_path):
    data = m1_fixture(tmp_path)
    data['problems'][1]['status'] = 'active'
    write(tmp_path, 'problems.json', data)
    assert any('exactly one active' in e for e in load(M1_STAGES[0]).validate_workspace(tmp_path))


@pytest.mark.parametrize('bad_status', [None, 'pass', {}, ['active']])
def test_registry_rejects_old_or_malformed_status(tmp_path, bad_status):
    write(tmp_path, 'problems.json', {'problems': [{'id': 'D1', 'status': bad_status}]})
    assert active_records(tmp_path, 'problems.json', 'problems', 'id')[1]


@pytest.mark.parametrize('bad_id', [None, {}, '../escape', ''])
def test_bad_active_id_reports_error_without_becoming_target(tmp_path, bad_id):
    write(tmp_path, 'problems.json', {'problems': [{'id': bad_id, 'status': 'active'}]})
    selected, errors = active_records(tmp_path, 'problems.json', 'problems', 'id')
    assert errors and not selected


@pytest.mark.parametrize('path', ['missing.md', '/tmp/outside.md', '../outside.md'])
def test_m1_active_paths_checked(tmp_path, path):
    data = m1_fixture(tmp_path)
    data['problems'][0]['problem_path'] = path
    write(tmp_path, 'problems.json', data)
    assert load(M1_STAGES[0]).validate_workspace(tmp_path)


@pytest.mark.parametrize('stage', [M1_STAGES[0], M1_STAGES[1]])
def test_m1_requires_active_literature_registry(tmp_path, stage):
    m1_fixture(tmp_path)
    (tmp_path / 'problems/D1/idea/literature/paper.json').unlink()
    assert any('paper.json' in e for e in load(stage).validate_workspace(tmp_path))


@pytest.mark.parametrize('stage', M2_STAGES)
def test_m2_checks_active_batch_and_ignores_history(tmp_path, stage):
    rows = [m2_fixture(tmp_path, 'E1'), m2_fixture(tmp_path, 'E2')]
    rows.extend({'experiment_id': f'old{i}', 'status': s} for i, s in enumerate(
        ['pending', 'revise', 'completed', 'discarded']))
    registry(tmp_path, rows)
    write(tmp_path, 'problems/D1/experiments/old2/design/experiment_contract.json', '{corrupt')
    write(tmp_path, 'problems/D1/experiments/unregistered/our_method/M1/M1.json', '{corrupt')
    module = load(stage)
    before = (tmp_path / 'problems/D1/experiments/experiments.json').read_bytes()
    assert module.validate_workspace(tmp_path) == []
    assert (tmp_path / 'problems/D1/experiments/experiments.json').read_bytes() == before
    file = tmp_path / 'problems/D1/experiments/E2/design/methods.json'
    data = json.loads(file.read_text())
    del data['methods'][0]['implementation_path']
    write(tmp_path, str(file.relative_to(tmp_path)), data)
    assert any('implementation_path' in e for e in module.validate_workspace(tmp_path))


@pytest.mark.parametrize('stage', M2_STAGES)
def test_m2_no_active_fails(tmp_path, stage):
    row = m2_fixture(tmp_path)
    row['status'] = 'revise'
    registry(tmp_path, [row])
    assert any('active' in e for e in load(stage).validate_workspace(tmp_path))


def test_analysis_requires_active_supporting_study(tmp_path):
    registry(tmp_path, [m2_fixture(tmp_path, kind='main')])
    assert any('active supporting' in e for e in load(M2_STAGES[2]).validate_workspace(tmp_path))


def test_optimization_does_not_skip_active_experiment_without_versions(tmp_path):
    registry(tmp_path, [m2_fixture(tmp_path, 'E1'), m2_fixture(tmp_path, 'E2')])
    (tmp_path / 'problems/D1/experiments/E2/our_method/M1/M1.json').unlink()
    assert any('E2' in e and 'No method version' in e for e in load(M2_STAGES[1]).validate_workspace(tmp_path))


@pytest.mark.parametrize('stage,relative', [
    (M1_STAGES[0], 'problems/D1/idea/literature/paper.json'),
    (M2_STAGES[0], 'problems/D1/experiments/E1/design/methods.json'),
    (M2_STAGES[1], 'problems/D1/experiments/E1/our_method/M1/M1.json'),
    (M2_STAGES[2], 'problems/D1/experiments/E1/design/methods.json')])
def test_artifact_symlinks_outside_workspace_rejected(tmp_path, stage, relative):
    if stage in M1_STAGES:
        m1_fixture(tmp_path)
    else:
        registry(tmp_path, [m2_fixture(tmp_path)])
    file = tmp_path / relative
    outside = tmp_path.parent / (tmp_path.name + '_outside.json')
    outside.write_bytes(file.read_bytes())
    file.unlink()
    file.symlink_to(outside)
    assert any('inside the workspace' in e for e in load(stage).validate_workspace(tmp_path))


def test_m2_scope_filters_only_active_not_revised(tmp_path):
    rows = [m2_fixture(tmp_path, 'E1'), m2_fixture(tmp_path, 'E2')]
    rows[1]['status'] = 'revise'
    registry(tmp_path, rows)
    assert active_experiments(tmp_path, experiment_id='E2')[1]
    assert load(M2_STAGES[0]).validate_workspace(tmp_path, 'D1', 'E1') == []


@pytest.mark.parametrize('stage', M1_STAGES + M2_STAGES)
def test_hook_trailing_arguments_are_not_target_ids(tmp_path, monkeypatch, stage):
    if stage in M1_STAGES:
        m1_fixture(tmp_path)
    else:
        registry(tmp_path, [m2_fixture(tmp_path)])
    module = load(stage)
    monkeypatch.setattr(module, 'resolve_workspace', lambda arg: str(tmp_path))
    monkeypatch.setattr(sys, 'argv', ['validate_completion.py', str(tmp_path), 'research-stage', 'metadata'])
    assert module.main() == 0


@pytest.mark.parametrize('stage', M2_STAGES)
@pytest.mark.parametrize('value', ['absent.py', '/tmp/external.py', '../external.py'])
def test_active_m2_implementation_paths_checked(tmp_path, stage, value):
    registry(tmp_path, [m2_fixture(tmp_path)])
    relative = 'problems/D1/experiments/E1/design/methods.json'
    data = json.loads((tmp_path / relative).read_text())
    data['methods'][0]['implementation_path'] = [value]
    write(tmp_path, relative, data)
    assert load(stage).validate_workspace(tmp_path)


def test_revived_history_is_checked(tmp_path):
    rows = [m2_fixture(tmp_path)]
    rows.append({'experiment_id': 'old', 'status': 'revise'})
    registry(tmp_path, rows)
    assert load(M2_STAGES[0]).validate_workspace(tmp_path) == []
    rows[1]['status'] = 'active'
    registry(tmp_path, rows)
    assert any('old' in e for e in load(M2_STAGES[0]).validate_workspace(tmp_path))


@pytest.mark.parametrize('stage', M2_STAGES)
def test_active_bad_registry_id_does_not_crash(tmp_path, stage):
    registry(tmp_path, [{'experiment_id': {}, 'experiment_type': 'analysis', 'status': 'active'}])
    assert load(stage).validate_workspace(tmp_path)


@pytest.mark.parametrize('stage', [M2_STAGES[0], M2_STAGES[2]])
def test_bad_active_experiment_type_reports_errors(tmp_path, stage):
    row = m2_fixture(tmp_path)
    row['experiment_type'] = {}
    registry(tmp_path, [row])
    assert load(stage).validate_workspace(tmp_path)


@pytest.mark.parametrize('stage', ['research-analysis-experiment'])
def test_variant_document_and_version_evidence_are_separately_registered(tmp_path, stage):
    registry(tmp_path, [m2_fixture(tmp_path)])
    base = 'problems/D1/experiments/E1'
    method_file = f'{base}/design/methods.json'
    data = json.loads((tmp_path / method_file).read_text())
    data['methods'][0].update(role='variant', document_path=f'{base}/variants/M1.md')
    write(tmp_path, method_file, data)
    selected = json.loads((tmp_path / base / 'results.json').read_text())
    selected['methods'][0]['role'] = 'variant'
    write(tmp_path, f'{base}/results.json', selected)
    document = write(tmp_path, f'{base}/variants/M1.md', '# Controlled variant\nBase M2; disable one component.')
    assert load(stage).validate_workspace(tmp_path) == []
    assert (tmp_path / base / 'our_method/M1/M1.json').is_file()
    document.unlink()
    assert any('variants/M1.md' in e for e in load(stage).validate_workspace(tmp_path))
