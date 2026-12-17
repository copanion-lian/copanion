---
name: iai-l3-presentation-design
aliases:
  - iai-l2-presentation-design
  - iai-l3-progress-timeline
  - iai-l3-evidence-overview
  - iai-l3-readiness-matrix
  - iai-l3-metric-dashboard
  - iai-l3-readiness-checklist
  - iai-l3-progress-detail-report
description: "Use when: realizing any research-progress overview/detail awareness gap as a semantic widget contract and template-based presentation blocks for L4 in one pass."
requires:
  - iai-l1-core-module
---

# Layer 3 - Research Progress Presentation

## Goal

In one activation, realize L2's diagnosed gap as a full semantic `widget_contract`
and turn its report into a concrete interface design plan: concise display
content, component assignments, layout, hierarchy and interaction behavior.
L3 defines the contract and blocks; L4 implements the plan in HTML/CSS/JS.

Each block is a relatively independent content unit, such as a finding with
its evidence, a comparison, or a barrier and response. Overviews remain brief;
detail reports use the depth needed to answer the user's question.

## Inputs

Require planner `research-progress`, its gap request and complete Markdown
report in the conversation. Do not rediagnose the gap or change its goal,
identity, edge, expected return or host-owned controls. L2's report is the sole
source of report facts, including any stage, workflow, time,
or cost information L2 selected. Do not supplement it from the original snapshot
or repeat the same runtime facts across a header and content blocks.

## Profile selection and semantic contract

Match the diagnosed gap exactly using this L3-owned table. Load only its
reference with `get_skill_reference(reference_name="<reference>")`; these are
data and domain constraints, not additional skill activations. Legacy aliases
also enter this same pass; the supplied gap, not the alias, selects the profile.
An unsupported gap, missing report or inconsistent detail/source binding is an
explicit contract error to return through L1 to L2, not a generic-card fallback.

| gap_type | widget_type | reference |
| --- | --- | --- |
| `research_framing_visibility_gap` | `progress_timeline` | `profile-progress-timeline` |
| `literature_evidence_visibility_gap` | `evidence_overview` | `profile-evidence-overview` |
| `method_readiness_visibility_gap` | `readiness_matrix` | `profile-readiness-matrix` |
| `experiment_performance_visibility_gap` | `metric_dashboard` | `profile-metric-dashboard` |
| `manuscript_release_visibility_gap` | `readiness_checklist` | `profile-readiness-checklist` |
| `progress_detail_visibility_gap` | `progress_detail_report` | `profile-progress-detail-report` |

Build Core's complete semantic `widget_contract`: retain the supplied
widget/snapshot/source identity, planner, purpose, interaction goal and IAI
binding; copy L2's report unchanged into `display`. Use the matched widget type
and reference's complete `presentation.profile`, including its `dev-inflak`
archetype, anatomy, responsive order, section labels and signature features.
Add concrete design details without replacing that hierarchy.

Use `surface: progress_card`, `interaction_mode: asynchronous`,
`response_policy: optional`, `update_policy: upsert`, `expected_return: {}`,
and `safety: {read_only: true, allow_html: false, allow_script: false}`.
Set `iai.state_update_target: human_awareness`,
`merge_strategy: no_task_state_merge` and
`next_planner_action: end_progress_sidecar`. The three fixed controls are
host-owned; do not invent action identities, limits or a return protocol.
Preserve the original free-text query and frozen evidence binding for detail.

## Workflow

Use [presentation-design.template.json](templates/presentation-design.template.json)
for both overview and detail reports. Load its actual content with
`run_skill_script(script_name="load_presentation_template")`; this sidecar has
no live file reader. Read the
[filling guide](references/presentation-design-filling-guide.md) through
`get_skill_reference(reference_name="presentation-design-filling-guide")`.
Read [sidecar presentation](references/sidecar-presentation.md) through
`get_skill_reference(reference_name="sidecar-presentation")` to map the selected
profile into the preserved shell and template. Its required anatomy applies to
supplied content, not empty sections or fabricated facts.

