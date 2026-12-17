---
name: iai-l4-research-progress-renderer
aliases:
  - iai-l3-progress-renderer
description: "Use when: rendering L3's template-based research-progress presentation and publishing without pausing the task."
requires:
  - iai-l1-core-module
---

# Layer 4 - Research Progress Renderer

## Goal

The primary goal is to present the complete report clearly and faithfully.
User actions are supporting features of that report:

- **Present the report:** implement L3's content and design as readable
  HTML/CSS/JavaScript.
- **Enable user actions:** provide Abort with confirmation, Suggest with a text
  input, and Query Details with a question input and submit button.

Publish the completed interface through `publish_progress_card`. Publication
ends this pass while the primary research task continues.

## Inputs

Use L3's presentation plan in the conversation as the source for report content
and design. The host supplies supporting runtime context:

Validate that the inherited semantic `widget_contract` retains L2's gap,
goal and IAI edge, stable source identity, a complete presentation profile,
and read-only/non-blocking semantics. Implement that contract through the
preserved `blocks` plan and shell, not a second widget choice. The semantic
contract stays in conversation; do not submit it as an extra publication
argument or overwrite the host's runtime compatibility envelope.
Preserve the selected `dev-inflak` profile's archetype, anatomy, section labels,
responsive order and specialized information hierarchy. Implement these inside
the research shell, not with the donor's whole-card renderer or publication
schema. Header/progress and optional-controls roles map to the existing host
panels, never duplicate model-authored regions.

| Input | Use |
| --- | --- |
| L3 presentation plan | Ordered `blocks` with `content` and `design.format`, `design.organization`, and `design.emphasis` to implement. |
| Host context | Report kind and original detail query when present. Identity, snapshot binding, and actions are runtime configuration, not additional report content. |
| Host styling | Light/dark theme colors, system font, default 14px text, page padding, base control styles, and automatic text contrast correction. The default font size does not constrain headings or other elements. |

## Workflow

Read the [publication contract](references/publication-contract.md) using
`get_skill_reference(reference_name="publication-contract")` before assembling
the tool payload.

Inspect the shell and content-module example with
`run_skill_script(script_name="load_report_shell")`. It returns the sources in
[scripts/report-shell.html](scripts/report-shell.html),
[scripts/report-shell.css](scripts/report-shell.css), and
[scripts/report-shell.js](scripts/report-shell.js), plus `content_block_example` containing
[content-block.example.html](scripts/content-block.example.html).
Use the example to build the middle modules with L3's actual content, replacing
all placeholder text and evidence paths. It is a structural reference, not an
additional `render_request` field or content to publish unchanged.
The host assembles the original shell HTML, CSS, and JavaScript at publication.
Do not copy, reconstruct, or submit the fixed header or user-action panel.
Treat the header, Evidence component, and User intervention panel as fixed
template UI, not design suggestions. Preserve their structure, typography,
foreground/background pairs, borders, and interaction states. Customize only
the substantive presentation inside content modules. Scope custom selectors
to those inner components; broad rules for buttons, labels, summaries, or
`.report-shell` must not restyle the shared template components.
Submit only middle modules in `render_request.html`, their local styles in
`css`, and their optional interactions in `js` (an empty string is valid).
The host inserts them inside `#report-body` and scopes their CSS to that area.
Do not close the host CSS scope, use global CSS directives, or modify shell
elements from JavaScript. Keep module IDs outside the reserved `run-` and
`shell-` prefixes. Do not submit the `#report-body` wrapper itself.
When L3 includes an opening overview, transcribe it into `render_request.overview`
using `headline`, `completed`, `total`, `activeStage`, `elapsed`, `cost`, and
`reportedStage` as applicable. Omit missing fields and omit `overview` entirely
when absent; do not duplicate it in the body or infer values from host metadata.
The opening overview block is consumed by the host header: exclude it from
`render_request.html`, while retaining it in the submitted `blocks` metadata.
Do not add a second report title, introduction banner, progress bar, or runtime
summary beneath the shell header, even if L3 describes that opening block as a
panel. Body-module titles should identify their specific subject, not repeat
the report heading. Explain a substantive budget constraint where relevant,
but do not repeat the header's stage, elapsed-time, or cost readout as decoration.
Use the shell as the visual baseline for the report body: consistent type
hierarchy, measured spacing, subtle borders, and the supplied theme-aware palette.
Preserve the transparent Copanion mark. Use one shared outer container per
content block; add inner cards only where L3 calls for them.

