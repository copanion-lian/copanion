# Paper Review Report Template Filling Guide

Store artifact paths relative to the workspace root, without absolute paths or a literal
`<workspace>` prefix. Links to skill resources remain skill-relative.

## `paper-review-report.template.md`

**Output:** The registered `review_path`, such as
`problems/<problem_id>/paper/reviews/paper/introduction.md`; use
`problems/<problem_id>/paper/reviews/paper/overall.md` for overall.

Name the file after the chapter using a stable filesystem-safe form, such as `related-work.md`
for Related Work. Reuse the registered path on later rounds.

Use [the report template](../templates/paper-review-report.template.md). Fill the metadata and
tables with actual findings. `Current Issues` and `Previous Solved Issues` each contain
`Manuscript Review` and `Presentation Review` tables. Keep instructions and examples in this
guide; the report contains headings and registration tables only. Replace or remove the
illustrative rows in the template and use verified locations for actual findings. Leave tables
empty when there are no entries.

| Field | How to fill it |
|---|---|
| `Review ID` | Copy `review_id` from this target's registry record. |
| `Section` | Copy `section` from the same record. |

All issue tables use the same four columns:

| Field | How to fill it |
|---|---|
| `Status` | Use `active`, `solved`, or `dismissed` according to the lifecycle below. |
| `Issue` | Describe the specific problem, missing required content element or visual, or useful improvement and its effect on the reader. Identify the unmet learning-table row by its table heading and Learning aspect. |
| `Evidence Location` | Prefer verified current LaTeX lines, such as `problems/<problem_id>/paper/main.tex:120–128`, or the actual included `.tex` file and lines. For figure/table coverage issues, identify captions, inclusion commands, registry entries, and asset paths. Add evidence entries, note criteria, or reference-paper IDs and section/figure locations when needed to support the finding. |
| `Improvement` | Specify the revision and expected benefit. Prefer repairs using existing evidence. If the experiment plan is inadequate, state the evidence gap and concrete planning changes for Experiment Design; do not execute experiments during review. |

## Issue status and history

| Status | Meaning | Location |
|---|---|---|
| `active` | A current issue requiring action or further verification. | `Current Issues` |
| `solved` | The requested repair was implemented and verified. | `Previous Solved Issues` |
| `dismissed` | Verification establishes that no repair is needed; record the rationale and evidence. | `Previous Solved Issues` |

On re-entry, refresh active issues and add new findings. Move a verified repaired issue to the
matching historical table with `solved`; move a verified issue requiring no action there with
`dismissed`. Preserve the original problem and requested improvement, appending the actual
resolution or dismissal reason and verification evidence. Retain earlier evidence locations as
historical context and label current verification locations clearly. If an issue recurs, move
its row back to `Current Issues` with `active` and preserve its prior resolution. Reuse matching
rows rather than duplicating the same issue.

Dismiss an issue only when verification establishes that the manuscript meets its applicable
learning-note criteria or the finding was factually incorrect. An unresolved evidence gap or
inability to implement a necessary repair remains `active` and follows the applicable upstream
route. These are issue-row states; the review registry continues to use `active` and `closed`
for the entire report.

Read the source with line numbers; do not guess or reuse stale locations. When no direct LaTeX
location exists, give the relevant asset or record path, and explain why a source line cannot be
supplied.

## Figure functions and missing elements

Verify reference observations using the cited sections and figure captions. Check every
non-statistical element in `Overall` and the active section table; for overall review, repeat
this for all sections and assess whole-manuscript expression, coherence, and scientific support.
Register findings directly in the issue tables, citing the affected learning row, reference
source, and actual manuscript locations in `Evidence Location`. Record content, naming,
claim-support, or evidence-mapping issues under `Manuscript Review`; record missing visual
functions, inclusion, and table coverage issues under `Presentation Review`. Give concrete,
evidence-grounded improvements with their expected scientific or reader benefit.

For Introduction, Method, and Experiments, verify the retained `Figures: count and purpose` row
and the learned visual elements. Section-local counts and arrangements are context, not quotas;
exact numeric matching is not required. Check the visual functions and other substantive
elements for presence and fulfillment. Check venue page/word limits separately as binding
submission requirements. Use source text, captions, registries, asset paths, and plotting code;
rendered image inspection and visual-quality comparison are not required.

Check that the manuscript implements the learned substantive elements and functions. Missing
coverage blocks acceptance and returns the target to Paper Draft for revision. Preserve
reference facts; Review does not rewrite notes to make the manuscript pass. For fulfilled rows,
also assess concrete improvements in expression and scientific explanation.

For an absent element, cite the learning-table heading/aspect and its verified note lines, the
relevant plan requirement, and the current LaTeX section boundary or proposed insertion
location. Add the PDF section/page region where useful. Explain that the required element is
absent; do not invent a figure number or source line for something that does not exist.
Recommend the specific text, equation, figure, or table needed using the available artifacts and
evidence.

For example, if a Method criterion requires a component equation and an architecture diagram, a
readable qualitative description does not fulfill either requirement. Record the missing
equation in Manuscript Review and the missing diagram in Presentation Review, with concrete
repairs. A result table does not automatically fulfill a criterion requiring a trend plot.

If evidence is insufficient, describe the boundary and applicable repair or Experiment Design
route instead of requesting fabricated content.

## Improvement standard and infeasible changes

Give concrete, evidence-grounded optimization suggestions and their expected benefit. Treat
learned completion criteria as a baseline for assessing quality. Even when an element meets
them, check whether useful content can be added, the explanation can be clearer, or a missing
figure/table function could strengthen it. For example, a correct method description may benefit
from clearer design rationale or an equation tied to the actual implementation; a complete
result table may benefit from a supported trend analysis or a plot that exposes the comparison
more clearly. Seek meaningful improvements in scientific explanation, analysis, and presentation
beyond the existing standards. Ground them in the manuscript, references, learned criteria, and
available evidence, selecting changes with a clear scientific or reader benefit.

On re-entry, check the updated manuscript and refresh the findings. Seek further useful
optimization opportunities and offer concrete, evidence-grounded suggestions. Evidence gaps
requiring a changed experiment plan use the workflow's Experiment Design route. Do not fabricate
results, equations, or visuals to satisfy an infeasible request.
