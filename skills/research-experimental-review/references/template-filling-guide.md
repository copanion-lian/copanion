# Experimental Review Filling Guide

Use [review.template.md](../templates/review.template.md) for
`problems/<pid>/experiments/experiment_review.md`. Read selected results, method version
indexes, method specifications, and `experiments/analysis_experiments.md`,
`code/eval_implementation.md`, experiment contracts, baseline version indexes in
`experiments/<experiment_id>/baselines/<method_id>/<method_id>.json`, and their
`versions/<version_id>/method.md` and `results.json` records. Follow
`selected_version_id` to the selected baseline specification and run history using the
[baseline version filling guide](../../research-evaluation-setup/references/method-versions-guide.md).
Read variant documents in `experiments/<experiment_id>/variants/` and version records
in `experiments/<experiment_id>/our_method/`,
and their referenced runs and outputs. Record the current problem ID and source paths;
review report content and actual evidence rather than file existence alone.

Assess Setup, Method Optimization, and Analysis Experiments separately, then
check overall consistency with user requirements and the Research Problem.
For each material issue, name the affected claim/artifact, supporting evidence,
concrete repair, owning M2 skill, and evidence required for resolution. Recheck
the preceding review's unresolved findings and results invalidated by changes.

Update existing statuses in `experiments/experiments.json` using the shared
[status rules](../../research-evaluation-setup/references/experiment-lifecycle-guide.md#experiment-status-ownership).
Mark valid complete studies `completed` and studies requiring repairs `revise`.
Only this review stage assigns `revise`; the owning preceding stage changes it
to `active` when repairs begin and to `completed` only after the required work
and ACCEPT checks succeed. Mark a justified abandoned study `discarded`, with
its reason and impact on evidence coverage; retain its history.
Preserve unrelated pending studies and unaffected completed studies. Record each
correction by experiment ID, with supporting evidence, owning stage, and
resolution criteria.
Experiment completion and the overall review decision are separate.

- `pass`: required research evidence is adequate, reproducible and consistent;
  no material unresolved issue prevents the intended M3 work. Use `ACCEPT`.
- `revise`: material evidence or execution issues remain. Use `REFINE` to the
  earliest owning M2 stage and list dependent repairs and reevaluations.

The M2 verdict stays in this report. Preserve the M1 review and `problems.json`
artifact paths and lifecycle status. Cite workspace-relative evidence, exact experiment/version/run
IDs and commits, and registered Paper IDs. Do not execute new experiments or
weaken the research objectives to manufacture a pass. Writing the review does
not itself establish readiness.

Follow the [experiment registration guide](../../research-evaluation-setup/references/experiment-lifecycle-guide.md).
Read each experiment's local design and element tables; check baseline
implementation documents and code directories registered in `design/methods.json`.
Follow the [results registration guide](../../research-evaluation-setup/references/contract-filling-guide.md)
to verify `results.json` against actual runs and outputs: evaluation commits for
all methods, plus method version commits for baselines, proposed methods, and variants.
Check protocol compatibility whenever results are reused across experiments.
