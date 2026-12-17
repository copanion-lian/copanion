---
name: research-experimental-review
description: >
  Review experimental setup, method optimization, and supporting analyses for
  evidence quality and readiness to enter paper writing; route necessary repairs.
auto_activate: false
parent_skill: auto-research
completion_criteria: false
completion_evidence:
  - problems/*/experiments/experiment_review.md
  - problems/*/experiments/experiments.json
---

# Research Experimental Review

## Goal

Determine whether the current problem's experimental artifacts support entering
M3. Review setup reliability, baseline fidelity, method exploration and main
results, supporting analyses, and the overall claim/evidence chain. Record a
reasoned `pass` or `revise` decision and concrete repairs owned by the relevant
M2 skill. This stage reviews evidence; it does not execute additional experiments.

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
    │   ├── idea_review.md                                      # M1 review; preserve unchanged
    │   └── literature/
    │       └── paper.json
    ├── experiments/
    │   ├── experiments.json
    │   ├── analysis_experiments.md
    │   ├── experiment_review.md                                # earlier M2 review, when present
    │   └── <experiment_id>/                                    # designs, versions, selected results, runs, analyses
    │       ├── design/
    │       │   ├── experiment_contract.json
    │       │   ├── methods.json
    │       │   ├── datasets.json
    │       │   └── metrics.json
    │       ├── our_method/<method_id>/
    │       │   ├── <method_id>.json
    │       │   └── versions/<version_id>/
    │       │       ├── method.md
    │       │       └── results.json
    │       ├── baselines/<method_id>/
    │       │   ├── <method_id>.json
    │       │   └── versions/<version_id>/
    │       │       ├── method.md
    │       │       └── results.json
    │       ├── variants/<method_id>.md
    │       └── results.json                                    # selected full results
    ├── code/eval_implementation.md
    └── runs/                                                   # underlying results and diagnostics
```

Review the problem currently being researched. Read the actual reports and
their referenced designs, code, runs, and raw evidence; report existence or
summaries alone do not establish quality. On re-entry, reassess prior findings
against the revised artifacts and any results invalidated by upstream changes.

## Workflow

1. **Check Evaluation Setup.** Assess dataset/split validity, leakage prevention,
   metric correctness, reproducible commands, tested evaluator provenance, fair
   protocols and budgets, baseline implementation fidelity, and reproduction
   agreement. Read each relevant experiment's `design/methods.json` and
   `results.json`, registered implementation documents and code directories,
   actual evaluation commits, selected runs/results, and raw outputs. Investigate
   unexplained reference discrepancies and missing required competitors.
   Record setup repairs with the evidence needed to
   resolve each issue.

2. **Check Method Optimization.** Assess the proposed mechanisms, implementation
   fidelity, version history and reference-code provenance, iteration/full distinction, credible main
   comparisons, exploration of justified improvements, and reported costs and
   uncertainty. Check original success criteria rather than selecting only
   favorable outcomes. Verify numeric claims against runs and raw evidence.
   Record method design, implementation, evaluation, or comparison improvements.

3. **Check Analysis Experiments.** Assess whether the important conclusions
   have discriminating supporting experiments and suitable controls. Check
   mechanism claims, sensitivities, robustness or applicability boundaries as
   required by the actual research objectives. Verify fixed-version consistency,
   uncertainty, negative findings, and justified omissions. Record missing or
   insufficient analyses and their resolution criteria.

4. **Check overall readiness and write the review.** Integrate the three checks
   against user requirements, the Research Problem, and the proposed paper
   claims. Check cross-experiment comparability, evidence completeness,
   reproducibility, limitations, and unresolved earlier findings. Write or
   update `experiments/experiment_review.md` using the [review template](templates/review.template.md)
   and [filling guide](references/template-filling-guide.md). Record `pass`
   only when material issues are resolved; otherwise record `revise`, prioritize
   concrete repairs, and choose the earliest owning M2 stage. Do not downgrade
   the objectives or rewrite the problem to justify advancement.

5. **Reconcile experiment statuses.**

   - Use `discarded` for a justified abandoned study; record the reason and
     evidence impact in the review and preserve its history. Unfavorable results
     alone do not justify abandonment.

   - Check each registered experiment against its contract and actual evidence,
     and update its entry in `experiments/experiments.json` by experiment ID,
     following the [experiment status rules](../research-evaluation-setup/references/experiment-lifecycle-guide.md#experiment-status-ownership).
   - Set valid complete experiments to `completed`. Mark experiments requiring
     repair `revise`, naming the owning preceding M2 stage and resolution criteria
     in the report. Preserve unrelated pending studies, valid unaffected studies,
     and historical results. The owning stage sets `active` when it starts repairs;
     this review stage alone may assign `revise`.
   - Record corrected statuses, affected experiment IDs, missing work, and
     invalidations in `experiment_review.md`. Experiment status tracks contract
     completion; the overall `pass` or `revise` decision stays in the review.
     Do not mark every experiment completed merely because the review passes,
     or reopen every experiment merely because it requires revision.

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
it from the template. Combine the previous report with the current round's
results to summarize the research so far, retaining earlier information that
remains accurate. Adjust the emphasis and update relevant sections as needed
to reflect the current stage's progress, findings, and difficulties.

1. **Milestone:** synthesize the important achievements and conclusions across
   the research to date, combining still-relevant earlier results with the
   current stage's new findings. Explain what has been achieved or learned and
   why it matters; do not replace accumulated progress with only this round's
   work. Revise superseded conclusions and update supporting `evidence_paths`.
2. **Barriers:** reassess previously reported difficulties against the latest
   progress. Remove resolved issues, revise those whose impact has changed,
   and add current obstacles with their effects on the research. Retain earlier
   issues only while they remain unresolved, and update their `evidence_paths`.
3. **Next steps:** reconsider earlier planned actions in light of completed
   work, new findings, and current barriers. Remove completed or obsolete steps,
   retain relevant pending work, and describe the actions now needed, including
   their order and dependencies, consistently with stage routing.
4. **Report metadata:** set `stage` to the
   canonical skill name being reported, and update `status` to `in_progress`,
   `blocked`, `completed`, or `failed` according to its current state. Preserve
   the template's field structure.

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

| Artifact | Format and responsibility |
|---|---|
| `problems/<problem_id>/experiments/experiment_review.md` | Use [review.template.md](templates/review.template.md) and the [filling guide](references/template-filling-guide.md). Check the three stage reports and underlying evidence separately, then give the overall decision and prioritized improvements. |
| `problems/<problem_id>/experiments/experiments.json` | Update existing experiment statuses using the [experiment registration guide](../research-evaluation-setup/references/experiment-lifecycle-guide.md); preserve IDs, designs, and unrelated entries. |

Keep the M2 decision in this report. Do not overwrite the M1 `idea/idea_review.md`,
`problems.json.review_path`, or M1 problem lifecycle `status`, and do not introduce a
second experiment registry. Cite stable experiment, method/version, and run
IDs, both implementation commits, workspace-relative evidence paths, and Paper
IDs for literature claims. Preserve unresolved earlier findings when updating.

### Output File Structure

```text
<workspace>/problems/<problem_id>/
└── experiments/
    ├── experiments.json                                        # reviewed experiment statuses
    └── experiment_review.md                                    # M2 assessment, pass/revise, and repairs
