# Presentation Design Guidance

Use this library to organize L2's report into L3 content blocks and design
their presentation.
Each scheme supplies options for `design.format`, `design.organization`, and
`design.emphasis`. Choose or combine schemes by the content, not research stage.
Neither a scheme name nor every option below is required in the output.

The [filling guide](presentation-design-filling-guide.md) defines field syntax
and basic typography choices. Here, adapt a coherent combination to each block
and describe it in those existing fields; do not add scheme-specific JSON keys.
L4 implements the design in HTML/CSS/JS.

For progress overviews, apply these schemes compactly: one coherent topic per
block, brief lists, selected code lines, and small result tables with short cells.
Use minimal prose and retain essential caveats. Longer walkthroughs and extended
evidence panels below are options for detail reports, not reasons to expand an
overview; deeper investigation belongs in Query Details.

## Scheme Selection

| Scheme | Useful visual relationship | Common combinations |
| --- | --- | --- |
| Conclusion and evidence | A finding connected to its support | Comparison panel, code walkthrough |
| Parallel comparison | Alternatives aligned along shared dimensions | Conclusion card, before/after view |
| Mechanism walkthrough | Components connected in an explained sequence | Code excerpt, evidence panel |
| Status and action | Work states and explicit prerequisites | Barrier callout, checklist |
| Before and after | Changes connected to their reasons and effects | Comparison table, event sequence |

## Worked Example: One Block, Three Peer Cards

Illustrative L2 input (these are example facts, not defaults for other reports):

```markdown
### Completed initialization for the ACL 2026 auto-research run
- Preserved the original research instruction as the authoritative task framing.
- Recorded compute: 24-core AMD EPYC CPU, 216 GiB RAM, NVIDIA A100 80GB PCIe.
- Selected the full 14-stage empirical workflow.
Sources: user/initial_instruction.md; env/hardware.md; workflow_plan.json.
```

The three points are peers under one milestone. Keep one block and assign a
subcard to each point. The input's bullet syntax does not prescribe the layout.

```json
{
  "blocks": [
    {
      "order": 1,
      "content": "Completed initialization for the ACL 2026 auto-research run\n01 · Task scope\nOriginal instruction preserved as the authoritative task framing.\nSource: user/initial_instruction.md\n02 · Compute\n24-core AMD EPYC CPU · 216 GiB RAM · NVIDIA A100 80GB PCIe\nSource: env/hardware.md\n03 · Workflow\nFull empirical workflow selected · 14 stages\nSource: workflow_plan.json",
      "design": {
        "format": [
          "Use the initialization takeaway as the block heading.",
          "Render Task scope, Compute, and Workflow as three peer subcards, each with its supplied number, short title, and compact body.",
          "Within Compute, use three labeled hardware rows. Within Workflow, emphasize 14 stages as the selected scope, not completed work.",
          "Add one collapsed Evidence control per subcard, opening a list of its supplied source references."
        ],
        "organization": "Place the heading above an equal-width three-column grid with aligned card tops and consistent padding. Within each card, order number, title, body, then Evidence. Stack cards 01–03 in one column when the container cannot comfortably fit three columns; never shrink text to retain the grid. Evidence expands locally without hiding the body.",
        "emphasis": "Use a prominent block heading, semibold card titles, and readable body text. Follow the rendering template's visual style and keep peers equal in visual weight. Emphasize hardware values and the selected stage count; pair all text and surfaces for readable contrast in both themes."
      }
    }
  ]
}
```

Adapt this pattern only when the content has short peer points. A sequence or
comparison needs its own relationship-based layout; not every block needs cards.

## 1. Conclusion and Evidence

Use when the reader should understand a finding first and then inspect its
support without losing the connection between them.

### format

- **Compact:** a finding heading, explanatory paragraph, and source list.
  Appropriate for a short point with one supporting excerpt.
- **Evidence card:** a conclusion area plus one or more inset evidence panels.
  Panels can contain quotations, code, compact tables, or a labeled numeric result.
- **Claim/evidence table:** repeated rows linking distinct findings to their
  supporting excerpts and qualifications. Useful when the relationships would
  otherwise be obscured by many separate cards.
- **Expandable support:** visible evidence summaries with expandable longer
  excerpts. Keep source labels attached to the corresponding evidence.

### organization

- Start with the conclusion, then the evidence, then source references. Place
  material qualifications beside the conclusion or immediately below it.
- For short content, use a single column with an inset evidence surface.
  For substantial evidence, use a roughly 2:1 explanation/evidence split, or
  reverse the proportions when the table or code deserves more width.