1. **Define the blocks.** Group related points into coherent topics and assign
   consecutive `order` values. For overviews, retain L2's applicable Milestone,
   Barriers, and Next steps groups; omit empty groups. For details, follow the
   question. A block may contain several components, not just one paragraph.
   When L2 includes run overview information, place it in a separate first
   block, ahead of substantive findings, using this fixed layout:

   - One compact, full-width rectangular panel. Its title briefly summarizes
     the current research progress from L2, rather than using a generic
     “Workflow progress” heading or the step count as the title.
   - The middle row pairs a horizontal progress bar with the visible label
     “N / Total steps completed”. Fill the bar to `N / Total`. This is
     completed-step progress, not elapsed-time progress or the active stage
     number.
   - Below the bar, one aligned metadata row: Active stage, Elapsed time, Cost.
     Give the stage label room to wrap; stack the fields on narrow screens.
     If needed, show the last reported stage as secondary text, explicitly
     distinguished from the framework's active stage.
   - Show each fact once, using only L2's supplied values. Omit missing fields;
     if valid completed/total counts are absent, omit the bar rather than
     inventing a percentage. Do not hardcode a 14-step total or add a second
     progress summary elsewhere.

   Specify this layout in the first block's `design` fields, not as an optional
   alternative to a text summary. Keep it visually compact so findings remain
   the report's main content.
   Identify this block as the host-rendered report header, not a body module.
   Consolidate the report title and run metadata here; do not plan another
   overview, status banner, or budget panel that repeats them. Subsequent blocks
   may have topic-specific titles, but should start with substantive findings,
   barriers, or actions rather than a second report introduction.

2. **Decompose the content.** Within each block, separate the takeaway,
   supporting points, results, qualifications, and sources as applicable.
   Write their actual display text in the `content` string, using short headings
   and line-separated items so each part can be referenced in the design.
   Prefer brief lists, core code lines, and compact result rows. Keep table cells
   to values or short phrases; preserve units, conditions, and dependencies.

3. **Map relationships to components.** Choose a layout based on how the
   points relate, then name each part and its component in `design.format`:

   | Content relationship | Preferred presentation |
   | --- | --- |
   | Two or three short, equal-status points | Parallel subcards with short titles and optional 01/02/03 labels. |
   | Ordered actions or dependencies | Compact step rows with number badges; connect them only when sequence or dependency is meaningful. |
   | Short supporting points or attributes | Aligned item rows with consistent markers and separators; label/value pairs or chips for brief attributes. |
   | Alternatives sharing comparison dimensions | Aligned panels or a comparison table. |
   | One conclusion with supporting evidence | Leading takeaway with a secondary evidence area. |

   Subcards are components within a block, not additional top-level blocks.
   Numbers on peer cards are visual labels, not workflow stages or completion
   counts. Read the worked example in the design guidance when composing peer cards.
   Give parallel elements one shared component treatment: matching title levels,
   markers, borders, spacing, and interaction states. Accent colors may differ;
   avoid unrelated decorations for equal-status points.
   Treat L2's bullets and numbering as content structure, not the final visual
   design. Even a simple list needs a specified item treatment: marker or badge,
   text hierarchy, alignment, spacing, and subtle separators or surfaces.
   Prefer compact rows, step tracks, or small grids over browser-default lists;
   do not turn every sentence into a large card. Use chips only for short labels,
   and do not imply completion or priority through unsupported icons or colors.
   "Use cards" is insufficient: a border around a paragraph does not explain
   how its information should be presented. Use brief prose where it fits;
   charts and diagrams require supported data or relationships.

   **Experimental result presentation.** Design for easy reading, comparison,
   and recognition of patterns. When L1 supplies comparable experimental results
   or method-iteration data, include an appropriate chart to make differences,
   trends, and turning points visible. Tables may supplement the chart with
   complete values; prose or tables alone do not replace the required chart
   when the supplied data support one. Two common forms are:

   - **Experimental result comparison:** show how methods, baselines, or
     experimental settings perform on the reported metrics, making the results
     obtained so far and the improvements clear. Choose a bar chart, scatter
     plot, or another chart appropriate to the comparison. A supplementary
     results table can provide complete comparisons across multiple metrics or
     datasets. State comparison conditions, metric units, and supplied uncertainty.
   - **Method iteration improvement curve:** show how a method's performance
     changes over successive iterations, revealing the optimization process,
     improvement magnitude, and current best result. Use iteration number,
     experiment order, or cumulative cost on the horizontal axis and the relevant
     metric on the vertical axis, according to L1's available data. Preserve real
     fluctuations and regressions; do not make results appear to improve
     continuously when they do not.

   Specify visible result-value labels on the chart, with metric names, units,
   and supplied uncertainty, so users can understand the values without
   repeatedly consulting prose or a table. Distinguish observed results,
   historical-best values, and baseline references; keep missing results missing
   and separate incompatible evaluation protocols.

   Prefer interactive charts. Define hover, keyboard-focus, and click/tap
   behavior for data marks in the design plan. A tooltip should identify the
   method or version and its result, with a brief method summary or the main
   change from its predecessor when L1 supplies that information. Include this
   supported annotation text in `content` so L3 can implement it without adding
   facts. Preserve the method explanation rather than replacing it with only
   a performance-rank or evaluation-status note. Keep result values visible
   even when the tooltip is closed.

   Use only data supplied by L1, distinguish preliminary from verified results,
   and retain material qualifications. When the data are insufficient, state
   what is missing rather than inventing values, method descriptions, or a curve.
   Charts should clarify the findings rather than serve as decoration.

