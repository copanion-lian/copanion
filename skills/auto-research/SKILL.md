---
name: auto-research
description: >
  Coordinate a research workflow from user instruction and literature search
  through problem formulation, solution survey, readiness review, experimentation, and final
  PDF/LaTeX delivery. Use for academic paper, survey, literature-review, or
  scientific-study tasks that benefit from staged execution.
auto_activate: false
kind: orchestrator
handoff_protocol: true
plan_projection: canonical
steps:
  - skill: research-topic-init
    description: Preserve the instruction, select the workflow template, and inspect hardware.
  - skill: research-problem-formulation
    description: Investigate and read literature to formulate a grounded, bounded, evaluable problem.
  - skill: research-solution-survey
    description: Compare existing solutions, validate the gap, and propose candidate solutions.
  - skill: research-readiness-check
    description: Review the current problem and survey, register the assessment, and route revisions.
  - skill: research-evaluation-setup
    description: Design the main comparison, implement the evaluation framework, and reproduce baselines.
  - skill: research-method-optimization
    description: Iteratively propose, implement, and evaluate methods against the full baseline comparisons.
  - skill: research-analysis-experiment
    description: Design and execute supporting experiments and synthesize the claim/evidence chain.
  - skill: research-experimental-review
    description: Review all experimental evidence, reconcile experiment statuses, and route necessary repairs.
  - skill: research-paper-plan
    description: Prepare the template, study writing references, and plan the manuscript.
  - skill: research-paper-draft
    description: Write and revise the active chapter or overall manuscript.
  - skill: research-paper-review
    description: Review content and presentation, update target status, and route necessary revisions.
  - skill: research-paper-export
    description: Export the final PDF and complete LaTeX source set.
max_steps: 1000
max_reflections: 5
max_stage_revisits: 30
max_backward_jumps_per_stage: 10
max_backward_jumps: 20
workspace_pattern: "sessions/*/workspaces/T*"
completion_criteria: completion_criteria.md
---

# Auto Research

## Goal

Complete the user-specified research task by coordinating specialized stage
skills across the full research lifecycle. The system has three defining
characteristics:

- **Self-Improving Research:** Assemble task-appropriate stage skills around
  human-designed stage priors, then autonomously loop across and refine those
  stages until the overall research objective is achieved.
- **Chain of Evidence:** Follow each stage's artifact and record-management
  contracts to preserve a complete, auditable evidence chain throughout the
  research process.
- **Progress Reporting:** Proactively summarize current progress and
  publish the required reports throughout every stage.

## Path convention

`<workspace>` is the absolute research workspace bound by the framework and
shown in the Agent context as `active_workspace_root` / `WORKSPACE`. Substitute
that actual directory when accessing `<workspace>/...` paths; do not create a
literal `<workspace>` directory. Skill resource links such as `references/...`
and `templates/...` are relative to this skill's directory. Path values stored
inside JSON records are workspace-relative, not relative to the JSON file,
problem directory, or experiment. Do not store absolute paths or a literal `<workspace>`
prefix; preserve URLs and template-prescribed empty/null values.

In workflow prose, `idea/`, `experiments/`, `code/`, `data/`, `runs/`, `paper/`,
and `deliverables/` refer to directories under `problems/<problem_id>/` for the
current problem. Recorded paths must include the full workspace-relative prefix,
for example `problems/<problem_id>/paper/figures/figure.json`.

## Workflow

### Canonical stages

The canonical auto-research workflow is divided into three milestones spanning
12 stages:

- **M1 — Research problem formulation (Stages 0–3):** Transform the user's
  research task into a well-defined, doable research problem through literature
  investigation and iterative refinement. M1 ends with a clearly motivated,
  evidence-grounded and evaluable Research Problem, a solution survey with
  justified candidate solutions, and a readiness review. Mathematical
  formalization and a unique concrete method are not required.
