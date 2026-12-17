from copanion.core.budget_policy import BudgetPolicy
from copanion.core.policy import (
    PolicyAggregator,
    PolicyContext,
    PolicySeverity,
    PolicySignal,
)


class _Provider:
    name = "test"

    def collect(self, context):
        assert context.task == "task"
        return [
            PolicySignal(
                code="missing_artifact",
                severity="block",
                source=self.name,
                message="artifact missing",
                suggested_action="write the artifact",
            ),
            PolicySignal(
                code="style_hint",
                severity="suggest",
                source=self.name,
                message="tighten prose",
            ),
        ]


def test_policy_aggregator_collects_and_formats_signals():
    aggregator = PolicyAggregator([_Provider()])

    signals = aggregator.collect(PolicyContext(task="task"))

    assert len(signals) == 2
    assert aggregator.blocking(signals)[0].code == "missing_artifact"
    assert aggregator.strongest(signals).normalized_severity == PolicySeverity.BLOCK
    prompt = aggregator.format_for_prompt(signals)
    assert "missing_artifact" in prompt
    assert "write the artifact" in prompt


def test_policy_severity_accepts_legacy_names_during_migration():
    assert PolicySeverity.coerce("mandatory") == PolicySeverity.BLOCK
    assert PolicySeverity.coerce("strong") == PolicySeverity.WARN
    assert PolicySeverity.coerce("soft") == PolicySeverity.SUGGEST


def test_budget_policy_names_legacy_thresholds():
    policy = BudgetPolicy(
        unvisited_rejections_before_force=6,
        min_steps_between_force=5,
        hard_block_force_safety_cap=20,
    )

    assert policy.should_force_workflow_progress(
        total_rejections=7,
        steps_since_force=5,
    )
    assert not policy.should_force_workflow_progress(
        total_rejections=6,
        steps_since_force=5,
    )
    assert policy.should_preserve_current_hard_block(total_rejections=20)
    assert not policy.should_preserve_current_hard_block(total_rejections=21)
