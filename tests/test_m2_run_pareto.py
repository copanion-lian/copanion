"""Run-based Pareto comparisons and persistent expansion rewards."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/m2_skills/5-research-result-analysis/scripts/analyze_pareto.py'
spec = importlib.util.spec_from_file_location('m2_run_pareto', SCRIPT)
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


@pytest.fixture
def study(tmp_path, monkeypatch):
    monkeypatch.setenv('AIAGENT_PARETO_CACHE_DIR', str(tmp_path / 'cache'))
    tmp_path = tmp_path / 'workspace'
    root = tmp_path / 'attempts/A1/experiment/E1'
    write(tmp_path / 'attempts/attempts.json', {'active_attempt_id': 'A1'})
    write(root.parent / 'experiment_plan.json', {'experiments': [{'experiment_id': 'E1', 'status': 'active'}]})
    write(root / 'design/methods.json', {'methods': [
        {'method_id': 'M1', 'method_name': 'ours', 'role': 'proposed', 'status': 'completed'},
        {'method_id': 'M2', 'method_name': 'baseline', 'role': 'baseline', 'status': 'active'}]})
    write(root / 'design/datasets.json', {'datasets': [{'dataset_id': 'D1', 'dataset_name': 'data'}]})
    write(root / 'design/metrics.json', {'metrics': [
        {'metric_id': 'Q1', 'metric_name': 'quality', 'direction': 'higher'},
        {'metric_id': 'Q2', 'metric_name': 'cost', 'direction': 'lower'}]})
    write(root / 'design/experiments.json', {'experiment_id': 'E1', 'experiment_type': 'main',
        'methods': [{'method_id': 'M1', 'method_name': 'ours'}, {'method_id': 'M2', 'method_name': 'baseline'}],
        'datasets': [{'dataset_id': 'D1', 'dataset_name': 'data', 'metrics': [
            {'metric_id': 'Q1', 'metric_name': 'quality'}, {'metric_id': 'Q2', 'metric_name': 'cost'}]}],
        'configuration': {m: {'repitition_time': 2, 'device': 'cpu', 'data_scale': m} for m in ('iteration', 'full')}})
    return tmp_path, root


def run(root, rid, parent=None, quality=(2, 2), cost=(8, 8), mode='iteration', evaluator='a'*40):
    evidence = []
    for i in (1, 2):
        directory = f'attempts/A1/runs/{root.name}/M1/{mode}/{rid}/D1/repeat_{i}'
        write(root.parents[3] / directory / 'result.json', {})
        evidence.append(directory)
    vid = f'M1-V{int(rid[1:])}'
    design_path = root / 'design/method/M1/M1.json'
    design = json.loads(design_path.read_text()) if design_path.exists() else {'method_id': 'M1', 'versions': []}
    if not any(v['version_id'] == vid for v in design['versions']):
        design['versions'].append({'version_id': vid, 'parent_run_id': parent,
                                   'version_git_commit': format(int(rid[1:]), '040x')})
    write(design_path, design)
    return {'run_id': rid, 'version_id': vid,
            'version_git_commit': format(int(rid[1:]), '040x'), 'evaluation_git_commit': evaluator,
            'evaluation_type': mode, 'evaluation_result': {'D1': {'Q1': list(quality), 'Q2': list(cost), 'evidence': evidence}}}


def register(root, *runs):
    write(root / 'run/M1.json', {'runs': list(runs)})


def reports(root):
    return p.analyze(root.parents[3])


def history_path(root):
    return p.cache_directory(root.parents[3], root) / 'history.json'


def group(report, mode='iteration', evaluator='a'*40):
    return report['groups'][f'M1:{mode}:{evaluator}']


def test_frontier_uses_repetition_means_and_mixed_directions(study):
    workspace, root = study
    register(root, run(root, 'R001', quality=(0, 10)),
             run(root, 'R002', 'R001', quality=(6, 6), cost=(7, 7)),
             run(root, 'R003', 'R001', quality=(8, 8), cost=(10, 10)))
    p.analyze(workspace)
    data = reports(root)
    assert group(data['frontiers'])['frontier_node_ids'] == ['M1/R002', 'M1/R003']
    assert data['measurements']['M1/R001']['scores']['D1/Q1']['mean'] == 5
    assert group(data['uct'])['nodes']['M1/R001']['visits'] == 2
    assert group(data['uct'])['recommendation']['version_git_commit'] == format(2, '040x')
    assert group(data['uct'])['nodes']['M1/R002']['unvisited'] is True
    assert group(data['uct'])['nodes']['M1/R002']['uct_score'] is None


def test_reward_propagation_idempotence_and_bad_child(study):
    workspace, root = study
    r1 = run(root, 'R001')
    r2 = run(root, 'R002', 'R001', quality=(4, 4), cost=(7, 7))
    r3 = run(root, 'R003', 'R002', quality=(1, 1), cost=(9, 9))
    register(root, r1, r2, r3)
    first = p.analyze(workspace)
    before = history_path(root).read_bytes()
    assert p.analyze(workspace)['generation_id'] == first['generation_id']
    assert history_path(root).read_bytes() == before
    stats = group(reports(root)['uct'])['nodes']
    assert stats['M1/R001']['visits'] == 2 and stats['M1/R001']['reward_sum'] == 1
    assert stats['M1/R002']['visits'] == 1 and stats['M1/R002']['reward_sum'] == 0
    assert stats['M1/R002']['uct_score'] >= 0
    r4 = run(root, 'R004', 'R002', quality=(5, 5), cost=(6, 6))
    register(root, r1, r2, r3, r4)
    p.analyze(workspace)
    stats = group(reports(root)['uct'])['nodes']
    assert stats['M1/R001']['visits'] == 3 and stats['M1/R001']['reward_sum'] == 2
    assert stats['M1/R002']['visits'] == 2 and stats['M1/R002']['reward_sum'] == 1


def test_equal_vectors_stay_frontier_but_no_reward(study):
    workspace, root = study
    register(root, run(root, 'R001'), run(root, 'R002', 'R001'))
    p.analyze(workspace)
    data = reports(root)
    assert group(data['frontiers'])['frontier_node_ids'] == ['M1/R001', 'M1/R002']
    assert group(data['uct'])['nodes']['M1/R001']['reward_sum'] == 0


def test_modes_evaluator_commits_and_parent_compatibility(study):
    workspace, root = study
    register(root, run(root, 'R001'), run(root, 'R002', 'R001', mode='full'),
             run(root, 'R003', evaluator='b'*40))
    p.analyze(workspace)
    data = reports(root)
    assert len(data['frontiers']['groups']) == 3
    stats = group(data['uct'], 'full')['nodes']['M1/R002']
    assert not stats['eligible'] and not stats['unvisited'] and stats['uct_score'] is None
    assert 'different evaluation_type' in stats['issue']
    assert group(data['frontiers'], 'full')['frontier_node_ids'] == ['M1/R002']


@pytest.mark.parametrize('fault', ['missing', 'self', 'cycle', 'absent_field'])
def test_invalid_lineage_does_not_invent_uct(study, fault):
    workspace, root = study
    a, b = run(root, 'R001'), run(root, 'R002', 'R001')
    design_path = root / 'design/method/M1/M1.json'
    design = json.loads(design_path.read_text())
    version = design['versions'][0]
    if fault == 'missing': version['parent_run_id'] = 'R999'
    if fault == 'self': version['parent_run_id'] = 'R001'
    if fault == 'cycle': version['parent_run_id'] = 'R002'
    if fault == 'absent_field': version.pop('parent_run_id')
    write(design_path, design)
    register(root, a, b)
    p.analyze(workspace)
    report = group(reports(root)['uct'])
    assert report['recommendation'] is None
    assert all(not n['eligible'] and n['issue'] for n in report['nodes'].values())


@pytest.mark.parametrize('fault', ['length', 'nan', 'infinity', 'boolean', 'evidence'])
def test_incomplete_measurements_are_excluded(study, fault):
    workspace, root = study
    row = run(root, 'R001')
    value = row['evaluation_result']['D1']
    if fault == 'length': value['Q1'].pop()
    if fault == 'nan': value['Q1'][0] = float('nan')
    if fault == 'infinity': value['Q1'][0] = float('inf')
    if fault == 'boolean': value['Q1'][0] = True
    if fault == 'evidence': value['evidence'][0] = 'missing/directory'
    if fault == 'duplicate': value['evidence'][1] = value['evidence'][0]
    register(root, row)
    p.analyze(workspace)
    report = group(reports(root)['frontiers'])
    assert report['frontier_node_ids'] == [] and report['exclusions']['M1/R001']


def test_settled_changes_and_protocol_changes_fail_without_rewriting_history(study):
    workspace, root = study
    original = run(root, 'R001')
    register(root, original)
    p.analyze(workspace)
    old = history_path(root).read_bytes()
    changed = json.loads(json.dumps(original))
    changed['evaluation_result']['D1']['Q1'][0] = 100
    register(root, changed)
    with pytest.raises(p.RecordError, match='settled run was changed'):
        p.analyze(workspace)
    assert history_path(root).read_bytes() == old
    register(root, original)
    plan = json.loads((root / 'design/experiments.json').read_text())
    plan['configuration']['iteration']['repitition_time'] = 3
    write(root / 'design/experiments.json', plan)
    with pytest.raises(p.RecordError, match='changed fixed experiment protocol'):
        p.analyze(workspace)


def test_cli_and_no_baseline_consumption(study):
    workspace, root = study
    register(root, run(root, 'R001'))
    write(root / 'run/M2.json', {'malformed': 'baseline not an optimization candidate'})
    result = subprocess.run([sys.executable, str(SCRIPT), '--workspace', str(workspace)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['experiment_id'] == 'E1'
    assert not (root / 'selected_results.json').exists()


def test_experiment_pointer_is_authoritative(study):
    workspace, root = study
    register(root, run(root, 'R001'))
    write(root.parent / 'experiment_plan.json', {'experiments': [{'experiment_id': 'E2', 'status': 'active'}]})
    with pytest.raises(ValueError, match='missing'):
        p.analyze(workspace)


def test_only_markdown_report_in_workspace(study):
    workspace, root = study
    register(root, run(root, 'R001'), run(root, 'R002', 'R001', quality=(4, 4)))
    result = p.analyze(workspace)
    assert {file.name for file in (root / 'analysis/pareto').iterdir()} == {'report.md'}
    report = Path(result['report_path']).read_text()
    assert 'Pareto frontier' in report and 'UCT priorities' in report
    assert 'M1/R002' in report and format(2, '040x') in report
    assert 'method-tree' not in report and 'history.json' not in report
    assert history_path(root).is_file() and not history_path(root).is_relative_to(workspace)


def test_legacy_state_migrates_without_reward_recount(study):
    workspace, root = study
    register(root, run(root, 'R001'), run(root, 'R002', 'R001', quality=(4, 4)))
    before = p.analyze(workspace)
    state = json.loads(history_path(root).read_text())
    folder = root / 'analysis/pareto'
    write(folder / 'history.json', state)
    for name in ('frontiers', 'method-tree', 'uct'):
        write(folder / (name + '.json'), {'experiment_id': 'E1', 'generation_id': 'old', 'groups': {}})
    (folder / '.lock').touch()
    history_path(root).unlink()
    after = p.analyze(workspace)
    assert after['generation_id'] == before['generation_id']
    assert {file.name for file in folder.iterdir()} == {'report.md'}
    assert json.loads(history_path(root).read_text()) == state


def test_internal_cache_directory_is_rejected(study, monkeypatch):
    workspace, root = study
    register(root, run(root, 'R001'))
    monkeypatch.setenv('AIAGENT_PARETO_CACHE_DIR', str(workspace / 'cache'))
    with pytest.raises(p.RecordError, match='outside the workspace'):
        p.analyze(workspace)
    assert not (workspace / 'cache').exists()


@pytest.mark.parametrize('count', [0, 1, 2, 3])
def test_current_evidence_layout_accepts_shared_directories(study, count):
    workspace, root = study
    row = run(root, 'R001', quality=(2, 6))
    directory = row['evaluation_result']['D1']['evidence'][0]
    (workspace / directory / 'result.json').unlink()
    row['evaluation_result']['D1']['evidence'] = [directory] * count
    register(root, row)
    data = reports(root)
    assert group(data['frontiers'])['frontier_node_ids'] == ['M1/R001']
    assert data['measurements']['M1/R001']['scores']['D1/Q1']['mean'] == 4
    assert group(data['uct'])['recommendation']['version_id'] == 'M1-V1'
    assert 'M1-V1' in Path(data['report_path']).read_text()


@pytest.mark.parametrize('version', ['M2-V1', 'M1-V999', None, {}])
def test_unknown_or_wrong_method_version_is_rejected(study, version):
    _, root = study
    row = run(root, 'R001')
    row['version_id'] = version
    register(root, row)
    with pytest.raises(p.RecordError, match='version ID'):
        reports(root)


def test_evaluator_commit_update_keeps_existing_rewards(study):
    _, root = study
    plan_path = root / 'design/experiments.json'
    plan = json.loads(plan_path.read_text())
    plan['configuration']['evaluation_git_commit'] = 'a' * 40
    write(plan_path, plan)
    a = run(root, 'R001')
    b = run(root, 'R002', 'R001', quality=(4, 4))
    register(root, a, b)
    reports(root)
    old_group = json.loads(history_path(root).read_text())['groups'][f'M1:iteration:{"a"*40}']
    plan['configuration']['evaluation_git_commit'] = 'b' * 40
    write(plan_path, plan)
    register(root, a, b, run(root, 'R003', evaluator='b' * 40))
    data = reports(root)
    assert len(data['frontiers']['groups']) == 2
    assert json.loads(history_path(root).read_text())['groups'][f'M1:iteration:{"a"*40}'] == old_group


def test_legacy_protocol_fingerprint_preserves_settlements(study):
    _, root = study
    path = root / 'design/experiments.json'
    plan = json.loads(path.read_text())
    plan['configuration']['evaluation_git_commit'] = 'a' * 40
    write(path, plan)
    register(root, run(root, 'R001'), run(root, 'R002', 'R001', quality=(4, 4)))
    reports(root)
    history = json.loads(history_path(root).read_text())
    protocol = p.load_design(root)[-1]
    history['protocol_fingerprint'] = p.fingerprint({**protocol, 'configuration': plan['configuration']})
    write(history_path(root), history)
    reports(root)
    assert json.loads(history_path(root).read_text())['groups'] == history['groups']


def test_reporting_metric_does_not_change_pareto_objectives(study):
    _, root = study
    path = root / 'design/metrics.json'
    metrics = json.loads(path.read_text())
    metrics['metrics'][1]['search_objective'] = False
    write(path, metrics)
    register(root, run(root, 'R001', quality=(2, 2), cost=(1, 1)),
             run(root, 'R002', 'R001', quality=(3, 3), cost=(99, 99)))
    report = reports(root)
    assert group(report['frontiers'])['frontier_node_ids'] == ['M1/R002']
    assert group(report['frontiers'])['objectives'] == {'D1/Q1': 'higher'}
    assert report['measurements']['M1/R002']['scores']['D1/Q2']['mean'] == 99
