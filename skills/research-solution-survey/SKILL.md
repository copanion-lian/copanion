---
name: research-solution-survey
description: >
  Analyze existing solutions to a formulated research problem, build a
  mechanism-based taxonomy, assess the research gap, and propose grounded
  candidate solutions for subsequent method design.
auto_activate: false
parent_skill: auto-research
on_complete: validate_completion.py
completion_evidence:
  - problems/*/idea/literature/paper.json
  - problems.json
  - problems/*/idea/solution_survey.md
---

# Research Solution Survey

## Goal

Develop an evidence-grounded understanding of existing solution approaches to
the formulated research problem. Organize methods into a coherent taxonomy,
compare their mechanisms, assumptions, limitations, and trade-offs, and assess
whether the preliminary research gap remains valid. Identify research
opportunities and feasible candidate solutions for Method Design
without committing to a specific algorithm or implementation.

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

Review the problem currently being researched, identified by the handoff or
explicit task context, and locate its entry in the index. Verify that the ID and
specification agree; do not infer the target from array order or review status.
If the target is ambiguous, resolve it before changing artifacts. On re-entry,
read available Readiness Check or downstream feedback through its actual
artifact references. A completed solution survey is not required as input.

## Workflow

Select the problem identified by the handoff or task context and set its
`problems.json` status to `active` before work or validation. Keep exactly one
active problem; review decisions remain in `idea_review.md`. Lifecycle states
are `pending`, `active`, `revise`, `completed`, and `discarded`.

1. **Understand the problem and investigate relevant solutions.**

   - Read the Problem Specification, user requirements, background in the specification, and known
     constraints. Identify the objectives, success criteria, preliminary gap
     claims, and open questions that the survey must examine.
   - Reuse existing papers and reading findings. Further paper searches are
     allowed whenever the survey needs evidence on competing approaches, key
     mechanisms, recent developments, or missing solution families. Follow
     references and fill coverage gaps as they emerge during comparison.
   - Screen, verify, and deduplicate newly found papers. Every paper retained
     as research evidence must be registered in
     `problems/<problem_id>/idea/literature/paper.json` using
     [papers.template.json](templates/papers.template.json) and the
     [literature filling guide](references/literature-template-filling-guide.md).
     Reuse existing Paper IDs and entries; do not create another library.
   - Read relevant full-text sections of representative and decisive works to
     understand their mechanisms, assumptions, evidence, and limitations.
     Download accessible key sources to
     `problems/<problem_id>/idea/literature/papers/<paper_id>.pdf` and record the
     workspace-relative path in the matching entry's `full_text_path`.
     Online full text is acceptable; use `null` when no local copy is saved.
     Cite registered Paper IDs in the survey. Mark partial access and avoid
     decisive claims based only on abstracts; downloading or registration
     alone does not count as reading.

2. **Build the solution landscape and assess the research opportunity.**

   - Group solutions by technical mechanism or core idea, based on the papers
     actually read. Explain representative methods and relationships between
     families; a chronological paper list is not a solution taxonomy.
   - Compare mechanisms, assumptions, applicability, strengths, limitations,
     and trade-offs against the problem's objectives and success criteria.
     Distinguish directly comparable results from those with different data,
     settings, budgets, or evaluation protocols. Do not infer superiority from
     incompatible headline numbers.
   - Test the preliminary gap against the strongest relevant existing work.
     State whether it remains meaningful, needs qualification, or is already
     resolved under the specified scope. Separate supported limitations from
     unknowns due to incomplete evidence; follow up material coverage gaps.
   - Identify opportunities supported by this analysis, including unresolved
     trade-offs, transferable mechanisms, possible combinations, and testable
     research hypotheses. Do not manufacture a gap to justify an initial idea.

   When a material evidence-selection or coverage choice needs human input,
   use [IAI L1](../iai-l1-core-module/SKILL.md).
   Supply `steering_context` describing the evidence-selection decision,
   `owner_skill: research-solution-survey`, stable `request_id`, problem ID,
   registry path, displayed Paper IDs, proposed choices, rationale and unresolved
   themes; activate only `iai-l1-core-module` and follow its helper transitions.
   L1, not this stage, selects the planner.
   Resume this stage and apply only validated decisions using its existing
   templates and filling guides. Keep unmentioned papers and exclusion
   provenance; do not delete sources, create a parallel library, treat dismissal
   as approval, or let human preference override scientific evidence.

