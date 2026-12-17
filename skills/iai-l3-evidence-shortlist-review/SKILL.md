---
name: iai-l3-evidence-shortlist-review
description: "Use when: realizing an evidence_shortlist_review_gap with stable Paper IDs and traceable evidence."
requires:
  - iai-l1-core-module
---

# Layer 3 - Evidence Shortlist Review

Require planner `research-literature-evidence`, gap
`evidence_shortlist_review_gap`, goal `review_evidence_shortlist`, and matching
request/problem identity. Build a semantic review contract, not code:

Output Core's full `widget_contract` with `widget_id: request_id`,
`widget_type: review_list`, `surface: conversation_widget`,
L2's structured `expected_return`, `iai.state_update_target:
literature_selection_contract`, `merge_strategy:
validated_selection_changes_preserving_provenance`, and
`next_planner_action: validate_selection_return`. Copy the gap/goal and edge,
define every profile field, and set both semantic safety flags false. The
returned selection values remain unchanged; only L2 validates domain decisions.

- A single-paper card carousel with unique Paper IDs, titles, proposed keep/drop
  choices and supplied relevance, evidence roles and selection rationales.
- Supplied themes, closest-work rationale, exclusions and reading limitations.
  Keep the original evidence references; do not invent findings or BibTeX IDs.
- Interactive keep/drop/unchanged selectors per displayed Paper ID and editable
  notes/theme controls when declared. Do not add a separate Decision dropdown.
  Submit confirms the current selection and sends decision: approve when that
  field is declared; Dismiss remains a separate non-approval action. Explain this
  submission meaning in the summary. Optional notes carry requests for further changes.
  Bind controls to the exact expected-return names and types. Explain that unmentioned papers are
  unchanged, and exclusions do not delete sources.
- Original request/planner/owner identity, expected L2 return fields,
  `interaction_mode: blocking`, `transport: render_html_widget` and
  `return_to: iai-l1-core-module`.

Reject duplicate/missing displayed identities before asking. Leave validation
of the returned decision and ID sets to L2. Hand the semantic contract to
`iai-l4-auto-research-steering-renderer` using Core's helper transition protocol.

## Presentation contract

Use `presentation.template: steering-shell-v1`. Preserve the template's header
and footer components, layout and styling; generate their task-specific wording. L4 inspects the template; the host assembles the shell. The middle content and styling may adapt to the supplied evidence,
while matching the header/footer's typography, green palette and spacing.

Reuse the template’s mountSteeringPaperReview component. Keep navigation below
the paper card: Previous on the left, paper position in the center, Next on
the right, with selection counts below. Adapt paper content, not this navigation
order or placement. Use one paper card at a time with Previous/Next navigation and
Keep/Drop/Unchanged actions. Retain choices across navigation and show position
and selection counts. Adapt each card's fields and grouping to the supplied
metadata; example paper content is not fixed. Keep Paper IDs, relevance,
evidence roles, rationales, reading limits and defaults when supplied.
Dropped papers remain accessible with their provenance.

Build every `presentation.profile` field for this task using
`archetype: review_compare`: actual content hierarchy, per-paper interactions,
responsive card layout and source-identity features. Declare stable control IDs,
labels, types, choices and defaults. Expose theme/closest-work editing only when
L2 declares those fields. Selected ID arrays must be unique, disjoint and limited
to displayed `papers[].id` values.

Use `display.evidence` for supplied `{label, reference, note?}` records and
`display.warnings` for limitations. Omit absent evidence; do not invent sources.
L2 interprets selections; the widget does not validate findings or readiness.

Populate profile keys: `archetype`, `summary`, `content` (primary, secondary,
supporting), `interaction` (primary_mode, controls, feedback), `appearance`
(layout, wide_screen, narrow_screen, grouping, visual_character), and
`signature_features`. Use task-specific values.

Match middle-content styling to the shared template. Prefer rounded rectangular
cards, fields and option groups over sharp corners; reuse its border radii,
green accents, typography and spacing.

Hand the contract to iai-l4-auto-research-steering-renderer; do not call
render_html_widget directly from L3. The host supplies the template shell.
L4 submits middle content and header/footer wording fields, not full-page HTML.
Describe the actual title, summary and optional feedback wording in the
contract; these change text, not the host's component design.

Require readable middle content in both app themes, including card/option/input
backgrounds, text, borders and selection states. Use shared theme tokens; do not
assume a white canvas or that the system theme matches the app theme.

Match content surfaces, subdued borders and selected states to the template as
a coherent design. Prefer the template's green accent border and subtle tint
for selected options; keep hover and focus visually consistent, with visible
selection marks in both themes. Avoid unrelated highlight colors and bright
outlines. Use the loaded template's border styling.
Do not rely on automatic color correction to produce the intended appearance.
