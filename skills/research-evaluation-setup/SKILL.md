---
name: research-evaluation-setup
description: >
  Establish reusable experimental infrastructure, define comparable evaluation
  protocols, and reproduce the baselines needed for method exploration.
auto_activate: false
parent_skill: auto-research
on_complete: validate_completion.py
completion_criteria: completion_criteria.md
completion_evidence:
  - problems/*/experiments/experiments.json
  - problems/*/experiments/*/experiment_contract.json
  - problems/*/experiments/*/methods/*/method_versions.json
  - problems/*/experiments/*/methods/*/versions/*.md
  - problems/*/code/eval_implementation.md
  - problems/*/runs/*/
---

# Research Evaluation Setup

## Goal

Build a reliable experimental foundation for the current Research Problem:
datasets, baseline implementations, metrics, reproducible evaluation protocols,
and a tested framework. Establish credible baseline results before proposed
method optimization. This stage owns the comparison environment, datasets,
scoring, protocol, and shared infrastructure. On re-entry, repair setup issues
for experiments identified by the handoff. Analysis Experiments owns the design
and execution of later supporting studies.

When Analysis Experiments returns a main-evaluation defect, use its evidence to scope the
repair and reuse unaffected setup and verification results. Identify which historical results
remain valid and which require rerunning, then hand off the required reevaluations through
the existing workflow. Analyses relying on invalidated results are not complete merely because
the setup has been repaired; identify affected studies for reassessment.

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
    │   ├── idea_review.md                                      # M1 readiness assessment
    │   └── literature/
    │       └── paper.json
    ├── experiments/                                            # evaluation setup, baselines, analyses, and M2 review
    ├── code/
    ├── data/
    └── runs/
