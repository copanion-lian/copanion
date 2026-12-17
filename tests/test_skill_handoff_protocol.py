"""Decision-aware handoffs check completion only for ACCEPT."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from copanion.tools.skill_tools import ActivateSkillTool, DeactivateSkillTool
from copanion.skills.loader import SkillLoader

A = "research-result-analysis"
B = "research-paper-draft"
UPSTREAM = "research-experiment-run"
SKILLS_ROOT = Path(__file__).resolve().parents[1] / "skills"
INSTALLED_STAGES = [
    step.skill for step in SkillLoader().load(SKILLS_ROOT / "auto-research").metadata.steps
]


class Executor:
    def __init__(self, workspace, *, protocol=True, validator=None, criteria=False):
        self.workspace = workspace
        self.parent = SimpleNamespace(
            name="auto-research",
            metadata=SimpleNamespace(handoff_protocol=protocol, max_stage_revisits=2),
        )
        self.skills = {
            name: SimpleNamespace(name=name, instructions=(
                "## Stage Routing\n\n| Allowed decision | Allowed transitions |\n|---|---|\n"
                "| `ACCEPT` | `next_stage: next uncompleted stage in <workspace>/workflow_plan.json` |\n"
                f"| `REFINE` | `next_stage: {UPSTREAM}` |\n"
                "| `PIVOT` | `next_stage: research-direction-formulation` |\n"
            ), metadata=SimpleNamespace(
                parent_skill="auto-research", handoff_protocol=False,
            )) for name in (A, B, UPSTREAM, "research-outside-plan")
        }
        self.registry = SimpleNamespace(
            get=lambda name: self.parent if name == "auto-research" else self.skills.get(name),
            list_skills=lambda: list(self.skills),
        )
        self.active = self.skills[A]
        self._workflow_state = {"orchestrator": "auto-research"}
        self._activated_stages = {A}
        self._completed_stages = {UPSTREAM}
        self._skipped_stages = set()
        self._transition_ready = None
        self._stage_revisit_counts = {}
        self.validator = validator
        self.validator_calls = 0
        self.criteria = criteria
        self.completed = []
        self.fail_activation = False

    def get_active_skill(self):
        return self.active

    def get_active_workspace_path(self):
        return str(self.workspace)

    def get_active_orchestrator(self):
        return self.parent

    def has_active_helper(self):
        return False

    def workflow_stage_id(self, skill):
        return skill if isinstance(skill, str) else skill.name

    _tracking_name_for_input = workflow_stage_id
    stage_tracking_name = workflow_stage_id

    def is_legacy_stage_alias(self, skill):
        return False

    def workflow_stage_order(self, name):
        return None

    def is_workflow_step_skill(self, name):
        return name in self.skills

    def has_completion_validator(self):
        return True

    def has_completion_criteria(self):
        return self.criteria

    def validate_completion(self):
        self.validator_calls += 1
        return self.validator

    def complete_workflow_step(self, name, result=""):
        self.completed.append(name)
        self._completed_stages.add(name)

    def deactivate_skill(self):
        self.active = None

    @property
    def _active_skill(self):
        return self.active

    def finish_ready_transition(self):
        from copanion.skills.executor import SkillExecutor
        SkillExecutor.finish_ready_transition(self)

    def activate_skill(self, name):
        if self.fail_activation:
            return None
        self.finish_ready_transition()
        self.active = self.skills[name]
        self._activated_stages.add(name)
        return self.active


@pytest.fixture
def executor(tmp_path):
    (tmp_path / "workflow_plan.json").write_text(json.dumps({
        "planned_stages": [UPSTREAM, A, B],
    }))
    return Executor(tmp_path)


async def submit(executor, decision="ACCEPT", target=B, tool=None):
    return await (tool or DeactivateSkillTool(executor)).execute(
        decision=decision, next_stage=target, reason="Evidence supports this route.")


@pytest.mark.asyncio
async def test_accept_runs_checks_then_completes_on_activation(executor):
    assert 'Completion checks passed' in await submit(executor)
    assert executor.active.name == A and executor.completed == []
    assert 'activated' in await ActivateSkillTool(executor).execute(B)
    assert executor.completed == [A] and executor.validator_calls == 1


@pytest.mark.asyncio
async def test_refine_skips_python_and_agent_and_does_not_complete(executor):
    executor.validator = 'HARD BLOCK: missing implementation'
    executor.criteria = True
    async def review(**kwargs):
        pytest.fail('REFINE must not invoke completion review')
    tool = DeactivateSkillTool(executor, on_completion_reflection=review)
    assert 'skipped' in await submit(executor, 'REFINE', UPSTREAM, tool)
    assert executor.validator_calls == 0
    assert 'activated' in await ActivateSkillTool(executor).execute(UPSTREAM)
    assert executor.active.name == UPSTREAM and executor.completed == []
    assert A not in executor._completed_stages


@pytest.mark.asyncio
async def test_pivot_skips_completion(executor):
    target = 'research-direction-formulation'
    executor.skills[target] = SimpleNamespace(name=target)
    (executor.workspace / 'workflow_plan.json').write_text(json.dumps({'planned_stages': [target, A, B]}))
    assert 'skipped' in await submit(executor, 'PIVOT', target)
    assert 'activated' in await ActivateSkillTool(executor).execute(target)
    assert executor.completed == [] and executor.validator_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('decision,target', [('REFINE', B), ('REFINE', None), ('PIVOT', B), ('ACCEPT', UPSTREAM), ('ACCEPT', None), ('BAD', B)])
async def test_invalid_route_never_grants_exit(executor, decision, target):
    await submit(executor, decision, target)
    assert executor._transition_ready is None and executor.validator_calls == 0
    assert executor.active.name == A


@pytest.mark.asyncio
async def test_disallowed_decision_and_unselected_target(executor):
    executor.active.instructions = '## Stage Routing\n| `ACCEPT` | next stage |\n'
    assert 'not allowed' in await submit(executor, 'REFINE', UPSTREAM)
    executor.active.instructions += '| `REFINE` | `next_stage: research-outside-plan` |\n'
    assert 'not selected' in await submit(executor, 'REFINE', 'research-outside-plan')
    assert executor.validator_calls == 0


@pytest.mark.asyncio
async def test_arguments_required_for_handoff_only(executor):
    assert 'require deactivate_skill' in await DeactivateSkillTool(executor).execute()
    assert executor.validator_calls == 0
    executor.parent.metadata.handoff_protocol = False
    executor.has_completion_validator = lambda: False
    assert 'deactivated' in await DeactivateSkillTool(executor).execute()


@pytest.mark.asyncio
async def test_missing_reason_and_malformed_parameters(executor):
    for kwargs in [dict(decision='ACCEPT', next_stage=B, reason=''),
                   dict(decision='ACCEPT', next_stage=[], reason='why')]:
        await DeactivateSkillTool(executor).execute(**kwargs)
        assert executor._transition_ready is None
    assert executor.validator_calls == 0


@pytest.mark.asyncio
async def test_cannot_change_target_or_finish_after_refine(executor):
    await submit(executor, 'REFINE', UPSTREAM)
    assert 'differs' in await ActivateSkillTool(executor).execute(B)
    assert 'allowed routes' in await ActivateSkillTool(executor).execute(None)
    assert executor.completed == []
    assert 'Completion checks passed' in await submit(executor)
    assert executor.validator_calls == 1
    assert 'activated' in await ActivateSkillTool(executor).execute(B)


@pytest.mark.asyncio
async def test_failed_accept_can_refine_but_exhaustion_does_not_accept(executor):
    executor.validator = 'HARD BLOCK: missing evidence'
    tool = DeactivateSkillTool(executor)
    for _ in range(7):
        response = await submit(executor, tool=tool)
        assert executor._transition_ready is None
    assert 'retry limit' in response
    assert 'ACCEPT is not approved' in response
    assert 'skipped' in await submit(executor, 'REFINE', UPSTREAM, tool)
    assert executor.validator_calls == 7
    assert 'activated' in await ActivateSkillTool(executor).execute(UPSTREAM)
    assert executor.completed == []


@pytest.mark.asyncio
async def test_agent_review_only_after_python_passes(executor):
    executor.criteria = True
    reviews = []
    async def review(**kwargs):
        reviews.append(kwargs)
        return False, 'Explain the evidence'
    tool = DeactivateSkillTool(executor, on_completion_reflection=review)
    executor.validator = 'missing output'
    await submit(executor, tool=tool)
    assert not reviews
    executor.validator = None
    assert 'Explain the evidence' in await submit(executor, tool=tool)
    assert len(reviews) == 1 and executor._transition_ready is None


def installed_executor(workspace, stage):
    """Exercise the handoff tools with installed instructions and configured checks."""
    executor = Executor(workspace)
    loader = SkillLoader()
    executor.skills = {name: loader.load(SKILLS_ROOT / name) for name in INSTALLED_STAGES}
    executor.active = executor.skills[stage]
    executor._completed_stages = set(INSTALLED_STAGES[:INSTALLED_STAGES.index(stage)])
    executor._activated_stages = {stage}
    executor.criteria = bool(executor.active.metadata.completion_criteria)
    executor.has_completion_validator = lambda: bool(executor.active.metadata.on_complete)
    (workspace / 'workflow_plan.json').write_text(json.dumps({'planned_stages': INSTALLED_STAGES}))
    return executor


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', INSTALLED_STAGES)
async def test_installed_stage_accept_reaches_configured_checks(tmp_path, stage):
    executor = installed_executor(tmp_path, stage)
    reviews = []

    async def review(**kwargs):
        reviews.append(kwargs['skill_name'])
        return True, 'Evidence reviewed.'

    index = INSTALLED_STAGES.index(stage)
    target = INSTALLED_STAGES[index + 1] if index + 1 < len(INSTALLED_STAGES) else None
    tool = DeactivateSkillTool(executor, on_completion_reflection=review)
    response = await submit(executor, target=target, tool=tool)
    assert executor._transition_ready is not None, response
    assert executor.validator_calls == int(bool(executor.active.metadata.on_complete))
    assert reviews == ([stage] if executor.criteria else [])
    assert executor.completed == []
    await ActivateSkillTool(executor).execute(target)
    assert executor.completed == [stage]
    assert (executor.active.name if executor.active else None) == target


@pytest.mark.asyncio
@pytest.mark.parametrize('stage,target', [
    ('research-solution-survey', 'research-problem-formulation'),
    ('research-readiness-check', 'research-problem-formulation'),
    ('research-readiness-check', 'research-solution-survey'),
    ('research-method-optimization', 'research-evaluation-setup'),
    ('research-analysis-experiment', 'research-method-optimization'),
    ('research-analysis-experiment', 'research-evaluation-setup'),
    ('research-experimental-review', 'research-evaluation-setup'),
    ('research-experimental-review', 'research-method-optimization'),
    ('research-experimental-review', 'research-analysis-experiment'),
    ('research-paper-review', 'research-paper-draft'),
    ('research-paper-review', 'research-experimental-review'),
])
async def test_installed_stage_refine_returns_without_completion(tmp_path, stage, target):
    executor = installed_executor(tmp_path, stage)
    executor.validator = 'HARD BLOCK: unfinished work'

    async def review(**kwargs):
        pytest.fail('REFINE must not invoke the completion reviewer')

    tool = DeactivateSkillTool(executor, on_completion_reflection=review)
    response = await submit(executor, 'REFINE', target, tool)
    assert executor._transition_ready is not None, response
    assert executor.validator_calls == 0
    await ActivateSkillTool(executor).execute(target)
    assert executor.active.name == target and executor.completed == []


@pytest.mark.asyncio
async def test_installed_method_optimization_cannot_bypass_failed_review(tmp_path):
    stage = 'research-method-optimization'
    executor = installed_executor(tmp_path, stage)
    reviews = []

    async def review(**kwargs):
        reviews.append(kwargs['skill_name'])
        return False, 'Test the remaining promising direction.'

    tool = DeactivateSkillTool(executor, on_completion_reflection=review)
    response = await submit(executor, target='research-analysis-experiment', tool=tool)
    assert 'Test the remaining promising direction.' in response
    assert executor.validator_calls == 1 and reviews == [stage]
    assert executor._transition_ready is None and executor.completed == []
    assert executor.active.name == stage


@pytest.mark.asyncio
async def test_terminal_accept_and_ready_state(executor):
    executor._completed_stages.add(B)
    assert 'Completion checks passed' in await submit(executor, target=None)
    assert 'already approved' in await submit(executor, target=None)
    assert 'final summary' in await ActivateSkillTool(executor).execute(None)
    assert executor.completed == [A] and executor.active is None
    assert executor.validator_calls == 1


@pytest.mark.asyncio
async def test_ready_target_rechecked_against_plan(executor):
    await submit(executor)
    (executor.workspace / 'workflow_plan.json').write_text(json.dumps({'planned_stages': [A]}))
    assert 'not selected' in await ActivateSkillTool(executor).execute(B)
    assert executor._transition_ready is None and executor.completed == []


@pytest.mark.asyncio
async def test_permission_is_bound_to_workspace(executor, tmp_path):
    await submit(executor)
    other = tmp_path / 'other'
    other.mkdir()
    executor.workspace = other
    assert 'deactivate_skill' in await ActivateSkillTool(executor).execute(B)
    assert executor.completed == []


@pytest.mark.asyncio
async def test_activation_failure_preserves_old_stage(executor):
    await submit(executor, 'REFINE', UPSTREAM)
    executor.fail_activation = True
    await ActivateSkillTool(executor).execute(UPSTREAM)
    assert executor.active.name == A and executor.completed == []


def test_schema_and_reset(executor):
    tool = DeactivateSkillTool(executor)
    assert set(tool.input_schema['properties']) == {'decision', 'next_stage', 'reason'}
    assert not tool.input_schema.get('required')
    executor._transition_ready = {'decision': 'REFINE'}
    tool.reset_task_state()
    assert executor._transition_ready is None


@pytest.mark.asyncio
async def test_direct_handoff_marker_requires_arguments(executor):
    executor.is_workflow_step_skill = lambda name: False
    executor.parent.metadata.handoff_protocol = False
    executor.active.metadata.handoff_protocol = True
    assert 'require deactivate_skill' in await DeactivateSkillTool(executor).execute()
    assert 'deactivate_skill' in await ActivateSkillTool(executor).execute(B)
    assert executor.validator_calls == 0


@pytest.mark.asyncio
async def test_changed_target_allowed_on_second_activation(executor):
    executor.active.instructions = executor.active.instructions.replace(
        f"`next_stage: {UPSTREAM}`", f"`next_stage: {UPSTREAM}`; `next_stage: {B}`")
    await submit(executor, "REFINE", UPSTREAM)
    assert "differs" in await ActivateSkillTool(executor).execute(B)
    assert executor.active.name == A
    # The warning survives recreating the tool, but does not alter the decision.
    assert "activated" in await ActivateSkillTool(executor).execute(B)
    assert executor.active.name == B
    assert executor.completed == [] and executor.validator_calls == 0


@pytest.mark.asyncio
async def test_new_deactivation_resets_target_warning(executor):
    await submit(executor, "REFINE", UPSTREAM)
    assert "differs" in await ActivateSkillTool(executor).execute(B)
    assert "already approved" in await submit(executor, "REFINE", UPSTREAM)
    assert "differs" in await ActivateSkillTool(executor).execute(B)
    assert "activated" in await ActivateSkillTool(executor).execute(UPSTREAM)


@pytest.mark.asyncio
@pytest.mark.parametrize("target, error", [
    ("unknown", "not found"),
    ("research-outside-plan", "not selected"),
    (B, "allowed routes"),
])
async def test_second_mismatch_keeps_route_and_plan_checks(executor, target, error):
    await submit(executor, "REFINE", UPSTREAM)
    assert "differs" in await ActivateSkillTool(executor).execute(target)
    assert error in await ActivateSkillTool(executor).execute(target)
    assert executor.active.name == A and executor.completed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("decision, target", [("ACCEPT", B), ("REFINE", UPSTREAM)])
async def test_approval_requests_direct_activation(executor, decision, target):
    response = await submit(executor, decision, target)
    assert "activate_skill directly" in response
    assert "generate" not in response.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'HARD BLOCK: missing evidence'])
async def test_python_only_completion_does_not_call_registered_judge(executor, failure):
    from unittest.mock import AsyncMock

    executor.validator = failure
    executor.criteria = False
    judge = AsyncMock(return_value=(False, 'Must not run'))
    tool = DeactivateSkillTool(executor, on_completion_reflection=judge)
    result = await submit(executor, tool=tool)
    assert executor.validator_calls == 1
    judge.assert_not_awaited()
    if failure:
        assert 'rejected' in result
        assert executor._transition_ready is None
    else:
        assert 'Completion checks passed' in result
        assert executor._transition_ready is not None
