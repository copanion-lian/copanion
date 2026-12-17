---
name: research-paper-plan
description: >
  Prepare the publication template, investigate and download writing-reference
  papers, and plan an evidence-grounded manuscript for section-by-section writing.
auto_activate: false
parent_skill: auto-research
completion_criteria: false
completion_evidence:
  - problems/<problem_id>/paper/writing_plan.json
  - problems/<problem_id>/paper/learning/notes.md
---

# Paper Plan

## Goal

Prepare the publication requirements, LaTeX template, verified local reference papers, and an
actionable manuscript plan before Paper Draft begins writing. Use the available literature,
method, experimental evidence, and analysis to plan a coherent scientific argument and
section-by-section execution followed by iterative whole-manuscript revision, explicitly
planning both main text and appendix.

Maintain one manuscript plan at `problems/<problem_id>/paper/writing_plan.json`. This stage
prepares its template and writing-reference inputs; subsequent stages write and review the
chapters, then revise the manuscript as a whole.

## Inputs

Paths are relative to the research workspace. For empirical papers, read the target problem ID
from `problems.json` and locate relevant experiments, including completed ones. Existing
planning and review artifacts may be absent on the first round.

```text
<workspace>/
├── workflow_plan.json                          # Required for routing: selected stages
├── problems.json                               # problem index: id, description, problem_path, survey_path, review_path, status
├── user/
│   └── initial_instruction.md                  # Prerequisite; required: scope, venue, paper type, and delivery requirements
├── env/                                        # As needed: resources, download access, LaTeX tools, and constraints
└── problems/
    └── <problem_id>/                           # research artifacts for the target problem
        ├── idea/                                               # problem formulation, survey, readiness, and literature
        │   ├── problem.md                                      # Problem Specification and background evidence
        │   ├── solution_survey.md                              # Solution comparison and candidate solutions
        │   └── literature/
        │       └── paper.json                                  # As needed: registered literature and research framing
        ├── experiments/
        │   ├── experiments.json                # Locate relevant experiments, including completed ones
        │   ├── analysis_experiments.md         # Supporting-study conclusions and limitations
        │   ├── experiment_review.md            # M2 readiness assessment
        │   └── <experiment_id>/
        │       ├── design/                     # Contract and method/dataset/metric tables
        │       ├── our_method/<method_id>/     # Version index and versions/<version_id>/method.md, results.json
        │       ├── baselines/<method_id>/
        │       │   ├── <method_id>.json         # Version index; follow selected_version_id
        │       │   └── versions/<version_id>/
        │       │       ├── method.md           # Selected baseline specification and fidelity checks
        │       │       └── results.json        # Version evaluation history and provenance
        │       ├── variants/<method_id>.md      # Controlled-variant implementation documents
        │       ├── results.json                # Selected full results and actual run_info
        │       └── mltrainer/                  # Optional: managed iteration evidence
        ├── code/                               # As needed: verify method details or resolve source conflicts
        ├── runs/                               # As needed: verify cited raw execution evidence
        └── paper/
            ├── writing_plan.json               # Re-entry artifact; when present: existing manuscript plan
            ├── learning/
            │   ├── notes.md                    # Re-entry artifact; when present: reference register and learning criteria
            │   ├── venue/                      # Re-entry artifact; reuse valid venue-reference PDFs
            │   └── domain/                     # Re-entry artifact; reuse valid domain-reference PDFs
            ├── evidence/                       # When present: existing evidence registries and source links
            ├── reviews/                        # Required when present: unresolved findings affecting the plan
            ├── main.tex                        # When present: existing manuscript structure and text
            ├── references.bib                  # When present: existing scientific bibliography
            └── ...                             # When present: reusable template files and assets
```

Do not require empirical artifacts for survey or non-empirical papers, and do not use progress
reports or smoke tests as scientific evidence.

## Workflow

### 1. Prepare the publication template

- **Verify submission requirements:** when the user requests a submission, first consult the
  current official instructions for the target venue, year, track, paper type, and submission
  stage. Record source URLs and access dates in `paper/learning/notes.md`, together with the
  maximum length, page/word counting rules and exclusions, template and formatting constraints,
  required sections, anonymity, and appendix/supplement rules. Do not assume limits or transfer
  them from another venue or track. Mark unverified requirements as unresolved. Without a
  submission requirement, follow the user's requested format, language, length, and scope.
- **Obtain the template:** use the supplied template, or obtain the current official conference
  template. If repeated downloads fail, use a matching
  [bundled template](../research-paper-draft/templates/paper/). Record requirements, template
  source, version or access date, and any fallback reason in
  `problems/<problem_id>/paper/learning/notes.md`.

