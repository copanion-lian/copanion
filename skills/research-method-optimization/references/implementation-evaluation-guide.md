# Implementation and Evaluation

Use the [contract guide](contract-filling-guide.md) for experimental requirements
and the [method versions guide](method-versions-guide.md) for registration. This
guide covers implementation and execution, not another set of result records.

## Purpose and Documentation Responsibilities

The execution guide turns the contract into reproducible runs. It does not create
another JSON schema. Fill <version_id>.md as design becomes working code, save
native evidence during execution, and update the version result after evaluation.
Only then promote a selected full result to the contract. Do not use repeated
registration checks as a prerequisite for implementing an unfinished method.

| Information | Authoritative location | Filling requirements |
|---|---|---|
| Dataset/metric coverage and mode budgets | Contract protocol | Define before running; change explicitly and identify invalidated results. |
| Framework entry points and adapters | code/eval_implementation.md | Document runnable framework commands, interfaces and dependencies; reuse unchanged instructions. |
| Method mechanism and execution | Version <version_id>.md | Fill all four sections using the [section reference](method-versions-guide.md#per-version-implementation-document). Record actual parameters, seeds and configuration paths. |
| Executed code snapshot | result.git_commit in method_versions.json | Record the actual combined method/evaluator snapshot with pinned dependencies. |
| Measurements and evidence | Version result | Use the [result field reference](method-versions-guide.md#result-fields); preserve raw attempts separately. |
| Final comparison | Contract results | Copy the selected full version's measurements and seven evidence references at stage completion. |

## Build or Reuse the Evaluation Framework

Read `protocol.registration`, the dataset-to-metric mapping and the selected mode's
`data`, `execution` and `evaluation` settings. Reuse local code, data, environments
and applicable existing evidence before building replacements. Resolve source_ref
against the original definition; reused IDs do not automatically make scores reusable.

- Prepare loaders, preprocessing and reproducible train/validation/test splits.
  Preserve sample identities and prevent leakage. Apply each dataset's assigned
  metrics rather than every registered metric to every dataset.
- Implement scoring from saved inference outputs and reference data. Check it
  against known cases or trusted implementations; preserve units and direction.
- Define a shared method adapter for training/loading, inference and scoring.
  Both modes cover the contract's datasets and assigned metrics. Resolve a null
  iteration configuration to full and record the actual mode as full.
- Keep framework commands and integration details in `code/eval_implementation.md`;
  keep experiment requirements in the contract, not duplicate registry files.

## Implement the Method Version

For baselines, inspect the paper, official implementation, released configurations
and checkpoints; explain necessary adaptations and maintain mechanism fidelity.
For proposed methods or variants, choose a parent based on results and the research
hypothesis. Reuse its implementation while preserving unrelated workspace work.
Document the complete current mechanism and changes in <version_id>.md using the
[implementation template](../templates/implementation.template.md).

Keep method, evaluator and lightweight configurations in a shared Git repository.
The result's single git_commit must resolve their actual executed versions. Pin
external repositories/dependencies in that snapshot. Large datasets, checkpoints
and runtime artifacts remain outside Git. Record exact commands, parameters, seeds
and configuration paths in <version_id>.md; follow the user's Git authorization.

## Verify and Run

Before expensive training, smoke-test the affected execution and artifact-saving
path on small real inputs: save/load the model, infer, save predictions and score.
Smoke proves implementation readiness, not superiority. Reuse unchanged checks;
do not create a new proof run solely because a version or registration changed.

Use the registered iteration settings for development and full for final comparisons.
Keep training repetitions distinct from repeated inference. Save actual settings,
seeds, outputs, checkpoints and logs during execution so evidence can be registered
without retraining. Native run manifests may map artifacts to datasets/repetitions;
they are not additional hand-maintained result indexes.

Separate raw outputs by method, version, mode and run under `runs/<experiment_id>/`.
Preserve earlier and failed attempts. Retries or reused measurements do not count
as new independent repetitions. Only reuse measurements when code, configuration,
data, metric and repetition identities support the intended comparison.

## Interpret, Register and Repair

Record each version's one result in method_versions.json. Keep performance values
as per-repetition arrays and attach the seven evidence categories using the contract
rules. Store failed/partial attempts and diagnostics in raw logs and <version_id>.md;
use result null when no valid complete evaluation exists. Select final full results
under the protocol, then register them once in the contract at stage completion.

For each baseline, aim to match the original paper's reported performance under
comparable conditions while preserving its method. If scores fall short, compare
architecture, losses, preprocessing/splits, training settings, checkpoint selection
and metric computation against the paper, supplement and official implementation.
Fix identified reproduction differences in subsequent versions; do not introduce a
new algorithm under the baseline name. Diagnose engineering/dependency failures
rather than immediately dropping the baseline. Once fidelity is established and
remaining comparison differences are understood, register the actual full result
and explain the gap honestly. Exact score parity is not required, and a low score
alone does not justify endless reruns or prove an implementation defect.

Check newly changed results and dependencies rather than repeatedly rereading every
registry or validator. Missing registration calls for locating and linking existing
artifacts; missing summaries call for recomputation from saved measurements. If
predictions are absent but a usable checkpoint exists, rerun inference only. Retrain
only when the required computation cannot be recovered or the experiment is invalid;
record why. Missing evidence is not not-applicable evidence.

Repair shared evaluator/protocol defects in Evaluation Setup and identify which
results are invalidated. Analysis-only defects remain with Analysis Experiments.
Do not silently change the protocol or rerun unaffected experiments. Keep historical
artifacts and avoid interpreting a documentation-only change as scientific invalidity.
