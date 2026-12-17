---
name: research-paper-review
description: >
  Review the active manuscript section, or the overall manuscript, for scientific
  content and figure/table functional coverage against the plan, learned standards, and
  existing evidence; record findings, update accepted targets, and route revision or final export.
auto_activate: false
parent_skill: auto-research
completion_criteria: false
completion_evidence:
  - problems/<problem_id>/paper/reviews/paper_review.json
---

# Paper Review

## Goal

Combine Manuscript Review and Presentation Review for the current active target in
`problems/<problem_id>/paper/writing_plan.json`. Assess the target's scientific argument,
evidence, writing, and figure/table functional coverage, including applicable content standards
in `problems/<problem_id>/paper/learning/notes.md`. Produce one review report with content and
presentation assessments and concrete improvement recommendations. Review existing figures for
presence, correct inclusion, page layout, and obvious rendering defects in the actual assets.
Font size and visual design are not routine review priorities; scientific interpretation of
figure content remains outside this review's scope. Missing useful figures may still be
requested under Step 1.

Review the active chapter in its surrounding context; when `overall` is active, review the
complete manuscript. Record findings without editing manuscript sources, evidence, or notes.
Mark an accepted chapter or `overall` as `completed` in the writing plan. Paper Draft implements
revisions; Paper Draft selects the next writing target; Paper Export packages the completed
manuscript.

Review the current manuscript and build artifacts under `problems/<problem_id>/paper/`:
`main.tex`, `references.bib`, `main.pdf`, `main.bbl`, and `main.log`. Use the PDF,
resolved bibliography, and diagnostics from the same successful build. Do not review
`deliverables/` copies or require that directory before acceptance; it is populated later
by Paper Export.

## Inputs

Read the inputs relevant to the active target. Assess the current manuscript using the existing
target review when present. Resolve upstream evidence through its registered paths; empirical
modules are not prerequisites for non-empirical papers.

```text
<workspace>/
├── workflow_plan.json                          # Required for routing: selected stages
├── problems.json                               # problem index: id, description, problem_path, survey_path, review_path, status
├── user/
│   └── initial_instruction.md                  # Required: task, scientific standard, and submission requirements
└── problems/                                   # As needed: resolve registered design, run, and analysis evidence
    └── <problem_id>/                           # research artifacts for the target problem
        ├── idea/                                               # problem formulation, survey, readiness, and literature
        │   ├── problem.md                                      # Problem Specification and background evidence
        │   └── literature/
        │       └── paper.json                                  # As applicable: registered scientific literature
        └── paper/
            ├── writing_plan.json               # Required first: identify the active chapter or overall
            ├── main.tex                        # Required: canonical source and target boundaries
            ├── main.pdf                        # Required: current compiled manuscript
            ├── main.bbl                        # As applicable: bibliography from the same build
            ├── main.log                        # Diagnostics from the same build
            ├── references.bib                  # As applicable: citation keys and metadata
            ├── learning/
            │   ├── notes.md                    # Required: applicable Completion Criteria and publication requirements
            │   ├── venue/                      # Required as relevant: study corresponding text and captions
            │   └── domain/                     # Required as relevant: study corresponding text and captions
            ├── evidence/
            │   └── evidence.json               # Required: manuscript content to upstream IDs and source paths
            ├── figures/
            │   ├── figure.json                 # Required: figure inventory, types, and code paths
            │   └── ...                         # As applicable: rendered assets and provenance
            ├── plot/                           # As applicable: reproducible evidence-figure code
            ├── reviews/
            │   ├── paper_review.json           # When present: locate the target review and preserve its ID/path
            │   └── paper/                      # When present: existing target report to update
            └── ...                             # Prepared template and support files
```

## Workflow

### 1. Identify the active target

- **Read the plan:** Identify the section with `status: active` in `main_text[]` or `appendix[]`
  (legacy `sections[]` represents main text), or active `overall`. Do not choose a pending
  chapter or activate the next target. Require a single active target; if none exists or entries
  conflict, report the inconsistency for Paper Draft. Overall revision is valid only after all
  main-text and appendix sections are completed.
- **Set review scope:** Read the target description and locate its source text, figures, tables,
  and applicable learning criteria. For a chapter, read surrounding content as needed for
  consistency; do not fail because other chapters are unwritten. For `overall`, cover every
  chapter and manuscript-wide requirements.
