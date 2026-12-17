import importlib.util
import json
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SKILLS = [ROOT / 'skills/auto-research', *sorted((ROOT / 'skills').glob('research-*')),
          *sorted((ROOT / 'skills').glob('iai-*'))]
TEMPLATES = [path for skill in SKILLS for path in (skill / 'templates').rglob('*.json')]


@pytest.mark.parametrize('path', TEMPLATES, ids=lambda path: str(path.relative_to(ROOT)))
def test_templates_have_no_schema_version(path):
    def check(value):
        if isinstance(value, dict):
            assert 'schema_version' not in value
            for item in value.values():
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
    check(json.loads(path.read_text(encoding='utf-8')))


def _load_validator(skill_name):
    path = ROOT / 'skills' / skill_name / 'scripts/validate_completion.py'
    spec = importlib.util.spec_from_file_location(skill_name.replace('-', '_') + '_validator', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_code_generation_collection_needs_no_version():
    module = _load_validator('research-code-generation')
    errors = []
    entries = module._collection({'datasets': [{'dataset_id': 'D1'}]},
                                 'datasets.json', 'datasets', errors)
    assert entries == [{'dataset_id': 'D1'}]
    assert errors == []
    module._collection({'datasets': 'invalid'}, 'datasets.json', 'datasets', errors)
    assert errors


def test_topic_plan_needs_no_version(tmp_path):
    validator = _load_validator('research-topic-init')
    for relative in ('user/initial_instruction.md', 'env/hardware.md'):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('Research task context', encoding='utf-8')
    plan = {'planned_stages': ['research-topic-init'], 'rationale': 'Initialize the task.'}
    path = tmp_path / 'workflow_plan.json'
    path.write_text(json.dumps(plan), encoding='utf-8')
    assert validator.validate_workspace(tmp_path) == []
    del plan['rationale']
    path.write_text(json.dumps(plan), encoding='utf-8')
    assert 'workflow_plan.json missing field(s): rationale' in validator.validate_workspace(tmp_path)


def test_paper_registry_templates_need_no_version():
    validator = _load_validator('research-paper-draft')
    errors = []
    for spec in validator.REGISTRIES:
        validator._validate_template(spec, errors)
    assert errors == []
