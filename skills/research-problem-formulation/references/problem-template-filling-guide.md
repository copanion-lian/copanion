# Research Problem Template Filling Guide

## Path convention

All local paths in output records and reports must be relative to the research
workspace, not to the JSON file, skill folder, or problem directory. For example,
use `problems/D1/idea/problem.md` or `problems/D1/idea/literature/papers/P1.pdf`. Do not use absolute
paths, `~`, a literal `<workspace>` prefix, or paths that escape the workspace.
Every populated local file path must refer to an existing file. Use `null` for
`full_text_path` when no local full text is saved. Web URLs remain URLs; links
to templates in this guide remain relative to the skill resource directory.

## `research_problem.template.json`

**Output:** `problems.json`

The `problems` array indexes the research problems. Each entry requires these
six fields; preserve any additional fields:

| Field | How to fill it |
|---|---|
| `id` | Stable, unique problem ID, such as `D1`. |
| `description` | Concise natural-language summary of the problem and scope, consistent with the referenced Problem Statement. |
| `problem_path` | Workspace-relative path to the Problem Specification, such as `problems/D1/idea/problem.md`. |
| `survey_path` | Set to `null` for a new problem. Solution Survey registers `problems/<problem_id>/idea/solution_survey.md` after completing the report; preserve existing registered paths. |
| `review_path` | Set to `null` for a new problem. Research Readiness Check registers `problems/<problem_id>/idea/idea_review.md` after writing its assessment, for any completed review decision. |
| `status` | Lifecycle: `pending`, `active`, `revise`, `completed`, or `discarded`. New records start `pending`; set the current problem `active` before work and Python validation. Review decisions remain in `idea_review.md`. |

Problem Formulation creates the specification and its `problem_path`.
Solution Survey registers `survey_path` after completing the survey;
Research Readiness Check registers `review_path` after writing its assessment.
Keep exactly one problem `active` while working through M1. Formulation and
Survey keep it active through their completion checks and forward handoffs.
Readiness Check records its decision in `idea_review.md` and keeps the problem
active during ACCEPT checks. After an approved ACCEPT, set `completed`; after
an approved REFINE, set `revise` or `discarded` according to the report. Start
repairs by changing the handed-off problem from `revise` to `active`; revisiting
a completed problem also requires explicit reactivation.

The five statuses mean: `pending` not started, `active` current work/check target,
`revise` awaiting repairs, `completed` M1 work checked and ready for downstream
research, and `discarded` abandoned with history retained. Completion does not
mean the whole research project is finished. Review `pass` is not a JSON status;
new records no longer use null status. The checker reads basic registry structure
and validates detailed fields and paths only for the active problem; no active
problem or multiple active problems fail validation.
Preserve historical records and existing registered paths on re-entry.

Work on the problem currently being researched, identified by the handoff or
explicit task context. Array position and review status do not select the problem.
On the first invocation, allocate a stable ID for the new problem. If the target
is ambiguous, resolve it before changing records.
Refine an unfinished current problem in place. When replacing a previously
handed-off problem, use a new ID and preserve the earlier record and document.
Replace placeholders and keep the index valid JSON. Do not duplicate the full
specification in the index.

## `problem.template.md`

**Output:** `problems/<problem_id>/idea/problem.md`, referenced by the index entry's `problem_path`.

Place the output Markdown file in `problems/<problem_id>/idea/`: an entry with
`id: D1` must use `problem_path: problems/D1/idea/problem.md`. `problem.template.md` is the
reusable template name, not the output filename.

Write a structured natural-language Problem Specification. A research topic
identifies an area; this document identifies a bounded, evidence-grounded,
evaluable problem. Mathematical formalization is optional.

| Section | How to fill it |
|---|---|
| Research Context | Define the research object, setting, scope, and user constraints; include only necessary background. |
| Problem Motivation & Preliminary Gap | Explain the motivating limitation and its importance with evidence. Distinguish established findings from provisional gap claims to validate in Solution Survey. |
| Problem Statement | Describe what needs to be addressed in 1–3 sentences, without selecting a solution. |
| Research Objectives & Success Criteria | State the objective, constraints or trade-offs, and observable evidence of success or failure. Defer unjustified dataset, baseline, metric, and threshold choices. |
| Assumptions & Open Questions | Record unresolved definitions, assumptions, feasibility concerns, and questions for Solution Survey. |
| Formal Problem Definition (Optional) | Define variables, objectives, or constraints only when they clarify the problem. Omit if unnecessary; do not invent quantities or require formulas. |

- Cite literature with registered Paper IDs from `problems/<problem_id>/idea/literature/paper.json`,
  following [`papers.template.json`](../templates/papers.template.json):
  `[P1]` or `[P1, P3]`. Every ID must exist; author names or URLs alone do not
  replace IDs. Cite evidence artifacts for non-literature observations.
- Provide enough evidence to motivate investigation, without claiming a
  comprehensive solution comparison or validated novelty. Mark uncertain gaps
  for downstream checking; an unsuccessful search is not proof of a gap.
- Define what to investigate and how to judge success. Solution Survey compares
  approaches and validates the gap; Method Design specifies concrete mechanisms.
  Do not lock in a method here.
- Refine objectives and criteria as downstream evidence develops, keeping the
  document and index consistent. Remove comments and unfinished placeholders.

## Final consistency check

1. The current problem entry contains `id`, `description`, `problem_path`, `survey_path`, `review_path`, and `status`;
   IDs are unique, `problem_path` resolves to the specification, and every
   non-null `survey_path` and `review_path` resolve to the corresponding
   survey and readiness assessment files.
2. **Well-Scoped:** the research object, boundaries, and central objective are
   explicit and aligned with user intent and known constraints.
3. **Evidence-Grounded:** the motivation and key observations have traceable
   support. The preliminary gap is plausible, its uncertainty is explicit,
   and claims requiring validation are identified for Solution Survey. An
   exhaustive solution comparison or definitive novelty judgment is not required.
4. **Evaluable:** reasonable supporting and challenging evidence can be
   described for the objectives, even if detailed experimental choices remain open.
5. The Problem Statement is one to three sentences, and the surrounding
   sections provide its evidence, assumptions, and assessment criteria.
6. No specific method is prematurely fixed. Any optional formalization adds
   clarity without undefined quantities, invented measurements, or unsupported precision.
7. All literature citations use registered Paper IDs, and each ID resolves to
   an existing `paper.json` entry supporting the associated claim.
8. The index summary agrees with the document and no instructional comments or
   unfinished placeholders remain in the completed output.
