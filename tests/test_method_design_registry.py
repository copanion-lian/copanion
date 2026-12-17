"""Method designs are individual files indexed by a cumulative registry."""
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/research-method-design/scripts/validate_completion.py'
spec = importlib.util.spec_from_file_location('method_design_registry_validator', SCRIPT)
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)


@pytest.fixture
def study(tmp_path):
    folder = tmp_path / 'attempts/A1/method'
    folder.mkdir(parents=True)
    (tmp_path / 'attempts/attempts.json').write_text(json.dumps({'active_attempt_id': 'A1'}))
    methods = []
    for mid, parent, status in [('M1', None, 'active'), ('M2', 'M1', 'active'), ('M3', 'M1', 'frozen')]:
        (folder / f'{mid}.md').write_text(f'# {mid}\nA concrete method design.')
        methods.append({'method_id': mid, 'parent_method_id': parent, 'status': status,
                        'method_name': mid, 'description': 'A method', 'design_path': f'method/{mid}.md'})
    return tmp_path, folder, {'schema_version': 2, 'methods': methods}


def validate(study):
    root, folder, document = study
    (folder / 'method.json').write_text(json.dumps(document))
    return validator.validate_workspace(root)


def test_multiple_active_and_frozen_designs_pass_without_method_md(study):
    assert validate(study) == []
    assert not (study[1] / 'method.md').exists()


@pytest.mark.parametrize('change,expected', [
    ({'design_path': 'method/method.md'}, 'design_path must be method/M2.md'),
    ({'design_path': 'method/M1.md'}, 'design_path must be method/M2.md'),
    ({'method_id': 'M1'}, 'duplicates M1'),
    ({'status': 'completed'}, 'status must be active or frozen'),
    ({'parent_method_id': 'M2'}, 'cannot refer to itself'),
    ({'parent_method_id': ''}, 'parent_method_id must be a non-empty string'),
    ({'method_id': '../outside'}, 'method_id must contain only'),
])
def test_invalid_entry_is_rejected(study, change, expected):
    study[2]['methods'][1].update(change)
    assert any(expected in error for error in validate(study))


@pytest.mark.parametrize('damage', ['missing', 'empty', 'redirect'])
def test_every_registered_design_must_be_its_own_readable_file(study, damage):
    path = study[1] / 'M3.md'
    path.unlink()
    if damage == 'empty':
        path.write_text(' ')
    elif damage == 'redirect':
        path.symlink_to(study[1] / 'M1.md')
    assert any('methods[2].design_path' in error for error in validate(study))


def test_parent_field_is_required_even_for_root(study):
    del study[2]['methods'][0]['parent_method_id']
    assert any('parent_method_id is required' in error for error in validate(study))


def test_legacy_single_method_record_is_rejected(study):
    study[2]['method'] = study[2].pop('methods')[0]
    assert any('non-empty methods array' in error for error in validate(study))


def test_parent_may_appear_later_in_registry(study):
    study[2]['methods'].reverse()
    assert validate(study) == []


def test_unknown_parent_is_rejected_even_if_design_file_exists(study):
    study[2]['methods'][1]['parent_method_id'] = 'M99'
    (study[1] / 'M99.md').write_text('Unregistered design')
    assert any("parent_method_id 'M99' is not registered" in error for error in validate(study))


def test_parent_registered_in_experiment_design_is_accepted(study):
    study[2]['methods'][0]['parent_method_id'] = 'M99'
    path = study[1].parent / 'experiment/design/methods.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'methods': [{'method_id': 'M99', 'role': 'baseline'}]}))
    assert validate(study) == []


@pytest.mark.parametrize('document', [
    {'methods': {}},
    {'template': True, 'methods': [{'method_id': 'M99'}]},
    {'methods': [None, {'method_id': []}]},
])
def test_invalid_design_registry_does_not_supply_parent(study, document):
    study[2]['methods'][0]['parent_method_id'] = 'M99'
    path = study[1].parent / 'experiment/design/methods.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(document))
    assert any("parent_method_id 'M99' is not registered" in error for error in validate(study))


def test_parent_from_another_attempt_is_not_accepted(study):
    study[2]['methods'][0]['parent_method_id'] = 'M99'
    path = study[0] / 'attempts/A2/method/method.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'methods': [{'method_id': 'M99'}]}))
    assert any("parent_method_id 'M99' is not registered" in error for error in validate(study))
