# Readiness matrix profile

Require planner `research-progress`, gap `method_readiness_visibility_gap`,
and L2's grounded report. Realize `G->I` with the supplied assessment,
evaluation protocol, dataset/baseline/metric readiness and dependencies.

Use a matrix only when comparable areas and explicit states are available.
Preserve distinctions between planned, implemented, tested and accepted.
Code existence is not successful execution; a proposal or human preference is
not readiness approval. Omit unsupported dimensions instead of inventing cells.

Use `widget_type: readiness_matrix` and this `presentation.profile` from
`dev-inflak`. This is reference data, not another skill activation. Omit
unsupported dimensions and empty sections.

```json
{
  "archetype": "readiness_matrix",
  "summary": "Readiness across method, data, baselines, metrics, and implementation.",
  "content": ["mandatory_triad", "matrix", "validation_summary", "environment_summary"],
  "interaction": ["expand_row", "open_artifact", "abort", "suggest", "request_details"],
  "appearance": ["dense_but_scannable", "status_cells", "responsive"],
  "signature_features": ["blocked_vs_missing", "stable_upsert", "next_steps_visible"],
  "anatomy": ["header_and_progress", "milestone_and_current_risk", "method_and_implementation_readiness", "what_happens_next", "optional_controls"],
  "responsive_layout": {
    "wide": "two-column milestone/risk and matrix with three-column controls",
    "narrow": "single-column in semantic order"
  },
  "section_labels": {
    "milestone": "Milestone", "risk": "Current risk",
    "specialized": "Method and implementation readiness",
    "next": "What happens next", "controls": "Optional controls"
  }
}
```

Keep missing prerequisites distinct from blocked work. Each supplied readiness
state needs a text label and its actual validation obligation or dependency;
do not communicate status only with color. Stack row information coherently on
narrow screens instead of horizontally scrolling the primary readiness view.
