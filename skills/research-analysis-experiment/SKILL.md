---
name: research-analysis-experiment
description: >
  Design and execute targeted supporting experiments to explain method effects,
  test mechanisms and limitations, and build evidence for research conclusions.
auto_activate: false
parent_skill: auto-research
on_complete: validate_completion.py
completion_criteria: completion_criteria.md
completion_evidence:
  - problems/*/experiments/*/experiment_contract.json
  - problems/*/experiments/analysis_experiments.md
  - problems/*/experiments/experiments.json
---

# Research Analysis Experiments

## Goal

Design and execute substantive supporting experiments for the selected proposed method to
explain its performance, test key mechanisms, assess robustness and limitations, and
substantiate the research claims. Use appropriate ablation, mechanism, sensitivity, robustness,
and failure analyses driven by the method and observed results, rather than a fixed experiment
count or checklist.

Within the user-specified **overall research time budget**, continue developing and testing
worthwhile supporting studies beyond the first few completed experiments. Assess the breadth and
depth of evidence across the main comparison and supporting studies, and prioritize unresolved
questions with high research value. Allocate time responsibly so that experimental review, paper
writing, and other necessary downstream work can still be completed. Preserve reproducible
evidence, report limitations, and return findings that require main-method changes to Method
Optimization.

## Inputs

```text
<workspace>/
├── workflow_plan.json
├── problems.json
├── user/initial_instruction.md
├── env/
└── problems/<problem_id>/
    ├── idea/                                                   # problem formulation, survey, readiness, and literature
    │   ├── problem.md
    │   ├── solution_survey.md
    │   └── literature/
    │       └── paper.json
    ├── experiments/
    │   ├── experiments.json
    │   ├── analysis_experiments.md                             # earlier synthesis, when present
    │   ├── experiment_review.md                                # M2 feedback, when present
    │   └── <experiment_id>/                                    # selected results, designs, runs, and analyses
    │       ├── experiment_contract.json                        # protocol and final results/evidence
    │       └── variants/<method_id>.md                         # controlled changes, when needed
    ├── code/eval_implementation.md
    ├── data/
    └── runs/

```

Review the current problem and selected method versions, not an arbitrary latest run. Reuse
valid supporting studies and unresolved review findings on re-entry.

## Workflow

The priority is to run informative supporting studies and interpret actual results.
Use known context directly; read additional files only to resolve a specific missing
fact. Do not repeatedly inventory artifacts, audit unchanged evidence, or inspect
validators before running. Save native evidence during execution, register results
after each study, and run stage validation only at closeout.

This stage fixes the selected main method and tests controlled conditions; it does
not require a method-version iteration loop or new method history indexes. Existing
main-method histories may be referenced. Main-method improvements return to Method
Optimization, rather than becoming an optimization loop here.

### A. Before a study: establish only the missing context

- Use the handoff, selected main result and relevant review feedback to identify a
  question or limitation. If these are known, proceed without rereading the history.
- Reuse valid studies and saved predictions/checkpoints under compatible settings.
  Investigate only changes affecting the current question; no routine re-audit of
  main-experiment training or evidence. Address assigned revise findings specifically.

### B. Experiment loop: design → execute → register → choose the next experiment

The unit of this loop is one complete supporting experiment, identified by its
experiment_id and contract. Design that experiment, implement and run its planned
comparisons, then register its results and interpret the findings before choosing
and designing the next experiment. Multiple methods, controlled conditions and
repetitions belong to the same experiment; they are not separate method-version
iterations. Do not design and register a large batch in detail before executing
the first study, or defer all result registration until the end of the stage.

1. **Design the next discriminating study.** Choose useful controls and measurements
   using the [design guide](references/analysis-experiment-design-guide.md).
   Register its identity/status in [experiments.json](templates/experiments.json),
   keeping this round's studies active through ACCEPT. Define the question, datasets,
   metrics, compared methods/conditions and iteration/full settings in the local
   [contract](templates/experiment_contract.json), following the
   [contract guide](references/contract-filling-guide.md). Initialize results to [].
   Full means the complete scope of this supporting study, not all main datasets.
   Set iteration to null when no separate development evaluation is useful.
2. **Implement and execute.** Reuse the evaluator and fixed main implementation.
   Describe controlled changes, base version/commit, exact commands and settings in
   [variants/<method_id>.md](templates/variant.template.md) when needed; otherwise
   reference existing implementation/configuration. Check only affected execution
   and artifact-saving paths. Resolve concrete correctness or execution issues and
   run the study. Preserve configurations, seeds, actual code commits, logs and raw
   outputs in native locations such as runs/<experiment_id>/<method_id>-<run_tag>/.
   Reuse existing compatible measurements without rerunning training or copying artifacts.
