---
name: research-paper-draft
description: >
  Write or revise the active manuscript section, or the overall manuscript,
  using reference lessons and review feedback; organize evidence and visuals,
  and compile the current LaTeX manuscript for review.
auto_activate: false
parent_skill: auto-research
completion_criteria: false
completion_evidence:
  - problems/<problem_id>/paper/writing_plan.json
  - problems/<problem_id>/paper/learning/notes.md
  - problems/<problem_id>/paper/main.tex
  - problems/<problem_id>/paper/main.pdf
---

# Paper Draft

## Goal

Complete one writing or revision round for the active target in
`problems/<problem_id>/paper/writing_plan.json`. Use the template, references, and chapter plan
prepared by Paper Plan; this stage selects the current target, learns its writing lessons,
organizes evidence, writes prose and visuals, and checks the result before handing it to Paper
Review.

Maintain one canonical source at `problems/<problem_id>/paper/main.tex` and one current compiled
PDF at `problems/<problem_id>/paper/main.pdf`. Keep all manuscript writing, revision, and
compilation in `paper/`, including `references.bib`, `main.bbl`, and `main.log`. Do not write
or refresh `deliverables/` during drafting or revision; Paper Export creates the delivery
package only after overall review accepts the completed manuscript.
Preserve previously written chapters when
drafting a section. In the overall phase, revise any chapter needed to satisfy the
whole-manuscript requirements. Paper Review owns acceptance; Paper Draft selects the next
writing target; Paper Draft keeps the current target `active` when handing off for review.

## Inputs

Paths are relative to the research workspace. For empirical papers, read the target problem ID
from `problems.json` and locate relevant experiments through `experiments.json`, including
completed experiments. Read inputs applicable to the current writing target; existing draft and
review artifacts may be absent on the first round.

```text
<workspace>/
├── workflow_plan.json                          # Required for routing: selected stages
├── problems.json                               # problem index: id, description, problem_path, survey_path, review_path, status
├── user/
│   └── initial_instruction.md                  # Prerequisite; required: task, scope, and constraints
├── env/                                        # As needed: resources and execution constraints
└── problems/
    └── <problem_id>/                           # research artifacts for the target problem
        ├── idea/                                               # problem formulation, survey, readiness, and literature
        │   ├── problem.md                                      # Problem Specification and background evidence
        │   └── literature/
        │       └── paper.json                                  # Required for Related Work: registered scientific literature
        ├── experiments/
        │   ├── experiments.json            # Empirical prerequisite: locate experiments used by the target
        │   ├── analysis_experiments.md         # Supporting evidence and limitations
        │   ├── experiment_review.md            # Experimental readiness review
        │   └── <experiment_id>/
        │       ├── design/                     # As needed: experiment purpose, datasets, metrics, and settings
        │       ├── results.json       # As needed: selected valid full runs and metric arrays
        │       ├── our_method/<method_id>/
        │       │   ├── <method_id>.json         # Version index; follow selected_version_id
        │       │   └── versions/<version_id>/
        │       │       ├── method.md           # Selected method specification
        │       │       └── results.json        # Version evaluation history and provenance
        │       ├── baselines/<method_id>/
        │       │   ├── <method_id>.json         # Version index; follow selected_version_id
        │       │   └── versions/<version_id>/
        │       │       ├── method.md           # Selected baseline specification and fidelity checks
        │       │       └── results.json        # Version evaluation history and provenance
        │       ├── variants/<method_id>.md      # Controlled-variant implementation documents
        │       └── mltrainer/                  # Optional: managed iteration evidence
        ├── code/                               # As needed: supporting implementation
        │   └── eval_implementation.md          # As needed: evaluator commands, interfaces, and prerequisites
        ├── data/                               # As needed for empirical papers: prepared datasets
        ├── runs/
        │   └── <experiment_id>/                # As needed: raw execution artifacts
        └── paper/
            ├── writing_plan.json               # Prerequisite; required: target definitions, goals, and statuses
            ├── learning/
            │   ├── notes.md                    # Prerequisite; required: requirements, template provenance, and writing criteria
            │   ├── venue/                      # Prerequisite: locked venue-reference PDFs
            │   └── domain/                     # Prerequisite: locked domain-reference PDFs
            ├── main.tex                        # Iteration artifact; when present: canonical cumulative manuscript
            ├── references.bib                  # Iteration artifact; when present: existing citation keys
            ├── evidence/
            │   └── evidence.json               # Iteration artifact; when present: manuscript content to upstream IDs
            ├── figures/                        # Iteration artifact; as needed: figures and provenance
            ├── plot/                           # Iteration artifact; as needed: figure-generation code
            ├── reviews/                        # Iteration artifact; required when present: unresolved relevant review findings
            └── ...                             # Prerequisite: prepared template and support files
```

Do not require empirical modules for survey or non-empirical papers. Do not use progress or
smoke-test records as scientific evidence.

## Workflow