### 2. Download writing-reference papers

- **Select references:** select 5 distinct papers accepted at the target venue's latest
  available proceedings, matching the track/type, and 5 important domain papers relevant to the
  research problem, method, and findings. Verify venue selections against official sources;
  document a comparable venue if none is specified.
- **Download and verify:** save readable individual PDFs under
  `problems/<problem_id>/paper/learning/venue/` and
  `problems/<problem_id>/paper/learning/domain/`. Reuse valid copies, verify each PDF's identity
  and readability, and replace inaccessible papers. Each collection must contain 5 distinct
  works; proceedings/programs and duplicate versions do not count.
- **Record sources:** register the selected papers in
  `problems/<problem_id>/paper/learning/notes.md` using
  [the learning-notes template](templates/learning-notes.template.md) and
  [filling guide](reference/learning-notes-template-filling-guide.md).

### 3. Synthesize the research and plan the manuscript

- **Assess the research:** review the research question, motivation, scope, method, supported
  results, analysis, and source evidence, using applicable outcomes for non-empirical papers.
  Read relevant reviews in `problems/<problem_id>/paper/reviews/` when present. Identify
  contributions, limitations, and gaps; do not invent evidence or launch experiments.
- **Study references:** complete `## Overall` and `## Manuscript Presentation` in
  `problems/<problem_id>/paper/learning/notes.md` following
  [the filling guide](reference/learning-notes-template-filling-guide.md). Under `Overall`,
  record manuscript-level structure, argument, and section functions. Under
  `Manuscript Presentation`, complete `Length and Space Allocation` for venue papers, `Reference Counts`
  for every registered paper, and `Presentation Practices` for manuscript-wide communication.
  Record verified lengths, bibliography-entry counts, counting scopes, and source locations.
  The learning tables faithfully record the actual structure, elements, functions, and settings of the downloaded
  `learning/domain/` and `learning/venue/` papers, preserving differences between references.
  Keep our manuscript-level choices in `writing_plan.json`; do not rewrite reference
  observations as decisions about our paper. Follow the learned non-statistical standards when
  planning the manuscript. Plan the learned substantive elements and functions using our own
  method and verified evidence, including the corresponding visuals. Record local quantities
  when they explain how a section presents its argument; use them as reference context for
  writing. Venue page/word limits remain separate submission requirements and must be checked.
  Use verified reference counts to establish the citation scale expected during overall
  drafting and review. Leave section-specific reference learning to Paper Draft.
- **Plan the main-text length:** for a submission, use the verified requirements above to
  allocate section space and supported explanatory content in `writing_plan.json`. Aim to use
  the permitted length fully without exceeding it; this is our writing objective, not an
  official minimum. If a draft exists, compile it and inspect the PDF before planning expansion.
  Otherwise, label allocations as provisional and require compiled-PDF checks during drafting.
  Without a submission requirement, follow the user's requested format and scope; do not invent
  a venue or fixed length target.
- **Define sections:** combine the research problem, outcomes, and reference lessons to choose
  section names and manuscript order. Define each section's purpose, arguments,
  evidence/citations, visuals, length, and content/presentation checks. Use upstream IDs and
  source paths when registries are absent, disclose evidence boundaries, and identify verified
  sources for planned citations. Layout-only exemplars need not be cited. Section numbering
  describes the manuscript structure, not the writing sequence.
- **Plan visual communication:** Actively identify opportunities for figures that improve
  understanding, especially motivation or problem illustrations in Introduction, method
  overviews or architecture diagrams in Method, and statistical visualizations in Experiments.
  Plan applicable figures based on the research content and learned reference functions,
  recording their purposes in the relevant section descriptions. Do not omit useful visual
  functions merely because prose or tables contain the same information, some references lack
  figures, or space is limited. Any omission of a strongly applicable visual function requires
  a specific scientific justification.
- **Plan experimental presentation:** For each experimental analysis in the main text or
  appendix, identify the question, the pattern readers should see, and the presentation form.
  Default to plots for trends, distributions, sensitivity, mechanism evidence, and trade-offs;
  use tables for exact numerical lookup and configuration records. Do not assign all results to
  tables before deciding what they should explain. Record these choices in the relevant section
  descriptions of `writing_plan.json`, grounded in available evidence and reference lessons.
  Refine them during drafting; do not impose figure or table quotas.
- **Plan the appendix:** explicitly allocate supporting material to appendix sections, such as
  technical derivations, implementation and reproducibility details, or additional results
  already supported by available evidence. Define each appendix section's purpose, sources,
  visuals, and checks, and identify its links to the main text. Keep the main argument and
  essential evidence in the main text; do not invent missing supplementary results.
