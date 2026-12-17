# Solution Survey Filling Guide

## Path convention

All local paths in reports and registry fields are relative to the research
workspace, not the skill or report directory. Use `problems/D1/idea/problem.md` and
`problems/D1/idea/solution_survey.md`; do not use absolute paths, `~`, `<workspace>`
placeholders, or paths escaping the workspace. Populated file paths must exist.
Web URLs remain URLs; resource links in this guide remain skill-relative.

## `solution_survey.template.md`

**Output:** `problems/<problem_id>/idea/solution_survey.md`.

Place `idea/solution_survey.md` under the target problem ID directory. Reuse the problem-specific paper library;
cite all literature through registered Paper IDs, for example `[P1, P3]`.
Register newly used papers before citing them. Replace template comments with
substantive analysis and mark unresolved evidence or partial reading explicitly.

| Section | Content |
|---|---|
| Target Problem | Specification path, central objective, and relevant constraints; avoid repeating background. |
| Existing Solutions | Mechanism-based categories, representative solutions and comparisons, remaining limitations, and whether the preliminary gap holds. Cite Paper IDs and qualify incompatible evaluations. |
| Candidate Solutions | A small set of solutions with targeted limitations, core ideas, evidence, benefits, feasibility, risks, and validation needs; briefly compare alternatives. Explain their absence if the problem is invalidated. |
| Survey Conclusion | Whether to proceed or return for formulation revision, the evidence-based reason, and outstanding questions. |

Candidate solutions do not require complete method specifications. Do not require equations, exact
algorithms, implementations, or experiment protocols. Comparative analysis
should address the actual problem rather than repeat topic-level background.

## Shared registry updates

Follow the [literature filling guide](literature-template-filling-guide.md)
when extending `problems/<problem_id>/idea/literature/paper.json`; preserve stable IDs and metadata.
Saved sources use workspace-relative `full_text_path`; unsaved sources use `null`.

After completing the report, register
`survey_path: problems/<problem_id>/idea/solution_survey.md` in the target entry of
`problems.json`. Preserve other records, IDs, descriptions, `problem_path`, and
`review_path`, and `status`. Use the [problem index template](../../research-problem-formulation/templates/research_problem.template.json)
for the shared field structure. `status` uses the shared lifecycle: `pending`, `active`, `revise`, `completed`,
or `discarded`. Set the target problem active when starting or repairing the
survey and keep it active through completion checks and the readiness handoff.
Preserve other problems' lifecycle states; review decisions stay in the report.
Registration records the survey artifact, not approval of the research gap.
On re-entry, surface changed conclusions for Readiness Check to reassess;
Problem Formulation owns replacement specifications and their new records.

## Final consistency check

- The report is linked to the correct problem and examines its objectives.
- Taxonomy, comparison, gap assessment, and candidates form an evidence chain.
- Literature citations resolve to problem-specific Paper IDs; decisive sources were read.
- The conclusion distinguishes completed investigation from readiness approval.
- The target entry's `survey_path` points to the completed report; local paths
  resolve and the report contains no unfinished placeholders.

Paper IDs are resolved within the target problem's `paper.json`. The two
stages reuse that same registry. When reusing papers for a replacement problem,
copy relevant verified entries with their IDs and keep workspace-relative
source paths valid; do not duplicate downloads unnecessarily.
