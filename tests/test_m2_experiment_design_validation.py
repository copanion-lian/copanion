"""Structural design checks and shared helper discovery after relocating a skill."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / 'skills/m2_skills/0-research-experiment-design'
spec = importlib.util.spec_from_file_location('design_validator', SKILL / 'scripts/validate_completion.py')
validator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validator)


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


@pytest.fixture
def workspace(tmp_path):
    write(tmp_path / 'attempts/attempts.json', {'active_attempt_id': 'A1'})
    root = tmp_path / 'attempts/A1/experiment/E1'
    for path in (SKILL / 'templates').glob('*.json'):
        document = json.loads(path.read_text())
        document.pop('template')
        name = path.name.replace('.template', '')
        if name == 'experiment_plan.json':
            document['experiments'][0]['status'] = 'active'
            output = root.parent / name
        else:
            output = root / 'design' / name
        write(output, document)
    return tmp_path


def test_template_types_and_no_cross_registry_checks(workspace):
    assert validator.validate_workspace(workspace) == []
    path = workspace / 'attempts/A1/experiment/E1/design/methods.json'
    data = json.loads(path.read_text())
    data['methods'][0]['method_id'] = 'unmatched'
    write(path, data)
    assert validator.validate_workspace(workspace) == []
    del data['methods'][0]['description']
    data['methods'][0]['references'] = []
    write(path, data)
    errors = validator.validate_workspace(workspace)
    assert any('description is required' in e for e in errors)
    assert any('references must be str' in e for e in errors)


@pytest.mark.parametrize('reference, valid', [
    ('attempts/A1/experiment/E1/design/method/M1/M1-V1.md', True),
    ('missing/paper.pdf', False),
    ('/tmp/paper.pdf', False),
    ('../paper.pdf', False),
    ('https://example.com/paper.pdf', True),
    ('Smith2025', True),
])
def test_reference_paths(workspace, reference, valid):
    path = workspace / 'attempts/A1/experiment/E1/design/methods.json'
    data = json.loads(path.read_text())
    data['methods'][0]['references'] = reference
    write(path, data)
    assert (validator.validate_workspace(workspace) == []) == valid


def test_skill_can_move_directly_under_skills(workspace, tmp_path):
    skills = tmp_path / 'relocated/skills'
    shutil.copytree(SKILL, skills / SKILL.name)
    shared = skills / 'auto-research/scripts'
    shared.mkdir(parents=True)
    shutil.copy(ROOT / 'skills/auto-research/scripts/validation_common.py', shared)
    result = subprocess.run(
        ['python', str(skills / SKILL.name / 'scripts/validate_completion.py'), str(workspace)],
        capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
