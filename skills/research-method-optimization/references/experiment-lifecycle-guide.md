# Experiment Lifecycle

Register experiment IDs, names, types and statuses in `experiments/experiments.json`
using [experiments.json](../templates/experiments.json). Preserve unrelated entries.
Detailed protocol and result registration follow the
[contract guide](contract-filling-guide.md); method history follows the
[method versions guide](method-versions-guide.md).

## Purpose and Maintenance Logic

This file is the experiment inventory and workflow-status source, not a result or
method registry. Add an entry when a study is designed; update only its status as
its owning stage executes and reviews it. Keep detailed protocol/results in the
contract and version history in the method index. Preserve unrelated studies.

**Template:** [experiments.json](../templates/experiments.json)
**Output:** `problems/<pid>/experiments/experiments.json`

| Field | Meaning | Filling requirements |
|---|---|---|
| `template` | Source example marker. | Remove from instantiated records. |
| `experiments` | Studies belonging to this research problem. | One entry per stable experiment ID; preserve historical entries. |
| `experiments[].experiment_id` | Stable study identity. | Match its contract and experiment directory; do not reuse IDs. |
| `experiments[].experiment_type` | Study role. | Choose main, ablation or analysis; match the contract. |
| `experiments[].experiment_name` | Human-readable study name. | Match the contract and describe the actual study. |
| `experiments[].status` | Workflow state. | Choose pending, active, revise, completed or discarded using the ownership rules below. Not a performance/success score. |

### Experiment Status Ownership

Update entries by experiment ID and preserve unrelated experiments. These rules
apply to `experiments/experiments.json`, not method or implementation status.

| Status | Meaning |
|---|---|
| `pending` | Registered but not started. |
| `active` | Current work and validation target; several experiments may form one stage's batch. |
| `revise` | Awaiting repairs identified by Experimental Review. |
| `completed` | Contract covered by valid full results and evidence after successful completion checks. This does not imply method superiority or overall review approval. |
| `discarded` | Abandoned with a written reason and preserved records/evidence. |

| Stage | Registration and status responsibility |
|---|---|
| Evaluation Setup | Register the main experiment and activate setup repairs. Initial setup leaves the main experiment active for optimization. After approved ACCEPT, complete a repaired study only if its whole contract is covered; otherwise keep it active for downstream reevaluation. |
| Method Optimization | Activate the current experiment, including repairs. After approved ACCEPT, mark it completed only if its full contract comparisons and evidence are covered. Reopen affected completed studies when changes invalidate their evidence. |
| Analysis Experiments | Register supporting studies. Keep every study in this round active through stage completion checks; after approved ACCEPT, mark the valid finished batch completed. Sequential execution does not remove studies from the check batch. |
| Experimental Review | Confirm valid complete studies as completed, mark required repairs revise, and mark justified abandoned studies discarded. Record the owning stage, issues, and resolution criteria in experiment_review.md. Do not execute experiments or activate repairs. |

Only Experimental Review assigns `revise` or `discarded`. Execution stages read
`experiment_review.md` and the handoff, change their assigned repair targets to
`active`, and preserve unrelated entries and historical evidence. An unfavorable
result alone does not justify discarding a study. Explain abandonment and its
effect on evidence coverage in the review; unmet user requirements stay visible.

Keep current targets active through ACCEPT checks; historical artifact directories
are not new validation targets. Apply approved lifecycle changes after the review.
Completion does not mean that the proposed method surpassed the baselines.

Keep valid unaffected studies completed. A revise verdict does not reopen every
experiment, and a pass verdict does not automatically complete pending studies.
An unmet performance goal remains disclosed even if full comparisons are complete.