- **Establish required coverage:** Read `Overall`, `Manuscript Presentation`, and the active
  section table in `problems/<problem_id>/paper/learning/notes.md`. Use their cited references
  to verify material or uncertain observations. Check that applicable substantive elements and
  functions are fulfilled, preserving important learned visual and mathematical presentation
  functions by default. Do not accept replacement by prose, tables, or simpler descriptions
  merely for convenience, brevity, or implementation effort. Accept a change of modality only
  with an evidence-based justification that its function is equally well served or genuinely
  inapplicable. Record unjustified omissions or downgrades as blocking issues.
  Venue length limits are binding submission requirements. In
  `overall` mode, recheck all section tables, expression, coherence, and scientific support.
  Independently assess whether the manuscript makes effective use of visual communication,
  including motivation figures in Introduction, method overviews in Method, and statistical
  plots in Experiments. Evaluate useful visual functions even when omitted from the writing
  plan. Do not accept omission solely because prose or tables convey the underlying information,
  some references lack figures, or figure generation is difficult. Record missing, strongly
  applicable visual functions as blocking issues unless their omission has a specific
  scientific justification.
  Actively look for important trends, trade-offs, ablation effects, sensitivity patterns, or
  diagnostics buried in tables or prose. Assess visualization coverage by experimental
  question, not by the presence or count of existing figures. When a plot would materially
  improve understanding, recommend the specific result and relationship to visualize in the
  main text or appendix. An existing analysis figure, a generic claim of avoiding duplication,
  or pressure to finish is not sufficient justification for omitting an independently useful
  plot; do not demand redundant plots merely to increase the count.

### 2. Review manuscript content and propose improvements

- **Study the references and notes:** Read the applicable learning notes and relevant reference
  sections, then any existing target review. Recheck prior issues against the current
  manuscript. In `overall` mode, consider cross-chapter organization and argument structure.
- **Assess content and functions:** Evaluate contribution, prior-work positioning, methodology,
  evaluation, analysis, limitations, and coherence as applicable. Check each applicable learned
  function for both presence and adequate explanation, citing actual manuscript locations.
  Missing substantive explanations or unjustified presentation downgrades are blocking
  revisions. Recommend concrete improvements to depth, clarity, organization, and interpretation
  based on our evidence and reference lessons. Record optional enhancements separately; do not
  make continuous optimization a condition of acceptance.
- **Check heading-content integrity in LaTeX:** within the review target, check for empty
  `\paragraph`, `\subsection`, or other headings left by edits. Inspect included TeX content
  where relevant; a heading immediately followed by a subordinate heading is not itself an
  empty section. Flag genuinely orphaned headings and require restoring the intended content
  or removing or relocating the obsolete heading. Verify repairs in the LaTeX source.
- **Review the title:** assess whether it is concise, distinctive, and accurately conveys the
  paper's most compelling technical feature or finding. Consider length, structure, specificity,
  and appeal; identify stacked concepts, generic wording, or overstated conclusions, and suggest
  more focused candidates where needed. Ground improvements in the paper's content rather than
  adding modifiers or broadening claims for greater impact.
- **Check citation support:** identify missing support for background, methods, baselines,
  datasets/protocols, theories, and factual claims in the active target. Specify the locations
  and relevant literature to add; necessary support remains blocking. Chapter reviews address
  concrete gaps, not whole-paper citation quotas. Reuse passed checks unaffected by revisions.
- **Review mathematical formulations:** Check whether necessary problems, mechanisms,
  objectives, and procedures are formalized correctly and sufficiently. Verify notation,
  equation sequence, derivations when applicable, surrounding explanation, and consistency with
  the implemented method and evidence. Flag missing necessary formalization, but do not require
  decorative or unsupported equations.
- **Check names and evidence mappings:** Ensure methods, variants, experiments, datasets,
  metrics, and other research entities have consistent, meaningful reader-facing names
  throughout the manuscript text. Check prose, tables, captions, and appendices for internal
  identifiers or paths; do not inspect text inside figure assets. All internal IDs (such as
  method, experiment, version, candidate, run, task, and artifact IDs) and internal filesystem or storage
  paths are prohibited. Record any occurrence as a blocking issue and require replacement with
  descriptive scientific names or explanations. Keep internal traceability in evidence records
  outside the manuscript. Confirm
  `problems/<problem_id>/paper/evidence/evidence.json` maps named `paper_content` to actual
  `source_type`, `source_id`, and `source_path`. Flag missing names or incorrect mappings;
  legitimate scientific notation is allowed.
