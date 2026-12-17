"""Method-ID Pareto reports and first-settlement tree UCT."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/research-result-analysis/scripts/analyze_pareto.py'
spec = importlib.util.spec_from_file_location('method_pareto_report', SCRIPT)
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)


def write(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))


class Study:
    def __init__(self, root):
        self.root = root
        self.attempt = root / 'attempts/A1'
        self.target = self.attempt / 'experiment/analysis/pareto'
        self.methods = []
        self.runs = []
        self.plan = {'experiment_id': 'E1', 'type': 'main', 'scope': 'search',
                     'plan_status': 'active', 'repetitions': 2, 'methods': [],
                     'datasets': [{'dataset_id': 'D1', 'dataset_name': 'data1', 'metrics': [
                         {'metric_id': 'ACC', 'metric_name': 'accuracy'},
                         {'metric_id': 'TIME', 'metric_name': 'latency'}]},
                         {'dataset_id': 'D2', 'dataset_name': 'data2', 'metrics': [
                             {'metric_id': 'ACC', 'metric_name': 'accuracy'}]}]}
        write(root / 'attempts/attempts.json', {'active_attempt_id': 'A1'})
        self.save()

    def add(self, mid, values, parent=None, status='active'):
        self.methods.append({'method_id': mid, 'method_name': mid, 'status': status,
                             'parent_method_id': parent, 'design_path': f'method/{mid}.md'})
        self.plan['methods'].append({'method_id': mid, 'method_name': mid})
        for did, metrics in [('D1', [('ACC', values[0]), ('TIME', values[1])]), ('D2', [('ACC', values[2])])]:
            for replica in (1, 2):
                self.runs.append({'run_name': f'{mid}-{did}-{replica}', 'method_id': mid,
                                  'dataset_id': did, 'run_index': replica, 'status': 'success',
                                  'method_git_commit': mid * 20, 'result_path': 'runs/result.json', 'log_path': 'runs/log.txt',
                                  'metrics': [{'metric_id': key, 'reported_value': value} for key, value in metrics]})
        self.save()

    def save(self):
        write(self.attempt / 'method/method.json', {'methods': self.methods})
        design = self.attempt / 'experiment/design'
        write(design / 'methods.json', {'methods': [{'method_id': m['method_id'], 'method_name': m['method_name'],
                                                    'role': 'proposed'} for m in self.methods]})
        write(design / 'datasets.json', {'datasets': [{'dataset_id': 'D1', 'dataset_name': 'data1'},
                                                     {'dataset_id': 'D2', 'dataset_name': 'data2'}]})
        write(design / 'metrics.json', {'metrics': [{'metric_id': 'ACC', 'metric_name': 'accuracy', 'direction': 'higher'},
                                                   {'metric_id': 'TIME', 'metric_name': 'latency', 'direction': 'lower'}]})
        write(design / 'experiments.json', {'experiments': [self.plan]})
        write(self.attempt / 'experiment/run/arbitrary-filename.json', {'experiment_id': 'E1', 'runs': self.runs})

    def run(self):
        return report.analyze(self.root)

    def output(self, filename):
        return json.loads((self.target / filename).read_text())

    def group(self, filename):
        return self.output(filename)['experiments']['E1']


@pytest.fixture
def study(tmp_path):
    return Study(tmp_path)


HOOK = SCRIPT.parents[2] / 'auto-research/scripts/refresh_pareto.py'


def test_transition_hook_refreshes_framework_workspace_and_preserves_counts(study):
    study.add('M1', (.7, 10, .7))
    study.add('M2', (.8, 10, .8), parent='M1')
    command = [sys.executable, str(HOOK), str(study.root),
               'pre_activate', 'research-result-analysis']
    first = subprocess.run(command, capture_output=True, text=True, cwd='/tmp')
    assert first.returncode == 0, first.stderr
    assert study.group('frontiers.json')['frontier_method_ids'] == ['M2']
    history = (study.target / 'history.json').read_bytes()
    second = subprocess.run(command, capture_output=True, text=True, cwd='/tmp')
    assert second.returncode == 0, second.stderr
    assert (study.target / 'history.json').read_bytes() == history


@pytest.mark.parametrize('event,stage', [
    ('pre_activate', 'research-method-design'),
    ('activate', 'research-result-analysis'),
    ('deactivate', 'research-result-analysis'),
    ('resume', 'auto-research'),
])
def test_transition_hook_ignores_unrelated_boundaries(tmp_path, event, stage):
    result = subprocess.run([sys.executable, str(HOOK), str(tmp_path), event, stage],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('workspace', ['', '/nonexistent-pareto-study'])
def test_transition_hook_reports_missing_workspace(workspace):
    result = subprocess.run([sys.executable, str(HOOK), workspace,
                             'pre_activate', 'research-result-analysis'],
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert 'failed' in result.stderr


def test_pareto_dominance_tradeoffs_and_equal_vectors(study):
    study.add('M1', (.85, 10, .8))
    study.add('M2', (.83, 12, .7))
    study.add('M3', (.87, 15, .8))
    study.add('M4', (.85, 10, .8))
    study.run()
    front = study.group('frontiers.json')
    assert front['frontier_method_ids'] == ['M1', 'M3', 'M4']
    assert front['objectives'] == {'D1/ACC': 'higher', 'D1/TIME': 'lower', 'D2/ACC': 'higher'}
    assert study.group('uct.json')['root_visits'] == 0
    assert study.group('uct.json')['recommended_method_id'] == 'M1'
    assert 'candidate_id' not in json.dumps(study.output('method-tree.json'))


def test_child_rewards_backpropagate_and_rereads_do_not_count(study):
    study.add('M1', (.7, 10, .7))
    study.run()
    study.add('M2', (.8, 10, .8), parent='M1')
    study.run()
    output = study.group('uct.json')
    assert output['stats']['M1']['direct_visits'] == 1
    assert output['stats']['M1']['direct_reward_sum'] == 1
    assert output['stats']['M2']['direct_visits'] == 0
    assert output['recommended_method_id'] == 'M2'
    assert output['selection_path'][-1]['unvisited'] is True
    before = {p.name: p.read_bytes() for p in study.target.glob('*.json')}
    study.run()
    assert before == {p.name: p.read_bytes() for p in study.target.glob('*.json')}
    study.add('M3', (.9, 9, .9), parent='M2')
    study.run()
    stats = study.group('uct.json')['stats']
    assert stats['M1']['visits'] == 2
    assert stats['M1']['direct_visits'] == 1
    assert stats['M2']['direct_visits'] == 1
    assert study.group('method-tree.json')['nodes']['M3']['parent_method_id'] == 'M2'


def test_duplicate_frontier_children_share_reward(study):
    study.add('M1', (.7, 10, .7))
    study.run()
    study.add('M2', (.8, 9, .8), 'M1')
    study.add('M3', (.8, 9, .8), 'M1')
    study.run()
    batches = next(iter(study.output('history.json')['groups'].values()))['batches']
    assert batches[1]['methods']['M2']['reward'] == .5
    assert batches[1]['methods']['M3']['reward'] == .5
    assert study.group('uct.json')['stats']['M1']['direct_visits'] == 2


def test_dominated_child_has_zero_reward(study):
    study.add('M1', (.8, 10, .8))
    study.run()
    study.add('M2', (.7, 11, .7), 'M1')
    study.run()
    stats = study.group('uct.json')['stats']['M1']
    assert stats['direct_visits'] == 1 and stats['direct_reward_sum'] == 0


def test_incomplete_and_failed_runs_do_not_count(study):
    study.add('M1', (.8, 10, .8))
    study.run()
    study.add('M2', (.9, 9, .9), 'M1')
    study.runs[-1]['status'] = 'fail'
    study.save()
    study.run()
    assert 'M2' in study.group('frontiers.json')['exclusions']
    assert study.group('uct.json')['root_visits'] == 0
    study.runs[-1]['status'] = 'success'
    study.save()
    study.run()
    assert study.group('uct.json')['root_visits'] == 1


@pytest.mark.parametrize('case', ['duplicate', 'missing_metric', 'mixed_commit', 'nonfinite'])
def test_invalid_measurements_are_excluded(study, case):
    study.add('M1', (.8, 10, .8))
    if case == 'duplicate':
        study.runs.append(deepcopy(study.runs[0]))
    elif case == 'missing_metric':
        study.runs[0]['metrics'].pop()
    elif case == 'mixed_commit':
        study.runs[0]['method_git_commit'] = 'other'
    else:
        study.runs[0]['metrics'][0]['reported_value'] = float('nan')
    study.save()
    study.run()
    assert study.group('frontiers.json')['frontier_method_ids'] == []
    assert study.group('frontiers.json')['exclusions']['M1']


def test_repetitions_aggregate_per_dataset(study):
    study.add('M1', (.8, 10, .8))
    study.runs[1]['metrics'][0]['reported_value'] = .6
    study.save()
    study.run()
    scores = study.group('method-tree.json')['nodes']['M1']['measurement']['scores']
    assert scores['D1/ACC']['mean'] == pytest.approx(.7)
    assert scores['D1/ACC']['count'] == 2
    assert scores['D2/ACC']['mean'] == .8


def test_frozen_method_stays_on_frontier_but_not_expandable(study):
    study.add('M1', (.8, 10, .8), status='frozen')
    study.run()
    assert study.group('frontiers.json')['frontier_method_ids'] == ['M1']
    assert study.group('frontiers.json')['expandable_method_ids'] == []
    assert study.group('uct.json')['recommended_method_id'] is None
    study.methods[0]['status'] = 'active'
    study.save()
    study.run()
    assert study.group('uct.json')['recommended_method_id'] == 'M1'


@pytest.mark.parametrize('case', ['missing', 'cycle'])
def test_broken_lineage_is_reported(study, case):
    study.add('M1', (.8, 10, .8), parent='UNKNOWN' if case == 'missing' else 'M1')
    study.run()
    assert study.group('method-tree.json')['nodes']['M1']['issues']
    assert study.group('uct.json')['recommended_method_id'] is None


def test_missing_ancestor_score_not_retroactively_rewarded(study):
    study.add('M1', (.7, 10, .7))
    study.runs.clear()
    study.add('M2', (.8, 9, .8), parent='M1')
    study.run()
    assert study.group('uct.json')['feedback_issues']
    assert study.group('uct.json')['root_visits'] == 0


@pytest.mark.parametrize('change', ['measurement', 'protocol', 'parent'])
def test_settled_history_cannot_be_silently_rewritten(study, change):
    study.add('M1', (.7, 10, .7))
    study.add('M2', (.8, 9, .8), parent='M1')
    study.run()
    before = (study.target / 'history.json').read_bytes()
    if change == 'measurement':
        study.runs[-1]['metrics'][0]['reported_value'] = .9
    elif change == 'protocol':
        study.plan['repetitions'] = 1
    else:
        study.methods[1]['parent_method_id'] = None
    study.save()
    with pytest.raises(report.RecordError, match='changed'):
        study.run()
    assert (study.target / 'history.json').read_bytes() == before


@pytest.mark.parametrize('kind,scope', [('ablation', 'search'), ('analysis', 'search'), ('main', 'full')])
def test_only_main_search_is_analyzed(study, kind, scope):
    study.add('M1', (.8, 10, .8))
    study.plan.update(type=kind, scope=scope)
    study.save()
    study.run()
    assert study.output('frontiers.json')['experiments'] == {}


def test_experiments_stay_separate_and_cli_works(study):
    study.add('M1', (.8, 10, .8))
    other = deepcopy(study.plan)
    other['experiment_id'] = 'E2'
    write(study.attempt / 'experiment/design/experiments.json', {'experiments': [study.plan, other]})
    result = subprocess.run([sys.executable, str(SCRIPT), '--workspace', str(study.root)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert set(study.output('frontiers.json')['experiments']) == {'E1', 'E2'}
    assert study.group('frontiers.json')['frontier_method_ids'] == ['M1']
    assert study.output('frontiers.json')['experiments']['E2']['frontier_method_ids'] == []


def test_uct_scores_actions_with_actual_parent_visit_counts(study):
    study.add('M1', (.7, 10, .7))
    study.run()
    study.add('M2', (.8, 10, .8), 'M1')
    study.run()
    study.add('M3', (.9, 9, .9), 'M2')
    study.run()
    group = study.group('uct.json')
    descend = next(action for action in group['actions']
                   if action['node_method_id'] == 'M1' and action['method_id'] == 'M2')
    assert descend['parent_visits'] == 2
    assert descend['visits'] == 1
    assert descend['mean_reward'] == 1
    assert descend['uct_score'] == pytest.approx(1 + (2 * report.math.log(2)) ** .5)
    assert group['selection_path'][-1]['method_id'] == 'M3'


def test_diagnostics_do_not_affect_dominance(study):
    study.add('M1', (.8, 100, .8))
    study.add('M2', (.7, 1, .7))
    metric_path = study.attempt / 'experiment/design/metrics.json'
    document = json.loads(metric_path.read_text())
    document['metrics'][1]['search_objective'] = False
    write(metric_path, document)
    study.run()
    assert study.group('frontiers.json')['frontier_method_ids'] == ['M1']
    assert 'D1/TIME' not in study.group('frontiers.json')['objectives']
    assert 'D1/TIME' in study.group('method-tree.json')['nodes']['M1']['measurement']['scores']


def test_design_only_baseline_is_measured_reference_root(study):
    study.add('M1', (.8, 10, .8))
    study.add('M2', (.7, 11, .7), 'M1')
    write(study.attempt / 'method/method.json', {'methods': [study.methods[1]]})
    method_path = study.attempt / 'experiment/design/methods.json'
    document = json.loads(method_path.read_text())
    document['methods'][0]['role'] = 'baseline'
    write(method_path, document)
    study.run()
    assert study.group('frontiers.json')['frontier_method_ids'] == ['M1']
    node = study.group('method-tree.json')['nodes']['M1']
    assert node['role'] == 'baseline' and node['measurement']['complete']
    assert study.group('uct.json')['recommended_method_id'] is None


def test_history_recovers_derived_file_interruption(study):
    study.add('M1', (.7, 10, .7))
    study.add('M2', (.8, 9, .8), 'M1')
    study.run()
    expected = study.group('uct.json')
    history = (study.target / 'history.json').read_bytes()
    (study.target / 'uct.json').unlink()
    (study.target / 'frontiers.json').write_text('stale partial file')
    study.run()
    assert study.group('uct.json') == expected
    assert (study.target / 'history.json').read_bytes() == history
    assert len({study.output(name)['generation_id'] for name in ['frontiers.json', 'uct.json', 'method-tree.json']}) == 1