- For several independent findings, use vertically stacked cards. Two-column
  grids work for similarly sized, short cards; uneven long explanations read
  better in a single column.
- Stack split layouts on narrow screens in conclusion → evidence → sources
  order. Allow wide code or tables to scroll locally rather than the whole card.
- Collapse only lengthy supporting material, with a descriptive control such
  as "Show supporting excerpt." Keep the finding and its limitations visible.

### emphasis

- Use a semibold point title, approximately 16–18 px, with readable 14–16 px
  explanation. A key numeric finding may be larger, but keep its unit and
  comparison condition adjacent.
- Separate evidence with a subtle surface or thin border rather than making
  every panel compete with the conclusion. Use monospace for literal code.
- Highlight the relevant excerpt lines or comparison cells; retain enough
  surrounding context to explain them.
- Use secondary styling for source labels, not for important caveats.
  A negative or inconclusive finding deserves the same readable hierarchy as
  a positive one.

## 2. Parallel Comparison

Use when the reader needs to inspect differences across alternatives without
remembering values from separate parts of the report.

### format

- **Two-panel comparison:** equally weighted cards for two alternatives, each
  using the same headings and metric order.
- **Comparison table:** alternatives as columns and dimensions as rows, or
  the transpose when many alternatives make columns too narrow.
- **Quantitative comparison:** a labeled bar or dot plot with a compact data
  table or textual values. Use only comparable supplied measurements.
- **Tradeoff summary:** a short conclusion below the comparison, with a small
  callout for the documented cost or limitation.

### organization

- Put the shared comparison question or context above the panels.
  Align corresponding rows so the reader can scan horizontally.
- Use equal column widths for peers. For more alternatives or long descriptions,
  prefer a table or vertically stacked aligned sections over a crowded card grid.
- Place the chart and its interpretation side by side when space permits, with
  the chart wider; otherwise put the interpretation directly below the chart.
- On narrow screens, stack panels with repeated dimension labels. Wide tables
  may scroll locally with their row labels still understandable.
- Keep the shared outcome and important tradeoffs visible. Detailed conditions
  or additional rows can be expandable, but not the conditions needed to make
  the main comparison valid.

### emphasis

- Assign consistent, restrained colors to alternatives and retain those colors
  across the report. Give peers equal title sizes and visual weight.
- Emphasize the meaningful differing row or supported delta, not every cell.
  Use aligned numeric values with units in clear column or row labels.
- Show missing values as unavailable rather than zero. Label confidence
  intervals or uncertainty alongside values when supplied.
- Avoid a winner badge unless the report actually supports that conclusion.
  Do not distort chart scales to amplify a small difference.
  Specify a shared numeric scale for marks and ticks on each numeric axis.
  Unequal numeric intervals need proportional spacing; use categorical spacing
  only for an explicitly categorical axis.

## 3. Mechanism Walkthrough

Use when the reader needs a coherent view of how documented parts connect,
with explanations or code attached to the relevant component.

### format

- **Step strip:** numbered component cards joined in the recorded sequence.
- **Mechanism diagram:** labeled nodes and arrows for components, inputs,
  outputs, or branches; use explicit relationship labels.
- **Diagram plus commentary:** an overview diagram with numbered explanation
  blocks keyed to its nodes.
- **Code walkthrough:** a code excerpt paired with annotations explaining
  important lines, optionally alongside a small mechanism diagram.

### organization

- Put the overall explanation above the detailed walkthrough. For a short
  linear mechanism, arrange nodes left to right; use a vertical flow for long
  sequences or narrow displays.
- For code-heavy explanations, use a wider code panel and a narrower annotation
  panel. Match annotations to verified line ranges, function names, or numbered
  markers; do not rely on color alone to connect them.
- Keep branching diagrams spacious enough to label connections. Break a large
  mechanism into an overview plus local subpanels rather than shrinking all
  nodes to fit.
- On narrow screens, put each explanation immediately after its associated
  component or code excerpt. Preserve the logical order when columns collapse.
- Keep the core mechanism visible; auxiliary implementation detail may be
  expandable below the relevant component.

### emphasis

- Make the core component or transformation visually prominent with an accent
  border or stronger title, while surrounding components use neutral surfaces.
- Use consistent node shapes for equivalent roles and distinguish recorded
  branches with labels. A dashed boundary can mark a proposed component when
  that status is explicitly stated.
- Use readable monospace code, subtle line highlighting, and normal-size
  annotations. Keep long code lines locally scrollable.
- Distinguish sequence arrows from causal claims through clear labels.
  Add no undocumented nodes or relationships merely to complete the diagram.