4. **Specify layout and interaction.** In `design.organization`, locate each
   component, define reading order, columns, and narrow-screen stacking.
   Keep gaps and decorative elements proportional to nearby components.
   Connectors should bridge only the necessary gap, with aligned endpoints and
   restrained thickness; do not stretch them to fill unused space. Specify how
   they reorient or disappear when components stack, preserving reading order.
   Give each content block two parts within one container: its substantive
   presentation above and an initially collapsed Evidence footer below.
   Use L4's shared content-module container and its green-border hover treatment;
   customize the presentation inside it, not the outer interaction style.
   Group that block's source-label/path list in the footer, retaining clear
   associations with its points; omit it when no paths are supplied.
   Each path opens L4's host-provided
   scrollable viewer of the report-bound frozen file, not a live workspace file.
   Keep results and material caveats
   visible. Optional subtle transitions may clarify expansion or focus; respect
   reduced-motion preferences and do not animate factual values or imply activity.

5. **Set hierarchy and review.** In `design.emphasis`, identify the primary
   takeaway and assign typography, spacing, and theme-aware treatments to
   specific components. Follow the rendering template's palette and visual style.
   Specify readable foreground/background pairings for
   both themes. Keep the report visually consistent and scannable.
   Remove repeated facts and long overview explanations; deeper discussion
   belongs in Query Details. Check that L4 can implement every component
   without inventing content or deciding how to split a paragraph.

## Output

Keep the completed semantic contract separately in the conversation, then
output one presentation JSON object using the preserved template. Do not
merge the semantic fields into that template or the publication tool arguments.
Keep its existing field types: `content` is a string, `design.format` is a list
of strings, and `organization` and `emphasis` are strings. Together they form
the implementation plan; do not output HTML/CSS/JS or a separate design essay.

## Additional Guidance

Read [presentation design guidance](references/presentation-design-guidance.md)
with `get_skill_reference(reference_name="presentation-design-guidance")`
when choosing formats, organization, and emphasis. Its five design schemes
can be combined according to the content; they are not stage routes or fixed
report layouts. L3 specifies the presentation; L4 implements it in HTML/CSS/JS.

No action blocks research. Do not disable historical Suggest or Details merely
because a newer report exists. No research artifact or task state is modified.
User actions are a fixed footer module supplied by L4's rendering instructions,
not report-content blocks. Do not design an alternative action layout.

## Handoff

Keep the presentation plan in the conversation, output the Core skill-transition
message, and activate `iai-l4-research-progress-renderer`. L4 publishes once
and ends the pass.
