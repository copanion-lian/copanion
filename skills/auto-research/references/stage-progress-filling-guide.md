# Stage Progress Filling Guide

Store filesystem paths in output fields relative to the workspace, not the
record, problem, or experiment directory. Do not store absolute paths or a
literal `<workspace>` prefix. Preserve URLs and prescribed empty/null values.
Links to skill resources such as `../templates/...` remain skill-relative.

Read
[`../templates/stage-progress.template.json`](../templates/stage-progress.template.json)
before writing `<workspace>/progress/current.json`. Follow its exact field names and types
to maintain a concise summary of the research so far for user-facing GenUI reports.

## `stage-progress.template.json`

**Output:** `<workspace>/progress/current.json` in the workspace, updated in place.

| Field | How to fill it |
|---|---|
| `stage` | Use the exact canonical skill name of the stage being reported. |
| `status` | Choose `in_progress`, `blocked`, `completed`, or `failed` for that stage. |
| `milestone.description` | Summarize the meaningful achievements and conclusions reached so far. Retain earlier results when they remain important to the current research state. |
| `milestone.evidence_paths` | List existing workspace-relative files supporting the summary. Prefer concise text evidence; use an empty list when none applies. |
| `barriers.description` | Summarize unresolved obstacles or limitations and their impacts. Multiple barriers may be described; use an empty string when none remain. |
| `barriers.evidence_paths` | List existing workspace-relative files supporting the barriers, such as failure logs, validation results, or review findings. Prefer concise text evidence; use an empty list when none applies. |
| `next_steps.description` | Summarize the next actions and relevant order or dependencies, consistent with stage routing and `<workspace>/workflow_plan.json`. Use an empty string when no work remains. |

## Field structure

- Preserve all template fields. `stage`, `status`, and each
  `description` are strings; each `evidence_paths` is a list of path strings.
- `milestone` and `barriers` each contain only `description` and `evidence_paths`.
  `next_steps` contains only `description`. Describe multiple points or action
  dependencies within that string, without introducing nested item records.
- Do not substitute `summary` for `description`, introduce `items`, `step`, or
  `depends_on`, or add metadata fields absent from the template.
- Empty sections retain their structure: use `""` for the description and
  `[]` for evidence paths where that field exists.

## Content rules

- Combine the previous current with this round's results to summarize the
  overall research state, not just the latest stage or changes since the last
  GUI report. Retain still-relevant achievements and evidence, incorporate new
  findings, and correct superseded conclusions.
- State concrete results and their meaning, not just file names, stage names,
  or counts. Keep descriptions concise; leave supporting detail in the cited files.
- Ground claims in available evidence. For reported measurements, preserve
  relevant units, comparison conditions, and preliminary/final status; do not
  invent results, uncertainty, or significance.
- Reassess earlier barriers, remove resolved issues and obsolete evidence,
  and add current difficulties with their impacts. Revise next steps around
  remaining work and dependencies, removing completed or obsolete actions.
- Adjust emphasis to the current progress, findings, and difficulties. Update
  relevant sections as needed while retaining earlier information that remains
  accurate. Factual claims in every section must remain grounded.
- Keep `milestone`, `barriers`, and `next_steps` as objects, not lists.
  Do not include private reasoning, secrets, full logs, or absolute paths.

## Writing the report

Write and publish when there is meaningful progress or a material barrier,
including a critical bug that persists after sustained attempts or a prolonged
period without meaningful progress. Do not wait for the round or stage to finish;
report the difficulty while it remains unresolved. At natural checkpoints, assess
whether work has stalled; avoid repeated reports of unchanged routine work.

1. Read the existing `<workspace>/progress/current.json`, or initialize it from the template
   if absent. Reuse its valid content, not a nonconforming field structure.
2. Integrate this round's results into milestone, barriers, and next steps using
   the rules above, and update `stage` and `status`.
3. Check the exact field names and types against the template and parse the
   complete document as JSON. Correct any mismatch before saving.
4. Create `<workspace>/progress/` if needed, write to a temporary file, and atomically rename
   it to `<workspace>/progress/current.json` to avoid partial reads. Every stage updates this
   same file.
5. Updating the record alone does not trigger reporting; the primary agent may
   maintain it incrementally. When it judges progress or a persistent barrier warrants
   notifying the user, it calls `report_progress` with a concise `milestone` summary
   and `trigger="milestone"` for progress or `trigger="barrier"` for a barrier. The tool
   immediately confirms scheduling, and the report agent generates and publishes in
   the background from the saved record and evidence. Continue the research without
   waiting for publication. For barriers, describe the impact,
   attempted fixes, duration without progress when known, and next recovery action
   in `barriers.description` and `next_steps.description`. Subagents return findings
   to the primary agent for registration and reporting.

Report status describes the stage; it does not replace completion validation
or mark the stage completed in the framework.