- **Verify support and propose repairs:** Check claims, values, citations, cross-references, and
  evidence boundaries against mapped upstream sources. Recommend writing repairs, deeper
  analysis of existing evidence, or calibrated claims. If the experiment plan cannot support
  essential claims or evaluation, identify affected experiments and needed planning changes for
  `research-experimental-review`; do not run experiments or edit the manuscript.
- **Write manuscript findings:** Use the
  [report template](templates/paper-review-report.template.md) and
  [report filling guide](references/paper-review-report-template-filling-guide.md) to fill
  `Manuscript Review` with issues, verified LaTeX locations, concrete improvements, and evidence
  boundaries. Follow the report guide for status and history.

### 3. Review figure inclusion, page layout, and tables

- **Read presentation learning:** Read `Figures: count and purpose` in applicable section notes,
  `Tables: count and purpose` for Experiments, and relevant `Overall` and
  `Manuscript Presentation` observations. For Introduction, Method, and Experiments, require the
  figure-learning row specified by the template. Identify the figures expected by the notes
  and any additional figure needs identified in Step 1.
- **Check figure presence and inclusion:** Confirm expected figures exist and actually appear
  in the compiled manuscript, using LaTeX inclusion commands, the figure registry, and asset
  paths. Record missing figures or unjustified substitutions with prose or tables as blocking
  issues. Generation failures alone do not justify omission.
  In `overall` review, recheck all expected figures and tables in the latest PDF; do not carry
  forward earlier "solved" conclusions without verifying their current inclusion.
- **Check figures and layout:** verify correct inclusion, total width within the current
  `\linewidth`, and no clipping, overflow, or overlap with surrounding text. Check placement in
  the compiled PDF and inspect the corresponding PNG or other actual image asset for obvious
  defects such as missing content or unintended occlusion. Address whitespace primarily through
  placement and adjacent content. Avoid requesting scaling or redraws based solely on PDF preview impressions;
  assess generated-figure selection separately below.
  Check for unnecessary enlargement, verbose in-figure labels, and low information density
  relative to occupied space. Recommend content-appropriate panel arrangements and widths,
  with detailed explanations moved to captions; absence of overflow alone is not sufficient.
  Do not request enlargement solely because a figure occupies a small page area or has ample
  surrounding whitespace. On re-review, confirm the original issue is resolved and no new
  layout problems have been introduced.
- **Check generated-figure selection:** inspect the selected asset and the comparison rationale
  in the figure registry's `description`. Confirm the LaTeX uses that selection. For a new or
  changed selection, visually compare the available candidates using
  [the selection criteria](../research-paper-draft/references/figure-generation-guide.md):
  **visual appeal, information richness, and overall composition**. Do not accept an overly
  sparse, bare-looking replacement when a factually correct, richer and more attractive
  candidate exists. Record a material regression or missing comparison as an actionable
  selection issue in the existing report; prefer selecting a suitable existing candidate over
  requiring another generation. Accept minor non-factual imperfections rather than demanding
  fixes that degrade the whole figure. Reuse an already verified comparison if the selection
  and candidates are unchanged.
- **Check tables and evidence:** Verify experimental table coverage, values, captions,
  references, scientific support, readability, and presentation of comparisons, trends,
  ablations, and trade-offs. Verify that each entire table fits within the current `\linewidth`,
  including cell content, column spacing, and rules, using source dimensions, compilation
  diagnostics, and the compiled PDF. For tables that exceed this width, recommend wrapping long
  headers and text cells, shortening redundant wording, or splitting the table by content first.
  If needed, recommend a layout that constrains total width and allocates column widths
  automatically. Check that table font sizes are consistent with the body text and that
  fitting tables have not been enlarged merely to fill the available width.
- **Check caption placement and style in LaTeX source:** establish figure and table caption
  rules separately from the submission template. Inspect `paper/main.tex` and included TeX
  files for every table and figure in the current target; at `overall`, cover both the main
  text and all appendices. For NeurIPS, table captions belong above the table body and figure
  captions below the figure. Check that `\caption` precedes the table body (`tabular`,
  `tabularx`, or its resize wrapper) and follows the figure content. Include starred
  environments and inspect any caption macros, `\captionof`, or long-table definitions in
  use to determine their placement and style. Appendix captions follow the same template
  rules as main-text captions. Perform and verify this check in LaTeX, not in the PDF.
  Record violations as blocking presentation issues in the existing review report, with the
  table/figure label, source path and line, template rule, and required correction. On
  re-review, verify the corrected LaTeX. Readability, absence of overflow, or successful
  compilation does not establish correct caption placement or justify a template violation.
