"""Installed twelve-stage workflow loads and selects current M2 artifacts."""
import importlib.util
import json
from pathlib import Path
import re

import pytest
import yaml
from copanion.skills.loader import SkillLoader

SKILLS = Path(__file__).resolve().parents[1] / 'skills'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def test_stage_allowlist_matches_orchestrator_and_topic_init(tmp_path):
    common = load('updated_common', SKILLS / 'auto-research/scripts/validation_common.py')
    topic = load('updated_topic', SKILLS / 'research-topic-init/scripts/validate_completion.py')
    metadata = yaml.safe_load((SKILLS / 'auto-research/SKILL.md').read_text().split('---', 2)[1])
    names = [entry['skill'] for entry in metadata['steps']]
    assert names == list(common.AUTO_RESEARCH_STAGES)
    assert len(names) == 12
    write(tmp_path / 'workflow_plan.json', {'planned_stages': names, 'rationale': 'Empirical research.'})
    (tmp_path / 'user').mkdir()
    (tmp_path / 'user/initial_instruction.md').write_text('Develop and evaluate a method.')
    (tmp_path / 'env').mkdir()
    (tmp_path / 'env/hardware.md').write_text('CPU environment.')
    assert topic.validate_workspace(tmp_path) == []
    assert 'on_complete' not in metadata
    assert 'on_step_transition' not in metadata


@pytest.mark.parametrize('states,expected', [
    (['active', 'completed'], ['E1']),
    (['completed'], []),
    (['completed', 'completed'], []),
    (['active', 'active'], ['E1', 'E2']),
    (['revise', 'active'], ['E2']),
    (['pending', 'discarded'], []),
])
def test_installed_workflow_selects_only_active_experiments(tmp_path, states, expected):
    selector = load('installed_lifecycle', SKILLS / 'auto-research/scripts/lifecycle_validation.py')
    entries = [{'experiment_id': f'E{i}', 'status': status} for i, status in enumerate(states, 1)]
    write(tmp_path / 'problems/D1/experiments/experiments.json', {'experiments': entries})
    targets, errors = selector.active_experiments(tmp_path)
    assert [row['experiment_id'] for _, row in targets] == expected
    assert bool(errors) == (not expected)


def test_loader_and_registered_hooks_resolve_all_installed_stages():
    loader = SkillLoader()
    parent = loader.load(SKILLS / 'auto-research')
    names = [step.skill for step in parent.metadata.steps]
    validator = load('registered_hooks', SKILLS / 'auto-research/scripts/validate_completion.py')
    for name in names:
        stage = loader.load(SKILLS / name)
        assert stage.metadata.name == name
        _, issue = validator.registered_validator(name)
        assert issue is None
        section = re.search(r'(?ms)^## Stage Routing\s*\n(.*?)(?=^## |\Z)', stage.instructions)
        assert section is not None
        for target in re.findall(r'next_stage:\s*(research-[a-z-]+)', section[1]):
            assert target in names
    hook, issue = validator.registered_validator('research-experimental-review')
    assert hook is None and issue is None


def test_retired_stage_is_rejected_by_topic_init(tmp_path):
    topic = load('updated_topic_retired', SKILLS / 'research-topic-init/scripts/validate_completion.py')
    write(tmp_path / 'workflow_plan.json', {
        'planned_stages': ['research-topic-init', 'research-experiment-design'],
        'rationale': 'Old workflow'})
    (tmp_path / 'user').mkdir()
    (tmp_path / 'user/initial_instruction.md').write_text('Research')
    (tmp_path / 'env').mkdir()
    (tmp_path / 'env/hardware.md').write_text('CPU')
    assert any('research-experiment-design' in e for e in topic.validate_workspace(tmp_path))
