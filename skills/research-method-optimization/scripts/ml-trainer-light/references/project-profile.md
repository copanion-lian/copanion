# Project settings and tool interface

Invoke `python <skill>/scripts/evolve.py STUDY ACTION --input args.json`.
The Python interface exposes `evolve.Study` and the same operations. JSON is
UTF-8; commands are argv arrays, not shell strings. Python 3.10+ and Git are
needed by the tools; the user's programs own their ML dependencies.

The Agent supplies scientific intent and actual material. Generated candidate/run
IDs, hashes, statuses, comparison keys, selected flags and Git snapshots are
tool-owned. Do not create a second canonical state document.

## Initialize and recover

`init` takes the study object shown in `assets/study.example.json`:

- `goal`: the complete research objective.
- `task_contract`: the user's prediction, allowed-data and evaluation requirements.
- `datasets`: only the task's required datasets. Each has a `search` description
  and actual role-to-file mapping. Optional `full` describes the user's final
  verification protocol; it can use a larger recipe or the same split when that
  is the supplied protocol. The Skill does not mandate a separate held-out set.
- `seeds`: the repeats planned for this task, at least one unique integer.
  Optional `full_seeds` sets final repeats. There is no universal repeat quota.
- `objectives`: metric names mapped to `higher` or `lower`.
- `scoring`: dependency `files`, argv `command` and metric `semantics`.
  Optional `core_files` is a nonempty subset of scoring dependencies needed for
  the declared core objectives; it must not omit an actual metric dependency.
- Optional `budget_seconds`: the user's actual budget, not a tool-invented limit.
- Optional `parent_pool_size`: maximum active UCT parents per comparison group,
  default `8`; a positive integer overrides it, and `null` keeps all eligible
  parents active. Configure it from the user's preference. It changes no evidence,
  history or accumulated UCT statistics, and requires no hand-maintained pool.

Paths for data, scorer, review instructions and final analysis resolve under
the study directory. `code_root` is an absolute Git checkout root with at least
one commit. Initialization never overwrites an existing study or resets its clock.
Keep the original user task available for interpretation and source navigation.

To recover, construct `Study(STUDY)` and inspect `history()`, `active_stop()`,
`continuation()`, `facts()` and `context()`. The ledger is append-only;
projections can be rebuilt. Locks cover short writes, never training or review.

## Proposal and binding

`propose` takes `{"proposal": {...}}`:

```json
{"proposal":{"parent_id":"<recommended measured parent ID>","hypothesis":"The intervention may address the observed error","mechanism":"Describe the proposed mechanism","intervention":"Describe the actual change","falsifier":"Describe evidence that would contradict the hypothesis","role":"proposed","questions":[]}}
```

`candidate_id` is generated unless an optional readable ID is supplied. Roles
are `baseline`, `control` and `proposed`; none requires baseline fidelity review.
Use provided baselines as original references and tuned variants as candidates.
Default `parent_id` to the current UCT recommendation and actually inherit its
captured implementation. A different parent or new root follows the workflow's
evidence-based exception; initial research without an eligible parent can start
from the supplied method or task evidence. For a genuine new root, `parent_id`
is null or omitted, with no extra `root_reason`. Never invent ancestry to match
the recommendation. For inheritance, supply the actual parent ID and, if needed,
`parent_comparison_key`. The tool binds its measured version. External immutable
references can set `parent_eligible:false` when they cannot be expanded.
A proposal can remain unimplemented until chosen for execution.

`bind` takes:

```json
{"candidate_id":"<returned ID>","implementation":{"code_root":"/absolute/checkout","implementation_files":["train.py","recipe.json"],"configuration_files":["recipe.json"],"config":{},"command":["{python}","{code}/train.py","--input","{data:train}","--evaluation-input","{data:evaluation}","--seed","{seed}","--output","{output}"]}}
```

Include every actual executable dependency and preplanned final recipe in the
capture. `configuration_files` is a declared subset, not inferred from suffixes.
One candidate retains one immutable executed method. A draft binding may be
replaced before launch; changes after launch need a new candidate. Retries keep
the same method and get a new run ID.

