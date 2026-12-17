# Method Versions Filling Guide

**Templates:** [method_versions.json](../templates/method_versions.json),
[implementation.template.md](../templates/implementation.template.md)
**Outputs:** `problems/<pid>/experiments/<eid>/methods/<mid>/method_versions.json`
and `versions/<vid>.md` beneath that method directory.

## Purpose and Maintenance Logic

Maintain one index per method for baselines, proposed methods and variants. It
explains the ancestry and measured outcomes of each attempted version without
requiring readers to join multiple result registries. Each version has one
implementation document and one result object; there is no per-version results.json,
current-version pointer, run list or selected-result pointer.

Before implementation, append the version ID, real parent, brief change description
and implementation path with result null. Describe the hypothesis and method in
<version_id>.md; after coding, update it to match the actual implementation.
After a complete evaluation, fill the single result with its actual code snapshot,
measurements and evidence. At final selection, set selected_version_id and register
that version's full result in the [contract](contract-filling-guide.md#final-results).

Changes to the mechanism, implementation or method/training settings create a new
version. Running the already registered iteration/full budgets or repetition seeds
does not alone create a new method version. When advancing iteration to full,
replace the one result record coherently while preserving earlier raw artifacts
and findings. Failed/partial attempts remain in logs and <version_id>.md; if no
valid evaluation exists, result remains null. A failed retry does not erase a prior
valid result. Never fabricate missing measurements to complete registration.

## Baseline Version Iteration

A baseline version records a reproduction repair, not a proposed algorithmic
improvement. Preserve the paper's mechanism. If performance is below expectation,
compare the implementation with the paper/supplement and official code: model,
losses, data preprocessing/splits, training hyperparameters, selection and scoring.
Record the discrepancy and repair it in the next version. Engineering or dependency
failures require diagnosis and faithful repair, not immediate abandonment.

Once source fidelity is established and comparison conditions are understood,
record the actual full result even if the paper's reported score is not reached.
Document the reference score, checks, changes and unexplained gap in the version
Markdown. Do not claim fidelity from successful execution alone; do not make
unrelated algorithm changes just to match the score. Remaining concrete blockers
are handled through the stage's contract-reduction process.

## Index and Version Fields

| Field | Meaning | Filling requirements |
|---|---|---|
| `template` | Source example marker. | Remove from actual records; replace all sample values. |
| `method_id` | Method identity. | Match the contract's method registration and result entry. |
| `method_name` | Readable method name. | Keep consistent with the registered identity. |
| `selected_version_id` | Final selected version. | Null until selected; otherwise reference an entry whose result is valid full evaluation. Selection does not mean the research target was achieved. |
| `versions` | Version history. | Append entries, preserving failed or abandoned versions and ancestry. |
| `versions[].version_id` | Unique version identity. | Stable within this method, for example M1-V2. Do not reuse an old ID for a different implementation. |
| `versions[].parent_version_id` | Actual ancestor. | Reference a version in this method; null for an initial version. Rollbacks may use earlier ancestors; no self-reference or cycles. |
| `versions[].description` | Concise change summary. | State the intervention or reproduction issue addressed; leave full design in <version_id>.md. |
| `versions[].implementation` | Version's scheme/implementation document. | Workspace-relative path to its <version_id>.md; keep it aligned with executed code. |
| `versions[].result` | One recorded evaluation of this version. | Null before a complete valid evaluation; otherwise use the result fields below. All repetitions belong in this one record. |

## Result Fields

| Field under result | Meaning | Filling requirements |
|---|---|---|
| `evaluation_type` | Actual evaluation mode. | Choose iteration or full from the contract. If iteration reuses full, record full. |
| `git_commit` | Single executed source snapshot. | Full commit covering method, evaluator and tracked configurations; mandatory for an actual result. Pin external repositories/dependencies through tracked submodules or version files. Do not use a later documentation commit or imply that untracked code is covered. |
| `performance` | Dataset/metric measurements. | List each required pair once; use the shared performance rules below. |
| `performance[].dataset_id` | Evaluated dataset. | Match the contract's dataset ID. |
| `performance[].metric_id` | Computed metric. | Match a metric assigned to that dataset by the contract. |
| `performance[].value` | Measured values per repetition. | Nonempty numeric array in documented seed/repetition order, including a one-element array for one measurement. Preserve units; do not average away or select favorable repetitions. |
| `evidence` | Seven categories supporting this result. | Use all seven keys from the [evidence field table](contract-filling-guide.md#evidence); arrays hold paths or explicit not-applicable/missing explanations. Reuse shared references. |
| `conclusion` | Scientific interpretation and next decision. | Explain the measured effect, limitations, and whether to retain, revise or abandon the direction; distinguish evidence from hypotheses. |

The seven evidence fields are inference_outputs, metric_computation_code,
model_parameters, inference_code, inference_data, training_data and training_code.
Their meanings and filling requirements are defined once in the linked table.
Actual commands, method-specific parameters, seeds and configuration paths belong
in <version_id>.md; track configuration files in result.git_commit. Save native
logs/manifests for exact measurement-to-seed/artifact mappings. Git branches per
version are not required. Follow the user's authorization for Git mutations.

## Per-Version Implementation Document

This document lets another researcher understand and execute the version without
reconstructing its design from diffs. Fill the intended design first, then reconcile
with actual code and findings. Keep numerical results and evidence registrations in
the index; cite them rather than maintaining another table here.

| Section | Meaning | Filling requirements |
|---|---|---|
| Title | Method and version identity. | Match method_id/version_id and use the actual method name. |
| Objective and Basis | Why this version exists. | Explain the research or reproduction goal, source papers/code and parent choice. Cite earlier versions and distinguish observations from assumptions. |
| Method | Complete mechanism. | Explain inputs/outputs, architecture, objective, algorithm and inherited/changed/removed components. For baselines preserve source fidelity; for new methods state the testable hypothesis. |
| Implementation and Execution | How to execute this version. | Give core paths, dependencies, exact commands/configurations, preprocessing, training/inference settings, seeds, checkpoint selection/loading and evaluator integration. Identify iteration/full settings and departures. Reference result.git_commit rather than duplicating it. |
| Checks and Findings | What was verified and learned. | Record relevant smoke/correctness/fidelity checks, failures and limitations; interpret the indexed result and next step. A low score alone does not prove a bug. |

## Selection and Handoff

Select under the contract's evaluation rules, not by cherry-picking test scores.
The contract history path points to this index; its selected_version_id matches
this file. Copy evaluation_type=full, performance and evidence from that version's
single result at stage completion. Preserve other versions and earlier raw outputs.

This describes the consolidated format; legacy readers/validators still require
migration. Do not recreate old-format indexes to satisfy incompatible schemas.