- **M2 — Experiment development and method iteration (Stages 4–7):** Establish
  the main evaluation framework and baseline results, iteratively improve the
  proposed method, and execute targeted supporting studies. Experimental Review
  checks setup, method results, supporting analyses, and overall evidence before
  paper writing; unresolved issues return to their owning M2 stage.
- **M3 — Paper writing and delivery (Stages 8–11):** Turn the preceding research
  results into an evidence-grounded paper, review both its scientific content and
  presentation, and deliver the final PDF and reproducible LaTeX source.

The table below describes each stage's milestone, responsibility, and normal
forward order. The numeric labels are not part of the skill IDs or installed
directory names. All canonical stage skills are installed directly under
`skills/`, alongside this orchestrator. M1 consists of `research-topic-init`,
`research-problem-formulation`, `research-solution-survey`, and
`research-readiness-check`; the old literature/direction/novelty stages are
replaced by these skills. The numbered copies in `m1_skills/` are editing
sources, not the installed stage locations. M2 consists of
`research-evaluation-setup`, `research-method-optimization`,
`research-analysis-experiment`, and `research-experimental-review`; the numbered
copies in `m2-skills/` are editing sources.

| Milestone | Stage | Skill | Description |
|---|---:|---|---|
| M1 | 0 | `research-topic-init` | Preserve the original user instruction, record available hardware, and select the stages required for the task in `<workspace>/workflow_plan.json`. |
| M1 | 1 | `research-problem-formulation` | Investigate and read literature, maintain the problem-local paper registry, and formulate what to study, why it matters, and how to judge success. |
| M1 | 2 | `research-solution-survey` | Compare mechanism families and existing solutions, validate the gap, and propose grounded candidate solutions. |
| M1 | 3 | `research-readiness-check` | Assess the current problem and survey separately and together; register review_path and the pass, revise, or discarded decision. |
| M2 | 4 | `research-evaluation-setup` | Design the main comparison, implement the evaluation framework, and reproduce baselines. |
| M2 | 5 | `research-method-optimization` | Iteratively propose, implement, and evaluate methods against the full baseline comparisons. |
| M2 | 6 | `research-analysis-experiment` | Design and execute supporting experiments and synthesize the claim/evidence chain. |
| M2 | 7 | `research-experimental-review` | Review all experimental evidence, reconcile experiment statuses, and route necessary repairs. |
| M3 | 8 | `research-paper-plan` | Prepare the template, study writing references, and plan the manuscript. |
| M3 | 9 | `research-paper-draft` | Write and revise the active chapter or overall manuscript using grounded evidence. |
| M3 | 10 | `research-paper-review` | Review content and presentation and route required revisions. |
| M3 | 11 | `research-paper-export` | Package the final PDF and self-contained LaTeX source set. |

### Child stage structure

Each stage is a self-contained skill with this typical directory structure:

```text
research-<stage>/
├── SKILL.md                       # stage instructions and contracts
├── completion_criteria.md         # optional Agent completion-review criteria
├── scripts/
│   └── validate_completion.py     # deterministic completion checks
├── templates/                     # optional structured output templates
└── references/                    # optional template-filling instructions and stage guidance
```

Within `SKILL.md`, the frontmatter registers the stage with the orchestrator
and declares its completion checks and evidence. The body normally defines the
stage's Goal, Inputs, Workflow, Progress Reporting, Evidence and Artifact Contract,
Termination Conditions, Stage Routing, and Additional Guidance. Together,
these sections define what the stage owns, how its artifacts are produced and
checked, and which transitions its result may support.

### Stage assembly

Stage 0, `research-topic-init`, reads the original user instruction and selects
the stages required for that specific task. It records the selected stages and
the rationale in `<workspace>/workflow_plan.json`, which defines the authoritative scope
and normal forward order for the current run; it does not require every
canonical stage to be selected. Downstream stages use this plan to determine
whether they are part of the run and which selected stage follows an `ACCEPT`
decision. Revisits and other non-forward transitions are handled by the
handoff protocol.

