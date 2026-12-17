---
name: research-problem-formulation
description: >
  Conduct a broad literature investigation and combine its findings with the
  user's requirements and experimental constraints to formulate one grounded,
  bounded, and researchable problem for subsequent solution survey.
auto_activate: false
parent_skill: auto-research
on_complete: validate_completion.py
completion_evidence:
  - problems/*/idea/literature/paper.json
  - problems.json
  - problems/*/idea/problem.md
---

# Research Problem Formulation

## Goal

Turn the user's research interest into a well-scoped, evidence-grounded, and
evaluable Problem Specification through broad literature investigation and
actual reading of key works. Define the context, motivation and preliminary
gap, problem statement, objectives, success criteria, and open questions within
the user's requirements and available environment. The specification guides
Solution Survey without committing to a method or requiring mathematical
formalization.

## Inputs

```text
<workspace>/
├── workflow_plan.json                          # selected stages
├── problems.json                               # problem index: id, description, problem_path, survey_path, review_path, status
├── user/
│   └── initial_instruction.md                  # authoritative task and requirements
├── env/                                        # available environment and constraints
└── problems/
    └── <problem_id>/                           # research artifacts for the target problem
        └── idea/                                               # problem formulation, survey, readiness, and literature
            ├── problem.md                                      # Problem Specification and background evidence
            ├── solution_survey.md                              # existing solutions, gap assessment, candidate solutions
            ├── idea_review.md                                  # prior readiness review, when present
            └── literature/
                ├── paper.json                                  # selected paper registry for this problem
                └── papers/
                    └── <paper_id>.pdf                          # downloaded full texts, when available
```

On re-entry, read the problem-specific documents and available feedback or
registered downstream evidence motivating revision. Existing literature and
problem documents are optional on the first invocation. Allocate or resolve a
stable problem ID before registering papers, and keep that ID while refining
an unfinished problem. When replacing a handed-off problem, allocate a new ID;
reuse relevant verified papers without changing existing IDs or losing sources.

## Workflow

Select the problem identified by the handoff or task context and set its
`problems.json` status to `active` before work or validation. Keep exactly one
active problem; review decisions remain in `idea_review.md`. Lifecycle states
are `pending`, `active`, `revise`, `completed`, and `discarded`.

1. **Clarify the research intent and constraints.**

   - Read the user's instruction and available environment. Identify the
     research scope, intended outcome, and resource constraints without
     silently changing the task.
   - On re-entry, review the existing problem and relevant feedback or findings
     to determine what needs revision.

   If a missing user decision materially changes scope or feasibility, supply
   `steering_context` describing the unresolved scope or feasibility decision,
   `owner_skill: research-problem-formulation`, stable `request_id`, problem ID,
   proposed scope, unresolved questions and existing source references; activate
   only `iai-l1-core-module`; let L1 select the planner. Follow its helper transitions and apply only validated
   returned choices through this stage's existing templates. Do not overwrite
   the original instruction, treat dismissal as approval, or add routine gates.

2. **Investigate and understand the literature.**

   - Search foundational and recent work, major research threads, and competing
     evidence. Follow key references and fill material coverage gaps.
   - Screen, verify, and deduplicate relevant papers; register retained works
     in `problems/<problem_id>/idea/literature/paper.json` following the
     [literature filling guide](references/literature-template-filling-guide.md).
     Retain useful contrary evidence rather
     than selecting only papers that support an initial idea.
   - Read the relevant full-text sections of key papers to understand their
     questions, assumptions, methods, evidence, and limitations. Download
     accessible key sources to `problems/<problem_id>/idea/literature/papers/` for reuse and record
     their paths; complete online text is also acceptable. Downloading or
     registering a paper does not count as reading.
   - Incorporate the background and relevant reading findings into the
     context and motivation of `problems/<problem_id>/idea/problem.md`, citing Paper IDs.
     Mark partial reading and uncertainty; do not use abstracts alone as
     decisive evidence or treat an unsuccessful search as proof of a gap.

   If evidence selection or coverage requires a human decision, use the
   [IAI L1](../iai-l1-core-module/SKILL.md).
   Supply `steering_context` describing the evidence-selection decision, this `owner_skill`, a stable
   `request_id`, problem ID, registry path, displayed Paper IDs, proposed
   selection/rationales and unresolved themes; activate only `iai-l1-core-module`.
   L1 selects the planner; this stage does not name or activate an L2 skill.
   Resume this stage after the helper loop. Apply validated decisions using
   the existing paper template and filling guide; preserve unmentioned papers,
   excluded sources and their provenance. Do not replace reading or readiness
   checks with user approval or create a second literature registry.