```

## Termination Conditions

- **Setup check completed:** inspect contracts, data and splits, metrics,
  evaluator verification, baseline fidelity, and raw evidence; record reliability
  and comparability issues.
- **Method check completed:** inspect method specifications, tested versions,
  iteration history, and selected full results. Assess goal attainment, exploration
  sufficiency, remaining opportunities, and the stopping rationale recorded in the
  progress report and handoff, including any supporting assessment documents.
- **Analysis check completed:** inspect each supporting study's completion,
  controls, results, and interpretation. Assess experimental breadth and depth
  against user requirements, and identify further necessary analyses.
- **Overall check completed:** assess the claim/evidence chain, cross-experiment
  consistency, reproducibility, limitations, and readiness for the intended
  paper. Reassess unresolved findings from earlier reviews.
- **Feedback recorded:** document the checks and a reasoned `pass` or `revise`
  decision in `experiment_review.md`. For material problems, identify the owning
  stage, affected experiments, concrete repairs, and resolution criteria.
- **Statuses reconciled:** check registered experiments against actual evidence,
  mark studies requiring repair `revise`, and record status corrections in the
  review. Select a handoff route consistent with the findings and workflow plan.

Completion means the review and its feedback are finished; identified research
defects may remain for the preceding stages to repair through REFINE. Only a
supported `pass` permits advancement to paper writing.

## Stage Routing

Follow the shared [handoff guide](../auto-research/references/handoff-message-generation-guide.md).
Fix report inconsistencies within this stage. For multiple issues, return to
the earliest owning stage and list dependent reevaluations. State the problem
ID, review path, decision, and prioritized repairs in the handoff reason;
activate only the approved selected target.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | `next_stage: next uncompleted selected stage` — review decision is `pass`; normally enter M3 at `research-paper-plan`, or finish when no writing stage is selected. |
| `REFINE` | <ul><li>`next_stage: research-evaluation-setup` — unreliable baselines, data, metrics, protocol, evaluator, or shared infrastructure.</li><li>`next_stage: research-method-optimization` — incomplete or inadequate main evidence, method design/implementation issues, or justified method improvements.</li><li>`next_stage: research-analysis-experiment` — missing supporting studies, inadequate controls, weak explanations, or insufficient evidence for material claims.</li></ul> |

## Additional Guidance

- Judge evidence quality and task completion rather than paper count, run count,
  or the presence of every possible analysis type. Represent negative results honestly.
- Identify research-question defects explicitly and ask the parent workflow to
  coordinate any M1 revision; do not silently change the question in an M2 repair.