**Initial drafting versus review-driven revision:** when drafting the current target for the
first time, follow Steps 1–5 to prepare, write, and check it. When revising an existing draft in
response to Paper Review, read the current target's review findings and proceed directly to
Step 4 to make targeted changes, then perform Step 5 to compile and check the revised manuscript.
Revisit only the relevant parts of Steps 1–3 when a specific change requires additional
information. Do not repeat the entire preparation workflow or repeatedly recheck content that
has already been verified and is unaffected by the revision. Prioritize implementing review
feedback and making concrete manuscript changes.

**Move promptly from preparation to writing:** for an initial draft, begin editing the
manuscript and creating figures or tables once the available material supports the current
section; fill specific information gaps as they arise during writing. Reuse writing plans,
evidence, and learning notes that have already been read and verified. Unless a specific gap,
contradiction, or change in the material requires it, do not reread the same content, reconfirm
the current target, or repeat the full preparation workflow. Do not substitute repeated plans
to "start writing next" for actual writing.

**Resolve review findings before resubmission:** resolve all reviewer issues for the current
target before returning it to Paper Review, and verify that the fixes have not introduced new
problems. For any issue that cannot be resolved, explicitly state the reason and impact; do not
claim that all issues are fixed. Use the existing review and handoff records rather than
creating additional tracking files.

**Respond to time pressure by completing quality improvements:** a reminder that time is
short or that paper writing should finish promptly means focus on effective revisions and
resolve the remaining quality gaps efficiently. It does not by itself prohibit literature
search, reasoning about better revisions, or other work needed to complete the manuscript and
address review findings. Skipping necessary literature search or lowering quality leaves review
issues unresolved, causing repeated rejection and revision cycles that consume more time rather
than saving it. Choose and implement changes that satisfy the established review criteria;
do not lower writing quality, abandon necessary repairs, or repeatedly resubmit a
known-inadequate draft merely because time is short. Accelerate completion by reducing redundant
preparation and checks, not by omitting the improvements needed to pass review.

### 1. Select the writing target

- **Resume active work:** read `problems/<problem_id>/paper/writing_plan.json` first. Look for
  active sections in both `main_text[]` and `appendix[]`; if a section is already `active`,
  continue it rather than selecting another. If `overall` is `active`, continue whole-manuscript
  revision. Maintain a single active target; reconcile conflicting active entries against the
  latest progress decision and review before writing.
- **Start pending work:** if no target is active and sections remain pending, choose the first
  pending entry in `main_text[]`, then in `appendix[]` after all main-text entries are
  completed; follow array order within each part. Set its status to `active` and save the plan
  before writing. You must write sections in that order, completing each section's drafting and
  review cycle before starting the next. Do not skip ahead, rewrite section names/order, or
  create a separate plan.
- **Enter overall revision:** once every main-text and appendix section is `completed`, set
  pending `overall` to `active`. Its revision round may change any chapter or several chapters.
  If all work including `overall` is already completed, do not start another writing round
  unless later changes require reopening it. Paper Review marks accepted targets completed;
  final export belongs to Paper Export. For legacy plans, treat `sections[]` as the main-text
  entries until the plan is migrated; do not discard existing section statuses.

### 2. Learn how references write the current section

- **Read the requirements:** read the active target's description, publication requirements, and
  learned elements and functions in `problems/<problem_id>/paper/learning/notes.md`. Read
  existing Paper Review reports and address `active` rows under `Current Issues` affecting this
  target or its relationship to other chapters. Consult `Previous Solved Issues` for prior
  decisions and context.
- **Prioritize implementing review feedback:** after receiving review feedback, prioritize
  edits to the manuscript and related artifacts. Identify each issue's affected locations,
  required material, and acceptance conditions; once information is sufficient, act immediately
  rather than repeatedly rereading unchanged files, updating the same plan, or anticipating
  whether review will pass. Group related issues into one substantive revision and aim to
  resolve the round's feedback in one pass; investigate only concrete remaining gaps.
  Then compile and verify the fixes and affected content together, reuse unaffected checks,
  and promptly return for review. Do not substitute lower standards, revised completion claims,
  or returning repairable issues to the reviewer for actual repairs.
- **Learn from references:** the learning target is the current section's note under
  `## Section: <current section name>` in `problems/<problem_id>/paper/learning/notes.md`. Study
  the corresponding text, equations, and figure captions of the locked reference PDFs. Append a
  separate multi-row learning table for the current section to the existing
  `problems/<problem_id>/paper/learning/notes.md` using
  [the learning-notes template](templates/learning-notes.template.md) and
  [filling guide](references/learning-notes-template-filling-guide.md). If this section's table
  already exists, add rows or revise existing rows in that table rather than creating a
  duplicate. Learn the reference elements and functions, and record the observed writing
  actions, their purposes, and verified sources using `Element`, `Function`, and `Sources`.
  These tables faithfully record what the downloaded `learning/domain/` and `learning/venue/`
  papers actually contain, including differences between references. Do not replace reference
  observations with our manuscript choices or delete an observed element to fit the current
  draft.
