# Metric dashboard profile

Require planner `research-progress`, gap `experiment_performance_visibility_gap`,
and L2's grounded report. Realize `G->I` while preserving actual findings,
failures, metric values, units, baselines, settings, uncertainty and provenance.

Completed-run counts do not replace scientific results. Do not compare values
from incompatible datasets, budgets or protocols, infer missing improvements,
or plot fabricated data. Use compact tables, code or labeled findings when
charts lack supported values. Keep negative/inconclusive results and caveats
visible; optional local interactions explore only the supplied data.

Use `widget_type: metric_dashboard` and this `presentation.profile` from
`dev-inflak`. This is reference data, not another skill activation. Omit
unsupported dimensions and empty sections.

```json
{
  "archetype": "metric_dashboard",
  "summary": "Experiment coverage, live jobs, performance, and risks.",
  "content": ["mandatory_triad", "execution_counts", "headline_metrics", "baseline_deltas", "resource_state"],
  "interaction": ["expand_metric", "open_artifact", "abort", "suggest", "request_details"],
  "appearance": ["metric_forward", "status_dense", "responsive"],
  "signature_features": ["pilot_vs_final", "failed_cells_visible", "stable_upsert"],
  "anatomy": ["header_and_progress", "milestone_and_current_risk", "findings_and_performance_evidence", "what_happens_next", "optional_controls"],
  "responsive_layout": {
    "wide": "two-column milestone/risk and comparison surface with three-column controls",
    "narrow": "single-column in semantic order"
  },
  "section_labels": {
    "milestone": "Milestone", "risk": "Current risk",
    "specialized": "Findings and performance evidence",
    "next": "What happens next", "controls": "Optional controls"
  }
}
```

Preserve actual numeric comparisons, baseline values, deltas and confidence
intervals; do not flatten structured comparisons into counts or decorative
charts. Each supplied finding retains its method/cell, value, unit, dataset,
sample size, study state and source. Mark preliminary/final only when L2
supplies that state. Keep negative/null/failed findings visible.

If completed results are declared but L2 provides neither actual findings nor
actual-valued metrics, return the content gap through L1 to L2. Do not repair
it from live files or turn completed-run counts into a scientific result.