3. **Propose candidate solutions to the research problem.**

   - Propose a small set of distinct candidate solutions. For each, identify
     the limitation it addresses, explain how its proposed mechanism could
     meet the research objectives, and cite the existing work supporting it.
     State what changes relative to existing solutions, the expected benefits
     and trade-offs, and whether it fits the user's environment and constraints.
   - Explain the key uncertainty or failure risk for each solution and what
     evidence could support or refute its expected benefit. Compare the
     candidates against the problem's success criteria without forcing a
     unique winner. Leave exact algorithms, loss functions, update rules,
     and implementation details to Method Design. Leave datasets, baselines,
     metrics, settings, and experiment protocols to Experiment Design.
   - Write `problems/<problem_id>/idea/solution_survey.md` using the
     [survey filling guide](references/solution-survey-filling-guide.md) and
     [Evidence and Artifact Contract](#evidence-and-artifact-contract).
     When the report is complete, register its workspace-relative path as
     `survey_path: problems/<problem_id>/idea/solution_survey.md` in the target
     entry of `problems.json`. Preserve `problem_path`, `review_path`, `status`, and other entries.
     This means the survey is complete, not that readiness or novelty has passed.
   - If existing work resolves the problem or the definition needs substantive
     revision, record the evidence and route back to Problem Formulation.
     Do not force candidate solutions for an invalidated problem or silently
     rewrite the Problem Specification to preserve an approach.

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

| Artifact | Template and format |
|---|---|
| `problems/<problem_id>/idea/solution_survey.md` | Use [solution_survey.template.md](templates/solution_survey.template.md) and the [survey filling guide](references/solution-survey-filling-guide.md). One report per problem contains taxonomy, comparative analysis, gap assessment, research opportunities, candidate solutions, and the handoff conclusion. No separate solution registry is required. |
| `problems/<problem_id>/idea/literature/paper.json` | Extend the existing problem-specific registry using [papers.template.json](templates/papers.template.json) and the [literature filling guide](references/literature-template-filling-guide.md). Register every paper retained as research evidence; preserve IDs and verified metadata. Store downloaded full texts under `idea/literature/papers/<paper_id>.pdf` inside the problem directory and record workspace-relative paths in `full_text_path`. |
| `problems.json` | Preserve `id`, `description`, and `problem_path`. Register the completed report in `survey_path` as `problems/<problem_id>/idea/solution_survey.md`; preserve `review_path`, `status`, and other entries. Use the [problem index template](../research-problem-formulation/templates/research_problem.template.json) for field structure and the [problem filling guide](../research-problem-formulation/references/problem-template-filling-guide.md) for field meanings. New problems start with null `survey_path`/`review_path` and `pending` status. Keep the current problem active through checks; readiness decisions stay in `idea_review.md`. |

All local paths are relative to the workspace and resolve to existing files.
Store the survey in the target problem's `idea/` directory. Cite literature using registered
Paper IDs such as `[P1]` or `[P1, P3]`; source names or URLs alone do not replace
IDs. Cite traceable artifacts for non-literature observations.

Update only the target problem's `survey_path`. Preserve historical problem
records, reports, existing `review_path`, and review decisions; report changed conclusions
for Readiness Check to reassess. A completed survey remains registered when
routing back for refinement; Problem Formulation owns the replacement
specification and its new problem record.
This stage reuses the existing problem directory and does not implement candidate methods.

[`scripts/validate_completion.py`](scripts/validate_completion.py) checks basic
IDs and lifecycle statuses in `problems.json`, then required fields and populated
workspace-relative paths for the single `active` problem and its paper registry.
No active problem or multiple active problems fail validation. Historical
problem artifacts are outside this structural check.

### Output File Structure

```text
<workspace>/
├── problems.json                               # problem index: id, description, problem_path, survey_path, review_path, status
├── problems/
│   └── <problem_id>/                           # research artifacts for the target problem
│       └── idea/                                               # problem formulation, survey, readiness, and literature
│           ├── problem.md                                      # Problem Specification and background evidence
│           ├── solution_survey.md                              # existing solutions, gap assessment, candidate solutions
│           └── literature/
│               ├── paper.json                                  # selected paper registry for this problem
│               └── papers/
│                   └── <paper_id>.pdf                          # downloaded full texts, when available
└── progress/
    └── current.json                            # accumulated progress report
```

## Termination Conditions

Complete the investigation only when all of the following hold:

- **Solution coverage and reading:** major relevant mechanism families,
  representative methods, close competitors, and recent work have been
  investigated. Decisive sources have actually been read in relevant full-text
  sections, and material evidence gaps have been addressed. Registration or
  downloading alone does not count as reading.
- **Landscape understanding:** the taxonomy and comparison explain how the
  methods address this problem, their relationships, conditions, limitations,
  and trade-offs. Claims cite registered Paper IDs and acknowledge incompatible
  evaluations, contrary findings, and partial access.
- **Gap assessment:** the preliminary gap is explicitly examined against
  existing solutions. The conclusion explains whether the research opportunity
  remains meaningful or why formulation must be revised; missing evidence is
  not presented as proof of novelty.
- **Next exploration:** a viable problem has a small set of grounded candidate
  approaches with mechanism explanations, feasibility, risks, and testable
  expectations. An invalidated problem instead has an evidence-based refinement
  conclusion; candidates need not be invented merely to complete the report.
- **Artifacts:** the report matches the target problem ID, the problem-specific registry
  contains its cited sources, `survey_path` is registered and resolves to the
  completed report, local paths resolve, registry updates follow the
  contract, and progress is current. There are no unfinished placeholders.

Do not advance while key solution families or decisive readings are missing,
the comparison is just a paper list, gap claims lack evidence, or a viable
problem has no justified exploration direction. A well-supported finding that
the gap is invalid is a legitimate survey outcome and must be routed for revision.

## Stage Routing

Follow `{SKILL_DIR}/../auto-research/references/handoff-message-generation-guide.md`
and use `{SKILL_DIR}/../auto-research/templates/handoff-message.template.json`
to submit `decision`, `next_stage`, and `reason` through `deactivate_skill`.
Use only `ACCEPT` or `REFINE` as permitted below. ACCEPT runs structural
completion checks; REFINE validates the return route without marking the
stage completed. After approval, call `activate_skill` with the approved
target, or `null` to finish.

1. **Resolve survey issues here.** Fill missing solution evidence and reading,
   improve comparisons, and revise candidate solution analysis before routing
   away. Return upstream only when the Problem Specification needs change.
2. **Choose the route from the findings.** ACCEPT advances a viable problem
   with a completed survey. REFINE returns to `research-problem-formulation`
   when existing solutions or constraints require revising or replacing the
   problem. Preserve the survey and explain the required change without
   silently changing user intent.
3. **Respect the workflow plan.** Use only selected canonical stages from
   `<workspace>/workflow_plan.json`. ACCEPT advances to the next uncompleted
   selected stage, normally `research-readiness-check`. If the required return
   target is not selected, record the unresolved routing need for the parent
   workflow rather than treating it as resolved.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | `next_stage: next uncompleted selected stage` — the solution landscape is understood, the opportunity remains meaningful, and candidate solutions are grounded and feasible. Normally advance to Research Readiness Check. |
| `REFINE` | `next_stage: research-problem-formulation` — the survey shows that the problem's scope, gap, objectives, or success criteria need revision, or trustworthy evidence requires a replacement problem. Preserve the report as evidence; Problem Formulation owns specification changes and any new problem ID. |

## Additional Guidance

- Build the taxonomy from actual technical mechanisms; do not impose a preset
  categorization or confuse publication order with solution relationships.
- Keep candidate solutions at the level of ideas, expected mechanisms, and
  risks. Concrete algorithms and implementation choices belong to Method Design.