- **Follow the learned standards:** draft as closely as possible to the non-statistical elements
  and writing standards in `Overall` and the current section's learning table, using our own
  method and verified evidence. Use these notes as the writing criteria: implement the learned
  substantive elements and functions, including figures, in the manuscript. Never invent
  evidence to imitate a reference; report evidence gaps as unresolved work. Actively implement
  the learned and planned visual functions, including motivation figures, method overviews,
  and appropriate experimental plots. Preserve their explanatory benefits rather than replacing
  them with prose or tables for convenience. Refine figure prompts and layouts when needed;
  generation difficulty alone does not justify omission. Record local
  quantities when they explain a reference's presentation, such as one motivation figure versus
  separate problem and idea figures, or experimental groups organized by evaluation question.
  These numbers are context, not quotas; exact numeric matching is not required. The substantive
  elements and functions still apply, such as an Introduction motivation figure. Venue page/word
  limits remain binding submission checks. Reuse valid notes and source IDs; preserve the source
  register, `Overall` structure observations, and other sections' tables. In overall revision,
  update the relevant `Overall` notes and affected section tables for the cross-chapter
  structure and presentation needed by the current findings. Reference selection and template
  preparation remain Paper Plan's responsibilities. In the Introduction, Method, and Experiments
  sections (using their actual plan names), retain one `Figures: count and purpose` row per
  section. Record reference figure counts per paper, with figure IDs, pages, and functions. Keep
  numeric observations distinct from substantive visual elements: counts guide scale; implement
  the learned visual elements in the manuscript.

### 3. Organize and deepen the supporting content

- **Check reference quantity and coverage:** develop the manuscript toward the citation-count
  level of verified, comparable reference papers while fully covering related work, methods
  and baselines, datasets, and key claims. Aim to meet both standards before the first overall
  review. Narrow research scope does not justify a substantially reduced count, and irrelevant
  citations must not be added to pad the bibliography.
- **Preserve research scope and experimental continuity:** systematically present the overall
  research problem, design, and results established in prior stages. Keep content organization
  and writing-plan revisions faithful to that research process and design; do not narrow the
  scope or shift to a new research topic without sufficient new findings or results. New
  patterns discovered while aggregating results may be organized into experimental analyses
  grounded in existing evidence and presented through figures or tables.
- **Select and register evidence:** identify the literature, method details, results, and
  analysis supporting the target. Map manuscript content to upstream IDs in
  `problems/<problem_id>/paper/evidence/evidence.json` using
  [the evidence template](templates/evidence.template.json) and
  [filling guide](references/evidence-template-filling-guide.md). Preserve valid mappings
  supporting other chapters; follow the guide for source types, IDs, and paths without copying
  raw artifacts.
- **Mine existing findings:** revisit registered reports and underlying sources for supported
  comparisons, trends, errors, failures, and variation across conditions or seeds. Produce
  traceable derived summaries or plots where useful, and reconcile contradictory values against
  the original records.
- **Choose how to present experimental results:** Actively visualize measured results to
  explain method differences, trends, performance trade-offs, ablations, parameter sensitivity,
  and mechanism diagnostics. Apply the same standard to the main text and appendix; do not
  treat the appendix as merely a repository of numerical tables. Tables provide exact values;
  plots reveal patterns, and the two can complement each other.
  Plan visuals by experimental question, not by a preset figure count. For each main experiment
  and analysis, assess whether a plot adds independent explanatory value. Give distinct
  questions separate plots or combine related questions into coherent panels without losing
  important information. Do not omit a useful plot merely because another analysis figure
  exists, to avoid supposed duplication, or to finish sooner.
  Prioritize figures supporting core findings in the main text. Use compact layouts,
  multi-panel figures, or the appendix for supporting trends and detailed diagnostics when
  space is limited, rather than abandoning useful plots. Base every experimental plot on
  actual results; do not repeat the same information merely to increase the figure count.
  Use figures to explain findings and tables primarily for exact-value checks and complete
  numerical records. Identify the finding first. When understanding an analysis requires
  comparing many rows, columns, or conditions, create a plot that makes the main pattern directly visible and
  explain the finding around it. Do not leave readers to reconstruct trends, calculate changes,
  or infer trade-offs from tables; prose summaries do not replace needed plots. Use line charts
  for trends, bar or point charts for comparisons and ablations, scatter plots for trade-offs,
  and distribution plots for variation, as supported by evidence. Use tables for exact lookup
  or complete numerical records; justify table-only presentation by explaining why it better
  serves the analysis. Ease of production or numerical completeness is not sufficient.
  Do not downgrade a needed plot to a table merely because tables are easier to implement or
  plotting is more complex or labor-intensive.
  Preserve visual functions learned from references or planned in `writing_plan.json`;
  replacing a planned figure requires a concrete justification that its explanatory function
  is preserved or genuinely inapplicable. An appendix may provide only exact values when a
  main-text figure already explains the same pattern. Avoid redundant displays unless they
  serve distinct purposes. Record the form, finding, and rationale in the relevant section
  description of `writing_plan.json`.
- **Bound the claims:** distinguish findings from interpretation and identify missing support.
  Calibrate claims and disclose limitations or unmet requirements; do not invent evidence, use
  smoke tests as scientific results, or launch new experiments. For non-empirical papers, use
  the applicable literature or other evidence rather than requiring experimental modules.

### 4. Write the prose and create visuals

