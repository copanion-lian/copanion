# Progress timeline profile

Require planner `research-progress`, gap `research_framing_visibility_gap`,
and L2's grounded report. Realize the `G->I` awareness edge without changing
task state or adding facts. Preserve scope decisions, problem boundaries,
documented dependencies and actual completion counts.

A timeline or dependency track is appropriate only when L2 supplied ordered
events or dependencies. Otherwise use compact labeled findings; do not invent
timestamps or turn a stage ordinal into completion progress.

Use `widget_type: progress_timeline` and this `presentation.profile` from
`dev-inflak`. This is reference data for the single presentation L3, not another
skill activation. Keep optional sections optional.

```json
{
  "archetype": "milestone_timeline",
  "summary": "Framing progress with current scope and decomposition state.",
  "content": ["mandatory_triad", "timeline", "scope_facts"],
  "interaction": ["expand_details", "open_artifact", "abort", "suggest", "request_details"],
  "appearance": ["compact", "stage_status", "responsive"],
  "signature_features": ["stable_upsert", "severity_visible", "next_steps_visible"],
  "anatomy": ["header_and_progress", "milestone_and_current_risk", "what_happens_next", "framing_artifact_status", "optional_controls"],
  "responsive_layout": {
    "wide": "two-column milestone/risk and three-column controls",
    "narrow": "single-column in semantic order"
  },
  "section_labels": {
    "milestone": "Milestone", "risk": "Current risk",
    "next": "What happens next", "artifacts": "Framing artifact status",
    "controls": "Optional controls"
  }
}
```

Keep scope facts and framing-artifact status separate from workflow completion.
Document existence is not an accepted scope or completed decomposition.
