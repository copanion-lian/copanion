# Readiness checklist profile

Require planner `research-progress`, gap `manuscript_release_visibility_gap`,
and L2's grounded report. Realize `G->I` with supplied claim/evidence coverage,
chapter status, review findings, figures/citations, build results and deliverables.

Distinguish a written section from an accepted review and a source file from
a successful export. Show completion/check marks only for explicit verified
states; do not claim delivery, novelty or passing review from file presence.
Honor the existing manuscript, review and export templates and source paths.

Use `widget_type: readiness_checklist` and this `presentation.profile` from
`dev-inflak`. This is reference data, not another skill activation. Omit
unsupported checks and empty groups.

```json
{
  "archetype": "readiness_checklist",
  "summary": "Manuscript completeness, review findings, build state, and deliverables.",
  "content": ["mandatory_triad", "check_groups", "review_findings", "build_state", "deliverables"],
  "interaction": ["expand_group", "open_artifact", "abort", "suggest", "request_details"],
  "appearance": ["checklist", "severity_visible", "responsive"],
  "signature_features": ["build_vs_quality", "failed_checks_visible", "stable_upsert"],
  "anatomy": ["header_and_progress", "milestone_and_current_risk", "manuscript_and_release_readiness", "what_happens_next", "optional_controls"],
  "responsive_layout": {
    "wide": "two-column milestone/risk and grouped checks with three-column controls",
    "narrow": "single-column in semantic order"
  },
  "section_labels": {
    "milestone": "Milestone", "risk": "Current risk",
    "specialized": "Manuscript and release readiness",
    "next": "What happens next", "controls": "Optional controls"
  }
}
```

Use the supplied Manuscript, Evidence, Review, Build and Deliverables groups,
omitting empty groups. Keep failed checks, unresolved citations and material
review findings prominent, with explicit text states. Generated, current and
accepted deliverables are different states; build existence is not build quality.