- **Design the title:** during initial drafting, propose a few candidates and select the best
  based on the research problem, final method, and main findings. Learn title length, structure,
  and expression from strong papers in the field without copying their wording.
  Keep the title concise, distinctive, and compelling, framing the work at the level of the
  research problem, core technical idea, or main finding. Center it on one clear focus rather
  than listing components, task background, and contributions or describing experimental
  configurations and result records.
  Specificity should convey the distinctive idea or finding, not experimental details.
  Generally omit dataset names, low-level implementation configurations, and experimental-scope
  qualifiers unless those objects themselves constitute the research topic.
  Let the title's appeal come from meaningful technical concepts and accurate framing, not
  generic modifiers, inflated claims, or excessive packaging. Once the manuscript is complete,
  recheck the title against its actual content and evidence for accuracy, focus, and claim
  strength consistent with the results.
  Inspect the title's line breaks in the compiled PDF. Avoid an orphan final line containing
  only one word or a very short fragment; revise and shorten the title wording while preserving
  its scientific meaning, then recompile to confirm balanced line wrapping.
- **Write the target:** create `problems/<problem_id>/paper/main.tex` from the prepared template
  if absent, then write or revise the active section in place using its plan, learned criteria,
  and unresolved review findings. Use the corresponding reference-section lengths recorded in
  `paper/learning/notes.md > Manuscript Presentation > Length and Space Allocation` to guide
  the section's length and depth: approximate PDF pages for longer sections and PDF text lines
  for short sections such as Conclusion. Check the compiled section against these observations
  and expand underdeveloped explanations. Keep terminology, notation, and claim scope consistent
  with existing chapters. For overall revision, follow the whole-manuscript requirements in
  Additional Guidance below.
- **Preserve heading-content integrity:** when revising, merging, moving, or deleting a
  paragraph, handle its heading together with its content. Check the affected LaTeX so edits
  do not leave empty `\paragraph`, `\subsection`, or other headings. If the content is removed
  or merged elsewhere, remove or relocate the obsolete heading as appropriate.
- **Insert appendix text in the right place:** when writing an appendix section, locate the
  existing appendix block and insert the text in the planned section order, after `\appendix`
  and before the checklist. Do not simply append it before `\end{document}` if that places it
  after the checklist. Preserve the main text → References → Appendix → Checklist order,
  unless the official template explicitly specifies a different order.
- **Ground citations:** cite the relevant literature fully in every section, including
  background, related methods, baselines, datasets, evaluation protocols, and theoretical or
  methodological foundations. Identify and repair missing citations each writing round. Do not
  reduce citation coverage or quantity because the research scope is narrow. Maintain verified
  keys in `problems/<problem_id>/paper/references.bib`
  and cite them using template-supported commands. For Related Work, build on
  `problems/<problem_id>/idea/literature/paper.json` and
  `problems/<problem_id>/idea/solution_survey.md`, covering registered sources substantively and
  resolving invalid records explicitly. Verify and cite additional scientific literature when
  needed; writing exemplars are not a bibliography boundary. Use temporary `[source: ...#L<n>]`
  tags for verification, then remove them from reader-facing output.
- **Choose citation commands to match the template and sentence:** first confirm the
  template's citation package and configured style (author–year or numeric, including bracket
  conventions). With `natbib`, use `\citet{key}` when the author is part of the sentence and
  `\citep{key}` for a parenthetical citation; check the configured behavior before using bare
  `\cite`. For other citation packages, use their corresponding supported commands.
- **Create figures:** reuse suitable assets or create visuals serving the target's argument.
  Conceptual method or motivation figures must be generated with `text2image` following
  [the generation guide](references/figure-generation-guide.md), using the current compiled
  manuscript PDF as context. Do not replace these figures with Python-drawn versions.
  Measured-evidence plots must use reproducible Python code under
  `problems/<problem_id>/paper/plot/`. When generating experimental plots in Python, check the
  layout within the output image: arrange titles, legends, axis labels, annotations, and subplot
  borders with sufficient spacing to avoid unintended overlap, clipping, or obscuring data.
  For conceptual figures and experimental plots, read [the color palettes](references/figure-color-palettes.md)
  and preferentially select a suitable palette or subset instead of relying on default colors.
  Use the selected HEX colors in plotting code and image-generation prompts, keeping colors
  consistent for recurring methods and categories across figures. Use pale colors for fills
  and sufficiently dark text, lines, and markers; prioritize appropriate scales for quantitative
  colormaps.
- **Select the best generated candidate:** before inserting or replacing a generated figure,
  including after review-driven revisions, visually compare all versions side by side using
  [the generation guide](references/figure-generation-guide.md). Prioritize **visual appeal,
  information richness, and overall composition**. Reject overly sparse, bare-looking versions
  that lose content elements and visual detail. You may generate further candidates, but keep
  the current best unless overall quality improves; minor non-factual imperfections are
  acceptable. Correct factual errors without accepting substantial overall degradation.
  Record the selected asset, compared versions, and rationale in the existing figure registry's
  `description`; integrate the selected version, not automatically the latest.
