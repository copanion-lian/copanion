---
name: research-method-optimization
description: >
  Design, implement, evaluate, and iteratively improve candidate methods within
  an established experimental framework while preserving versioned evidence.
auto_activate: false
parent_skill: auto-research
on_complete: validate_completion.py
completion_criteria: completion_criteria.md
completion_evidence:
  - problems/*/experiments/*/experiment_contract.json
  - problems/*/experiments/*/methods/*/method_versions.json
  - problems/*/experiments/*/methods/*/versions/*.md
---

# Research Method Optimization

## Goal

Design and continuously improve our proposed method to outperform every registered baseline on
every dataset and assigned metric in the main experiment, confirming improvements through
complete, comparable full evaluations. Within the user-specified overall research time budget,
use experimental feedback to propose, implement, and test improvements, address weak
performance, explore promising directions, and maximize overall performance while preserving
reproducible versions and results.

Surpassing all baselines is a milestone, not sufficient grounds for stopping. Continue
worthwhile optimization while reserving adequate time for subsequent analysis experiments, paper
writing, and other essential research tasks. Conclude this stage when further optimization would
jeopardize those tasks or no worthwhile direction remains, based on actual results and iteration
history. Disclose unmet objectives and limitations explicitly.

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
    │   ├── analysis_experiments.md                             # prior feedback, if available
    │   ├── experiment_review.md                               # M2 review feedback, if available
    │   └── <experiment_id>/
    │       ├── experiment_contract.json                        # protocol and selected baseline results
    │       ├── methods/<method_id>/                            # shared baseline/proposed-method layout
    │       │   ├── method_versions.json                        # one result per version
    │       │   └── versions/<version_id>.md                    # method scheme and execution details
    │       └── mltrainer/                                      # optional ml-trainer-light artifacts
    ├── code/eval_implementation.md
    ├── data/
    └── runs/
```

Identify the current problem and experiment from the handoff and established context. On re-entry,
consult only the relevant latest result and assigned feedback needed for the next version.

## Workflow

The primary purpose of this skill is to iteratively improve our method toward
state-of-the-art performance on every registered dataset and evaluation metric.
Prioritize proposing new ideas, implementing them, evaluating them, and using actual
experimental feedback to guide the next version. Spend the available research time
on this loop; avoid repeated artifact inspection, evidence audits, or rereading
unchanged records that do not inform the next experiment. Save native artifacts as
experiments run and register each completed version once. Check further only to
resolve a concrete execution, correctness, comparison, or missing-evidence issue.
Evidence supports method iteration and credible conclusions; its bookkeeping must
not displace them. Claim SOTA only when comparable results support it, and report
unmet objectives honestly.

The working unit is a method version: propose, implement, evaluate, then record and
interpret its result. Repeat the version loop while worthwhile improvements remain.
Preparation is conditional; final contract registration happens after version selection.
Save native evidence during execution, but do not make complete registration or stage
validation a prerequisite for running an experiment.

Set assigned experiments active and keep them active through ACCEPT. Apply approved
status changes using the [lifecycle rules][experiment-registration-guide].

### A. Before the loop: resolve missing execution context only

Use the handoff and already established context. If the objective, baseline reference,
registered evaluation settings and runnable entry point are known, proceed directly
to the version loop; do not reread files just to repeat setup confirmation.

- If a specific item is missing, read only the relevant part of
  `experiment_contract.json` or `code/eval_implementation.md`. The contract provides
  comparison requirements and selected baseline results. Open baseline history or
  source code only to resolve a concrete implementation/comparison question.
- On re-entry, inspect the latest relevant version result and assigned review feedback,
  not the complete history or all baseline evidence. For revise requests, address the
  specific assigned defects without restarting evaluation setup.
- Optional: consult [ml-trainer-light](scripts/ml-trainer-light/SKILL.md) when useful
  for the version loop. Keep its artifacts in the experiment's mltrainer/ directory,
  resume existing state and preserve the shared contract/version records. It is not
  an additional setup or validation gate. For an existing light study, continue
  using its UCT/Memory context rather than replacing it with informal selection.

### B. Version iteration loop: repeat B1–B5

#### B1. Choose the parent

- When using the embedded [ml-trainer-light](scripts/ml-trainer-light/SKILL.md),
  obtain the current comparable UCT recommendation and relevant Memory. Default to
  its recommended version as the actual implementation parent. Another parent or
  independent start needs the user's instruction or concrete, traceable evidence
  under the [exception criteria](scripts/ml-trainer-light/references/research-workflow.md#select-the-next-exploration).
  Compare a viable recommendation-based option with the alternative, or explain
  why none is feasible. Record the recommendation, actual choice and supporting
  reason in the pre-implementation version scheme; if a native design analysis
  already records the comparison, link it instead of duplicating it. A higher
  current score or generic novelty/diversity alone does not justify switching.
- Without a light study, prefer versions with strong performance under comparable
  evaluation settings, or versions with a credible path to better performance based
  on experimental findings and a concrete improvement hypothesis. The current
  highest-scoring version need not be the best parent for every new direction.
- Use the latest feedback and relevant historical comparisons to assess weak
  datasets/metrics, variability, trade-offs and remaining improvement potential.
  Briefly explain the choice; do not reread the entire history to rank all versions.
  Record the actual parent_version_id; use null for an independent start.
  Inspiration alone is not implementation ancestry; never invent a parent to match
  a UCT recommendation.

#### B2. Propose a novel method version

- For a light study, follow its Memory-guided brainstorm and comparison: default
  to four ideas and one selected for execution, unless the user requests otherwise.
  Different mechanisms may use the same recommended implementation parent;
  choosing another parent or a new root still requires the B1 exception.
- Propose a substantive methodological change with a testable hypothesis, such as a
  new mechanism, objective, architecture, or learning/inference strategy. Explain
  the limitation it addresses, how it differs from the parent and relevant existing
  methods, and why it should improve the target metrics. A parameter change alone
  is not a new method version; pursue meaningful novelty rather than relabeling
  routine tuning as a new proposal.
- Ground the proposal in prior experimental findings (including failures and weak
  conditions), relevant literature, or both. Reuse local papers and implementations;
  search for methods that could address the identified limitation when useful.
  Cite borrowed ideas, explain the proposed adaptation or contribution, and keep
  novelty claims proportional to the literature examined. Do not turn literature
  review into a prerequisite for every experiment.
- Keep parameter tuning and routine implementation fixes for the same methodological
  idea within this version. Use the registered validation/selection protocol to
  choose settings; preserve trial configurations and native results without creating
  a new version or structured result entry for every trial. A substantive change
  in the method hypothesis starts a new version with its actual parent recorded.
- Start `methods/<method_id>/versions/<version_id>.md` using the local
  [implementation template][method-template], with a concise scheme and execution plan.
  Complete actual implementation details after coding. For a new method, register
  its identity in protocol.registration.methods and its ID in protocol.methods.
  A minimal index entry may have result null; do not fill evidence before it exists.

#### B3. Implement and execute the experiment

- Build from the parent's result.git_commit when available, preserving unrelated work
  and previous artifacts. Follow the [implementation guide][method-implementation-and-evaluation-guide].
  Smoke-test affected execution/artifact-saving paths; reuse unchanged checks. Smoke
  is diagnostic, not formal performance. Fix concrete defects and commit verified
  method/evaluator code and configuration before formal runs.
- Trust and use the iteration/full configurations established by Evaluation Setup.
  This stage does not reassess iteration representativeness, redesign its reductions,
  or initiate protocol changes based on candidate performance. If a separate iteration
  configuration is registered, use it for fast method development and within-version
  tuning, then promote promising candidates to full. If iteration is null, use full
  directly for the development loop; do not invent a reduced mode or duplicate a
  full run as an iteration run.
- Compare candidates with baselines/parents under the same registered mode and use
  actual results to guide method iteration. Iteration results may be recorded in the
  version history for development, but cannot serve as the final selected result.
  Complete full evaluation before final selection; only valid full results may be
  registered in the experiment contract's final comparison. Never relabel iteration
  measurements as full.
- Save configurations, seeds, logs, checkpoints and inference outputs while running,
  under `runs/<experiment_id>/<method_id>-<version_id>-<run_tag>/` or existing native
  locations. Put exact commands/configuration paths in the version Markdown. The
  result's single commit must cover method, evaluator and pinned dependencies.
  Within-version trials may use different commits; the registered result must point
  to the exact commit and artifacts of the selected evaluated configuration.
- Only concrete correctness, fairness or execution defects block the experiment.
  Resolve local issues here; shared evaluator/protocol defects return to Evaluation
  Setup. Do not pause a runnable candidate to inspect completion-validator source.

#### B4. Interpret and register this version once

- After evaluating the version and completing its within-version tuning, compare the
  selected configuration with the baseline and relevant parents under compatible
  settings. Assess improvement magnitude, repetition variability, weak conditions and
  trade-offs. Distinguish observed findings from untested explanations.
- Update this version's one result in method_versions.json: evaluation_type, git_commit,
  performance value arrays, seven evidence categories and conclusion, following the
  [filling guide][template-filling-guide]. Link the artifacts already saved; do not
  duplicate a per-version results file, index summary or evidence report.
- If full follows iteration, update the single result coherently and preserve prior raw
  artifacts/findings. Keep failed or partial attempts in logs and the version Markdown;
  use result null if no valid evaluation exists, and preserve a prior valid result
  when a retry fails. Check only newly changed fields and references.
- Do not update the contract's final comparison after each candidate. Registration
  closes this iteration; it should not become another unrestricted inspection cycle.

#### B5. Decide whether to iterate or select

- If a worthwhile direction remains, prioritize it by supporting evidence, expected
  benefit and experimental cost, then return to B1. Reuse known context; read more
  files only to answer an identified question. Resolve engineering uncertainty with
  a concrete implementation or relevant diagnostic rather than repeated inspection.
- Continue meaningful exploration within the overall budget, reserving time for
  analysis and writing. Surpassing baselines is a milestone, not an automatic stop.
- When further optimization would jeopardize downstream work or no worthwhile
  direction remains, leave the loop with an evidence-based selection/stopping reason.
  If the preferred candidate lacks valid full results, complete its full evaluation
  and record it through B3–B4 before final selection. If full results change the
  conclusion and worthwhile work remains, return to B1. Disclose unmet targets.

### C. After final version selection: register and hand off

- Select a version with valid full results under the protocol and set the method
  index's selected_version_id. Failed, partial and iteration-only results cannot
  substitute for the final full comparison.
- At optimization closeout, register the method in experiment_contract.json using
  the [contract guide][results-registration-guide]: method_id, history,
  selected_version_id, evaluation_type=full, performance and seven evidence categories.
  Copy the selected version's result, preserve baseline entries, and do not mix
  per-dataset winners. Do not create a parallel experiment results registry.
- Review final coverage and evidence, then run the contract field/path check and
  request stage completion. Address concrete feedback rather than restarting a full
  audit of unchanged records. If scientific review requires a new justified experiment,
  return to the version loop; a missing registration alone calls for linking existing
  evidence, not rerunning experiments.
- Disclose limitations and stopping rationale in the progress report and handoff.
  Selection or stage completion does not imply the objective was achieved. Apply
  lifecycle updates only after approved ACCEPT using the
  [lifecycle guide][experiment-registration-guide-2].

## Progress Reporting

Proactively report when there is meaningful progress (a verified result, important
finding, completed deliverable, or material change of direction), or a material
barrier. A barrier also includes a critical bug that remains unresolved after
sustained attempts, or a prolonged period without meaningful progress. Report
while the issue is still unresolved; do not wait for a round or stage to finish.
Assess stalled work at natural checkpoints, including checks on long-running jobs.
Avoid repeated reports of unchanged routine work or mere skill transitions.

When either condition occurs, read and update `<workspace>/progress/current.json` using the
[template][stage-progress-template] and [filling guide][stage-progress-filling-guide]. If
absent, create it from the template.

Combine prior reports with the current round's results to summarize cumulative research
progress, retaining information that remains accurate. Update emphasis and relevant sections to
reflect current progress, findings, and difficulties.

1. **Milestone:** Synthesize key achievements and conclusions across the research, combining
   relevant prior results with new findings. Explain what was achieved or learned and why it
   matters. Do not replace cumulative progress with only the current round. Revise superseded
   conclusions and update supporting `evidence_paths`.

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

2. **Barriers:** Reassess previously reported difficulties against the latest progress. Remove
   resolved issues, revise those whose impact has changed, and add current obstacles and their
   effects. Retain prior issues only while unresolved, and update their `evidence_paths`.
3. **Next steps:** Reconsider planned actions based on completed work, new findings, and current
   barriers. Remove completed or obsolete steps, retain relevant pending work, and specify
   required actions, ordering, and dependencies consistent with stage routing.
4. **Report metadata:** Set `stage` to the canonical skill name and `status` to `in_progress`,
   `blocked`, `completed`, or `failed` as appropriate. Preserve the template's field
   structure.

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

The [registration validator][validate-completion] reuses Evaluation Setup's contract-only
field/path check. It does not parse method histories, compare duplicated records, check
commits or judge scientific sufficiency. The completion-check agent reviews selected
results and relevant iteration history against [completion_criteria.md][completion-criteria].

Use the local [method versions guide][template-filling-guide] and
[contract guide][results-registration-guide]. Register each version's result after its
experiment; populate the contract's proposed-method result only at stage closeout.
All stored local paths are workspace-relative. Reuse native artifact paths, including
those produced by optional ml-trainer-light tools, without moving or copying them.

| Artifact | Format and responsibility |
|---|---|
| `experiments/<experiment_id>/experiment_contract.json` | Protocol/element registration and selected full comparison. Preserve baseline entries; register proposed-method results at closeout. |
| `experiments/<experiment_id>/methods/<method_id>/method_versions.json` | Use [method_versions.json][method-versions-template]; ancestry and one result per version, with actual commit, performance and evidence. |
| `experiments/<experiment_id>/methods/<method_id>/versions/<version_id>.md` | Use [implementation.template.md][method-template]; scheme, implementation, commands and findings. |
| `experiments/<experiment_id>/mltrainer/` | Optional ml-trainer-light study and native artifacts; reference them from the shared version index. |
| `runs/<experiment_id>/<method_id>-<version_id>-<run_tag>/` | Native logs, checkpoints, predictions and configuration. Unique tags distinguish modes and retries; no separate hand-maintained result registry. |

### Output File Structure

```text
<workspace>/problems/<problem_id>/
├── experiments/
│   └── <experiment_id>/
│       ├── experiment_contract.json
│       ├── methods/<method_id>/
│       │   ├── method_versions.json
│       │   └── versions/<version_id>.md
│       └── mltrainer/                                         # optional
├── code/
└── runs/<experiment_id>/<method_id>-<version_id>-<run_tag>/
```

## Termination Conditions

- Method designs and changes are documented, implemented, and linked to tested code versions.
- All required main-experiment comparisons have valid, comparable full evaluations covering
  assigned datasets, metrics, and independent repetitions, with complete results preserved.
- The final selected version's complete inference results and model parameters (if applicable)
  are saved, with their locations registered in the corresponding `evidence`.
- Improvements over the baselines have been thoroughly assessed for magnitude, reliability,
  consistency across conditions, and trade-offs among historical versions. Numerical superiority
  over all baselines alone does not establish completion.
- Meaningful iterations have followed experimental feedback, and remaining optimization
  opportunities have been assessed. Promising directions have been explored while reserving time
  for subsequent analysis, writing, and other essential research tasks. If further optimization
  would jeopardize the overall research task or no worthwhile direction remains, document the
  stopping rationale and limitations in the progress report and handoff.
- The selected version, method specifications, and results are consistent and ready for Analysis
  Experiments. The completion-check agent reviews result quality and exploration sufficiency
  against [completion_criteria.md][completion-criteria]. Resolve failed checks and address
  evidence-based, actionable improvement suggestions before retrying ACCEPT.

Completing Method Optimization does not establish that the research objective was met. Disclose
unmet performance targets without marking them completed. Only Experimental Review determines
readiness for M3.

## Stage Routing

Follow the shared [handoff guide](../auto-research/references/handoff-message-generation-guide.md)
and use the [handoff template](../auto-research/templates/handoff-message.template.json)
to submit `decision`, `next_stage`, and `reason` through `deactivate_skill`.
Use only ACCEPT or REFINE as permitted below. ACCEPT runs completion checks;
REFINE validates the return route without marking the stage completed. After
approval, call `activate_skill` with the approved target, or `null` to finish.

1. **Resolve method issues here.** Iterate method design, implementation, and evaluation
   within this stage. Address completion feedback and evidence-based, actionable improvement
   suggestions before retrying ACCEPT. Shared setup defects return to Evaluation Setup.
2. **Choose the route from findings.** ACCEPT requires the current termination conditions and
   completion criteria to be satisfied, including valid full results, meaningful iteration,
   and assessment of remaining opportunities and the overall research budget. Surpassing
   baselines alone does not justify stopping. Disclose unmet objectives, limitations, and the
   evidence-based stopping rationale in the progress report and handoff. REFINE returns to
   Evaluation Setup for shared infrastructure or protocol repairs. Include the problem,
   experiment, method/version and run IDs, commits, evidence, and next action in the reason.
3. **Respect the workflow plan.** Use selected canonical stages from
   `<workspace>/workflow_plan.json`. ACCEPT advances to the next uncompleted selected stage,
   normally `research-analysis-experiment`, or finishes if none remains. If a required REFINE
   target is absent, report the unresolved routing need to the parent workflow rather than
   treating the defect as resolved.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | `next_stage: next uncompleted selected stage` — full evaluations, iteration history, and the stopping rationale satisfy this stage's termination conditions and completion review. Register actual results and disclose unmet objectives and limitations. Normally `research-analysis-experiment`; this does not approve M3 readiness. |
| `REFINE` | `next_stage: research-evaluation-setup` — baseline fidelity, datasets, scoring, evaluator implementation, or shared comparison settings need repair. Cite affected results and required reevaluations. |

[experiment-registration-guide]: references/experiment-lifecycle-guide.md#experiment-status-ownership
[method-template]: templates/implementation.template.md
[template-filling-guide]: references/method-versions-guide.md
[method-implementation-and-evaluation-guide]: references/implementation-evaluation-guide.md
[results-registration-guide]: references/contract-filling-guide.md
[experiment-registration-guide-2]: references/experiment-lifecycle-guide.md
[stage-progress-template]: ../auto-research/templates/stage-progress.template.json
[stage-progress-filling-guide]: ../auto-research/references/stage-progress-filling-guide.md
[validate-completion]: scripts/validate_completion.py
[completion-criteria]: completion_criteria.md
[method-versions-template]: templates/method_versions.json
