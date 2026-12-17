# Evidence, reuse and independent Search stopping

This contract protects the link from a scientific proposal to the actual executed
version and measured result. It does not implement scientific judgment or a
stage scheduler. The Agent chooses methods and interprets evidence.

## One factual history

`study.json` declares the user task and protocol. `events.jsonl` records proposals,
bindings, launches, results, settlements, analyses, stops and continuations.
Each registered result has a file digest; raw outputs, metrics, logs and retained
scorer files are bound in its execution evidence.

`research_state.py` reads/writes this history and aggregates already verified
measurements. It derives current stop state, planned coverage, comparable vectors
and statistics. It never hashes Git/data/output files or independently grants
evidence validity. Memory, Pareto and reports consume that same derived view.

`evidence.py` owns actual material capture, snapshots/restoration, integrity and
reuse decisions. In one synchronous operation it deduplicates hashes using file
identity, size and modification metadata. A later operation re-reads material;
there is no cache across training or scoring that could hide changes.

Memory is a rebuildable experience view, not another persistent fact authority.
Research interpretations come from the existing analysis events and artifacts.
Format 3 uses candidate/run references and one shared analysis representation.

## Candidate, actual method and attempt

A candidate is a scientific proposal with one immutable executed method. A run is
one dataset/seed/scope execution attempt; several runs can measure that candidate.
A Git snapshot records recoverable code; captured bytes and recipes determine
method identity. Unrelated bookkeeping commits do not establish a new method.

Before execution, the tool captures code/configuration, mechanism, command,
declared data roles/split semantics, seeds, scorer and metric/task meanings.
The snapshot uses a temporary Git index, preserving the user's branch/index.
A durable reference keeps the measured version recoverable.

If the candidate inherits, it binds a real measured parent and restores that
version. Subsequent child commits on its restored branch are allowed. A parent ID
without its actual starting version is insufficient. New roots need no parent;
scientific motivation belongs in existing proposal fields, without an additional
approval gate. Describing a combination does not manufacture a second Git parent.

Declare actual dependencies. Hashes cannot infer missing data/scorer inputs or
prove scientific fidelity. The user's baseline uses this same binding path;
there is no independent baseline fidelity review.

## Execution closure

`prepare` captures the intended version; `run` rechecks it before launch.
The entry invokes the Agent's command and frozen scorer with separate logs.
After execution, changed material or protocol invalidates the attempt. Only
finite numeric metrics with all required objectives can be successful measurements.
The result then binds raw output, metrics, logs and scorer sources automatically.

Failure retains its error and available logs. A launch without a terminal result
remains unresolved until real process/output evidence is inspected. Do not blindly
replay an active command or alter history to make it appear finished.

The small wrapper supports targeted child timeouts and contains no liveness
signal-zero probes. It is not a job scheduler. Follow the project's process and
native steering requirements for long-running research controllers.

## Reuse and rescoring

The tool compares complete execution identity and verifies existing artifacts:

- Same training/scoring material and intact metrics: reuse scores.
- Same training material and intact raw outputs, with changed scoring material
  or mismatched recorded metric summary: independently rescore those outputs.
- Changed training/data/recipe material or unavailable/corrupt required artifacts:
  do not reuse that result; execute the required work or recover authentic evidence.

A relocation can preserve identity through portable paths; merely using the same
dataset name or commit message cannot. Scorer dependencies and their retained
bytes remain evidence, including existing Python package initializers. Legacy
comparison projections can still be read, without retaining a new Attempt/registry
framework in the standalone capture API.

During rescoring, keep the original prediction isolated from scorer writes.
After scoring exits, verified byte equality and unchanged file identities permit
immutable hard-link sharing on supported filesystems. Unsupported linking retains
the independent copy. Do not delete bound paths or edit completed shared bytes.

Every planned dataset/seed cell must have intact comparable evidence before a
complete vector is formed. One candidate cannot pool different method versions;
different protocols remain separate. Partial observations do not establish a
complete scientific negative. The tool does not invent statistical significance.

## UCT and Memory feedback

Pareto retains all nondominated measured vectors, including equal vectors.
UCT suggests parents from the active pool, default at most eight per protocol,
filled by Pareto layers and boundary-layer crowding. Eligible dominated methods
can be active. Pool filtering preserves the full lineage, cumulative exploration
statistics and Pareto-novelty rewards computed from the complete history.
Neither a frontier nor reward is a success/stop verdict.