### Resuming a prior run

Use `mark_stages_completed` only for a framework-confirmed `pipeline_resume`,
before activating the first remaining stage. It may restore only work
completed in a prior run.

## Stage Transition Flow

Every selected child stage uses the handoff protocol when leaving the stage.

1. **Choose the route first.** Use the active stage's Stage Routing and the
   workflow plan to choose `decision`, `next_stage`, and `reason`. Submit them
   through `deactivate_skill(decision=..., next_stage=..., reason=...)`.
2. **Respond to feedback.** ACCEPT runs configured Python and Agent completion
   checks; fix failed checks before retrying ACCEPT. REFINE validate the
   route without requiring completion outputs or marking the stage completed.
   A failed ACCEPT may be replaced with an allowed REFINE for an upstream
   issue. The framework owns retry counts; exhaustion does not approve ACCEPT.
3. **Activate the approved target.** After approval, call `activate_skill`
   directly with the submitted target, or `null` for terminal ACCEPT.
   A target mismatch prompts one retry; a second submission may use a different
   target but must still pass routing and activation checks.
4. **Handle activation feedback.** If the plan or iteration limit prevents the
   target, reconsider the route and resubmit it through `deactivate_skill`.

## Handoff in Context

Follow [the handoff guide](references/handoff-message-generation-guide.md) and
[template](templates/handoff-message.template.json) for field definitions.
Supply `decision`, `next_stage`, and `reason` to `deactivate_skill`, then call
`activate_skill` directly after approval. No separate handoff message or file
is required. Activation checks target consistency with one retry for a mismatch.

### Routing Decisions

Use only these decisions:

| Allowed decision | Meaning |
|---|---|
| `ACCEPT` | The current stage has completed its responsibility and its result is suitable for normal forward progress. Choose the next stage from `<workspace>/workflow_plan.json` based on the completed work and remaining research needs. |
| `REFINE` | Return through a route explicitly allowed by the active stage. Preserve valid work and identify affected problems or experiments, required changes, and acceptance evidence. Paper Review may return a completed chapter to Draft for the next writing target. |

## Stage Selection Guidance

- Read `<workspace>/user/initial_instruction.md` and assess actual workspace
  artifacts against the user's requirements. Pursue feasible, material
  improvements within the available time before handing off.
- Use the active stage's Stage Routing and `<workspace>/workflow_plan.json` to
  choose the route. The table below is a reference; only selected targets and
  transitions allowed by the active stage are available.
- For Readiness Check, Experimental Review, and Paper Review, route according
  to the substantive verdict. A completed review report alone does not justify
  ACCEPT; its findings must satisfy the corresponding acceptance condition.

