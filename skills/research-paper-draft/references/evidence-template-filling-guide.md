# Evidence Template Filling Guide

**Output:** `problems/<problem_id>/paper/evidence/evidence.json`

Use [../templates/evidence.template.json](../templates/evidence.template.json) to register which
upstream entity supports each piece of manuscript content. Remove `template` and fill
`evidence[]`. Record only sources actually used; use `[]` if none is applicable. Keep artifact
paths relative to the workspace root, without absolute paths or a literal `<workspace>` prefix.

## Fields

| Field | How to fill it |
|---|---|
| `paper_content` | Identify the supported claim, method description, comparison, result, figure, or table. Include its section name or LaTeX label and a specific explanation of what the source supports. |
| `source_type` | The upstream entity type from the examples below. This disambiguates IDs reused for different kinds of entities. |
| `source_id` | Copy the existing upstream ID exactly. Do not invent an ID, rename it, or concatenate experiment and method IDs into a new identifier. |
| `source_path` | Exact workspace-relative path to the canonical record containing that ID. The path provides problem, experiment, and method context for locally scoped IDs. |

Use one entry per manuscript-content/source mapping. If a claim depends on several entities, add
a row for each supporting entity. Reuse an existing row when the same mapping is unchanged, and
preserve mappings for other chapters.

## Types of IDs to register

The following are examples drawn from the current upstream skills. Read the actual record rather
than assuming an example ID exists.

| `source_type` | ID to copy | Typical source path |
|---|---|---|
| `problem` | `problems[].id`, such as D1 | `problems.json` |
| `paper` | `papers[].id`, such as P1 | `problems/<problem_id>/idea/literature/paper.json` |
| `experiment` | `experiment_id`, such as E1 | `problems/<problem_id>/experiments/<experiment_id>/design/experiment_contract.json` |
| `method` | `methods[].method_id`, such as M1 | `problems/<problem_id>/experiments/<experiment_id>/design/methods.json` |
| `method_version` | `versions[].version_id`, such as M1-V1 | `problems/<problem_id>/experiments/<experiment_id>/our_method/<method_id>/<method_id>.json` |
| `dataset` | `datasets[].dataset_id`, such as D1 | `problems/<problem_id>/experiments/<experiment_id>/design/datasets.json` |
| `metric` | `metrics[].metric_id`, such as METRIC1 | `problems/<problem_id>/experiments/<experiment_id>/design/metrics.json` |
| `run` | `runs[].run_id`, such as R001 | `problems/<problem_id>/experiments/<experiment_id>/our_method/<method_id>/versions/<version_id>/results.json` |

Problem and dataset IDs may share a prefix; method and run IDs may repeat across experiments or
versions. Identify each source by type, ID, and path together. For version-specific method
statements, register the method version as well.

A hypothesis is text in the Problem Specification or method proposal, not a separately
registered ID. Link it to the relevant problem or method version. For analysis findings,
register supporting experiment, version, or run IDs and identify report/evidence paths in
`paper_content`; do not invent analysis IDs.

Other entity types may be added if an upstream artifact genuinely registers their IDs.
Writing-reference IDs V1–V5 and D1–D5 belong to learning notes and do not establish scientific
support by themselves.

## Resolve the supporting source

For empirical content, identify the target problem from the task context and `problems.json`.
Read `problems/<problem_id>/experiments/experiments.json`, including completed experiments. Each
experiment's `results.json` records selected full measurements and actual commits/evidence
directories in `run_info`.

Follow the method index's `selected_version_id` and `versions[].path`, then read that version's
`method.md` and `results.json`. Baseline documentation is linked from `design/methods.json`.
Read supporting conclusions in `experiments/analysis_experiments.md` and readiness findings in
`experiments/experiment_review.md`. Optional ml-trainer-light managed evidence remains under the
experiment's `mltrainer/`; follow its registered paths.

The evidence index links content to IDs; it does not replace reading the underlying records.
Verify that the linked entity actually supports the manuscript statement. Register valid
scientific evidence, not smoke tests, failed runs, progress reports, or illustrative examples
presented as results. For literature citations without a registered Paper ID, use verified
bibliography entries in `problems/<problem_id>/paper/references.bib`; do not invent a P ID.

## Updates and checks

Update mappings when the current target's content or supporting evidence changes, without
clearing valid mappings for other chapters. Check that the output is valid JSON, required fields
are non-empty, IDs exist in their specified source records, paths resolve, and each
content/source mapping accurately describes its support. Keep new IDs and copied raw results out
of this index.
