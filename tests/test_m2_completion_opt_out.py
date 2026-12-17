"""M2 opts out of the inherited completion judge while retaining Python hooks."""
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import SkillLoader
from copanion.skills.registry import SkillRegistry

ROOT = Path(__file__).resolve().parents[1]
STAGES = [
    'research-experiment-design', 'research-experiment-implementation',
    'research-method-design', 'research-method-implementation',
    'research-method-evaluation', 'research-result-analysis',
]


@pytest.mark.parametrize('name', STAGES)
def test_m2_disables_parent_judge_but_keeps_python(name):
    loader = SkillLoader()
    parent = loader.load(ROOT / 'skills/auto-research')
    path = ROOT / 'skills' / name
    stage = loader.load(path)
    registry = SkillRegistry()
    registry.register(parent)
    registry.register(stage)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._active_skill = stage

    assert parent.metadata.completion_criteria
    assert stage.metadata.completion_criteria is False
    assert executor.get_completion_criteria() is None
    assert not executor.has_completion_criteria()
    assert stage.metadata.on_complete == 'validate_completion.py'
    assert executor.has_completion_validator()

    # Omitting the field still inherits criteria; only explicit false opts out.
    stage.metadata.completion_criteria = None
    assert executor.has_completion_criteria()
