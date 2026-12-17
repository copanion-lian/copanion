# Method Optimization Template Guide

## Purpose and Filling Order

Use the local templates and field guides below. They use the same record structure
as Evaluation Setup. Preserve the existing experimental protocol and baseline
results; do not rebuild completed setup records during method optimization.

1. Write the new version's hypothesis and execution plan in versions/<version_id>.md.
   Keep parameter tuning for the same method idea within that version.
2. Save native artifacts during execution. After evaluating the version, register
   its one selected result in method_versions.json, including the exact commit,
   performance and seven evidence categories. Retain tuning trials in native logs.
3. At stage closeout, copy the selected full version's result and evidence into
   experiment_contract.json. Do not update final selections for every trial.

## Templates and Field Guides

| Record | Local template | Field meanings and filling requirements |
|---|---|---|
| Experimental protocol and final comparison | [experiment_contract.json](../templates/experiment_contract.json) | [Contract guide](contract-filling-guide.md) |
| Method ancestry and one result per version | [method_versions.json](../templates/method_versions.json) | [Method versions guide](method-versions-guide.md) |
| Per-version scheme and execution details | [implementation.template.md](../templates/implementation.template.md) | [Version document sections](method-versions-guide.md#per-version-implementation-document) |
| Experiment lifecycle index | [experiments.json](../templates/experiments.json) | [Lifecycle guide](experiment-lifecycle-guide.md) |

Use the [implementation and evaluation guide](implementation-evaluation-guide.md)
for execution details. The lifecycle index tracks status, not another copy of results
or evidence. Version Markdown explains the method and execution; do not duplicate
structured performance or evidence there. Reuse existing native artifact paths.

Check newly changed fields and links after registration. Run the contract field/path
checker at closeout; do not repeatedly audit unchanged evidence while experiments
can proceed. Missing registration calls for linking existing artifacts, not retraining.