- **Regenerate content edits; crop only empty margins:** do not use Python/PIL or other drawing
  tools to patch generated images. Regenerate when content needs revision. Before integration,
  trim excessive outer whitespace into a separate copy, preserving the original, every content
  element, and a small safety margin; visually verify that nothing was cut off. Follow
  [the generation guide](references/figure-generation-guide.md).
- **Size and arrange figures by content:** choose side-by-side or stacked panels and their
  manuscript width to suit the comparisons; do not default to full-text-width figures. Keep
  in-figure titles and labels concise; put detailed definitions and explanations in captions.
- **Preserve effective layouts when revising figures:** distinguish content errors from local
  layout defects. The layout guidance below does not by itself justify regenerating a usable
  image. Correct the affected data, grouping, labels, and explanations. For crowded
  or overlapping labels, first try concise wording, line breaks, label repositioning, shared
  legends, and adjusted panel spacing. Do not default to stacking side-by-side panels or
  expanding a figure suited to half-width placement to full width.
  When a layout change is necessary, compare readability, clarity of comparisons, and page
  usage at the final manuscript size. Avoid fixing a local defect by creating an excessively
  tall figure, large blank areas, or unnecessary page breaks. Apply the same standards to the
  main text and appendix. Check the compiled PDF for resolution of the original issue and
  new layout defects; stop adjusting once these requirements are met.
- **Register and integrate figures:** store accepted images and provenance in
  `problems/<problem_id>/paper/figures/`, and update
  `problems/<problem_id>/paper/figures/figure.json` using
  [the figure template](templates/figure.template.json) and
  [filling guide](references/figure-template-filling-guide.md). Give each included figure a
  unique label after its caption, place it near its supporting claim, and explain it through
  prose cross-references.
- **Write tables:** create tables directly in `problems/<problem_id>/paper/main.tex` from
  verified evidence. Organize tables around the paper's content so they communicate information
  clearly and work coherently with the prose. Give each table a caption, unique label, and prose
  reference.
  - **Design rows and columns:** arrange methods, datasets, and metrics around the intended
    comparisons, using grouped headers where helpful for reading and comparison.
  - **Highlight the proposed method:** usually place our method in the bottom row when methods
    are rows, or the rightmost column when methods are columns, with modest visual emphasis.
  - **Use natural width:** when a table fits, retain its natural width and keep its font size
    consistent with the body text. Never enlarge the whole table, including through
    `\resizebox`, merely to fill the column or page.
  - **Respect total width:** the entire table must fit within the current `\linewidth`,
    including cell content, column spacing, and rules. Column-width fractions alone do not
    account for the table's total width.
  - **Keep text readable:** follow the submission template's font-size requirements. If fitting
    the table requires substantially smaller text, adjust the layout or reorganize it first.
  - **Rework wide tables:** first make headers and cell text more concise while preserving
    their meaning and necessary qualifications. Use clearly defined abbreviations where helpful,
    and move repeated explanations into the caption or table notes. Wrap remaining long text
    or split the table by content when needed. Consider compact numeric formatting: for metrics naturally
    expressed as percentages, use a clearly labeled percent scale (e.g., 0.82345 → 82.35 with
    `(%)` in the column heading); otherwise consider two or three decimal places where adequate
    for the comparison. Apply consistent units and precision within each metric, scale any
    uncertainty values consistently, and retain enough precision to show meaningful differences.
    Change only the displayed formatting, not the underlying results or ranking. If needed,
    use a layout that constrains total width and allocates column widths automatically.
  - **Verify the PDF:** after table changes, recompile and inspect the updated PDF. Fix
    table-related `Overfull \hbox` warnings; confirm tables stay within the text area, text is
    readable, and rows and columns align correctly.
  - **Stop when compliant:** once these requirements are met, stop adjusting. Whitespace on
    either side alone does not justify further changes.
- **Follow template caption placement and style:** establish figure and table caption
  placement and style separately from the submission template's instructions and examples,
  then apply those conventions in both the main text and appendices. Do not change them for
  personal layout preferences or local layout adjustments; loading the template style file
  does not automatically place captions correctly. After figure or table changes, check the
  caption's order relative to the display body in the source and verify the final PDF.

### 5. Compile and check against notes and review

- **Build the current manuscript:** compile `problems/<problem_id>/paper/main.tex` with the
  prepared template and required bibliography tools, using enough passes to resolve citations
  and cross-references. Use `paper/` as both the working directory and build output directory;
  keep `main.pdf`, `main.bbl`, and `main.log` from the same successful build there. Repair
  errors in the canonical source and assets, and refresh this build after each material change.
  Hand off these `paper/` artifacts to Review, not an earlier exported copy. Remove template
  sample prose and references; never create parallel drafts.