## 4. Status and Action

Use when the reader should quickly locate current work, a reported obstacle,
or the prerequisites for the next action.

### format

- **Status list:** item title, textual status badge, short explanation, and
  optional source reference.
- **Checklist or matrix:** independent obligations in rows, with shared status
  dimensions in columns where useful. These are read-only displays.
- **Dependency sequence:** action cards connected by explicit prerequisites.
- **Barrier callout:** a visible obstacle with its impact and recorded next
  action or resolution condition.
- **Progress indicator:** a bar for a known completed/total amount; otherwise
  use a labeled stage sequence or a textual state rather than a percentage.

### organization

- Use one column for a few related actions. Use status-grouped columns only
  when they help scanning and do not hide the required execution order.
- A useful split is a wider action list beside a narrower barrier/dependency
  panel. Place the most relevant barrier near the action it affects.
- Put a progress bar above its item list and label exactly what the fraction
  counts. It should remain secondary to substantive work descriptions.
- Arrange dependencies in their recorded direction. On narrow screens, stack
  cards in that order and name prerequisites explicitly if connectors disappear.
- Long completed-item explanations may be expandable. Keep current obstacles,
  next actions, and important dependencies visible. Omit sections with no
  remaining actions or barriers rather than creating empty widgets.

### emphasis

- Pair status colors with words or icons: completed, in progress, blocked,
  or unknown only when supported. Unknown is not equivalent to failed.
- Make current work easy to find with a restrained accent; use a labeled warning
  surface for an actual blocker, not every unfinished task.
- Use consistent badge size and normal-size action descriptions. Keep a
  dependency label readable rather than relegating it to tiny metadata.
- Do not turn completed-stage counts into an estimate of research quality or
  overall completion unless that interpretation is explicitly supported.

## 5. Before and After

Use when L2 includes documented changes and the presentation should make the
changed parts, reasons, and effects easy to locate.

### format

- **Before/after panels:** paired states with aligned attributes.
- **Change table:** rows for the changed element, prior state, current state,
  and documented reason or effect.
- **Event sequence:** ordered cards for multiple changes; use a time-scaled
  timeline only when recorded timestamps support it.
- **Annotated difference:** selected changed code or text with an explanation,
  not an unexplained full diff.
- **Trend view:** a chart only when actual comparable observations are supplied.

### organization

- Place before and after side by side with explicit labels, followed by the
  reason or consequence spanning both columns. Keep matching dimensions aligned.
- For multiple changes, use a vertical sequence with each event's explanation
  close to its marker. Distinguish an ordered sequence from elapsed time.
- Put detailed excerpts below the summarized change; long unchanged context
  can be expandable while the meaningful difference stays visible.
- On narrow screens, stack before then after within each change, rather than
  presenting all prior states before all current states.
- If history is unavailable, use a current-state explanation from another
  scheme instead of constructing a hypothetical comparison.

### emphasis

- Keep both states readable, but use an accent to identify the changed element.
  Do not fade the prior state so much that comparison becomes difficult.
- Label additions, removals, or replacements explicitly; color alone is
  insufficient. Change does not automatically mean improvement or regression.
- Use stronger weight for the change summary, normal body text for its reason,
  and secondary text for dates or record identifiers.
- For actual trends, keep axes, units, and observation points visible; do not
  imply continuous measurements between sparse observations.

## Combining Schemes into One Report

- Preserve the overview's applicable Milestone, Barriers, and Next steps
  groups, omitting empty ones; within them, choose schemes independently. Detail reports follow
  their question and need not use those three groups.
- A conclusion card may contain a comparison table; a mechanism walkthrough
  may contain a code panel; a barrier callout may sit beside a dependency list.
  Describe which component leads and how the supporting components relate.
- Keep one typography scale, spacing rhythm, and template-based palette across
  blocks, reusing consistent component styling.
- Match complexity to content. One clear paragraph can be preferable to a
  diagram; not every point needs a border, badge, chart, or expandable region.
- Specify responsive reading order and any initially collapsed content in
  `organization`; specify visual hierarchy and highlighting in `emphasis`.
  Preserve substantive meaning and essential evidence; overview plans may
  condense supporting detail instead of reproducing all L2 text.
- Local expansion reveals content already supplied to the renderer; it does
  not read more files or send a new research request. Query Details remains
  the host's separate report action.
- Source paths open the host's frozen-evidence viewer through L4's evidence
  component; do not invent URLs. Keep critical limitations visible, and provide textual labels
  for charts and diagrams.
