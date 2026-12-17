---
name: research-readiness-check
description: >
  Review the research problem and solution survey for user alignment,
  literature coverage, actual reading, gap validity, and readiness for method
  design. Record whether to revise, proceed, or discard the problem.
auto_activate: false
parent_skill: auto-research
on_complete: validate_completion.py
completion_evidence:
  - problems.json
  - problems/*/idea/idea_review.md
---

# Research Readiness Check

## Goal

Review the registered Markdown artifacts for the problem currently being
researched: its Problem Specification and solution survey. Assess whether the problem
is well-scoped, evidence-grounded, and evaluable; whether the literature
investigation is sufficiently broad and based on actual reading; and whether
the survey supports a meaningful opportunity and feasible candidate solutions.
Write an evidence-grounded review, register its path, and record `revise`,
`pass`, or `discarded` to guide the M1 revision loop and downstream research.

## Inputs

```text
<workspace>/
├── workflow_plan.json                          # selected stages
├── problems.json                               # problem index and registered artifact paths
├── user/
│   └── initial_instruction.md                  # authoritative task and requirements
├── env/                                        # available environment and constraints
└── problems/
    └── <problem_id>/                           # target problem workspace
        └── idea/                                               # problem formulation, survey, readiness, and literature
            ├── problem.md                                      # Problem Specification
            ├── solution_survey.md                              # existing solutions, gap assessment, candidate solutions
            ├── idea_review.md                                  # prior review, when present
            └── literature/
                ├── paper.json                                  # selected paper registry for this problem
                └── papers/
                    └── <paper_id>.pdf                          # downloaded full texts, when available
```

Review the problem currently being researched, identified by the handoff and
its entry in `problems.json`. Read the Markdown documents at its registered
`problem_path` and `survey_path`. On re-entry, read the existing report through
`review_path` and recheck unresolved findings. A previous review is not required
on the first invocation.

## Workflow

Select the problem identified by the handoff or task context and set its
`problems.json` status to `active` before work or validation. Keep exactly one
active problem; review decisions remain in `idea_review.md`. Lifecycle states
are `pending`, `active`, `revise`, `completed`, and `discarded`.

1. **Read the current problem's registered artifacts.**

   - Locate the current problem's entry in `problems.json` and read the actual
     Markdown content at `problem_path` and `survey_path`, together with the
     user requirements and available environment. The two documents are the
     primary review objects; registry summaries or file existence alone do not
     establish their quality. Missing or incomplete artifacts require revision.
   - Identify the objectives, scope, success criteria, preliminary gap, and
     candidate solutions in those documents. If `review_path` is populated,
     read the previous review before assessing the revised artifacts.
   - Consult the registered papers and relevant full-text sections to verify
     decisive claims and literature understanding. Distinguish actual reading
     from search snippets, abstract-only access, or downloaded but unread files.
     Recheck prior review findings against the revised artifacts.

2. **Check the Research Problem.**

   - Assess the Problem Specification registered at `problem_path`. Check
     alignment with user intent and environment constraints, clear
     boundaries, motivation, assumptions, and observable success criteria.
     Mathematical formalization is optional; a concrete method must not be
     fixed prematurely.
   - Check whether the supporting investigation covers relevant research
     threads, terminology, foundational and recent work, and contrary findings.
     Verify that key sources were read and actually support the motivation
     and preliminary gap. Identify unsupported claims, omitted perspectives,
     or unresolved definitions that affect the problem's validity.
   - Record this assessment and concrete improvements in the template's
     Research Problem Check section, citing Paper IDs and evidence. State
     what Problem Formulation must revise and what would resolve each issue.

3. **Check the Solution Survey.**

   - Assess the solution survey registered at `survey_path`. Check coverage
     of major technical mechanisms, representative methods,
     strongest direct competitors, recent developments, relevant alternative
     approaches, and negative or contrary evidence. Explain material omissions
     or exclusions; a large paper count does not establish comprehensive coverage.
   - Verify actual reading of decisive sources. Check whether comparisons
     explain assumptions, applicability, limitations, and trade-offs, qualify
     incompatible experiments, and test the gap against the strongest prior work.
     Assess whether candidate solutions are grounded, distinct, feasible, and
     accompanied by uncertainty and risks, without requiring finished algorithms.
   - Record this assessment and concrete improvements in the template's
     Solution Survey Check section. Name missing solution families, sources,
     readings, or comparisons and what Solution Survey must do to address them.

4. **Check overall readiness and register the review.**

   - Integrate the two assessments. Check consistency between the problem's
     scope, objectives, gap, and success criteria and the survey's comparisons,
     conclusions, and candidate solutions. Verify that the evidence chain can
     guide Method Design within the user's constraints.
   - Explicitly assess overall investigation breadth, reading depth, and
     unresolved evidence gaps. A pass requires both checks and their combined
     evidence to be adequate; strengths in one area do not offset material gaps
     in another. Recheck all previous unresolved findings.
   - Create `problems/<problem_id>/idea/idea_review.md` if no review is registered;
     otherwise update the report at the current problem's `review_path` with
     this round's assessment and the resolution of earlier findings. Use
     [review.template.md](templates/review.template.md) and the
     [review filling guide](references/template-filling-guide.md). In Overall
     Check, prioritize the required improvements, identify their owning skill,
     and state the evidence needed to resolve them. Follow the
     [Evidence and Artifact Contract](#evidence-and-artifact-contract).
   - Record `pass` when the problem and survey are ready; `revise` when a viable
     problem needs formulation or survey improvements; or `discarded` when
     trustworthy evidence warrants abandoning the problem. Missing evidence
     alone calls for `revise`.
   - After writing the report, register its workspace-relative `review_path`
     in the current problem's existing entry in
     `problems.json`. Preserve its ID, description, other artifact paths, and
     all other problem entries; keep the target active through ACCEPT checks.
     After approved ACCEPT set `completed`; after approved REFINE set `revise` or
     `discarded`. For `revise`, name concrete changes and the owning skill;
     for `discarded`, explain why bounded revision is insufficient and request
     a replacement problem while preserving the existing record and artifacts.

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
| `problems/<problem_id>/idea/idea_review.md` | Use [review.template.md](templates/review.template.md) and the [review filling guide](references/template-filling-guide.md). Create the initial report or update the existing report at `review_path`. Assess the Markdown documents registered at `problem_path` and `survey_path`, cite Paper IDs, and explain the decision, improvements, and resolution of earlier findings. |
| `problems.json` | Use the shared [problem index template](../research-problem-formulation/templates/research_problem.template.json) and [problem filling guide](../research-problem-formulation/references/problem-template-filling-guide.md). Register `review_path: problems/<problem_id>/idea/idea_review.md` and keep `status: active` during checks. After approved ACCEPT set `completed`; after approved REFINE set `revise` or `discarded`. Preserve `id`, `description`, `problem_path`, `survey_path`, and other entries. |

All local paths are workspace-relative and resolve to existing files. Cite
literature using registered Paper IDs such as `[P1]` or `[P1, P3]`. Problem
Formulation and Solution Survey own changes to the specification and paper
library; this stage records review findings and routes those changes upstream.
Retain discarded problems and their artifacts as history.

[`scripts/validate_completion.py`](scripts/validate_completion.py) selects the
single active problem. It checks registry identity/status structure, required
fields, and populated workspace-relative paths for that problem, excluding
historical details. No active problem fails validation. Report content and the
review decision are checked by this workflow, not the Python script.

### Output File Structure

```text
<workspace>/
├── problems.json                               # updated review_path and status
├── problems/
│   └── <problem_id>/
│       └── idea/                                               # problem formulation, survey, readiness, and literature
│           └── idea_review.md                                  # readiness assessment and decision
└── progress/
    └── current.json                            # accumulated progress report
```

## Termination Conditions

Finish the review only when all of the following hold:

- **Problem assessment:** user alignment, scope, motivation, gap, and success
  criteria have been examined with traceable evidence and explicit uncertainty.
- **Survey assessment:** coverage, actual reading, solution comparisons, gap
  validation, and candidate solutions have been assessed. A `pass` requires
  adequate breadth and understanding; missing material evidence is recorded
  as a concrete revision need, rather than treated as proof of novelty.
- **Overall assessment:** the two assessments are synthesized into a check of
  consistency, comprehensive evidence coverage, unresolved findings, and
  readiness for Method Design. Each material issue has a concrete improvement,
  owning skill, and evidence needed for resolution.
- **Actionable decision:** the report states `pass`, `revise`, or `discarded`
  with reasons. Revision findings identify the required work and owning skill;
  abandonment is supported by evidence and preserves the research history.
  Prior unresolved findings have been rechecked.
- **Artifacts:** the report identifies the correct problem, its Paper ID
  citations resolve to the registry, `review_path` points to the report, and
  the index stays active during checks and its final status is updated after approval. Progress is current and there are
  no unfinished placeholders.

Do not advance a problem whose review identifies unresolved material issues.
A completed review may legitimately require revision or discard the problem;
writing a report or passing structural checks does not establish readiness.

## Stage Routing

Follow `{SKILL_DIR}/../auto-research/references/handoff-message-generation-guide.md`
and use `{SKILL_DIR}/../auto-research/templates/handoff-message.template.json`
to submit `decision`, `next_stage`, and `reason` through `deactivate_skill`.
Use only `ACCEPT` or `REFINE` as permitted below. ACCEPT runs structural
completion checks; REFINE validates the return route without marking the
stage completed. After approval, call `activate_skill` with the approved
target, or `null` to finish.

1. **Resolve review issues here.** Correct unsupported findings, inconsistent
   decisions, or incomplete registration before routing away.
2. **Route from the recorded decision.** Map report decision `pass` to ACCEPT and
   report decision `revise` or `discarded` to REFINE. Keep the problem active
   during ACCEPT checks; after approval set `completed`, or after approved REFINE
   set `revise`/`discarded`, before activating the target. For `revise`, return to the skill
   owning the required changes. For `discarded`, return to Problem Formulation
   for a replacement problem while retaining the abandoned record and artifacts.
   Cite the review and explain the next action.
3. **Respect the workflow plan.** Use only selected canonical stages from
   `<workspace>/workflow_plan.json`. ACCEPT advances to the next uncompleted
   selected stage. If a needed upstream stage is not selected, record the
   unresolved routing need for the parent workflow rather than passing the problem.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | `next_stage: next uncompleted selected stage` — report decision `pass`; set `status: completed` after approved ACCEPT; the problem and survey are ready for downstream research in the same problem workspace. |
| `REFINE` | <ul><li>`next_stage: research-problem-formulation` — `status: revise` for scope, motivation, problem definition, or success criteria issues; `status: discarded` when the problem should be abandoned and replaced with a new ID.</li><li>`next_stage: research-solution-survey` — `status: revise`; solution evidence, reading, comparisons, gap validation, or candidate solution analysis needs improvement.</li></ul> |

## Additional Guidance

- Judge breadth and understanding from the evidence, not a fixed paper count,
  downloaded PDFs, or artifact presence alone.
- Distinguish provisional gaps and missing evidence from demonstrated reasons
  to abandon a problem. Consider contrary findings and the strongest existing
  solutions; future Method Design must not be assumed to repair an invalid gap.
- Review problem and survey readiness without choosing a concrete method or
  requiring mathematical formulas, implementations, or additional experiments.