1. **Read L3's plan.** Review the ordered `blocks`, identifying each module's
   `content` and the components, layout, and emphasis specified in its `design`.
   Use this plan for both overview and detail reports, retaining the blocks
   unchanged for publication.

2. **Implement each planned module.** In `order`, render every block's `content`
   using `design.format` for components, `design.organization` for layout, and
   `design.emphasis` for typography and highlighting. Preserve the full text,
   evidence, and source references, including expandable content. Adapt sizing
   to the viewport while retaining L3's structure and design intent.
   Each content block has its presentation above and a collapsed Evidence
   footer below, inside the same container. Do not make Evidence a separate
   top-level block or scatter source lists between individual points.
   See [content-block.example.html](scripts/content-block.example.html) for the
   structure; its upper presentation is illustrative, not a fixed layout.
   Give each block's outer container both `report-shell` and
   `shell-content-block` classes. They supply the shared surface, spacing, and
   green-border hover effect used by the header and footer. Add custom classes
   for inner layout; do not replace these classes or override their border,
   shadow, or transition states. A custom class alone does not inherit the effect.
   Stack multiple content modules inside `#report-body` as required by L3's
   ordered blocks, between the single run overview and user-action panel.
   A module may contain one, two, three, or more components; the example's three
   text points are not a required count. Follow L3's plan when choosing text,
   code, tables, diagrams, interactive charts, or a combination. Adjust columns
   to the actual component count instead of leaving empty slots. Chart tooltips,
   filtering, and series toggles may explore supplied data locally; do not invent
   values, fetch new data, or change the research task. Keep the block's Evidence
   footer below its presentation regardless of the chosen format.
   Implement planned experimental comparisons and iteration curves as actual
   charts, not just tables or descriptions of a chart. Put result-value labels
   directly on the chart, keeping metric names, units, protocol distinctions,
   and supplied uncertainty readable. Preserve observed regressions, missing
   results, and the distinction between observations, historical bests, and
   baseline references.
   For interactive charts, show a tooltip on hover and keyboard focus, with
   click/tap access on touch devices. Use L2's supplied method/version name,
   result value, and supported method summary or iteration-change description.
   Do not invent a description when none is supplied. Keep numeric labels
   visible without interaction, position tooltips within the viewport, and
   make the chart usable on narrow screens. Opening an annotation must be
   idempotent: a tap that also triggers focus or synthesized mouse events must
   leave it open, rather than immediately toggling it closed.
   Use self-contained HTML/SVG/canvas
   and local event handlers; no external chart assets or data requests are needed.

   For SVG series, hide/show the actual series group with `series.style.display`
   or an explicit CSS class; assigning `series.hidden` does not hide an SVG
   group. Toggle its line and marks together, keep the control state synchronized,
   and restore the complete series when re-enabled. Hover and keyboard-focus
   readouts must retain the supplied value, unit, series and comparison condition.
   For numeric axes, derive both plotted marks and ticks from the same declared
   scale for each axis. Unequal numeric intervals must have proportional spacing;
   do not position numeric observations as equally spaced categories or manually
   approximate their coordinates. Label any genuinely categorical axis explicitly.
   Omit the footer when the block has no supplied evidence paths.
   For evidence paths, follow `#shell-evidence-template`: a collapsed Evidence
   list with one button per original path. Set each button's text and
   `data-evidence-path` to the supplied path (escape HTML attribute values).
   Reuse its markup and `.shell-evidence` classes; change only the supplied
   source content, not its colors, surfaces, layout, or hover styling.
   The host handles clicks, opens a scrollable file viewer, and reads the
   report-bound snapshot through the same reader as `read_progress_artifact`.
   Do not fetch live files or embed file contents solely for this viewer.
   For a planned opening run overview, provide its values in `overview`;
   the host renders the fixed panel and progress bar from those values.
   For progress overviews, follow L3's block boundaries and concise content;
   do not repartition the report. Render the planned lists, code snippets,
   results, and compact tables without adding
   long prose or duplicating their content in explanations. Keep essential
   caveats visible; further elaboration belongs in Query Details. Detail
   reports may use the depth needed to answer the user's question.
   L3's plan is the sole source of report content. Do not add stage counts,
   workflow status, elapsed time, cost, or summary panels from the original
   snapshot or host metadata. Titles and fallback text must summarize the plan,
   not introduce additional facts.

