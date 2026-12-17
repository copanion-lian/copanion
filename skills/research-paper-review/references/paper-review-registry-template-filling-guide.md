# Paper Review Registry Template Filling Guide

Store artifact paths relative to the workspace root, without absolute paths or a literal
`<workspace>` prefix. Links to skill resources remain skill-relative.

## `paper-review-registry.template.json`

**Output:** `problems/<problem_id>/paper/reviews/paper_review.json`

Use [the registry template](../templates/paper-review-registry.template.json). Keep one record
per chapter or `overall`. Reuse its ID and report path on re-entry; create a new record only
when the target is not yet registered.

| Field | How to fill it |
|---|---|
| `template` | Remove this field from the completed output. |
| `reviews` | Array of current review records, one per chapter or overall. |
| `reviews[].review_id` | Assign a stable, unique review ID, such as R1 or R2; retain it when updating the same target. |
| `reviews[].status` | Use `active` while reviewing or when unresolved content/functional-coverage issues or experiment-plan changes remain. Use `closed` when the target meets applicable content and functional-coverage requirements. Reopen as `active` if later changes invalidate acceptance. |
| `reviews[].section` | Copy the active entry's `name` from `main_text[]` or `appendix[]` in `problems/<problem_id>/paper/writing_plan.json` (legacy plans may use `sections[]` for main text); use `overall` when the overall target is active. |
| `reviews[].review_path` | Workspace-relative report path under `problems/<problem_id>/paper/reviews/paper/`, named after the chapter, such as `problems/<problem_id>/paper/reviews/paper/introduction.md`; use `problems/<problem_id>/paper/reviews/paper/overall.md` for overall. |

The registered report holds the current findings for that target. Identify the writing target
from the writing plan; review status records whether its findings remain open, not which chapter
should be written next.

## Updates and checks

Update the existing target record/report rather than appending a duplicate. Preserve records and
reports for other targets. Check required fields, unique IDs, and report-file existence with:

```bash
python {SKILL_DIR}/scripts/validate_completion.py <workspace>
```

This checks registration structure and file existence, not review quality or Markdown content.
Follow the [report filling guide](paper-review-report-template-filling-guide.md) for the report
itself.