- **Confirm the current PDF:** Verify `problems/<problem_id>/paper/main.pdf` corresponds
  to the reviewed sources and that any `main.bbl` or `main.log` used for checks belongs to
  the same build in `paper/`. If needed, compile unchanged canonical sources with prepared
  dependencies, using `paper/` as both the working directory and build output directory.
  Record build failure or inability to verify the PDF; the current PDF remains required for
  review. Do not substitute a PDF or bibliography from `deliverables/`.
- **Check whole-document page layout (`overall`):** browse thumbnails of every page in the
  current PDF, including the main text, references, appendices, and checklist, and inspect
  anomalous pages at a readable scale. Verify that these parts appear continuously and
  completely in their intended order, without interleaving content from different parts.
  Verify in `paper/main.pdf` that References directly follow the final main-text content,
  without a forced page break unless the official template requires it. References may begin
  on the same page when space permits or flow naturally to the next page. The appendix and
  checklist may each start on a new page; check their boundaries and preceding floats without
  requiring every appendix section to start a new page.
  **Verify that adjacent prose, figures, and tables flow naturally and continuously.** If
  `\FloatBarrier` or other float restrictions split them into sparse text pages and unnecessary
  float-only pages, or create large avoidable gaps, require removal or adjustment of those
  restrictions. Recommend changes to float positions, placement options, and adjacent-content
  layout while preserving section order; judge the rendered flow, not the command alone.
  Check page breaks and figure/table placement for disruptions to this continuity or
  unnecessary forced breaks. Check for avoidable large blank areas, short paragraphs stranded on
  separate pages, headings separated from their content, and excessive gaps between displays.
  Review appendix pages together to identify avoidable gaps caused by table/text placement,
  beyond checking clipping and overflow. Where useful, specify pages and suggest repositioning
  tables, regrouping adjacent content, or modestly adjusting table size. Do not request larger
  tables merely because whitespace exists or sacrifice text readability to fill pages.
  Record page numbers and required repairs in `Presentation Review`. Keep these issues blocking
  until the manuscript is repaired, recompiled, and the affected pages visually rechecked.
  Allow reasonable natural whitespace, necessary full-page figures or long
  tables, and venue-required page breaks. Unfinished chapters do not fail a chapter review;
  padding is not required.
- **Write presentation findings:** Use the
  [report template](templates/paper-review-report.template.md) and
  [report filling guide](references/paper-review-report-template-filling-guide.md) to fill
  `Presentation Review` in the same report. Record verified LaTeX locations, figure/table
  identifiers and asset paths, concrete improvements within the review scope, and issue history.

### 4. Perform additional overall checks

For `overall`, complete Steps 1–3 and additionally check citation coverage, quantity, and
submission length below. These checks supplement the regular review; skip this step for
chapter reviews. Record assessments even when no issues are found.

- **Check reference quantity and coverage:** actual citation counts must approach the level
  of verified, comparable reference papers in
  `paper/learning/notes.md > Manuscript Presentation > Reference Counts`.
  A significant count shortfall or missing important literature independently blocks acceptance.
  At the first overall review, fix the target range and consolidate the current count, major
  gaps, recommended works or literature directions, and affected paragraphs into actionable
  feedback sufficient for the drafting agent to meet the standard in one revision.
  Necessary claims already having citations does not justify lowering the quantity standard.
  Count distinct works correctly resolved and listed in `paper/main.pdf`; when using
  `paper/main.bbl` to count, verify it comes from that same build. Exclude uncited entries
  and irrelevant padding. Once quantity and coverage meet the standard, close the issue without
  repeatedly requesting small count increases. Keep the target stable unless its comparison
  basis is wrong or the manuscript scope materially changes.