3. **Register the completed study once.** Write each method/condition's valid full
   result directly into experiment_contract.json: method_id, optional existing
   history/selected_version_id, actual git_commit, performance arrays and seven
   evidence categories. Use null for history and selected_version_id when no method
   version history exists; do not create an index to fill these fields. The commit
   fixes evaluated method, evaluator and configuration, including pinned dependencies.
   Keep failed, diagnostic and intermediate runs in native logs, not final results.
   Preserve all planned conditions, including unfavorable outcomes; distinct sweep
   conditions use distinct registered method IDs, not cherry-picked winning settings.
   Check only new/changed fields and paths; no separate results.json or evidence registry.
4. **Interpret and choose the next study.** Compare observations with the hypothesis,
   controls, variability and competing explanations. Update
   [analysis_experiments.md](templates/analysis-experiment.template.md), following the
   [analysis report guide](references/analysis-report-guide.md), with claims,
   findings, limitations and links to contract results; do not duplicate seven-category
   evidence tables. Prioritize useful follow-ups based on actual findings and remaining
   research budget, reserving time for review and writing. Return to Step 1 in this loop to design
   the next experiment after completing the current study's result registration
   and interpretation. Repeat while worthwhile studies remain; neither a fixed study count nor a favorable result
   establishes sufficient analysis.

### C. Closeout and handoff

- Review coverage and unresolved scientific questions using known results. Run the
  contract field/path checker once at closeout. Repair specific missing registrations
  by linking existing artifacts; rerun only when the scientific or execution issue
  requires it. Do not restart an audit of unchanged records after each correction.
- Request completion review with the synthesis and contracts. Scientific feedback
  requiring a justified new study returns to B; documentation fixes do not.
- Disclose remaining gaps and stopping reasons. After approved ACCEPT, update status
  using the [lifecycle guide](references/experiment-lifecycle-guide.md).
- Resolve study-local issues here. Route demonstrated main-evaluator defects to
  Evaluation Setup, and required main-method changes/comparisons to Method Optimization,
  with the specific evidence and affected comparisons.

## Progress Reporting

Proactively report when there is meaningful progress (a verified result, important
finding, completed deliverable, or material change of direction), or a material
barrier. A barrier also includes a critical bug that remains unresolved after
sustained attempts, or a prolonged period without meaningful progress. Report
while the issue is still unresolved; do not wait for a round or stage to finish.
Assess stalled work at natural checkpoints, including checks on long-running jobs.
Avoid repeated reports of unchanged routine work or mere skill transitions.

When either condition occurs, read and update `<workspace>/progress/current.json` using the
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

   When experimental results are available, make them visible in the milestone
   report so the user can understand the results obtained so far, method improvements,
   and their significance. As appropriate, present an overall results table comparing
   methods and baselines, or focus on a method's iterations using an iteration tree
   or performance-improvement curve to show the exploration path and result changes.
   Distinguish verified results from preliminary results, state comparison conditions
   and unfinished experiments, and avoid presenting a local improvement as an overall
   conclusion. Include the relevant findings in `milestone.description` and reference
   the supporting result tables or iteration records in `milestone.evidence_paths`
   so the report agent can build an evidence-based presentation.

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

## Evidence and Artifact Contract

### Artifact Registration

The [validator](scripts/validate_completion.py) scopes the current active supporting
studies using experiments.json, then checks only their contract fields and supplied
local paths. It does not inspect method histories, compare duplicate result files,
validate commits or judge scientific sufficiency. The completion reviewer assesses
study validity and the synthesis using [completion_criteria.md](completion_criteria.md).

| Artifact | Responsibility |
|---|---|
| `experiments/experiments.json` | Study identities and workflow status; no copied evidence. |
| `experiments/<eid>/experiment_contract.json` | Protocol/element registration and each condition's final full result, commit and seven evidence categories. |
| `experiments/<eid>/variants/<mid>.md` | Controlled changes and execution details when needed; no result/evidence registry. |
| `experiments/analysis_experiments.md` | Cross-study interpretation and claim coverage, referencing contracts. |
| `runs/<eid>/<mid>-<run_tag>/` | Native configurations, logs, checkpoints and outputs; existing native locations may be reused. |

### Output File Structure

```text
<workspace>/problems/<problem_id>/
├── experiments/
│   ├── experiments.json
│   ├── analysis_experiments.md
│   └── <experiment_id>/
│       ├── experiment_contract.json
│       └── variants/<method_id>.md              # when a controlled change needs documentation
├── code/
└── runs/<experiment_id>/<method_id>-<run_tag>/
```

## Termination Conditions