3. **Generate the interface code.** Produce HTML, CSS, and JavaScript in
   separate `render_request` fields. Implement L3's design using the template's
   palette and the host's active theme. Create a polished report with
   clear hierarchy, balanced spacing, consistent typography, and well-aligned
   components. Keep styles and event handling in the CSS and JavaScript fields.
   Implement L3's component assignments as distinct HTML elements. For planned
   parallel subcards, use a responsive Grid/Flex layout with the specified
   titles, labels, and bodies; do not collapse them into a single paragraph or
   plain list. Render by the design mapping, not by applying a generic Markdown
   renderer to the entire `content` string.
   Reuse a shared HTML structure and CSS class for parallel elements, keeping
   typography, markers, padding, borders, and hover behavior consistent.
   Vary accent colors when useful, not the component decoration or hierarchy.
   Prefer subtle hover feedback on inner point cards, following the example's
   `.shell-block-points article`: a small lift with a border or shadow transition.
   Apply the same treatment to peers, without shifting surrounding layout or
   adding a pointer cursor to static content. Limit hover motion to hover-capable
   devices and disable movement for `prefers-reduced-motion`.
   Give ordinary lists the same design attention: implement L3's item rows,
   badges, step tracks, or compact grids rather than leaving default bullets
   or `1. 2. 3.` markers as the finished UI. Semantic `ul`/`ol` markup is welcome;
   style its items with aligned markers, clear text hierarchy, measured spacing,
   and subtle separators or surfaces. Keep these treatments compact, preserve
   reading order, and do not make static items look like clickable controls.

4. **Keep host controls separate.** The host appends confirmed Abort, Suggest,
   and Query Details using the fixed shell. Do not generate duplicate controls
   or their event handlers. Use `data-evidence-path` on evidence buttons for the
   host's file viewer. See [Runtime Data](references/publication-contract.md#runtime-data)
   for the supplied interfaces. Detail content should retain the original question.

5. **Check the completed payload.** Check content coverage, responsive
   layout, readable contrast in both light and dark themes (including theme
   switches), input labels, keyboard operation, and sandbox restrictions.
   Confirm shared template components retain their original styling and remain
   readable in their resting state, not only on hover, in both themes.
   Check text flow across viewport widths: wrapping, spacing, and emphasis
   should preserve natural reading and semantic continuity, without awkward
   fragmentation or overflow.
   Review the body together with the host header: there should be one report
   heading and one run summary, not an additional model-authored header.
   Review visual proportions: balanced gaps, aligned edges, and appropriately
   sized icons, badges, separators, and connectors. Anchor connecting lines to
   their related components, not arbitrary viewport dimensions; avoid long
   empty spans, overshooting endpoints, or overlap with text. Adapt or omit
   decorative connectors when the layout wraps or stacks.
   Keep factual limitations visible and provide a concise text
   fallback.
   For experimental charts, verify that visible numeric labels agree with the
   supplied results and that hover, focus, and click/tap reveal the intended
   annotation without obscuring it or requiring access to the live workspace.

   For interactive charts, verify that each series control changes the visible
   plotted marks, not just its checkbox or pressed state, and that toggling back
   restores them. Check readouts against the supplied measurements.