- **Create the plan:** create `problems/<problem_id>/paper/writing_plan.json` from
  [the template](templates/writing-plan.template.json) using
  [the filling guide](reference/writing-plan-template-filling-guide.md). List the chosen
  sections in manuscript order in separate `main_text` and `appendix` arrays, with
  `section_number`, `name`, `status`, and `description`; keep `overall` as the third, separate
  part. Initialize all statuses as `pending`; preserve existing writing/review statuses on
  re-entry or legacy-plan migration. If no appendix is appropriate under the venue or paper
  scope, retain `appendix: []` and explain the omission in `overall.description`. Plan
  completion of both main-text and appendix writing and checks before overall revision, which
  may change either part through repeated writing/review rounds until the complete manuscript
  meets requirements and passes checks.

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
│           ├── writing_plan.json               # main_text, appendix, overall; initial statuses pending
│           ├── learning/
│           │   ├── notes.md                    # requirements, template provenance, and reference notes
│           │   ├── venue/                      # 5 verified venue-paper PDFs
│           │   └── domain/                     # 5 verified domain-paper PDFs
│           └── ...                             # selected LaTeX template and required support files
└── progress/
    └── current.json                            # stage progress report
```

- **`problems/<problem_id>/paper/writing_plan.json`:** main-text sections, appendix sections,
  and overall revision goals, following the template and filling guide. Initial statuses are
  `pending`; existing downstream statuses are preserved on re-entry.
- **`problems/<problem_id>/paper/learning/notes.md`:** submission requirements, template
  provenance and fallback reasons, reference sources, selection reasons, and observations used
  to determine the plan.
- **`problems/<problem_id>/paper/learning/venue/` and
  `problems/<problem_id>/paper/learning/domain/`:** 5 verified writing-reference PDFs in each
  collection.
- **Template files under `problems/<problem_id>/paper/`:** the selected LaTeX template and
  required support files.
- **`progress/current.json`:** the stage progress report.

## Termination Conditions

Complete this skill when the three workflow outputs are ready:

- **Template ready:** submission requirements and template provenance are recorded in
  `problems/<problem_id>/paper/learning/notes.md`; the selected template and its support files
  are available, with any fallback reason documented.
- **References ready:** `problems/<problem_id>/paper/learning/venue/` and
  `problems/<problem_id>/paper/learning/domain/` each contain 5 distinct, verified, readable
  PDFs meeting the selection criteria. `problems/<problem_id>/paper/learning/notes.md` records
  their sources, roles, selection reasons, and observations used for planning.
- **Plan ready:** `problems/<problem_id>/paper/writing_plan.json` follows the template and
  filling guide. Section names, manuscript order, and descriptions reflect the research problem,
  supported outcomes, and reference lessons; new statuses are `pending` and existing downstream
  statuses are preserved. Both `main_text` and `appendix` are explicitly planned. The separate
  `overall` plans iterative full-paper revision after both parts are written and reviewed.
  Section descriptions identify supported arguments, evidence and sources, planned visuals,
  applicable checks, and main-text/appendix connections. For submissions, space allocations
  follow verified official limits and counting rules, with compiled-PDF checks planned for
  drafting and review.

## Stage Routing

Before leaving this stage, choose the decision and target below and follow
`{SKILL_DIR}/../auto-research/references/handoff-message-generation-guide.md` and use
`{SKILL_DIR}/../auto-research/templates/handoff-message.template.json` to submit `decision`,
`next_stage`, and `reason` through `deactivate_skill`. Only ACCEPT runs completion checks. After
approval, call `activate_skill` directly with the approved target, or `null` if no selected
stage remains.

1. **Apply the general principle.** Read `user/initial_instruction.md` and compare the actual
   template, reference collections, learning notes, and manuscript plan against the user's
   requirements. Resolve material preparation gaps rather than advancing merely because minimum
   checks pass.
2. **Choose a decision and target.** Use only ACCEPT when preparation is complete. If this
   stage's outputs are incomplete, revise them here before handing off. Include the prepared
   artifacts, planning decisions, and relevant limitations in the handoff reason.
3. **Fit the route to the workflow plan.** Read `workflow_plan.json` before choosing the target.
   Use the next uncompleted selected stage, normally `research-paper-draft`; if none remains,
   complete the selected workflow. Do not infer runtime stage names from numeric directory
   prefixes or route to stages absent from the plan.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | <ul><li>`next_stage: next uncompleted stage in workflow_plan.json` — the template, verified reference collections, learning notes, and JSON manuscript plan are ready for the selected writing stage. Proceed to Paper Draft in the normal workflow.</li></ul> |