- **Measure length from the PDF:** after each material writing or layout change, compile and
  inspect the current PDF using the verified submission limits and counting rules recorded in
  `paper/learning/notes.md`, or the user's format requirements when no submission is requested.
  Record the PDF path, counted page span, final-page usage, and excluded-section boundaries in
  `progress/current.json`; for word limits, also measure words under the official counting rules.
  Never infer rendered page length from LaTeX lines, word counts, or planned allocations.
  Inspect `paper/main.pdf` itself, including the last main-text page and the start of References.
  Develop the main text through the maximum permitted page, using at least half of that
  page's usable text area without exceeding the limit. Apply the venue's counting rules for
  References, appendix, and checklist. If the main text ends earlier or occupies less than
  half of the last permitted page, consider substantive additions to method explanations,
  experimental analysis, related work, or limitations, and explanatory diagrams for complex
  mechanisms, workflows, or key comparisons. Merely staying below the limit does not meet
  this target. Do not pad with enlarged displays, whitespace, repetitive text or figures, or
  irrelevant content. If no substantive addition is warranted, explain why. Recompile and
  remeasure after repairs.
  If submission rules are unresolved, obtain official instructions before claiming compliance.
  While sections remain unwritten, use measurements to adjust their space allocations; do not
  require unfinished chapters for a chapter handoff.
- **Keep manuscript parts coherent:** present the main text, references, appendices, checklist,
  and other parts continuously and completely in their intended order, without interleaving
  content from different parts. Manage page breaks and figure/table placement, avoid unnecessary
  forced breaks, and verify the actual layout in the compiled PDF.
  **Keep adjacent prose, figures, and tables flowing naturally and continuously.** Do not
  separate them into sparse text pages and unnecessary float-only pages merely to keep floats
  within section boundaries. If `\FloatBarrier` or other float restrictions disrupt this flow
  or create large avoidable gaps, remove or adjust them. Repair placement through float
  positions, placement options, and adjacent-content layout while preserving section order.
- **Keep References directly after the main text:** unless the official template explicitly
  requires otherwise, place References immediately after the final main-text content without
  inserting `\newpage`, `\clearpage`, or equivalent forced breaks. Let References begin on
  the same page when space permits, or flow naturally to the next page. Check this boundary
  in `paper/main.pdf`; source order alone does not establish correct rendered placement.
- **Page breaks and whitespace repairs:** do not use `\clearpage`. Use `\newpage` only before
  the appendix as a whole and before the checklist, not before individual appendix sections,
  subsections, figures, or tables. Do not force page breaks to fix float placement or mask gaps.
  When repairing whitespace, adjust only the relevant figures or tables and adjacent content,
  removing unnecessary forced breaks; preserve the logical order of
  sections and of the main text, References, Appendix, and Checklist. Possible repairs include
  adjusting float placement, modestly resizing displays, improving table layout, or reorganizing
  adjacent prose. Preserve necessary content, readability, and template-defined fonts and
  margins. Allow natural whitespace; pages need not be completely filled. Recompile and inspect
  `paper/main.pdf` to verify the affected layout after repairs. Before handoff, check the
  manuscript source for residual `\clearpage` commands and misplaced `\newpage` commands.
- **Check the active target:** compare its manuscript source against its plan description,
  applicable learning-note criteria, and unresolved review findings. Verify claims, values,
  citations, labels, captions, and consistency with other chapters. Use meaningful reader-facing
  names throughout the manuscript. Never expose internal identifiers or paths in reader-facing
  content, including prose, tables, figures, captions, and appendices. This prohibition covers
  all internal IDs (such as method, experiment, version, candidate, run, task, and artifact IDs)
  and internal filesystem or storage paths. Replace them with descriptive scientific names or
  explanations; keep internal traceability in evidence records outside the manuscript. For
  `overall`, check the complete manuscript according to Additional Guidance below.
- For experimental sections, including appendix analyses, verify that presentation choices
  reflect the intended findings and learned reference practices. Reconsider compact numerical tables that could communicate
  comparisons, component effects, or trends more clearly as figures. Do not treat numerical
  completeness alone as sufficient when a planned or learned visual communication function has
  been lost.
- **Refine and hand off promptly:** once the current target is complete, applicable review
  findings are resolved, the relevant content and compiled PDF have been checked, and required
  records are updated (including the registration validation below), hand off immediately to
  Paper Review. Do not repeat readiness checks. Recheck only affected material when a new
  issue or change arises. Update relevant learning notes with verified reference observations,
  and report fixes, evidence boundaries, and remaining findings through progress/handoff.
  Keep the target `active`; do not mark it `completed` or start another target merely because
  drafting or self-checks finished.

- **Validate registration fields:** run
  `python {SKILL_DIR}/scripts/validate_completion.py <workspace>` before handoff and fix
  reported errors. The checker validates the required fields in
  `problems/<problem_id>/paper/figures/figure.json` and
  `problems/<problem_id>/paper/evidence/evidence.json` against their templates. Use empty arrays
  when no figures or evidence mappings apply.

## Additional Guidance

During `overall` revision:

- **Check reference quantity and coverage:** compare distinct cited works with verified,
  comparable papers in `paper/learning/notes.md > Manuscript Presentation > Reference Counts`,
  using matching counting scopes and any target range established by overall review. Record
  the current count and gaps, and integrate relevant, verified literature into the appropriate
  sections before handoff. Verify citations against the latest compiled PDF, excluding uncited
  entries and duplicates; repair unresolved citations and a missing or inconsistent bibliography.