- **Check submission length:** inspect the current compiled PDF, not source-length estimates.
  For submissions, read the official requirements and sources recorded in
  `paper/learning/notes.md`; verify that they match the venue, year, track, paper type, and
  submission stage. Resolve missing or uncertain rules from official sources. Record the PDF
  path, applicable limit and counting rules, counted page span, final-page usage, and boundaries
  of excluded sections. For word limits, also verify the word count under the official rules.
  For venue submissions, require the main text to reach the maximum permitted page and use
  at least half of that page's usable text area, without exceeding the limit. Inspect the final
  main-text page and References boundary in `paper/main.pdf`; apply the venue's counting rules
  for References, appendix, and checklist. Merely staying below the limit does not meet this
  target. If the main text ends earlier or occupies less than half of the last permitted page,
  assess opportunities to develop method explanations, experimental analysis, related work,
  and limitations, or add explanatory diagrams for complex mechanisms, workflows, or key
  comparisons. If no substantive addition is warranted, require and record an explicit reason
  rather than silently treating the shortfall as compliant.
  For identified content gaps, issue section-specific expansion requests: name each section, identify
  missing explanation or analysis, cite available supporting evidence, and state what to add.
  Assess motivation, related work, method, experimental setup, result interpretation,
  mechanism/failure analysis, and limitations as applicable. A generic request
  to "add pages" is insufficient; narrow scope or improvement over a shorter draft does not
  resolve substantive gaps. Check for underdevelopment even when a few lines reach the last
  permitted page. Without a submission requirement, assess length against the user's requested
  format and scope; do not impose a venue-derived target.
  Record required content repairs in `Manuscript Review` and PDF measurements in
  `Presentation Review`; keep unresolved substantive gaps blocking. Reject enlarged displays,
  added whitespace, repetitive text or figures, irrelevant content, and unsupported additions
  used to fill pages. If overlength, require focused condensation. Verify repairs
  and remeasure the recompiled PDF before closing the findings; if no current PDF can be
  inspected, leave the length check unresolved.

### 5. Register the review and hand off

- **Register or update this review:** Use
  [the registry template](templates/paper-review-registry.template.json) and
  [registry filling guide](references/paper-review-registry-template-filling-guide.md). Keep one
  record and chapter-named report per target. Reuse existing `review_id` and `review_path`;
  create them only for a new target. Keep unresolved blocking issues in `Current Issues` as
  `active`; move verified `solved` or `dismissed` issues to `Previous Solved Issues` with
  rationale and evidence. Record non-blocking improvements without leaving them as unresolved
  acceptance blockers, following the report guide. Preserve other targets' records and reports.
- **Update status and hand off:** Mark a chapter or `overall` as `completed` in
  `problems/<problem_id>/paper/writing_plan.json` and close its registered review when all
  applicable requirements and learned substantive communication functions are adequately
  fulfilled and no blocking issues remain. A justified alternative or genuine non-applicability
  must be documented; unjustified omission or downgrade remains blocking. Otherwise, keep the
  target and review `active`, and return to `research-paper-draft` for manuscript repairs or
  `research-experimental-review` for essential experiment-plan revisions. On completion, hand
  off to `research-paper-draft` for the next target or `research-paper-export` after `overall`.
  Preserve other plan entries and do not activate another target.
- **Validate before handoff:** After saving reports and status updates, run
  `python {SKILL_DIR}/scripts/validate_completion.py <workspace>` to check registry fields,
  review statuses, and registered Markdown file existence. Repair registration errors before
  handoff; this does not assess review quality.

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

Paths are relative to the research workspace:

```text
<workspace>/
├── problems.json                               # problem index: id, description, problem_path, survey_path, review_path, status
├── problems/
│   └── <problem_id>/                           # research artifacts for the target problem
│       └── paper/
│           ├── writing_plan.json               # current chapter or overall status updated after acceptance
│           └── reviews/
│               ├── paper_review.json           # combined review registry and target identity
│               └── paper/
│                   ├── introduction.md         # current chapter review, updated on re-entry
│                   └── overall.md              # current whole-manuscript review
└── progress/
    └── current.json                            # cumulative progress and review findings
```

Use the respective templates and filling guides for registry fields and report structure.

Update the existing target record/report on re-entry; preserve other targets.

Only update the reviewed chapter or overall status as specified in the workflow. Do not modify
manuscript sources, figures, tables, learning notes, or upstream scientific artifacts.
Compilation may refresh the current PDF from unchanged sources; source and asset repairs remain
with Paper Draft.

## Termination Conditions

Complete the review round when:

- **Target scoped:** The active chapter or `overall` target is identified and its source, PDF,
  and review scope are established.
- **Content checked:** Applicable learned elements and functions, scientific support,
  reader-facing names, evidence mappings, and mathematical formulations were assessed.
  Unjustified omissions or modality downgrades and other substantive failures are recorded as
  blocking issues. Missing necessary figures were assessed under Step 1; existing figures were
  checked for layout, obvious rendering defects, and generated-candidate selection within Step 3's scope. `overall` rechecks all
  section tables and manuscript coherence.
