# Readiness Assessment Filling Guide

Use [review.template.md](../templates/review.template.md) to write a concise,
evidence-grounded review. Store local paths relative to the workspace.

## Assessment artifact

**Output:** `problems/<problem_id>/idea/idea_review.md`.

Review the problem currently being researched. Read the Markdown documents at
its registered `problem_path` and `survey_path`; they are the primary review
objects. Create the initial report when `review_path` is null, or update the
existing registered report with this round's findings and the resolution of
earlier issues.

| Section | How to fill it |
|---|---|
| Target Problem | Record the target ID, `problem_path`, and `survey_path` from root `problems.json`; briefly state the objective and user constraints. |
| Research Problem Check | Assess user alignment, scope, motivation, assumptions, gap, and success criteria. Check breadth of supporting investigation and actual reading. Under Required Improvements, identify formulation changes and evidence needed to resolve each issue. |
| Solution Survey Check | Check major mechanism families, strongest competitors, recent work, alternatives, and contrary evidence; explain material omissions. Verify actual reading, comparisons, gap validation, and candidate solutions. Under Required Improvements, specify missing sources, readings, or analyses and how to address them. |
| Overall Check | Check consistency across the problem and survey, overall coverage and reading depth, and readiness for Method Design. Recheck earlier findings. Give `revise`, `pass`, or `discarded` with reasons; prioritize improvements with their owning skill, action, and resolution evidence. |

Cite registered Paper IDs from the target problem's `idea/literature/paper.json`,
such as `[P1, P3]`, and traceable artifacts for non-literature evidence.
Do not treat paper counts, downloaded PDFs, or registry completeness as proof
of adequate investigation. Missing material evidence prevents a pass. Assess
research readiness without requiring a finished algorithm or experiments.
Replace template comments with substantive content; reference the specification
and survey rather than copying them. Retain still-relevant earlier findings.

## Problem index registration

Use the shared [problem index template](../../research-problem-formulation/templates/research_problem.template.json).
After creating or updating the assessment, register its workspace-relative
`review_path` (normally `problems/<problem_id>/idea/idea_review.md`) in the current problem's entry of
`problems.json`, for any completed decision. Preserve `id`,
`description`, `problem_path`, `survey_path`, and other problem entries.
Keep the target problem `active` while writing the review and running ACCEPT
checks. Record `pass`, `revise`, or `discarded` in the report, not as an immediate
JSON status change. After the handoff is approved:

- ACCEPT with report decision `pass`: change `active` to `completed`.
- REFINE with decision `revise`: change `active` to `revise`; the owning M1 stage
  changes it back to `active` when repairs begin.
- REFINE with decision `discarded`: set `discarded` and preserve history.

The index uses `pending`, `active`, `revise`, `completed`, and `discarded`.
New problems start `pending`; keep exactly one active problem in M1. Continue a
reviewed problem in the same directory; do not copy snapshots.
For `discarded`, retain the record and artifacts, explain the abandonment, and
use `REFINE` to return to Problem Formulation for a replacement with a new ID. Missing
literature evidence alone calls for `revise`, not abandonment.

## Consistency check

The review identifies the correct problem, its verdict agrees with its evidence,
the index remains `active` during completion validation and its approved final
status follows the lifecycle rules above. `review_path` is
workspace-relative and points to the written assessment.
No template comments or unfinished placeholders remain.

The structural checker selects the single `active` problem from `problems.json`.
It checks registry ID/status structure and only that problem's required fields
and populated workspace-relative paths. Historical details and artifacts are
excluded; absence of an active problem fails validation. It does not assess
report content. A registered report and recorded decision are required by the
workflow; set the final lifecycle status only after approved handoff.