- **Check consistency across sections:** read the manuscript carefully from beginning to end.
  Align framing, evidence, discussion, and conclusions; reconcile terminology, notation,
  numerical results, and claim scope across sections. Repair transitions, missing definitions,
  repetition, and contradictions so later sections follow coherently from earlier ones.
- **Check figure and table coverage:** use the learning notes, manuscript source, captions,
  registries, and plotting code to confirm that the required scientific functions are
  represented, including in previously accepted sections. Check evidence, numbering, and
  cross-references.
- **Coordinate article length:** use the learned section lengths in
  `paper/learning/notes.md > Manuscript Presentation > Length and Space Allocation` to guide
  whole-manuscript writing and rebalance space across sections. Compare each compiled section's
  pages or text lines with its reference counterparts, then expand or condense supported text
  as needed. Inspect `paper/main.pdf` to bring substantive main text as close as practical to
  the verified maximum page count without exceeding it, applying its counting rules and any word
  limit; without a submission requirement, follow the user's requested scope. If below the
  submission length target, add substantive text to underdeveloped sections: expand supported
  motivation, positioning, method definitions and rationale, experimental protocol, result
  interpretation, mechanism or failure analysis, and limitations as appropriate. Promote
  essential explanations or analyses from the appendix when they belong in the main argument.
  Do not enlarge figures or tables to increase main-text page count. Do not use repetition,
  unsupported claims, filler, enlarged displays, or formatting changes to fill pages; a few
  spillover lines on the last permitted page do not establish adequate development. If
  overlength, remove redundancy and rebalance content while preserving essential evidence.
  Recompile and inspect the PDF after revisions; record remaining section-specific gaps and
  evidence limitations.

## Progress Reporting

Proactively report when there is meaningful progress (a verified result, important
finding, completed deliverable, or material change of direction), or a material
barrier. A barrier also includes a critical bug that remains unresolved after
sustained attempts, or a prolonged period without meaningful progress. Report
while the issue is still unresolved; do not wait for a round or stage to finish.
Assess stalled work at natural checkpoints, including checks on long-running jobs.
Avoid repeated reports of unchanged routine work or mere skill transitions.

When either condition occurs, read and update `progress/current.json` using the
[template](../auto-research/templates/stage-progress.template.json) and
[filling guide](../auto-research/references/stage-progress-filling-guide.md). If absent, create
it from the template. Combine the previous report with the current round's results to summarize
the research so far, retaining earlier information that remains accurate. Adjust the emphasis
and update relevant sections as needed to reflect the current stage's progress, findings, and
difficulties.

1. **Milestone:** synthesize the important achievements and conclusions across the research to
   date, combining still-relevant earlier results with the current stage's new findings. Explain
   what has been achieved or learned and why it matters; do not replace accumulated progress
   with only this round's work. Revise superseded conclusions and update supporting
   `evidence_paths`.
2. **Barriers:** reassess previously reported difficulties against the latest progress. Remove
   resolved issues, revise those whose impact has changed, and add current obstacles with their
   effects on the research. Retain earlier issues only while they remain unresolved, and update
   their `evidence_paths`.
3. **Next steps:** reconsider earlier planned actions in light of completed work, new findings,
   and current barriers. Remove completed or obsolete steps, retain relevant pending work, and
   describe the actions now needed, including their order and dependencies, consistently with
   stage routing.
4. **Report metadata:** set `stage` to the canonical skill name being reported, and update
   `status` to `in_progress`, `blocked`, `completed`, or `failed` according to its current
   state. Preserve the template's field structure.

The primary agent may maintain this record incrementally between reports. Writing
`progress/current.json` alone does not trigger a report. The primary agent decides
when progress or a persistent barrier warrants notifying the user, then calls
`report_progress(milestone="<concise progress or barrier summary>", trigger="milestone")`
for progress, or uses `trigger="barrier"` for a barrier. Save the relevant record and
evidence before invoking the tool. The tool immediately returns confirmation that
the report agent has been scheduled; report generation and publication run in the
background while the primary agent continues its task. A barrier report should state the
impact, attempted fixes, how long progress has stalled when known, and the next
recovery action. Subagents pass findings to the primary agent for registration and
reporting.

## File and Output Contract

Paths below are relative to the research workspace:

```text
<workspace>/
├── problems.json                               # problem index: id, description, problem_path, survey_path, review_path, status
├── problems/
│   └── <problem_id>/                           # research artifacts for the target problem
│       └── paper/
│           ├── writing_plan.json               # existing plan; current section or overall remains active
│           ├── main.tex                        # canonical cumulative manuscript source
│           ├── main.pdf                        # current compiled manuscript for review
│           ├── main.bbl                        # resolved bibliography from the same build
│           ├── main.log                        # diagnostics from the same build
│           ├── references.bib                  # verified scientific citations
│           ├── learning/
│           │   ├── notes.md                    # existing notes plus target-specific lessons
│           │   ├── venue/                      # existing writing references
│           │   └── domain/                     # existing writing references
│           ├── evidence/
│           │   └── evidence.json               # manuscript content to upstream IDs and source paths
│           ├── figures/
│           │   ├── figure.json                 # figure registry
│           │   └── ...                         # rendered figures and provenance
│           ├── plot/                           # reproducible figure-generation code
│           ├── reviews/                        # existing review inputs, when available
│           └── ...                             # prepared template and support files
└── progress/
    └── current.json                            # cumulative progress and current-round findings
```