<table>
  <thead><tr><th>Stage</th><th>Allowed decision</th><th>Allowed transitions</th></tr></thead>
  <tbody>
    <tr><td rowspan="1"><strong><code>research-topic-init</code></strong></td><td><code>ACCEPT</code></td><td><code>next_stage: next uncompleted selected stage</code> — the original instruction is preserved, hardware information is grounded, and the workflow plan is ready for downstream work.</td></tr>
    <tr><td rowspan="1"><strong><code>research-problem-formulation</code></strong></td><td><code>ACCEPT</code></td><td><code>next_stage: next uncompleted selected stage</code> — broad investigation and actual literature reading support a grounded, bounded, evaluable problem, with its specification and registries ready for solution survey.</td></tr>
    <tr><td rowspan="2"><strong><code>research-solution-survey</code></strong></td><td><code>ACCEPT</code></td><td><code>next_stage: next uncompleted selected stage</code> — the solution landscape is understood, the opportunity remains meaningful, and candidate solutions are grounded and feasible. Normally advance to Research Readiness Check.</td></tr>
    <tr><td><code>REFINE</code></td><td><code>next_stage: research-problem-formulation</code> — the survey shows that the problem's scope, gap, objectives, or success criteria need revision, or trustworthy evidence requires a replacement problem. Preserve the report as evidence; Problem Formulation owns specification changes and any new problem ID.</td></tr>
    <tr><td rowspan="2"><strong><code>research-readiness-check</code></strong></td><td><code>ACCEPT</code></td><td><code>next_stage: next uncompleted selected stage</code> — report decision <code>pass</code>; set <code>status: completed</code> after approved ACCEPT; the problem and survey are ready for downstream research in the same problem workspace.</td></tr>
    <tr><td><code>REFINE</code></td><td><ul><li><code>next_stage: research-problem-formulation</code> — <code>status: revise</code> for scope, motivation, problem definition, or success criteria issues; <code>status: discarded</code> when the problem should be abandoned and replaced with a new ID.</li><li><code>next_stage: research-solution-survey</code> — <code>status: revise</code>; solution evidence, reading, comparisons, gap validation, or candidate solution analysis needs improvement.</li></ul></td></tr>
    <tr><td rowspan="1"><strong><code>research-evaluation-setup</code></strong></td><td><code>ACCEPT</code></td><td><code>next_stage: next uncompleted selected stage</code> — infrastructure and required baseline comparisons are ready; normally <code>research-method-optimization</code>.</td></tr>
    <tr><td rowspan="2"><strong><code>research-method-optimization</code></strong></td><td><code>ACCEPT</code></td><td><code>next_stage: next uncompleted selected stage</code> — full evaluations, iteration history, and the stopping rationale satisfy this stage's termination conditions and completion review. Register actual results and disclose unmet objectives and limitations in the progress report and handoff. Normally <code>research-analysis-experiment</code>; this does not approve M3 readiness.</td></tr>
    <tr><td><code>REFINE</code></td><td><code>next_stage: research-evaluation-setup</code> — baseline fidelity, datasets, scoring, evaluator implementation, or shared comparison settings need repair. Cite affected results and required reevaluations.</td></tr>
    <tr><td rowspan="2"><strong><code>research-analysis-experiment</code></strong></td><td><code>ACCEPT</code></td><td><code>next_stage: next uncompleted selected stage</code> — supporting evidence and limitations are registered; normally <code>research-experimental-review</code>.</td></tr>
    <tr><td><code>REFINE</code></td><td><ul><li><code>next_stage: research-evaluation-setup</code> — actual analysis findings reveal defects in the main experiment’s evaluation setup or implementation that affect conclusions. Cite the defect, evidence, affected results, and required reevaluations; this is not a routine re-audit of unchanged main settings.</li><li><code>next_stage: research-method-optimization</code> — measured findings require changes to the main method or additional main comparisons. Identify the supporting studies that must be reassessed after revision.</li></ul></td></tr>
    <tr><td rowspan="2"><strong><code>research-experimental-review</code></strong></td><td><code>ACCEPT</code></td><td><code>next_stage: next uncompleted selected stage</code> — review decision is <code>pass</code>; normally enter M3 at <code>research-paper-plan</code>, or finish when no writing stage is selected.</td></tr>
    <tr><td><code>REFINE</code></td><td><ul><li><code>next_stage: research-evaluation-setup</code> — unreliable baselines, data, metrics, protocol, evaluator, or shared infrastructure.</li><li><code>next_stage: research-method-optimization</code> — incomplete or inadequate main evidence, method design/implementation issues, or justified method improvements.</li><li><code>next_stage: research-analysis-experiment</code> — missing supporting studies, inadequate controls, weak explanations, or insufficient evidence for material claims.</li></ul></td></tr>
    <tr><td rowspan="1"><strong><code>research-paper-plan</code></strong></td><td><code>ACCEPT</code></td><td><ul><li><code>next_stage: next uncompleted stage in workflow_plan.json</code> — the template, verified reference collections, learning notes, and JSON manuscript plan are ready for the selected writing stage. Proceed to Paper Draft in the normal workflow.</li></ul></td></tr>
    <tr><td rowspan="1"><strong><code>research-paper-draft</code></strong></td><td><code>ACCEPT</code></td><td><ul><li><code>next_stage: research-paper-review</code> — the active target's current manuscript, registries, and PDF are ready for content and presentation review; the target remains <code>active</code>.</li></ul></td></tr>
    <tr><td rowspan="2"><strong><code>research-paper-review</code></strong></td><td><code>ACCEPT</code></td><td><ul><li><code>next_stage: research-paper-export</code> — <code>overall</code> passes whole-manuscript checks and is marked <code>completed</code>; its review is <code>closed</code>, and the final manuscript is ready for export.</li></ul></td></tr>
    <tr><td><code>REFINE</code></td><td><ul><li><code>next_stage: research-paper-draft</code> — the current chapter passes content and presentation checks and is marked <code>completed</code>, with its review <code>closed</code>, but chapter writing or overall revision remains; return to select the next target.</li><li><code>next_stage: research-paper-draft</code> — feasible manuscript or presentation improvements remain, including repairs needed to enable reliable inspection; the current target and review remain <code>active</code>, and the report specifies the necessary actions.</li><li><code>next_stage: research-experimental-review</code> — the current experiment plan cannot meet the research requirements or support the necessary claims; the target and review remain <code>active</code>, and the report identifies evidence gaps and required planning changes.</li></ul></td></tr>
    <tr><td rowspan="1"><strong><code>research-paper-export</code></strong></td><td><code>ACCEPT</code></td><td><ul><li><code>next_stage: next uncompleted stage in <workspace>/workflow_plan.json</code> — the final PDF and self-contained source package are complete and reproducible, and all required evidence has been recorded according to the skill's internal requirements.</li></ul></td></tr>
  </tbody>
