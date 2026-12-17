# Sidecar presentation: dev-inflak profiles in the research shell

Use `dev-inflak` for sidecar information design. Steering uses the separate
`copanion-inflak-main-spike` reference. Do not mix their interaction or rendering
contracts. Use `iai-` CSS names, not donor-brand `inflak-` names.

## Preserve the shell and templates

The user selected the existing research shell and templates, not the donor's
whole-card generative renderer. Preserve the report and presentation templates,
fixed header, content-module/Evidence containers and User intervention panel.
The host remains responsible for snapshot binding and actions.

Keep the semantic contract separate from the presentation JSON and the
four-argument publication API. Derive only the template's ordered `blocks`,
whose `content` is a string and whose `design` contains `format` (list of
strings), `organization` (string) and `emphasis` (string).

The single progress L3 loads one `profile-*` reference for the diagnosed gap,
builds the semantic contract and derives blocks without activating another L3.
Do not overwrite the selected profile. Preserve its archetype, anatomy,
responsive layout, section terminology and signature features while adding
concrete implementation guidance. Apply anatomy to the supplied L2 content:
`mandatory_triad` is the donor profile's name for milestone/barrier/next-step
information, not permission to override the research template's optional
0-3 points, add missing sections or manufacture findings.

## Map the semantic anatomy once

- `header_and_progress` maps to the fixed host header. Supply an opening
  overview block only from facts L2 selected; do not duplicate it in body modules.
- `milestone_and_current_risk` uses supplied Milestone and Current risk as
  balanced peer regions on wide surfaces, milestone-first on narrow surfaces.
  If only one exists, use the space for that region. Use Current status only
  when the source explicitly states there is no barrier. Do not infer severity.
- The specialized region follows the selected profile, not a generic paragraph
  box. Keep actual findings primary and operational counts secondary.
- `what_happens_next` uses the label What happens next for supplied next steps.
  Preserve their order and stated dependencies. Show Ready, In progress or
  Blocked only when supplied; never invent readiness or completion states.
- `framing_artifact_status`, when supplied, stays distinct from scientific
  acceptance and actual workflow completion.
- `optional_controls` maps to the existing User intervention panel. Its label,
  order, confirmation, fields and enabled states remain template/host-owned.
  Do not add a second Optional controls region or model-authored action buttons.

Keep the specialized regions in the profile's semantic order across revisions.
Omit unsupported or empty regions rather than changing facts to fill them.

## Specialized content

| Primitive | Primary content and required distinctions |
| --- | --- |
| Progress timeline | Actual scope/decomposition milestones and supplied dependencies; no invented dates, sequence or completion percentages. |
| Evidence overview | Coverage conclusion, verified versus abstract-only reading, supplied themes/roles, closest work by Paper ID and source health. Counts do not establish novelty or quality. |
| Readiness matrix | Explicit component states, validation obligations and dependencies; missing is not blocked, implemented is not validated, code existence is not successful execution. |
| Metric dashboard | Actual-valued findings, compatible baseline comparisons, units, sample sizes, supplied uncertainty and preliminary/final status; failed/null/negative findings remain visible. |
| Readiness checklist | Supplied Manuscript, Evidence, Review, Build and Deliverables groups; generated is not current or accepted, and build existence is not quality. |
| Progress detail report | Only the original question's grounded answer with original source/revision binding; no unrelated overview replay. |

Use bars, dot plots, compact tables, uncertainty intervals or other graphics
only when L2 supplied numeric values and compatible scales. Never invent a
denominator, trend, relationship, confidence interval or status to make a chart.
Qualitative facts deserve compact qualitative interfaces, not decorative plots.
Reject completed-results reports without actual findings rather than rendering
counts as a scientific conclusion. Return that content gap through L1 to L2;
do not read live evidence to repair it during design.

## Detail reports are not overview cards

Preserve the detail profile's three-part anatomy: existing header, focused detail
body, existing controls. The original free-text question and selected report's
frozen evidence remain authoritative. Do not replace that question with a focus
dropdown or add Milestone, Current risk, What happens next, readiness or metric
summary regions unless the question actually asks for that content. Even then,
expand it as focused detail rather than copying the overview panel.

## Responsive and accessible layout

Use explicit text states, stable headings and visual order matching keyboard
order. Stack primary information on narrow screens without horizontal
scrolling. Keep material caveats, failures and limitations visible; put
provenance and source access in the existing collapsed Evidence footer.

Use shared `--iai-*` tokens with readable foreground/background pairs in both
themes. Keep `.report-shell` and `.shell-content-block` containers and their
hover/state styling unchanged. Customize only inner components. Do not add
nested decorative cards, repeat runtime metadata, or turn every sentence into
a large bordered panel. Preserve historical Suggest/Details and confirmed Abort
semantics; publication never waits for a user response.