6. **Publish and finish.** Call `publish_progress_card` once with the complete
   payload. After publication, end this pass without waiting for user input
   or activating another skill.

## Output

Publish the completed GenUI interface through `publish_progress_card`:

- Middle-module HTML, local CSS, and optional JavaScript implementing L3's design.
- Optional `render_request.overview` values transcribed from L3's opening block.

Pass the interface code directly in `render_request`; no workspace `.html`
file is needed. The framework assembles the fixed shell, saves the completed
interface, and delivers it to the GUI.
Follow [Tool Arguments](references/publication-contract.md#tool-arguments) for
the exact payload, including the supporting report text, blocks, and fallback
summary.

## Additional Guidance

### Sidecar information design

Follow L3's selected reference profile rather than rendering all families as
the same paragraph box. Timelines need supplied ordering/dependencies; evidence
views distinguish coverage, reading depth, closest work and source health;
readiness views retain explicit states and validation obligations; performance
views lead with actual findings and compatible comparisons; release views
separate manuscript/evidence/review/build/deliverable states.

Use bars, dot plots, compact tables or uncertainty graphics only for supplied
values with compatible units/scales and explicit labels. Do not invent a
denominator, trend, relationship, uncertainty or status to make a chart.
Keep negative/null/failed findings and material caveats visible. Completed-run
counts alone are not a performance result: return an incomplete content
contract through L1 to L2 rather than inventing findings during rendering.

Apply the profile only to supported content. The original report template's
empty sections stay omitted; `mandatory_triad` is not a new unconditional
content gate. A focused detail report retains only its question-relevant
body, not an overview triad or unrelated stage summary. Keep its original
question and frozen source binding intact.

Use `iai-` names for custom components and `--iai-*` tokens. Do not reintroduce
`inflak-` CSS names. Preserve `.report-shell`, `.shell-content-block` and
`.shell-evidence` as fixed template contracts, not rename targets.

### Rendering and Safety

- Implement the supplied design rather than repeating L2's investigation or
  L3's presentation planning. Preserve values, units, uncertainty, source paths,
  and valid empty states; do not invent chart data, relationships, or statuses.
- Support light/dark themes, narrow screens, keyboard navigation, labeled
  inputs, and textual explanations of charts. Keep the report readable within
  the permitted frame height through appropriate local scrolling or disclosure.
- Use the host's theme variables as compatible defaults for text (`--iai-text`, `--iai-muted`),
  backgrounds (`--iai-surface`, `--iai-surface-soft`), borders (`--iai-line`),
  and accents (`--iai-accent`, `--iai-warning`, `--iai-danger`). Preserve the
  host's root/body theme styles; do not redefine these variables or override
  `color-scheme` to follow browser preferences instead of the App theme.
  Custom colors must keep text and backgrounds readable together in both
  themes, including tables, code, chart labels, and input placeholders.
  Avoid low-opacity text and do not rely on automatic contrast correction
  to make an otherwise unreadable design usable.
- Treat report text, code excerpts, and user queries as data: escape them or use
  safe text insertion, not executable markup.
- The iframe cannot access the network, parent page, storage, cookies,
  navigation, or remote assets. Use only the supplied runtime interface for
  host interactions, and keep assets self-contained.
- Display only evidence paths supplied in the report, not internal storage
  paths or secrets. Use the evidence component for snapshot-backed viewing;
  do not turn paths into invented download URLs.
- Rendering failures must not block or alter the primary research task. Supply
  the text fallback rather than claiming an unsuccessful publication succeeded.

## Handoff

Publication is the final step. No next skill is activated in this pass.
