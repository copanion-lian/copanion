# Experiment Contract Filling Guide

**Template:** [experiment_contract.json](../templates/experiment_contract.json)
**Output:** `problems/<pid>/experiments/<eid>/experiment_contract.json`

## Purpose and Maintenance Logic

The contract states what the experiment compares and, at stage completion, the
selected full result for each method. Readers should understand the evaluation
without reconstructing it from code. It is not a running journal: method evolution,
actual execution details and intermediate results belong in
[method_versions.json and <version_id>.md](method-versions-guide.md).

Define the research objective and a comparison table grounded in relevant papers:
methods form rows, dataset/metric pairs form columns. Include relevant strong
baselines and explain exclusions or protocol departures. Register reusable element
definitions once, then refer to their IDs in the compact protocol. Do not separately
maintain method/dataset/metric tables or an experiment-level results.json.

Fill in three phases:
1. Before experiments, define the protocol and registration; initialize results to [].
2. During exploration, maintain method version records and save native evidence.
   Change protocol only for an explicit design correction; identify affected results.
3. At stage completion, select each method's valid full version and copy its result
   into results. Preserve other methods' entries. Missing final results remain absent,
   not invented zeros or partially filled final rows.

Remove template markers and placeholders. Store file paths relative to the workspace;
keep locatable external URLs as URLs. Example scores and IDs are not measurements.
The Evaluation Setup Python checker reads only contracts: required fields/container
structure and supplied local paths. It does not inspect referenced file contents,
validate Git commits, enforce ID/score semantics or judge scientific completion.
By default it discovers all experiment contracts in the workspace; callers can
scope by problem/experiment ID. It does not read lifecycle or method indexes.
Prefer the direct experiment contract path; design/experiment_contract.json is a
location fallback, not support for the old schema. Other stages' legacy validators
still require migration; do not generate duplicate old-format result registries.

Paths are checked in history, evidence, explicit *_path(s) fields, Markdown links,
backtick paths and standalone paths in settings. Make prose references explicit
with Markdown/backticks so they can be located. URLs and Not applicable:/Missing:
explanations are not local files. Local paths must resolve inside the workspace
and exist, including symlink targets; referenced JSON or code is not executed.

## Identity and Structure

| Field | Meaning | Filling requirements |
|---|---|---|
| `template` | Marks the source example. | Remove from instantiated records. |
| `experiment_id` | Stable experiment identity. | Match experiments.json and the experiment directory; do not renumber historical records. |
| `experiment_type` | Study role. | Choose main, ablation or analysis; match experiments.json. |
| `experiment_name` | Human-readable study name. | Describe the actual comparison; match experiments.json. |
| `description` | Research question and experiment objective. | Explain what this comparison tests and the intended claim; include scientific justification or departures where relevant. |
| `protocol` | Authoritative comparison requirements. | Complete before formal evaluation; keep distinct from observed results. |
| `results` | Selected final results, one per evaluated method. | Start with []; append only valid full results. See Final Results. |

## Protocol

| Field | Meaning | Filling requirements |
|---|---|---|
| `protocol.datasets` | Dataset coverage for this comparison. | List each evaluated dataset once; both modes use this coverage. |
| `protocol.datasets[].dataset_id` | Dataset to evaluate. | Resolve to registration.datasets or its explicit source definition. |
| `protocol.datasets[].evaluation` | Metrics assigned to that dataset. | Array of registered metric IDs; use only the applicable metrics, without duplicates. |
| `protocol.methods` | Methods to compare. | Array of registered method IDs; a method ID does not implicitly select its latest version. |
| `protocol.configuration` | Settings for development and final evaluation. | Keep iteration and full explicit; settings must be executable, not placeholders. |
| `protocol.configuration.iteration` | Development settings. | Fill data/execution/evaluation or use null to reuse full. Declare differences from full; reduced training budgets are allowed when comparable within this mode. |
| `protocol.configuration.full` | Final comparison settings. | Fill all three sections; cover the complete designated evaluation scope. |
| `protocol.configuration.<mode>.data` | Data used in this mode. | State train/validation/test splits, sample counts, preprocessing and sampling. Identify dataset-specific differences by ID. |
| `protocol.configuration.<mode>.execution` | How methods run. | State model/method parameters, epochs, batch size, optimizer, learning rate, early stopping, device and precision, or reference exact versioned configurations. Identify method-specific settings by ID. |
| `protocol.configuration.<mode>.evaluation` | How measurements and selections are made. | State checkpoint/version selection, primary objective, repetitions and seeds, scoring and aggregation. Distinguish independent training from repeated inference; protect held-out test data from tuning. |
| `protocol.registration` | Definitions reused by the compact protocol. | Register datasets, metrics and methods here; do not attach per-element result evidence. |

Both modes retain the dataset/metric coverage. Iteration scores guide development
but do not establish final superiority. An iteration request resolved to full is
recorded as full. Sharing an ID does not imply reusable scores under changed settings.