3. **Formulate and refine the research problem.**

   - Combine the literature findings with user intent to specify the context,
     motivation and preliminary gap, a bounded problem statement, objectives,
     observable success criteria, and open questions. Keep formalization
     optional and avoid committing to a concrete method.
   - Check that the problem is well-scoped, evidence-grounded, and evaluable
     within known constraints. Revisit searches and reading when needed;
     identify gap claims for validation in Solution Survey. Request missing
     information when it materially affects scope or feasibility.
   - Write `problems/<problem_id>/idea/problem.md` and register its summary and `problem_path` in
     `problems.json`; initialize `survey_path` and `review_path` to `null` for a new problem.
     Register future problems as `pending` and the current target as `active`;
     preserve other entries and existing paths, following the
     [problem filling guide](references/problem-template-filling-guide.md) and
     [Evidence and Artifact Contract](#evidence-and-artifact-contract).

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

Use the following templates for the registered artifacts. Scientific outputs
belong under `<workspace>/problems/<problem_id>/`; reuse existing literature and background on
re-entry. Background evidence in the Problem Specification and progress reporting are maintained as
specified in Workflow and Progress Reporting.

| Artifact | Template and format |
|---|---|
| `problems/<problem_id>/idea/literature/paper.json` | Use [papers.template.json](templates/papers.template.json) and the [literature filling guide](references/literature-template-filling-guide.md). The `papers` array contains only selected, verified, deduplicated papers with stable IDs. Remove the template marker; populate bibliographic fields from sources and use `null` for unavailable optional values. |
| `problems.json` | Use [research_problem.template.json](templates/research_problem.template.json) and the [problem filling guide](references/problem-template-filling-guide.md). Each entry in `problems` requires `id`, `description`, `problem_path`, `survey_path`, `review_path`, and `status`; preserve any additional fields. Set `survey_path` and `review_path` to `null` for new problems. Lifecycle status starts `pending`; the current target is `active`. Preserve other entries. Readiness decisions stay in `idea_review.md`. |
| `problems/<problem_id>/idea/problem.md` | Use [problem.template.md](templates/problem.template.md) and the problem filling guide. Store it in the target problem's `idea/` directory and register its workspace-relative `problem_path`. Cite literature using registered Paper IDs such as `[P1]` or `[P1, P3]`; cite evidence artifacts for non-literature observations. |

All populated local paths must be relative to the workspace and point to
existing files. Set `full_text_path` to `null` when no local source is saved.
Refine an unfinished problem in place; when replacing a handed-off problem,
append a new ID and preserve the previous record and document. This stage does
not create a separate downstream workspace.

[`scripts/validate_completion.py`](scripts/validate_completion.py) selects the
single active problem from `problems.json` and checks its required fields,
workspace-relative paths, and `idea/literature/paper.json`. It checks registry
identity/status structure without validating historical problem artifacts.
Extra fields and null/empty optional paths remain allowed; no active problem
fails validation. Markdown quality remains the Readiness Check's responsibility.

### Output File Structure

```text
<workspace>/
├── problems.json                               # problem index: id, description, problem_path, survey_path, review_path, status
├── problems/
│   └── <problem_id>/                           # research artifacts for the target problem
│       └── idea/                                               # problem formulation, survey, readiness, and literature
│           ├── problem.md                                      # Problem Specification and background evidence
│           └── literature/
│               ├── paper.json                                  # selected paper registry for this problem
│               └── papers/
│                   └── <paper_id>.pdf                          # downloaded full texts, when available
└── progress/
    └── current.json                            # accumulated progress report
```

User instructions, environment records, and prior assessments are inputs
described in Inputs, not outputs of this stage.

## Termination Conditions

Complete this skill only when all of the following hold:

- **Broad investigation:** searches cover the relevant terminology, major
  research threads, foundational and recent work, and differing perspectives.
  The investigation includes evidence that could challenge the proposed
  motivation, rather than only support an initial idea. Material coverage gaps
  affecting problem formulation have been followed up through additional
  searches or reference tracing. Coverage is sufficient to understand the
  topic and motivate a preliminary problem; exhaustive solution comparison
  and final gap validation belong to Solution Survey.
- **Actual literature reading:** the agent has retrieved and read relevant
  full-text sections of key foundational, representative, and problem-defining
  works. It can explain their questions, assumptions, approaches, evidence,
  findings, and limitations in the background evidence in the Problem Specification with Paper ID citations.
  Search snippets, a bibliography, downloaded files, or generic summaries alone
  do not establish reading. Abstract-only or partial access is explicitly
  marked and is not the sole basis for a decisive claim; unresolved evidence
  needs material to the problem have been addressed.
- **Grounded synthesis:** `problems/<problem_id>/idea/problem.md` reflects the
  consulted literature, including important differences, contrary findings,
  and uncertainties. It explains why the proposed problem is worth investigating
  without presenting a provisional gap as established novelty.
- **Problem readiness for survey:** the specification is well-scoped, aligned
  with user intent and known constraints, and evaluable through observable
  evidence of success or failure. It includes a concise problem statement,
  objectives, success criteria, and open questions for Solution Survey.
  A hypothesis or mathematical formulation is optional; a concrete solution
  is not required and must not be prematurely fixed.
- **Artifact completeness:** the selected paper registry, background evidence in the Problem Specification,
  problem index, and referenced Problem Specification exist and are consistent.
  JSON fields satisfy the templates; populated local paths are
  workspace-relative and resolve to files. The problem document is stored under
  its ID directory, its summary matches the index, and literature citations resolve to
  registered Paper IDs. Historical records and IDs are preserved, and there
  are no unfinished placeholders. Progress Reporting is updated.

Do not complete while material literature gaps remain, key claims rely on
unread or unavailable sources without adequate corroboration, the problem
cannot be evaluated, user requirements have been silently changed, or required
artifacts are missing or inconsistent.

## Stage Routing

Follow `{SKILL_DIR}/../auto-research/references/handoff-message-generation-guide.md`
and use `{SKILL_DIR}/../auto-research/templates/handoff-message.template.json`
to submit `decision`, `next_stage`, and `reason` through `deactivate_skill`.
Only `ACCEPT` is allowed in this stage and runs its structural completion
checks. After approval, call `activate_skill` with the approved target, or
`null` to finish.

1. **Resolve formulation issues here.** Keep this stage active while material
   search, reading, synthesis, or problem-definition issues remain. These
   activities belong to this merged stage; the M1 review loop is owned by
   Research Readiness Check.
2. **Respect the workflow plan.** Read `<workspace>/workflow_plan.json` and
   advance to the next uncompleted selected stage, normally
   `research-solution-survey`. Use canonical skill names without numeric
   directory prefixes; if no selected stage remains, finish the workflow.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | `next_stage: next uncompleted selected stage` — broad investigation and actual literature reading support a grounded, bounded, evaluable problem, with its specification and registries ready for solution survey. |

## Additional Guidance

- Adapt search depth to the task and available resources. Sufficient breadth
  and understanding matter more than an arbitrary paper count.
- Keep preliminary gap claims and unresolved evaluation choices explicit for
  Solution Survey; do not invent precision or claim novelty prematurely.