```

Work on the problem identified by the handoff and task context. Reuse existing
artifacts and review findings; do not select a problem by array position.

## Workflow

Set the experiments identified by the handoff or current task to `active` before
work and validation. Keep this round's targets active through ACCEPT checks;
several experiments may form one check batch even when executed sequentially.
After approved ACCEPT, update statuses using the
[shared lifecycle rules](references/experiment-lifecycle-guide.md#experiment-status-ownership).

1. **Understand the research problem, existing work, and research history.**

   - Read the authoritative user instruction, environment constraints, current
     `idea/problem.md`, `idea/solution_survey.md`, and readiness `idea/idea_review.md`.
   - Identify the research objective, success criteria, candidate solutions,
     relevant baselines, and unresolved questions.
   - Consult `idea/literature/paper.json` and read source papers or official code
     when the survey lacks implementation or evaluation detail.
   - Review existing experiment designs, results, method iterations, and review
     findings when available to identify reusable work and required changes.
     On re-entry, identify affected experiment IDs from the handoff and reuse
     valid designs and implementations rather than restarting main-experiment setup.
   - Read `experiments/experiment_review.md` for experiments marked `revise`.
     Address the setup repairs assigned to this stage, setting the experiment
     being repaired to `active`; preserve other review-marked experiments until
     their owning stages begin work.

2. **Design and register the main experiment.**

   - Design the main comparison table: decide which methods to compare, on which
     datasets, and how to evaluate each dataset. Define the `full` configuration
     and an optional `iteration` configuration, following the
     [main experiment design guide](references/contract-filling-guide.md)
     and relevant papers in the same field.
   - **Confirm full configuration and expected cost first.** Specify
     `protocol.configuration.full` through `data`, `execution`, and `evaluation`:
     training/validation/test data, training and inference settings, selection,
     scoring and repetitions. Estimate end-to-end wall time on the available hardware,
     including all required datasets and repeats, using existing runs or a short
     representative timing probe when needed. State the estimate, basis and uncertainty
     in `code/eval_implementation.md`; do not run full merely to measure its cost.
   - **Choose whether a separate iteration mode is useful.** If full is short enough
     to support repeated method development within the research budget, use full for
     iteration: set `protocol.configuration.iteration` to null, without duplicating
     settings or running the same experiment twice. If full is expensive, define a
     cheaper iteration configuration that can meaningfully screen which ideas deserve
     full evaluation. Judge cost relative to the available budget and useful iteration
     cadence, rather than a universal time threshold.
   - **Design and justify representative reductions.** Consider fewer training samples,
     fewer training epochs/steps, or other justified budget reductions. Carefully
     assess each change against learning dynamics, convergence and the mechanism being
     tested; do not mechanically shrink every dimension or compare methods before they
     have had a meaningful opportunity to learn. Preserve registered dataset/metric
     coverage and representative classes, distributions and hard cases. Keep validation
     and test roles separate, avoid test-based tuning, and retain enough evaluation
     samples/repeats to distinguish useful effects from noise. Use comparable reduced
     budgets across methods, except for justified method-specific requirements.
   - **Confirm screening usefulness, not just executability.** In the iteration
     configuration, specify exact `data`, `execution`, and `evaluation` differences
     from full. In `code/eval_implementation.md`, explain the expected speedup, why
     these reductions should preserve useful relative-performance signals, and limits
     such as slow-converging methods or effects visible only at scale. Use available
     baseline learning curves and iteration/full results to assess this; if uncertainty
     could invalidate screening, use a small targeted pilot. Do not require a separate
     calibration campaign or repeat unchanged checks for every version. If evidence
     shows misleading rankings or undertraining, revise the reduction or use full.
     Hand off the chosen settings and the evidence/uncertainty behind them. Iteration
     guides promotion to full; final selected results always require valid full runs.
   - Design for sufficient evidence to support the intended paper claims, not
     merely the smallest runnable table. Use the survey and readiness findings
     to include relevant strong competitors and representative baseline families,
     with meaningful dataset and metric coverage. Do not preemptively shrink
     these comparisons for convenience or assume that one baseline per family
     is sufficient. Explain exclusions by scientific relevance or concrete
     feasibility evidence; not every surveyed paper is a required baseline.
     A small smoke or iteration table does not replace the full comparison
     contract. Do not defer necessary baselines to unspecified later work while
     treating the main experiment design as sufficient.
   - Register the experiment identity and lifecycle in `experiments/experiments.json`
     using the [lifecycle guide](references/experiment-lifecycle-guide.md).
     Fill `experiments/<experiment_id>/experiment_contract.json` using the
     [contract guide](references/contract-filling-guide.md): define elements in
     `protocol.registration`, reference their IDs in the comparison protocol,
     and initialize `results` to []. No separate design tables are needed.

3. **Implement the registered evaluation framework.**

   - **Build the framework.** Under the problem's `code/`, implement data
     preparation and splits, model loading and inference, metric computation,
     result aggregation, and evidence output. Provide a `full` evaluation entry
     point and support `iteration` when configured, defaulting to `full` otherwise,
     following the
     [evaluation implementation guide](references/implementation-evaluation-guide.md).
   - **Ensure the framework is usable.** The configured modes must support the registered
     datasets, metrics, and configurations. Use available runs to establish
     usability and fix concrete failures. Reuse valid evidence; separate test
     adapters, duplicate verification runs, and per-version iteration proofs
     are not required when existing results already establish usability.
   - **Document the framework.** Record runnable commands and remaining constraints
     in `code/eval_implementation.md`. Commit usable code and configurations;
     each evaluated method result records the actual combined code snapshot in
     `result.git_commit`. Before expensive runs, verify the affected model-saving,
     loading, prediction-saving and scoring path with a small smoke check; reuse
     existing checks when unchanged. After repairs, rerun only affected work.

4. **Implement, evaluate, and iterate baseline reproductions.**

   Reproduce registered baselines **one by one**, faithfully preserving the original
   method and aiming to match the paper's reported performance under comparable
   conditions. Baseline version iteration repairs reproduction differences; it is
   not a search for a different algorithm that happens to score better.

   If performance falls below expectation, compare the current implementation with
   the paper, supplementary material and official code/configuration: architecture,
   objectives, preprocessing/splits, training recipe, checkpoint selection and metrics.
   Identify concrete differences, fix them in a new version, and evaluate again.
   Do not abandon a baseline because of initial dependency, engineering or implementation
   failures; investigate and repair them, using faithful alternatives where needed.

   When these checks establish that the algorithm matches the original method and
   remaining protocol differences are understood, register the actual valid full
   reproduction result even if it remains below the reported score. Document the
   source score, comparison conditions, fidelity checks, fixes and remaining gap in
   the version document. Do not invent parity, weaken the baseline, or keep rerunning
   merely to chase an exact published number. Genuine unresolved blockers follow
   Step 5's evidence-based reduction process; unsuccessful initial attempts alone
   do not justify dropping a required baseline.
   For each baseline:

   - **Choose a starting point.** Read the paper and supplementary material,
     inspect the official repository, and reuse suitable code or implement from
     the paper. For subsequent iterations, review prior versions and results,
     choose a parent version, and identify the issues to address.
   - **Register and implement a version.** Follow the
     [method versions guide](references/method-versions-guide.md) to append a version
     to `methods/<method_id>/method_versions.json`, recording its actual parent,
     description and `versions/<version_id>.md` path; use `result: null`
     before a valid evaluation. Implement from the reference code or parent's tested
     snapshot, integrate with the evaluator, smoke-test and commit verified code.
     Put the mechanism, commands and configuration details in `<version_id>.md`.
   - **Evaluate and iterate.** Use registered `iteration` settings for development,
     or `full` when iteration reuses full. Record one `result` per version with its
     actual `evaluation_type`, `git_commit`, per-repetition `performance` arrays,
     seven evidence categories and conclusion. Keep attempts and raw outputs in
     run directories; do not create a separate version results file or copy metrics
     into an index summary. Update the record coherently when advancing to full,
     preserving earlier raw evidence. Check fidelity, correctness and training
     sufficiency; compare with the paper under comparable conditions and iterate
     within the available time. Document remaining gaps and attempts in
     `<version_id>.md`, then proceed to the next baseline. Method changes create
     versions; registered evaluation modes and repetitions alone do not.
   - **Preserve artifacts during execution.** Save model parameters and inference
     outputs as part of the run. Register the seven evidence categories in its
     result using existing paths or explicit not-applicable/missing explanations.
     Do not rerun an experiment merely because its existing artifacts need linking.
   - **Select the final version.** Select a faithful version with valid full
     evaluations and set the method index's `selected_version_id`. An explained
     performance gap after sufficient attempts does not prevent selection of
     faithful, complete results. Keep unavailable results null and explain the
     remaining work; do not promote failed or partial measurements. Populate the
     contract's final comparison once at stage closeout in Step 5.

5. **Check contract coverage and resolve remaining gaps.**

   - **Verify coverage.** Check the framework, baseline versions, and full results
     against `experiment_contract.json`: datasets, assigned metrics,
     registered evaluation configurations, and required baseline evaluations. On re-entry,
     include assigned setup repairs. Proposed-method results belong downstream.
   - **Resolve gaps.** Complete missing work through Steps 3–4. Before considering
     a reduction, verify substantive implementation, debugging, and applicable
     alternatives within the available time. Missing packages, initial failures,
     unavailable official code, generic difficulty, or unfavorable results alone
     do not justify removal. Required baselines left unresolved keep setup incomplete.
   - **Justify necessary reductions.** Reduce only where a concrete blocker
     remains, preserving the core objective, representative baselines, and meaningful
     dataset/metric coverage. In `code/eval_implementation.md`, record the original
     requirement, attempts and evidence, remaining blocker, exact change, and effects
     on coverage, fairness, and conclusions. For time constraints, include the actual
     remaining budget and why the remaining work cannot fit. Review this evidence
     before accepting the reduction; if the core objective can no longer be tested,
     keep the limitation unresolved.
   - **Register and hand off.** At stage closeout, populate the contract's `results`
     from each baseline's selected version: `method_id`, `history`,
     `selected_version_id`, `evaluation_type: full`, `performance` and `evidence`.
     Preserve other methods' entries. Review newly registered or changed evidence;
     do not repeatedly reread unchanged histories or validator source. Run the
     contract field/path check when ready for handoff, and address concrete failures.
     Documentation-only corrections do not require new experiments. For actual
     protocol/framework repairs, clear invalid selections, rerun only affected
     work, and hand off downstream reevaluations with the reason and source paths.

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

The [registration validator](scripts/validate_completion.py) checks only the
contract's required fields/container structure and supplied local paths inside the
workspace. It does not read method histories, validate commits, compare result
registries or assess scientific quality. It discovers experiment contracts directly;
callers may scope by problem and experiment ID. Referenced files are checked for
existence only. Scientific completion remains in
[completion_criteria.md](completion_criteria.md).

Use the [contract guide](references/contract-filling-guide.md) and
[method versions guide](references/method-versions-guide.md). Each version result is
registered once in its method index; the contract collects selected full results
at stage closeout. Raw artifacts can be shared by reference. Local paths are
workspace-relative. Read filling rules when needed, then update only changed
records rather than repeatedly checking all files. Existing evidence that needs
registration should be linked, not regenerated.

Paths below are relative to `problems/<problem_id>/`. This stage registers baseline
results; Method Optimization adds proposed-method results to the same structure.

| Artifact | Format and responsibility |
|---|---|
| `experiments/experiments.json` | Experiment identity and lifecycle; use [experiments.json](templates/experiments.json). |
| `experiments/<experiment_id>/experiment_contract.json` | Protocol, shared element registration and final full comparison; use [experiment_contract.json](templates/experiment_contract.json). |
| `experiments/<experiment_id>/methods/<method_id>/method_versions.json` | Version ancestry and one result per version, with actual commit, performance and seven evidence categories; use [method_versions.json](templates/method_versions.json). |
| `experiments/<experiment_id>/methods/<method_id>/versions/<version_id>.md` | Complete method scheme, runnable configuration and findings; use [implementation.template.md](templates/implementation.template.md). |
| `code/eval_implementation.md` | Framework commands, interfaces, verification, constraints and explanations of protocol reductions. |
| `runs/<experiment_id>/` | Native logs, configurations, checkpoints and inference outputs; referenced by evidence, not another manually maintained registry. |

### Output File Structure

```text
<workspace>/problems/<problem_id>/
├── experiments/
│   ├── experiments.json
│   └── <experiment_id>/
│       ├── experiment_contract.json                            # protocol and selected full results
│       └── methods/<method_id>/
│           ├── method_versions.json                            # one result per version
│           └── versions/<version_id>.md                        # method scheme and execution details
├── code/
│   └── eval_implementation.md
├── data/
└── runs/<experiment_id>/
    └── <method_id>-<version_id>-<run_tag>/                       # native evidence
