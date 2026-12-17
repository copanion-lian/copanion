---
name: research-paper-export
description: >
  Export the final paper PDF and the complete LaTeX source set needed to
  compile it as the terminal research deliverables.
auto_activate: false
parent_skill: auto-research
completion_criteria: false
on_complete: validate_completion.py
completion_evidence:
  - problems/<problem_id>/deliverables/paper.pdf
  - problems/<problem_id>/deliverables/latex/
---

# Paper Export

# # Goal

Deliver the final paper PDF together with a self-contained LaTeX source set
that can compile the paper.

# # Inputs

Paths below are relative to the workspace. When analysis findings are relevant,
read the target problem ID from `problems.json` and follow registered
experiment and method-version report paths.

```text
<workspace>/
├── problems.json                               # problem index: id, description, problem_path, survey_path, review_path, status
├── user/
│   └── initial_instruction.md                  # Required: task, scope, and final-deliverable requirements
└── problems/                                   # When analysis findings are relevant
    └── <problem_id>/                           # research artifacts for the target problem
        ├── experiments/
        │   ├── experiments.json                # Locate relevant experiments, including completed ones
        │   ├── analysis_experiments.md         # Evidence boundaries and limitations
        │   ├── experiment_review.md            # M2 readiness assessment
        │   └── <experiment_id>/
        │       ├── our_method/              # Selected method specifications and evaluation history
        │       └── results.json                # Selected full measurements and provenance
        ├── paper/
        │   ├── main.tex                        # Required: canonical manuscript source
        │   ├── main.pdf                        # Required: current PDF accepted by Paper Review
        │   ├── references.bib                  # As applicable: bibliography
        │   ├── figures/                        # As applicable: manuscript figure assets
        │   ├── reviews/                        # When present: current findings relevant to delivery
        │   └── ...                             # Required as applicable: included sources and compilation dependencies
        └── deliverables/
            └── paper.pdf                       # Created by this stage from the accepted paper/main.pdf
```

# # Workflow

1. Confirm that the export satisfies the applicable final-deliverable
   requirements in `<workspace>/user/initial_instruction.md`.
2. After overall review accepts the completed manuscript, copy
   `<workspace>/problems/<problem_id>/paper/main.pdf` to
   `<workspace>/problems/<problem_id>/deliverables/paper.pdf`. Keep writing and revision in
   `paper/`; `deliverables/` is the export package, not a second working manuscript.
3. Copy `<workspace>/problems/<problem_id>/paper/main.tex` and every source file, bibliography, figure, class,
   style, bibliography-style, and other dependency needed to compile it into
   `<workspace>/problems/<problem_id>/deliverables/latex/`. Preserve the relative paths used by the manuscript.
4. If the user specified an output directory or an exact file path, copy the requested
   artifacts from this problem's finished export to that destination. For a directory,
   place the requested files directly inside it and preserve the LaTeX package layout.
   For an exact PDF path such as `reports/final.pdf`, copy `deliverables/paper.pdf`
   to that filename. Resolve relative user paths against the task workspace.
5. Verify the exported files and compare each requested copy with its original, including
   the relative files in a requested source package. Skip copying when both paths resolve
   to the same file. On success, report the requested location first and complete the stage.
   If a requested copy fails, keep the problem-local export and report the failed destination
   and what remains to deliver.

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

# # File and Output Contract

```text
<workspace>/
├── problems.json                               # problem index: id, description, problem_path, survey_path, review_path, status
├── problems/
│   └── <problem_id>/                           # research artifacts for the target problem
│       └── deliverables/
│           ├── paper.pdf                       # OUTPUT: final paper
│           └── latex/                          # OUTPUT: compilable LaTeX source set
│               ├── main.tex
│               ├── references.bib
│               ├── figures/
│               └── ...                         # required LaTeX dependencies
└── progress/
    └── current.json                            # OUTPUT: active progress report for the GUI
```

# # Termination Conditions

- `<workspace>/problems/<problem_id>/deliverables/paper.pdf` contains the final paper.
- `<workspace>/problems/<problem_id>/deliverables/latex/` contains the complete LaTeX source set needed to
  compile that paper.
- Any explicitly requested destination contains the corresponding verified final artifacts.

## Stage Routing

Before leaving this stage, choose the decision and target below and follow
`{SKILL_DIR}/../auto-research/references/handoff-message-generation-guide.md`
and use `{SKILL_DIR}/../auto-research/templates/handoff-message.template.json`
to submit `decision`, `next_stage`, and `reason` through `deactivate_skill`.
Only ACCEPT runs completion checks; REFINE validate the route without
marking the stage completed. After approval, call `activate_skill` directly with the approved target,
or `null` to finish.

1. **Apply the general principle.** Before choosing a handoff route, read
   `<workspace>/user/initial_instruction.md` and compare the workspace's actual artifacts
   against the user's original requirements. Within the remaining time, pursue
   materially better completion rather than advancing merely because minimum
   checks pass. If there is a concrete issue owned by an upstream stage that
   can realistically be improved, return to an allowed upstream stage;
   otherwise, advance to the next selected stage.
2. **Choose a decision and target.** Use only the decisions shown in the
   table below. Match the stage's actual result to a condition under
   `Allowed transitions`, then select the `next_stage` specified by that
   route. If the issue is still owned by this stage, revise its artifacts and
   retry ACCEPT instead of routing away.
3. **Fit the route to the workflow plan.** Read `<workspace>/workflow_plan.json` before
   choosing the target. The table is a reference of possible transitions, and
   some listed routes may be unavailable in the current run. Use a route only
   when its target stage is selected in the plan. An `ACCEPT` decision uses
   the next uncompleted selected stage; if none remains, complete the research
   workflow.

| Allowed decision | Allowed transitions |
|---|---|
| `ACCEPT` | <ul><li>`next_stage: next uncompleted stage in <workspace>/workflow_plan.json` — the final PDF and self-contained source package are complete and reproducible, and all required evidence has been recorded according to the skill's internal requirements.</li></ul> |

# # Additional Guidance

Do not add review reports, intermediate build files, or unrelated workspace
artifacts to the delivery package.
