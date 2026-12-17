# Progress detail report profile

Require planner `research-progress`, gap `progress_detail_visibility_gap`,
`report_kind: progress_detail_report` and L2's complete evidence-based answer.
Preserve the original query, clicked report, source snapshot ID/revision and
the derived report identity. Realize `G->I` without consulting live evidence,
changing task state or replacing the source overview.

Organize around the actual question or requested focus, not a mandatory
milestone/barrier/next-steps triad. Preserve the depth, values, mechanisms and
limitations supplied by L2. A follow-up on a detail card uses that card's text
but the same original evidence binding. Keep unavailable evidence explicit.

Follow `dev-inflak`'s detail-only anatomy: unchanged header, focused detail body,
unchanged controls. Normalize its display-nested partial profile into Core's
complete, top-level `presentation.profile`; do not copy that incomplete nesting
or the donor's obsolete stage names/action routing.

Use `widget_type: progress_detail_report` and this `presentation.profile`.
This is reference data, not another skill activation.

```json
{
  "archetype": "progress_detail_report",
  "summary": "Focused explanation of the selected frozen report.",
  "content": ["focused_detail", "source_identity", "evidence_refs"],
  "interaction": ["expand_details", "open_artifact", "abort", "suggest", "request_details"],
  "appearance": ["focused", "readable_measure", "responsive"],
  "signature_features": ["frozen_source_binding", "original_query_preserved", "no_overview_replay"],
  "anatomy": ["header_and_progress", "focused_detail", "optional_controls"],
  "responsive_layout": {
    "wide": "Focused detail at readable measure followed by the three controls.",
    "narrow": "The same semantic order in one column."
  },
  "section_labels": {"specialized": "Focused detail", "controls": "Optional controls"}
}
```

Expand evidence, mechanisms, implications or dependencies only when they answer
the original question. Do not add milestone/risk/next-step panels, a metric
summary or a full-stage recap merely to fill the overview anatomy. A free-text
Query Details question remains verbatim; do not replace it with a donor focus
dropdown or reinterpret it as permission to inspect current workspace state.