</table>


## Progress Reporting

Proactively report when there is meaningful progress (a verified result, important
finding, completed deliverable, or material change of direction), or a material
barrier. A barrier also includes a critical bug that remains unresolved after
sustained attempts, or a prolonged period without meaningful progress. Report
while the issue is still unresolved; do not wait for a round or stage to finish.
Assess stalled work at natural checkpoints, including checks on long-running jobs.
Avoid repeated reports of unchanged routine work or mere skill transitions.

When either condition occurs, read and update `<workspace>/progress/current.json` using the
[template](templates/stage-progress.template.json) and
[filling guide](references/stage-progress-filling-guide.md). If absent, create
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

## Research IAI Interactions

Invoke only the shared [L1 router](../iai-l1-core-module/SKILL.md), supplying
the current request, unresolved decision, proposed choices, owner and existing
artifact references. Do not select or name an L2 planner in the calling stage.
L1 owns internal planner routing without replacing this workflow or its templates:

| Interaction | Entry and ownership |
|---|---|
| Scope | Topic Init or Problem Formulation requests a material scope decision; the requesting stage applies validated changes. |
| Literature evidence | Problem Formulation or Solution Survey requests a paper/coverage decision using the existing problem-local registry and stable Paper IDs. |
| Progress | The host starts L1 in an isolated read-only sidecar from frozen `progress/current.json`; the IAI chain uses the preserved presentation template and fixed-shell publication. |

Primary-agent steering is optional and displays an interactive scope form or
paper review widget, not a plain-text `ask_human` replacement. Structured
returns go through L1 and its selected planner before the owning stage resumes.
Follow L1's atomic-helper unwind
protocol so the selected research stage and workflow remain intact. Do not
reintroduce old LSM gates or retired stage names.
Keep confirmed Abort, historical Suggest and Query Details host-dispatched;
progress reports never block execution. All stage artifact templates, the
stage-progress template and the ordinary completion/handoff protocol remain
authoritative.

## Workspace Contract

Organize the research around stable problem IDs. The root `problems.json`
indexes the problems; each `problems/<problem_id>/` directory contains that
problem's formulation, solution survey, literature, method iterations,
experiments, and paper. Child skills' Evidence and Artifact Contracts define
the exact schemas and registration rules inside these directories.