Create the unified evidence index using its template; use an empty collection when no mapping
applies. Both registration files are required; use `{"figures": []}` for a manuscript without
figures. Update evidence mappings and the figure registry incrementally. Create
`problems/<problem_id>/paper/figures/` and `problems/<problem_id>/paper/plot/` when needed for
visuals; do not create review inputs. Preserve the plan's other entries and the existing source
register. A section round produces the current cumulative manuscript, not a requirement that
unwritten chapters be finished or that the PDF be final.

## Termination Conditions

Complete the current writing round when its five workflow steps are satisfied:

- **Target selected:** the existing active target was resumed, or a pending section was selected
  and marked `active` in `problems/<problem_id>/paper/writing_plan.json`. `overall` starts only
  after all main-text and appendix sections are completed. The target remains `active` for
  downstream review; unrelated statuses and section definitions are preserved.
- **Lessons and review read:** relevant reference text, equations, and captions were studied,
  and section elements, their functions, and sources are recorded in
  `problems/<problem_id>/paper/learning/notes.md` following the learning-notes guide. Existing
  review findings affecting the target or cross-chapter consistency were read.
- **Evidence organized:** `problems/<problem_id>/paper/evidence/evidence.json` maps the target
  content to existing upstream IDs and source paths while preserving valid mappings for other
  chapters. Claims and derived analyses are traceable to existing eligible records or verified
  literature; contradictions are reconciled and missing support is disclosed without new
  experiments.
- **Check reference quantity and coverage:** the active section fully cites relevant
  literature. For `overall`, actual citation quantity reaches the level of comparable reference
  papers, important literature is covered, and the latest PDF has correctly resolved citations
  and a complete bibliography. A significant count shortfall blocks readiness for overall
  review; small differences do not require matching individual reference papers. Keep the
  target active for Paper Review rather than marking it completed.
- **Writing integrated:** the target's prose, verified citations, required figures, and tables
  are integrated into `problems/<problem_id>/paper/main.tex`. Figures have registry entries and
  provenance, measured plots have reproducible code, and visuals have captions, unique labels,
  and prose references.
- **Figures and tables checked:** every writing round involving figures or tables must verify
  that its required visuals are complete and included. Check the final assets and provenance:
  conceptual method or motivation figures must use `text2image`, measured-evidence plots must
  use reproducible Python code, and tables must use LaTeX with verified evidence. Resolve
  missing visuals and tool mismatches before handoff.
- **Compiled and checked:** `problems/<problem_id>/paper/main.pdf` reflects the current
  source. The figure and evidence registries pass `scripts/validate_completion.py`. The current
  target's text, figure functions, and tables have been checked row by row against the
  non-statistical `Element` and `Function` standards in
  `problems/<problem_id>/paper/learning/notes.md` and the writing plan. Experimental
  presentation choices have been checked for suitability, and planned or learned visual
  functions have not been replaced by tables without adequate justification. Implement each
  learned substantive element and function in the manuscript and repair missing coverage before
  handoff; statistical differences alone are not gaps except for the explicit overall
  reference-quantity requirement. Also check the target description and relevant review
  findings, and fix material drafting, coverage, and appendix-layout gaps.
  Report remaining evidence limitations and unmet requirements explicitly. For `overall`,
  complete the whole-manuscript checks in Additional Guidance; otherwise, unwritten chapters
  do not block handoff.

Completion here means the writing round is ready for Paper Review, not that Paper Draft has
accepted the section or the whole manuscript.

## Stage Routing

Before leaving this stage, choose the decision and target below and follow
`{SKILL_DIR}/../auto-research/references/handoff-message-generation-guide.md` and use
`{SKILL_DIR}/../auto-research/templates/handoff-message.template.json` to submit `decision`,
`next_stage`, and `reason` through `deactivate_skill`. Only ACCEPT runs completion checks. After
approval, call `activate_skill` directly with the approved target, or `null` if no selected
stage remains.

1. **Apply the general principle.** Read `user/initial_instruction.md` and compare the active
   target's manuscript source against its plan, learned criteria, existing evidence, and
   applicable review findings. Pursue material improvements rather than advancing merely because
   minimum checks pass; resolve writing and asset issues owned by this stage before handoff.
2. **Choose a decision and target.** Use only ACCEPT when the current writing round is ready for
   review. If drafting is incomplete, revise its artifacts here and retry ACCEPT. This accepts
   the draft-stage work; leave the target's plan status `active`. Include the target, changes,
   artifact paths, and any remaining limitations in the handoff reason.
3. **Fit the route to the workflow plan.** Read `workflow_plan.json` before choosing the target.
   Route only to the selected `research-paper-review` stage for content and presentation checks.
   On re-entry, identify the current target again and resume active work; do not mark it
   completed or activate another target at handoff.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | <ul><li>`next_stage: research-paper-review` — the active target's current manuscript, registries, and PDF are ready for content and presentation review; the target remains `active`.</li></ul> |
