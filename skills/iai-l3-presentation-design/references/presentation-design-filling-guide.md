# Presentation Design Filling Guide

Use [presentation-design.template.json](../templates/presentation-design.template.json)
for both overview and detail reports. Output the completed JSON in the
conversation for L4 to render.

## Fields

| Field | Filling guidance |
| --- | --- |
| `blocks` | Divide L2's report into relatively self-contained content units, each centered on one finding, comparison, obstacle, or related action group. Keep its essential evidence and sources together; do not bundle unrelated topics. |
| `order` | Number blocks consecutively from 1 in display order. Keep the array in the same order. |
| `content` | Write user-facing text points summarized from L2's report for HTML display, retaining essential evidence, values, qualifications, and original relative paths. |
| `design.format` | Map each part of the text to its visual component. |
| `design.organization` | Specify where those text parts appear, their grouping and reading order, and responsive behavior. |
| `design.emphasis` | Assign visual hierarchy, typography, and styling to specific findings, evidence, qualifications, and sources. |

## Writing Content

`content` is the actual text to display, not the full L2 report, a description
of its topic, or instructions for L4 to write the copy. Keep it as a string;
headings and line breaks may distinguish the points within a block.

For progress overviews, keep prose minimal. Prefer short lists, core code
snippets, selected experimental results, and compact tables. Table cells should
contain values or short phrases, not paragraphs; put shared units and conditions
in headers or a brief caption. Keep necessary caveats visible. Summarize secondary
detail rather than moving a long report into hidden panels; users can ask Query
Details for a fuller explanation. Detail reports may expand as needed to answer
the question, while remaining focused and readable.

- Extract distinct findings, obstacles, or actions and summarize them in
  readable language. Combine repetition without dropping meaningful points.
- Include the supporting details a user needs to understand each point, such
  as a core code excerpt, result comparison, or documented limitation. Avoid
  copying long evidence passages when a concise explanation suffices.
- Preserve supplied values, units, uncertainty, action dependencies, and the
  relationship between claims and original evidence paths. Keep literal
  quotations and code accurate; label paraphrases as explanations, not quotes.
- Write display copy only: put presentation instructions in `design`, and
  leave HTML/CSS/JS implementation to L4.

## Writing the Design Fields

Together these fields describe **what to show it with**, **how to arrange it**,
and **what should stand out**. Give concrete instructions tied to the block's
content, rather than phrases such as "use a clear layout." The options below
are a vocabulary, not a checklist: choose only what helps this content.
Identify the relevant text by its heading, point, or a short quoted phrase so
L4 can tell which component, position, and styling applies to each part.
For example, map the finding to a card title, its comparison to a table,
the limitation to a visible note, and its paths to a source list.
Keep `format` as a list of strings and the other two fields as descriptive
strings. L4 translates these instructions into HTML/CSS/JS.

### format — Visual Components

Name the components and, when combining them, what each represents.

| Component options | Appropriate content |
| --- | --- |
| Paragraph, bullet list, numbered steps | Explanations, independent points, or ordered actions. |
| Finding card, evidence panel, quotation, callout | A conclusion with its support, an excerpt, or an important limitation. |
| Metric tile, comparison table, bar chart, dot plot | Actual values or comparable alternatives; retain units and evaluation conditions. |
| Code block, annotated excerpt | Core implementation lines and explanations of their role. |
| Component diagram, flow diagram, dependency graph | Documented structure, mechanisms, or prerequisites. |
| Checklist, status badge, stage sequence | Explicitly recorded work states or ordered work. |
| Progress bar | A known completed amount and total, with a label stating what is counted. Do not infer a percentage from narrative progress or imply that completed stages measure research quality. |
| Timeline, before/after panels | Recorded events or changes; a time-scaled timeline requires actual timestamps. |
| Source list, expandable evidence panel | Traceable evidence paths or supporting excerpts. Path entries open the host's frozen-evidence viewer through L4's component; no invented URLs. |

A component is an element within a report block, not necessarily another
top-level `blocks` item. A finding card may contain a paragraph, a chart,
and a source list. Avoid charts when the necessary values are unavailable.

### organization — Layout and Reading Order

Describe the arrangement of the selected components:

- **Grouping:** identify the title, conclusion, evidence, qualification, and
  sources; explain which belong in one card or separate subpanels.
- **Columns and proportions:** choose a single reading column, two equal
  comparison columns, a wider explanation with a narrower evidence panel,
  or a grid of small metrics. State what goes in each area and why.
- **Sequence and alignment:** specify top-to-bottom or left-to-right reading
  order, shared rows for comparisons, diagram direction, and where captions
  and source references appear.
- **Spacing and density:** describe separation between groups, compact versus
  spacious rows, and whether a wide table or code excerpt needs local scrolling.
- **Responsive behavior:** describe how columns stack on narrow screens,
  preserving the intended reading order without shrinking text to fit.
- **Evidence disclosure:** keep the main conclusion and material limitations
  visible; lengthy excerpts may be expandable. State what is initially shown.

For example: "Place the conclusion above two equal comparison panels; align
their metric rows, place sources below each panel, and stack the panels on
narrow screens." Specify the arrangement in prose, not CSS.

### emphasis — Typography and Visual Priority

Identify the specific content to emphasize and how:

- **Priority:** distinguish the main finding, supporting evidence, and
  secondary source metadata. State which values, contrasts, or code lines
  deserve attention, while retaining uncertainty and negative findings.
- **Font choice:** use the host/system sans-serif family for prose and a
  system monospace family for code or literal paths; no remote font is needed.
- **Size and weight:** describe a consistent hierarchy, optionally with target
  sizes. For example, use 20–24 px section headings, 16–18 px point titles,
  14–16 px body text, and 12–14 px source labels; emphasize key findings with
  semibold text. These are starting ranges, not fixed requirements.
- **Color and surfaces:** follow the rendering template's palette and pair text with readable surfaces
  in both themes. Keep status colors meaningful; color alone should not encode
  a category, warning, or result.
- **Local highlights:** call out a supported numeric difference, highlight
  relevant code lines, or mark a comparison row. Keep units, qualifiers, and
  baseline context close to the highlighted content.

For example: "Use a semibold point title and a restrained accent for the
supported comparison; keep the limitation directly underneath in normal-size
body text. Show code in monospace and source paths as secondary text."
Keep typography and color meanings consistent across blocks; L4 may adjust
exact sizing to the available viewport.

## Content Organization

- For overviews, retain Milestone, Barriers, and Next steps as recognizable
  groups where content exists; omit empty sections. Summarize key points and
  their essential evidence rather than reproducing every supporting detail.
- For details, organize around the user's question or L2's expanded explanation;
  no fixed three-section structure is required.
- Preserve L2's substantive meaning across the summarized blocks; verbatim
  reproduction is not required. Do not replace essential evidence with a short
  label, invent findings, or turn ordinary paths into invented links.
- Use [presentation design guidance](presentation-design-guidance.md) when helpful.
  Combine formats within a block when this clarifies the evidence; simple prose
  is also valid.
- L4 owns HTML/CSS/JS; the host supplies publication metadata. This plan
  contains only content and design instructions.