```text
<workspace>/
├── workflow_plan.json                        # selected stages and forward order
├── problems.json                             # problem index: id, description, problem_path, survey_path, review_path, status
├── user/
│   └── initial_instruction.md                # verbatim user research task
├── env/
│   └── hardware.md                           # available execution hardware
├── problems/
│   └── <problem_id>/
│       ├── idea/                                               # problem formulation, survey, readiness, and literature
│       │   ├── problem.md                                      # Problem Specification and background evidence
│       │   ├── solution_survey.md                              # existing solutions, gap assessment, candidate solutions
│       │   ├── idea_review.md                                  # assessment registered through review_path
│       │   └── literature/
│       │       ├── paper.json                                  # problem-specific paper registry
│       │       └── papers/
│       │           └── <paper_id>.pdf                          # downloaded full texts, when available
│       ├── experiments/
│       │   ├── experiments.json               # experiment index and lifecycle statuses
│       │   ├── analysis_experiments.md        # supporting-study synthesis
│       │   ├── experiment_review.md           # M2 evidence and readiness review
│       │   └── <experiment_id>/
│       │       ├── design/
│       │       │   ├── experiment_contract.json # comparison, configurations, evaluator snapshot
│       │       │   ├── datasets.json
│       │       │   ├── metrics.json
│       │       │   └── methods.json
│       │       ├── our_method/<method_id>/
│       │       │   ├── <method_id>.json   # current/selected versions and tested commits
│       │       │   └── versions/<version_id>/
│       │       │       ├── method.md
│       │       │       └── results.json   # version's iteration/full evaluation history
│       │       ├── baselines/<method_id>/
│       │       │   ├── <method_id>.json   # reproduction versions, current/selected IDs, tested commits
│       │       │   └── versions/<version_id>/
│       │       │       ├── method.md     # complete reproduction implementation and fidelity checks
│       │       │       └── results.json  # version's iteration/full evaluation history
│       │       ├── variants/<method_id>.md      # controlled-variant implementation documents
│       │       └── results.json               # selected full comparisons and actual run_info
│       ├── code/                             # shared Git project for this problem
│       │   └── eval_implementation.md        # evaluator commands, interface, prerequisites
│       ├── data/                             # prepared datasets and caches for this problem
│       ├── runs/
│       │   └── <experiment_id>/
│       │       ├── smoke/                    # diagnostic execution evidence; baseline attempts under <method_id>/<version_id>/<attempt_id>/
│       │       ├── baselines/<method_id>/<version_id>/<mode>/<run_id>/ # baseline raw outputs
│       │       └── <method_id>/<version_id>/<mode>/<run_id>/ # proposed/variant raw outputs
│       ├── paper/
│       │   ├── writing_plan.json             # writing plan and chapter statuses
│       │   ├── learning/
│       │   │   ├── notes.md                  # source register and learned writing criteria
│       │   │   ├── venue/                    # verified venue-reference PDFs
│       │   │   └── domain/                   # verified domain-reference PDFs
│       │   ├── main.tex                      # cumulative manuscript source
│       │   ├── references.bib                # verified bibliography
│       │   ├── evidence/
│       │   │   └── evidence.json             # manuscript claims linked to evidence IDs and paths
│       │   ├── figures/
│       │   │   ├── figure.json               # figure registry
│       │   │   └── ...                       # rendered assets and provenance
│       │   ├── plot/                         # reproducible figure-generation code
│       │   ├── reviews/
│       │   │   ├── paper_review.json         # combined review registry
│       │   │   └── paper/
│       │   │       ├── <chapter-name>.md      # chapter review reports
│       │   │       └── overall.md            # whole-manuscript review
│       │   └── ...                           # template and compilation dependencies
│       └── deliverables/
│           ├── paper.pdf                     # current and final compiled paper
│           └── latex/                        # reproducible LaTeX source package
└── progress/
    └── current.json                          # overall workflow and user-facing progress
```