```

Use a distinct run_tag for smoke, iteration, full or retry attempts to avoid
overwriting raw evidence. Reuse existing raw artifact locations; this layout does not require relocating
historical files or regenerating evidence. Do not maintain parallel legacy design
tables, version result files or experiment result registries for new records.

## Termination Conditions

- The main experiment is designed and registered, and its evaluation framework
  is verified and documented for method optimization.
- Required baselines have full results; unmet reproduction targets have
  documented substantive attempts and remaining limitations.
- Selected `full` results have complete inference artifacts and trained method
  parameters (if applicable) saved, with their locations registered in the
  corresponding `evidence`.
- The completion-check agent verifies the workspace against
  [completion_criteria.md](completion_criteria.md). Resolve failed criteria before
  handoff; proposed-method implementation and results remain downstream work.

## Stage Routing

Follow the shared [handoff guide](../auto-research/references/handoff-message-generation-guide.md)
and use the [handoff template](../auto-research/templates/handoff-message.template.json)
to submit `decision`, `next_stage`, and `reason` through `deactivate_skill`.
Only `ACCEPT` is allowed in this stage and runs its completion checks. After
approval, call `activate_skill` with the approved target, or `null` to finish.

1. **Resolve setup issues here.** Keep this stage active while experiment design,
   framework implementation, baseline reproduction, or registration issues remain.
   Verify contract coverage and document any necessary reductions before handoff.
2. **Choose the route from readiness.** Use ACCEPT only when the termination
   conditions and completion criteria are satisfied. Include the current problem
   and experiment IDs, supporting evidence, limitations or contract reductions,
   and the next action in the handoff reason.
3. **Respect the workflow plan.** Read `<workspace>/workflow_plan.json` and advance
   to the next uncompleted selected stage, normally `research-method-optimization`.
   Use canonical skill names without numeric directory prefixes; if no selected
   stage remains, finish the workflow.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | `next_stage: next uncompleted selected stage` — infrastructure and required baseline comparisons are ready; normally `research-method-optimization`. |
