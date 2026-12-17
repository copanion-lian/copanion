"""Experiment design validates metric references separately for each dataset."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from tests.test_research_template_schema_versions import _load_validator


@pytest.fixture
def design(tmp_path):
    templates = Path(__file__).resolve().parents[1] / 'skills/research-experiment-design/templates'
    documents = {}
    for name in ('datasets', 'methods', 'metrics', 'experiments', 'experiment_contract'):
        documents[name] = json.loads((templates / f'{name}.template.json').read_text())
        documents[name].pop('template')
    documents['methods']['methods'][0]['role'] = 'proposed'
    dataset = documents['datasets']['datasets'][0]
    dataset2 = {**dataset, 'dataset_id': 'D2', 'dataset_name': 'second dataset'}
    documents['datasets']['datasets'].append(dataset2)
    metric = documents['metrics']['metrics'][0]
    metric2 = {**metric, 'metric_id': 'METRIC2', 'metric_name': 'second metric'}
    documents['metrics']['metrics'].append(metric2)
    experiment = documents['experiments']['experiments'][0]
    experiment.update(plan_status='active', device='cpu')
    method = documents['methods']['methods'][0]
    experiment['methods'] = [{k: method[k] for k in ('method_id', 'method_name')}]
    experiment['datasets'].append({
        'dataset_id': 'D2', 'dataset_name': 'second dataset',
        'metrics': [{'metric_id': 'METRIC2', 'metric_name': 'second metric'}]})
    return tmp_path, documents


def validate(design):
    root, documents = design
    folder = root / 'experiment/design'
    folder.mkdir(parents=True, exist_ok=True)
    for name, document in documents.items():
        (folder / f'{name}.json').write_text(json.dumps(document))
    (folder / 'experiment_plan.md').write_text('Experiment plan')
    return _load_validator('research-experiment-design')._validate_workspace(root)


def test_datasets_can_use_different_metrics(design):
    assert validate(design) == []


@pytest.mark.parametrize('case', ['missing', 'empty', 'unknown', 'wrong_name', 'duplicate', 'not_list'])
def test_invalid_dataset_metrics_are_reported(design, case):
    dataset = design[1]['experiments']['experiments'][0]['datasets'][1]
    if case == 'missing':
        dataset.pop('metrics')
    elif case == 'empty':
        dataset['metrics'] = []
    elif case == 'not_list':
        dataset['metrics'] = {}
    elif case == 'duplicate':
        dataset['metrics'].append(deepcopy(dataset['metrics'][0]))
    else:
        dataset['metrics'][0]['metric_id' if case == 'unknown' else 'metric_name'] = 'UNKNOWN'
    errors = validate(design)
    assert errors and all('experiments[1].datasets[2].metrics' in error for error in errors)


def test_experiment_level_metrics_are_rejected(design):
    design[1]['experiments']['experiments'][0]['metrics'] = []
    assert any('declare metrics under each datasets[] entry' in error for error in validate(design))


@pytest.mark.parametrize('role', ['proposed', 'baseline', 'variant'])
def test_method_roles(design, role):
    design[1]['methods']['methods'][0]['role'] = role
    assert validate(design) == []


@pytest.mark.parametrize('role', ['control', 'ablation', '', None, [], 'proposed | baseline | variant'])
def test_invalid_method_roles(design, role):
    design[1]['methods']['methods'][0]['role'] = role
    assert any('.role must be one of' in error for error in validate(design))


@pytest.mark.parametrize('reference', [[], ['method.md'], '', None])
def test_method_reference_must_be_nonempty_string(design, reference):
    design[1]['methods']['methods'][0]['references'] = reference
    assert any('methods[1] requires non-empty references' in error for error in validate(design))