## Registration

| Field | Meaning | Filling requirements |
|---|---|---|
| `registration.datasets` | Dataset definitions. | One entry per dataset ID used or explicitly reused. |
| `registration.datasets[].dataset_id` | Stable dataset identity. | Use the same ID in protocol and performance, for example DS1. |
| `registration.datasets[].dataset_name` | Dataset name. | Give the actual dataset/version name; split details belong in configuration.data. |
| `registration.metrics` | Metric definitions. | Register each metric ID once. |
| `registration.metrics[].metric_id` | Stable metric identity. | Use the same ID in dataset evaluation lists and performance. |
| `registration.metrics[].metric_name` | Readable metric name. | Use a precise name such as Recall@1. |
| `registration.metrics[].direction` | Preferred direction. | Choose higher or lower; do not confuse units with direction. |
| `registration.metrics[].definition` | Metric computation semantics. | State formula or trusted definition, units, within-run aggregation and relevant references. |
| `registration.methods` | Compared method identities. | Register baselines, proposed methods and variants; keep version details in the method index. |
| `registration.methods[].method_id` | Stable method identity. | Match protocol.methods, method_versions.json and final result entries. |
| `registration.methods[].method_name` | Readable method name. | Use the actual method name rather than a version-specific run label. |
| `registration.methods[].role` | Role in this experiment. | Choose baseline, proposed or variant; role is local to this comparison. |
| `registration.<collection>[].source_ref` | Reuse of an existing definition. | Use null for a local definition, otherwise an object containing experiment_id and element_id. Reference the original definition directly within the same research problem. |
| `source_ref.experiment_id` | Experiment owning the definition. | Resolve to its contract; do not infer the source by searching for a bare element ID. |
| `source_ref.element_id` | Element in the source registration. | Resolve in the corresponding collection. Keep local IDs/names consistent and omit inherited definition fields rather than maintaining conflicting copies. |

In this table, registration is under protocol. Keep experiment-specific coverage,
role and execution settings local even when a definition is reused.

## Final Results

| Field | Meaning | Filling requirements |
|---|---|---|
| `results[].method_id` | Method whose result is selected. | Must occur in protocol.methods; at most one final entry per method. |
| `results[].history` | Method version index. | Workspace-relative path to method_versions.json, not an <version_id>.md. |
| `results[].selected_version_id` | Chosen method version. | Match the index selection; the version must have a valid full result. |
| `results[].evaluation_type` | Final evaluation mode. | Always full; never promote smoke, iteration or partial measurements. |
| `results[].performance` | Selected dataset/metric measurements. | Copy the selected version's performance without recombining versions or repetitions. |
| `performance[].dataset_id` | Dataset measured. | Must occur in protocol.datasets. Each dataset/metric pair occurs once. |
| `performance[].metric_id` | Metric measured. | Must occur in that dataset's evaluation list. Cover all required pairs. |
| `performance[].value` | Per-repetition numeric measurements. | Always a nonempty array: [0.82] for one repetition, [0.81, 0.83, 0.82] for three. Preserve documented seed order and units; do not replace values with their mean or omit unfavorable repeats. |
| `results[].evidence` | Seven evidence categories for these measurements. | Copy references from the same selected version result. Apply the table below. |

Keep seed-to-value and artifact mappings in <version_id>.md or native run
manifests. Derive mean and uncertainty for reporting without replacing the stored
arrays. Selection follows the protocol, not the highest observed test score.

## Evidence

Every category is an array of concrete paths or locatable sources. Reference shared
artifacts without copying them. Multiple repetitions/datasets may share a manifest
that maps each measurement to its actual artifacts; do not invent positional
alignment between an arbitrary path array and value arrays.

| Field under evidence | Meaning | Filling requirements |
|---|---|---|
| `inference_outputs` | Predictions, rankings, embeddings or other scored outputs. | Point to the actual selected evaluation outputs and sample identities needed for scoring. |
| `metric_computation_code` | Code computing the metrics. | Point to scoring entry points/configuration at the selected result's Git snapshot. |
| `model_parameters` | Parameters used for inference. | Reference the selected checkpoints and required fitted state, not an unrelated final-epoch model. |
| `inference_code` | Code producing the outputs. | Reference inference/loading/preprocessing entry points with their configuration identified in <version_id>.md. |
| `inference_data` | Actual evaluation inputs and references. | Identify data, split/sample manifests and required labels or reference targets. |
| `training_data` | Actual training data. | Identify source, training split and preprocessing; for released models document known provenance and unavailable portions honestly. |
| `training_code` | Code producing fitted parameters. | Reference training entry points and pinned implementation/configuration; external released code must have a locatable version. |

For inapplicable categories, use an explanatory string such as
["Not applicable: this method has no trained parameters."]. For unavailable
required evidence, use ["Missing: <reason>"], not not-applicable. Save models and
outputs during execution; final registration must not be the first artifact check.
