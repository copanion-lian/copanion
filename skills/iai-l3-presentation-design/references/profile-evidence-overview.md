# Evidence overview profile

Require planner `research-progress`, gap `literature_evidence_visibility_gap`,
and L2's grounded report. Realize `G->I` without new research or user approval.
Retain supplied literature conclusions, mechanism families, closest prior work,
contrary findings, coverage gaps and reading/access limitations.

Keep stable Paper IDs and source references. Do not equate paper counts or PDF
downloads with substantive reading, evidence quality or validated novelty.
Use comparisons only for dimensions actually supported in L2's report; never
create a second paper registry or a selection gate on a progress card.

Use `widget_type: evidence_overview` and this `presentation.profile` from
`dev-inflak`. This is reference data, not another skill activation. Omit
unsupported or empty sections.

```json
{
  "archetype": "evidence_overview",
  "summary": "Evidence volume, coverage, closest work, and current risks.",
  "content": ["mandatory_triad", "evidence_counts", "themes", "closest_prior_work", "coverage"],
  "interaction": ["expand_details", "open_artifact", "abort", "suggest", "request_details"],
  "appearance": ["compact", "count_forward", "severity_visible", "responsive"],
  "signature_features": ["verified_vs_abstract_only", "stable_upsert", "next_steps_visible"],
  "anatomy": ["header_and_progress", "milestone_and_current_risk", "evidence_coverage_and_quality", "what_happens_next", "optional_controls"],
  "responsive_layout": {
    "wide": "two-column milestone/risk and three-column controls",
    "narrow": "single-column in semantic order"
  },
  "section_labels": {
    "milestone": "Milestone", "risk": "Current risk",
    "specialized": "Evidence coverage and quality",
    "next": "What happens next", "controls": "Optional controls"
  }
}
```

Lead with the grounded coverage conclusion, not paper counts. Distinguish
candidates, selected papers, full-text-verified and abstract-only reading when
supplied. Use coverage graphics only with a known denominator. Keep themes and
evidence roles compact, closest work traceable by Paper ID, and source failures,
access limitations and overlap risk visible rather than hidden in details.