- **Presentation checked:** Expected figures are correctly included within the current
  `\linewidth`; PDF placement and actual image assets were checked for clipping, overflow,
  overlap, and obvious rendering defects. Missing necessary figures, including those
  identified in Step 1, remain blocking unless their omission is specifically justified.
  Experimental tables were checked for coverage, readability, and evidence support. For
  `overall`, the whole-document page-layout inspection is complete; unresolved layout defects
  remain blocking for acceptance until repaired and visually rechecked.
- **Findings recorded:** Both `Manuscript Review` and `Presentation Review` record `Issue`,
  `Status`, `Evidence Location`, and `Improvement`. Blocking issues have actionable fixes and
  verified locations; non-blocking improvements do not prevent completion. Solved or dismissed
  issues retain rationale and evidence. Infeasible repairs remain active with upstream routes
  documented.
- **Overall checks completed:** For `overall`, Step 4 assessments are recorded: citation
  quantity approaches the established target range, key literature and necessary claims are
  supported, comparisons and gap resolutions are documented, and submission length is verified from
  the current PDF. If the user requests
  submission, the main text reaches the maximum permitted page and occupies at least half
  of that page's usable text area without exceeding the limit, verified from the compiled PDF
  under the venue's counting rules; otherwise, the report explains why no substantive addition
  is warranted.
  Significant citation shortfalls or important coverage gaps independently remain blocking;
  small count differences with adequate coverage do not.
  Material underlength or underdevelopment findings include section-specific expansion
  requests; unresolved substantive shortfalls remain blocking. A page-count shortfall must
  be assessed and explained, not accepted solely because the manuscript is below the limit.
- **Outputs ready:** The report has a unique ID and matching section/path, validation passes,
  issue history and other targets are preserved, and `progress/current.json` is updated. An
  accepted target is `completed` with a `closed` review; a target requiring repairs and its
  review remain `active`.

Review completion means the findings and applicable target-status update are recorded. This
stage does not implement repairs or select the next writing target.

## Stage Routing

Before leaving this stage, choose the decision and target below and follow
`{SKILL_DIR}/../auto-research/references/handoff-message-generation-guide.md` and use
`{SKILL_DIR}/../auto-research/templates/handoff-message.template.json` to submit `decision`,
`next_stage`, and `reason` through `deactivate_skill`.

Only ACCEPT runs completion checks; REFINE validates the route without marking the stage
completed. After approval, call `activate_skill` directly with the approved target.

1. **Apply the general principle.** Read `user/initial_instruction.md` and compare the current
   target against the user's requirements, learned content and presentation criteria, and actual
   evidence. Pursue material improvements rather than advancing merely because minimum checks
   pass. Seek useful optimization opportunities and propose concrete suggestions.

2. **Choose a decision and target.** Match the review outcome to a condition in the table below.
   Resolve incomplete review work within this stage before handing off. Use REFINE to continue
   remaining chapters or overall revision, repair the current target in Paper Draft, or revise
   the experiment plan in `research-experimental-review`. Use ACCEPT only when overall work is
   complete and ready for final export. Include the reviewed target, findings, improvement
   suggestions, target status, and report path in the handoff reason.

3. **Fit the route to the workflow plan.** Read `workflow_plan.json` before choosing the target.
   Use a route only when its target stage is selected in the plan. Paper Draft selects the next
   writing target; Paper Export packages the manuscript only after `overall` is completed. This
   stage does not activate another chapter or execute experiments; experiment-plan changes are
   handed to the selected `research-experimental-review` stage.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | <ul><li>`next_stage: research-paper-export` — `overall` passes whole-manuscript checks and is marked `completed`; its review is `closed`, and the final manuscript is ready for export.</li></ul> |
| `REFINE` | <ul><li>`next_stage: research-paper-draft` — the current chapter passes content and functional-coverage checks and is marked `completed`, with its review `closed`, but chapter writing or overall revision remains; return to select the next target.</li><li>`next_stage: research-paper-draft` — feasible manuscript or functional-coverage improvements remain; the current target and review remain `active`, and the report specifies the necessary actions.</li><li>`next_stage: research-experimental-review` — the current experiment plan cannot meet the research requirements or support the necessary claims; the target and review remain `active`, and the report identifies evidence gaps and required planning changes.</li></ul> |