Only a real child's first terminal settlement credits exploration to its actual
parent. Retry, exact reuse and rescoring do not create new visits. A new root
does not credit the unused recommended parent. Historical feedback stays with
the protocol evidence actually available at that settlement; later measurements
do not rewrite what was known then.

Memory distinguishes deferred, unresolved and valid tested results. Scientific
negatives retain their comparable evidence and conditions; engineering failures
remain failures. Shared analyses occur once. Default Search context excludes Full
metrics, quotes real conclusions and exposes truncation/coverage explicitly.
`inspect` resolves complete candidate analyses and source references as needed.

## Independent autonomous stop review

Baseline review is removed. The sole independent review added by this Skill is
the review of a proposed autonomous Search stop. Ordinary smoke and completion
checks are separate operational concerns.

`stop-request` binds the full current goal, rationale, selected measured versions,
Search evidence, candidate index, relevant Memory and continuation. Give its exact
task/request ID to an independent native read-only reviewer. The reviewer evaluates
substantive exploration, supported gains or sufficiently explored negative findings,
promising unresolved directions and the proposed real versions. It does not enforce
a fixed percentage/trial threshold or demand unfinished Full before ending innovation.

Scientific sufficiency is separate from request/report integrity. Findings must
distinguish actual user end conditions, local branch closure and an end to the
overall allowed research. Before saturation, account for credible task-appropriate
untested directions or give evidence-based reasons they are not worth pursuing.
Many variants of one family, local negatives or fixing prior review objections
cannot alone establish that coverage. A new mechanism, other parent, combination
or root remains task-appropriate unless the user's boundary excludes it. If a
concrete feasible high-value alternative survives, recommend continuing or pivoting.
Scope negatives to tested interventions; do not require exhaustive search or
abstract possibilities to be eliminated. The workflow contains the review questions.

The tool derives task constraints and objectives from the existing study. New
requests bind the generated review task's digest into their identity, so changing
the review instructions or policy cannot reuse a previous request's PASS. These
are request snapshots, not another factual authority or Agent-filled identity.
Existing requests and accepted historical decisions remain readable.

The response is one JSON object containing `verdict` PASS/FAIL, exact `request_id`,
substantive `findings` and `limitations`. A PASS authorizes ending innovation;
it does not establish scientific success or completed final evaluation.

Conditions that require Full remain pending until that confirmation. A justified
Search method selection can proceed to Full without claiming those conditions
already hold; missing Full alone does not demand further invention. Restricted
Full labels, predictions and candidate scores cannot support Search stopping.

The current native report contract includes its original report, receipt and durable
agent log. The reader verifies native provenance, read-only delegation, successful
completion, report/log consistency and actual delegated request. Reports outside
the study require the native workspace context on initial acceptance; saved locators
and hashes support later reads or genuine relocation. Main-Agent-written reports
and self-created receipts are not independent evidence.

Scientific FAIL calls for addressing findings. Locator, serialization or native
finalization errors call for inspecting/recovering the original native outcome.
Do not classify delivery errors as scientific rejection or repeat broad review
merely to extract deterministic fields. Extract JSON/CSV/array facts with code.
Do not edit a received report to add the missing identity or change its verdict.

`finish` rechecks the request and current evidence before recording an autonomous
stop. Changed material needs a current request/review. User stopping instead binds
the actual instruction; budget stopping uses the original authorized clock and
justified reserve. They do not impersonate reviewer-supported autonomous closure.

## Final evidence and delivery

Select the true version before the user's planned Full evaluation. Match its
method/recipe to the selected Search method. Respect the task's split and data
access rules; no separate Full dataset is required by the Skill itself.

The entry checks selected evidence, stop provenance, planned final coverage and
the final scientific analysis once. `generate_report.py` presents those checked
facts; it does not independently rescan or grant readiness. Result tables retain
the original baseline when present. Graphs are projections of actual measured
objectives, not claims that projected dominance equals full-dimensional dominance.

`ready_for_delivery` requires complete evidence for the declared task protocol.
An honest unmet conclusion can be ready; a PASS with missing final evidence cannot.
Keep evidence readiness distinct from delivery of requested task-specific files.
There are no M1/M3 readiness receipts or pipeline gates in this independent package.
