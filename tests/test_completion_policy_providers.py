from copanion.core.completion.providers import (
    ArtifactQualityPolicyProvider,
    SkillValidationPolicyProvider,
)
from copanion.core.policy import PolicyContext, PolicySeverity


class _AgentWithArtifacts:
    def _artifact_quality_signals(self, task):
        return [
            {
                "check": "latex_citations_missing",
                "severity": "mandatory",
                "message": "citations missing",
                "suggested_action": "restore citations",
            }
        ]


class _SkillExecutor:
    def get_active_skill(self):
        return object()

    def has_history(self):
        return True

    def validate_completion(self):
        return "PDF missing"

    def validation_repeat_key(self, *, current_skill_name, validation_msg):
        return "export", "pdf-missing"


class _AgentWithSkill:
    skill_executor = _SkillExecutor()

    def _is_scoped_followup_answer_task(self, task):
        return False


def test_artifact_quality_provider_converts_legacy_signals():
    provider = ArtifactQualityPolicyProvider(_AgentWithArtifacts())

    signals = provider.collect(PolicyContext(task="paper task"))

    assert len(signals) == 1
    assert signals[0].code == "latex_citations_missing"
    assert signals[0].normalized_severity == PolicySeverity.BLOCK
    assert signals[0].to_legacy_dict()["severity"] == "mandatory"


def test_skill_validation_provider_reports_validation_failure():
    provider = SkillValidationPolicyProvider(_AgentWithSkill())

    signals = provider.collect(PolicyContext(task="research task"))

    assert len(signals) == 1
    assert signals[0].code == "skill_validation:export:pdf-missing"
    assert not signals[0].blocks_completion
    assert "PDF missing" in signals[0].message


def test_skill_validation_provider_preserves_hard_block_marker():
    class _HardExecutor(_SkillExecutor):
        def validate_completion(self):
            return "HARD BLOCK: PDF missing"

    class _HardAgent(_AgentWithSkill):
        skill_executor = _HardExecutor()

    signals = SkillValidationPolicyProvider(_HardAgent()).collect(
        PolicyContext(task="research task")
    )

    assert signals[0].blocks_completion


def test_skill_validation_provider_uses_skill_scope_and_splits_blockers():
    class Executor(_SkillExecutor):
        reasons = []

        def validate_completion(self, reason=None):
            self.reasons.append(reason)
            return "HARD BLOCK: first\nHARD BLOCK: second"

    class Agent(_AgentWithSkill):
        skill_executor = Executor()

    signals = SkillValidationPolicyProvider(Agent()).collect(PolicyContext(
        task="research task",
        state={"completion_scope": "skill"},
    ))

    assert Agent.skill_executor.reasons == ["skill_completion"]
    assert [signal.message for signal in signals] == [
        "HARD BLOCK: first",
        "HARD BLOCK: second",
    ]
    assert all(signal.blocks_completion for signal in signals)
