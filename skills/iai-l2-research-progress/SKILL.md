---
name: iai-l2-research-progress
aliases:
  - iai-l1-progress-report
  - iai-l1-progress-detail
description: "Use when: planning a non-blocking research overview or detail report from the host's immutable progress snapshot and frozen evidence."
requires:
  - iai-l1-core-module
---

# Layer 2 - Research Progress

## Responsibility

Identify the human's operator-awareness gap, select and write the complete
evidence-grounded report, then hand the gap and report to L3. Do not choose a
concrete presentation primitive, design blocks, render code, execute research,
or wait for the user. The awareness graph is `A -> Aug -> G -> I`; no edge
merges report output into research artifacts.

## Inputs and content

Require the supplied frozen `progress_snapshot`, stable `snapshot_id`,
`task_id` and positive integer `revision`, and the host's read-only sidecar
context. Preserve the source binding for derived reports. Do not reconstruct
missing evidence from memory or the current workspace.

- Overview: read [overview-report](references/overview-report.md) through
  `get_skill_reference(reference_name="overview-report")`. Use the preserved
  [report template](templates/progress-report.template.md), keeping its optional
  0-3 Milestone, Barriers and Next steps points and omitting empty sections.
  Load the actual template with
  `run_skill_script(script_name="load_report_template")`; no live file tool is
  available in this sidecar.
- Detail: read [detail-report](references/detail-report.md) through
  `get_skill_reference(reference_name="detail-report")`. Answer the original
  question against the selected report and its bound frozen evidence. Do not
  force an overview triad or fixed point count onto a focused answer.

Only L2 selects facts, excerpts, qualifications and runtime metadata. Preserve
actual comparisons, units, uncertainty and source paths; counts of completed
runs do not replace findings. Make unavailable or contradictory evidence
explicit. An absent section must not be filled with fabricated content.

## Gap diagnosis

Choose by canonical stage name, not a numeric stage ordinal or a fixed total.
For detail reports, `progress_detail_visibility_gap` always takes precedence.

| Stages | gap_type | interaction_goal |
| --- | --- | --- |
| `research-topic-init`, `research-problem-formulation` | `research_framing_visibility_gap` | `inspect_research_framing_progress` |
| `research-solution-survey` | `literature_evidence_visibility_gap` | `inspect_literature_evidence_progress` |
| `research-readiness-check`, `research-evaluation-setup` | `method_readiness_visibility_gap` | `inspect_method_readiness_progress` |
| `research-method-optimization`, `research-analysis-experiment`, `research-experimental-review` | `experiment_performance_visibility_gap` | `inspect_experiment_performance_progress` |
| `research-paper-plan`, `research-paper-draft`, `research-paper-review`, `research-paper-export` | `manuscript_release_visibility_gap` | `inspect_manuscript_release_progress` |
| Any other supplied research stage | `research_framing_visibility_gap` | `inspect_research_framing_progress` |
| `report_kind: progress_detail_report` | `progress_detail_visibility_gap` | `inspect_progress_detail` |

The fallback reports the supplied stage and supported facts without pretending
to recognize a specialized workflow. Preserve the actual completed/total counts;
neither an old 14-stage total nor the current 12-stage catalog is a progress count.

## Handoff

Output the complete Markdown `report_text`, unchanged source identity, and:

```json
{
  "handoff_type": "planner_handoff",
  "planner_id": "research-progress",
  "planner_decision": "gap_open",
  "widget_composition": "sequential",
  "gap_requests": [{
    "gap_type": "research_framing_visibility_gap",
    "interaction_goal": "inspect_research_framing_progress",
    "iai_binding": {
      "source_nodes": ["G"],
      "maps_to_edge": "G->I",
      "target_node": "I",
      "reason": "Expose grounded research progress without pausing execution."
    },
    "expected_return": {},
    "display_context": {},
    "order": 1,
    "depends_on_previous": false
  }],
  "return_to": "iai-l1-core-module"
}
```

Replace the example gap/goal with the diagnosed values. Populate
`display_context` with this pass's complete `report_text`, snapshot/source
identity and original question when present; do not emit an empty placeholder.
`expected_return` is empty because this publication pass does not await input;
the host supplies the separate asynchronous progress-action contracts.

All supported overview/detail gaps route directly to `iai-l3-presentation-design`
as described in [progress-realization](references/progress-realization.md).
Output the Core transition message with that skill as `next` and activate it
once. Pass the gap and grounded report, not a selected widget type, profile or
component layout: the single L3 owns realization and presentation design.
All report passes continue through template-based design and L4 publication;
a Markdown answer or textual handoff alone is not completion.