Commands support `{python}`, `{code}`, `{workspace}`, `{scoring}`, `{dataset}`,
`{seed}`, `{scope}`, `{output}`, `{metrics}` and `{data:ROLE}`. Data role names
are those declared by the task. Training writes raw output to `{output}`; its
`.json` suffix is conventional, while the scorer determines the actual format.
Scoring writes a JSON object of finite metric values to `{metrics}` using the
raw output and captured data. Invoke frozen scorer files through `{scoring}`.

## Prepare and run

`prepare`: `{"candidate_id":"<ID>","dataset_id":"dataset","seed":0,"scope":"search"}`.
Dataset/seed can be omitted when exactly one is planned. Scope is Search by
default. Returns run ID, immutable plan, real snapshot, captures and comparison
key. It does not launch or request baseline review.

`run`: `{"run_id":"<returned ID>","timeout":120}`. Timeout is optional and
bounds each training/scoring child; do not impose an arbitrary timeout on a
user-authorized long job. Success binds raw output, metrics, frozen scorer and
logs. Failure retains error/logs and does not become a scientific negative.
Prepare a new run for a retry; an unknown existing launch must be inspected first.

The operation chooses `run`, `reuse_scores` or `rescore_outputs` from intact
evidence. Rescoring uses an isolated output copy. After scoring exits, identical
verified bytes and unchanged file identities can share immutable storage on a
supported filesystem. This reduces retained copies, not concurrent temporary
peak use. Preserve bound paths and never edit completed shared output in place.

## Settle and analyze

`settle`: `{"candidate_ids":["<IDs in the completed comparison>"]}`.
Record the genuine joint batch when comparison coverage is complete or a real
engineering failure is known. Identical settlement is idempotent. Partial cells
are observations, not a complete candidate result. Retries, reuse and rescoring
do not generate another UCT exploration.

`analyze`: `{"candidate_ids":["<IDs>"],"conclusion":"Substantive interpretation and conditions","questions":["Unresolved question"],"evidence":["optional/diagnostics.md"]}`.
The tool generates `analysis_id` and binds optional artifact sources. Conclusions
and questions are the Agent's scientific input. They do not manufacture metrics.
One analysis can relate to several candidates and is represented once in Memory.
For the pre-implementation design comparison, reuse `conclusion` to record the
tool-returned UCT recommendation, actual parent/root choice and selection reasoning.
A departure needs concrete supporting evidence and why the recommendation-based
option is deferred. Follow the workflow's criteria; no extra schema or ledger is needed.

## Context, detail and restoration

`context`: `{"query":"relevant mechanism or issue","seed":0,"count":1,"parent_ids":[],"comparison_key":null,"max_chars":16000}`.
The default response contains compact protocol-specific frontiers, every eligible
parent ID, the bounded `active_ids`, recommended-parent metrics/statistics and a
Search Memory brief. `parent_pool_size` reports the configured capacity;
`parent_policy` is `pareto_layers_crowding` by default or `all_measured` when uncapped.
UCT recommends only from `active_ids`. `eligible_parent_ids` remains the complete
valid-parent set for history, inspection and actual implementation inheritance;
`frontier_ids` remains the complete first Pareto layer. Full details distinguish
`outside_parent_pool` from `invalid_lineage` in `inactive_reasons`.
Reading it consumes no visit. `max_chars` budgets the entire compact serialized
JSON response, including population, Memory and `budget` metadata, not tokens
or parent eligibility. The CLI emits compact JSON for this default response.
`budget.serialized_chars` reports its actual size. The minimum is 1024, but a
complete parent index plus the Memory envelope may require more: a too-small
budget raises an explicit required-size error, never a top-K pool restriction.
Additional population statistics are included when space permits; `detail_counts`
and `detail_required` identify the compact view, not scientific exclusions.

Brief `items` contain hypotheses, mechanisms, results, open questions and
`analysis_ids`; shared conclusions are in `findings[analysis_id]`. Long prose
has actual excerpts and `detail_required`. Coverage distinguishes substantive
summaries from locator-only records, and `omitted` counts undisplayed records.
Resolve missing information with detail reads before relying on it.
Brief comparisons group directional deltas by reference and objective. Source
artifacts and their complete hashes remain in the full analysis/`inspect` result;
they are not repeated beside every brief conclusion.

With several protocols, choose `comparison_key`. Pass actual `parent_ids` for
focused Memory reads when a justified departure selects a different parent;
this does not change the tool's UCT recommendation. Unexecuted directions without
a protocol remain visible. A new method still benefits from relevant Memory.