Directory roles and lifecycle:

- `problems.json` is the canonical problem index. Each entry contains `id`,
  `description`, `problem_path`, `survey_path`, `review_path`, and `status`.
  `problem_path` points to `problems/<problem_id>/idea/problem.md`.
  New problems have `survey_path: null`, `review_path: null`, and `status: pending`.
  The problem lifecycle is `pending | active | revise | completed | discarded`.
  Keep exactly one problem active during M1 work and Python checks. Formulation
  and Survey keep it active through forward handoffs. Survey registers
  `idea/solution_survey.md`; Readiness Check registers `idea/idea_review.md`, whose
  decision is `pass`, `revise`, or `discarded`. Keep active during ACCEPT checks;
  after approved ACCEPT set completed, or after approved REFINE set revise or
  discarded. Reactivate the current problem before repairs. JSON status tracks
  lifecycle, not the review verdict or whole-project completion. Retain history.
  These paths are workspace-relative. M1 Python checks basic registry IDs/statuses
  and the single active problem's detailed fields and paths; no active or multiple
  active problems fail. M2 stages similarly validate only active
  experiments, allowing a stage's multi-experiment batch; their lifecycle uses
  the same five states. Keep targets active until completion checks succeed.

- `problems/<problem_id>/` is the research unit across all stages, replacing
  the former separate idea and attempt workspaces. Its `idea/` subdirectory
  holds problem formulation, solution survey, readiness review, and literature.
  Readiness approval selects the existing problem; it does not create an Attempt or copy formulation and
  review snapshots into another workspace.
- The same problem may have multiple candidate methods, method versions, and
  experiments. Method changes do not require a new problem ID. A substantive
  change to the research question, scope, or central objective creates a new
  problem ID while preserving the predecessor's records and evidence.
- `idea/literature/` is shared by formulation, solution survey, and writing for
  that problem. Paper ID citations resolve in its `paper.json`; downloaded
  sources live under `idea/literature/papers/`.
- `code/` holds the problem's shared Git project. Each experiment keeps proposed
  method designs and version histories under `our_method/<method_id>/` and
  baseline reproduction versions under `baselines/<method_id>/`, alongside
  `design/methods.json`, which identifies the methods being compared. Each method
  index records current/selected version IDs and tested implementation commits;
  each version has `method.md` and `results.json`. Controlled-variant documents
  remain under `variants/`. Evaluator and method commits remain registered with
  the relevant designs and run records. Follow the
  [baseline version filling guide](../research-evaluation-setup/references/method-versions-guide.md)
  for baseline schemas, selection, and evidence paths.
- `data/` holds prepared datasets and caches for that problem, reused across
  its experiments. Record their workspace-relative paths in dataset definitions.
- `experiments/` holds experiment registries, contracts, method/version records,
  selected full results, supporting analyses, and the experimental review. `runs/` holds the actual execution
  artifacts referenced by those records. Selection and analysis preserve
  evidence paths rather than duplicating or overwriting execution evidence.
- `paper/` and `deliverables/` belong to the problem whose evidence they report.
  A different problem can retain its own manuscript and exported package.
- Root `user/`, `env/`, and `workflow_plan.json` hold shared intent, resources,
  and workflow scope. `progress/`
  records overall progress and does not replace scientific evidence.

Installed child skills, templates, and validators use this workspace contract.
Existing research workspaces are not automatically migrated by installing skills.

## Termination Conditions

Complete the orchestrated workflow only when every stage listed in
`<workspace>/workflow_plan.json` is completed and satisfies its own Termination Conditions
and any configured Agent completion criteria. Stages run only their configured
completion checks when submitting ACCEPT; a stage without `on_complete` or
Agent criteria is not required to provide them. Final orchestration review uses the recorded stage
outcomes and the delivered evidence; it does not rerun active-stage validators
against completed methods or experiments.