- At closeout, assess supporting experiments against their contracts and actual findings,
  reusing verified unchanged facts and inspecting raw outputs only for concrete questions.
  Required conditions, datasets, metrics, and repetitions are complete, with valid full results.
  Investigate execution failures, missing or invalid outputs, scoring errors, and
  inconsistencies between registered and raw results; resolve errors affecting the conclusions
  before handoff.
- Studies use traceable fixed versions, suitable controls, comparable budgets, and uncertainty
  appropriate to the evidence. Incomplete or failed experiments remain explicitly identified; do
  not mark them completed or use them as valid evidence. Explain justified exclusions and their
  effects on the conclusions.
- Assess the breadth, depth, and complementarity of supporting studies against the research
  claims and intended deliverable, considering the main comparison separately from supporting
  analyses. For a conference or journal paper, use relevant papers and venue scope and length as
  context for a substantive experimental section. A few completed studies do not by themselves
  establish sufficiency; examine untested mechanisms, missing controls, sensitivity, robustness,
  and failure evidence, and pursue worthwhile follow-ups.
- Judge further exploration against the user-specified overall research time budget, reserving
  time for experimental review, paper writing, and other required work. Do not approve
  completion merely because the initial studies are complete or remaining questions are not
  mandatory by type. If further valuable studies are infeasible without compromising downstream
  stages, document the remaining evidence gaps and the basis for stopping.
- `experiments/analysis_experiments.md` maps claims to registered results and raw evidence,
  summarizes each study's completion and unresolved errors, and states the assessment of
  experimental sufficiency. Distinguish demonstrated findings, tentative explanations,
  contradicted claims, and limitations; identify required follow-up work and preserve main and
  historical results.
- The completion-check agent verifies actual workspace evidence against
  [completion_criteria.md](completion_criteria.md), including individual study quality, overall
  sufficiency, and further necessary analyses. Resolve failed checks and carry out material
  follow-up studies before handoff. Do not claim a mechanism from performance alone. Resolve
  supporting-study gaps and local evaluation issues here; route defects in the main experiment's
  evaluation setup to Evaluation Setup, and necessary main-method revisions or additional main
  comparisons to Method Optimization. This sufficiency assessment does not
  replace the final Experimental Review's decision on readiness for paper writing.

## Stage Routing

Follow the shared
[handoff guide](../auto-research/references/handoff-message-generation-guide.md) and use the
[handoff template](../auto-research/templates/handoff-message.template.json) to submit
`decision`, `next_stage`, and `reason` through `deactivate_skill`. Use only ACCEPT or REFINE as
permitted below. ACCEPT runs completion checks; REFINE validates the return route without
marking the stage completed. After approval, call `activate_skill` with the approved target, or
`null` to finish.

1. **Resolve analysis issues here.** Complete supporting-study design, implementation,
   execution, registration, and interpretation within this stage. Resolve study-local evaluation errors,
   address completion feedback, and conduct necessary additional analyses before retrying
   ACCEPT.

2. **Choose the route from findings.** ACCEPT requires the termination conditions and completion
   criteria to be satisfied, including sufficient supporting exploration within the overall
   research budget and time for downstream work. REFINE returns to Evaluation Setup when actual
   findings reveal defects in the main experiment's data splits, scoring, evaluation protocol,
   or baseline comparison settings that affect conclusions. Do not routinely re-audit unchanged
   main settings. REFINE returns to Method Optimization when findings require main-method
   changes or additional main comparisons. Include the problem, experiment, method/version IDs,
   specific defect and evidence, affected results, and required reevaluations in the handoff.

3. **Respect the workflow plan.** Use selected canonical stages from
   `<workspace>/workflow_plan.json`. ACCEPT advances to the next uncompleted selected stage,
   normally `research-experimental-review`, or finishes if none remains. If the required REFINE
   target is absent, report the unresolved routing need to the parent workflow rather than
   treating the issue as resolved.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | `next_stage: next uncompleted selected stage` — supporting evidence is sufficiently developed within the overall research budget, and remaining limitations are disclosed; normally `research-experimental-review`. |
| `REFINE` | `next_stage: research-evaluation-setup` — actual findings reveal a defect in the main experiment’s evaluation setup or implementation that affects conclusions. Cite the defect, evidence, affected results, and required reevaluations. |
| `REFINE` | `next_stage: research-method-optimization` — measured findings require changes to the main method or additional main comparisons. Identify the supporting studies that must be reassessed after revision. |

## Additional Guidance

- Choose analyses from the research claims and task requirements, not a fixed checklist of
  ablation, sensitivity, and robustness experiments.
- Prioritize complementary, hypothesis-driven studies that add distinct evidence; do not count
  the main comparison as a substitute for supporting analysis or multiply near-duplicate studies
  solely to increase the experiment count.
- Plot and report measured values with reproducible analysis code. Preserve failures and
  counterevidence; do not invent explanatory measurements.