`context` with `full:true` returns the complete population and Memory format 3:
each `occurrence` once, group indices into occurrences, `analyses` once keyed by
ID, and run evidence locators. This explicit detail response is not bounded by
`max_chars`; that argument still bounds its nested Memory brief. Use detail only
for information missing from the compact view, not to repeat extraction of
unchanged facts. Use `comparison_key` to narrow a compact protocol view.
`inspect`: `{"candidate_id":"<ID>","scope":"search","comparison_key":"optional exact group"}`
returns complete candidate records with resolved scientific analyses.

`restore`: `{"candidate_id":"<ID>","destination":"/absolute/new-checkout","branch":"ruifeng/new-method","comparison_key":"optional exact group"}`.
It verifies measured parent bytes and restores the captured Git commit. Use a
new destination outside the source checkout and follow the project's branch
convention. Prefer a managed-worktree API when it can target this repository;
this helper supports standalone repositories without that integration.

## Stop, final verification and delivery

`stop-request`: `{"candidate_ids":["<real selected IDs>"],"rationale":"Why ending innovation is justified","conclusion":"supported"}`.
`unmet` is equally valid. Supply `comparison_key` when rescoring produced several
eligible protocol views. The response contains the exact independent reviewer
task, request ID, evidence hash, candidate index and Memory summary. Task constraints,
objectives and the review-task digest are generated from existing records/code;
do not hand-fill another stop-condition form or computed identity.

Write `rationale` using the whole user goal: which actual end conditions are
supported, or why the remaining credible task-appropriate directions are not
worth pursuing after substantive exploration. Discuss other mechanisms, parents,
combinations and roots when relevant. A completed local branch, variants of one
family, one gain or resolved previous FAIL findings are insufficient by themselves.
No fixed gain, trial/family count or implicit time budget is introduced.
For example, `unmet` can explain valid negatives and evidence-based exclusions
while retaining the actual unresolved goal; it must not claim global optimality.

Delegate the returned task intact, including its request ID. The reviewer judges
actual conditions, comparable evidence, mechanism coverage, Memory omissions,
remaining directions and next-step value in its existing findings. User or budget
stops still bind their actual operational sources and require no autonomous PASS.
Full-dependent conditions remain unconfirmed until Full; preserve held-out rules.

`finish` is called through the same CLI:

- Autonomous: `request_id`, `source:"autonomous"`, original native `report`,
  optional `log_root` for the real/relocated agent logs.
- User stop: `request_id`, `source:"user"`, study-local `instruction_path`
  and literal `quote` from the actual user instruction.
- Budget: `request_id`, `source:"budget"`, justified `reserve_seconds` and
  `budget_reason`, evaluated against the original initialization clock/budget.

The Agent interprets user intent; the tool verifies its recorded source and
binding. No new proposals or Search edits after an accepted stop.

When the task has a Full scope, prepare/run selected candidates with
`scope:"full"` and their selected method. Full evidence has its own protocol
and does not enter Search selection. With no Full scope, selected verified
Search evidence is sufficient for the tool's version check, subject to the
user's requested delivery and honest limits.

`export`: `{"final_analysis":"final-analysis.md"}`. Returns
`ready_for_delivery`, concrete issues, real `final_versions`, figures and source
index. It writes `analysis/results.csv`, `results.md`, verified facts, Pareto,
Memory and `delivery.json`/`delivery.md`. Evidence readiness does not by itself
mean the Agent has delivered every task-specific artifact.

`resume`: `{"instruction_path":"continue.txt","quote":"literal continuation instruction","goal":"complete updated goal"}`.
Only an actual explicit continuation supersedes a stop. It preserves clocks,
protocols, run evidence, settlements and analyses. Old stop review cannot authorize
the resumed closeout. Disclose prior Full exposure and select on Search evidence.

## Migration from 0.2.0

Existing study/event/run evidence remains readable and is not rewritten.
Baseline review fields are historical material, never a new execution/eligibility
requirement. Removed baseline report arguments are not part of the new `run` API.
Use `evolve.py` as the entry, shared Memory analysis references, and
`ready_for_delivery` in place of the former M3 readiness output. The package
contains no M1/M3 bridge or old capped-parent selector mode.
