---
name: ml-trainer-light
description: Conduct iterative ML research using five research activities, traceable code and experiments, Pareto and UCT suggestions, rebuildable research memory, independent autonomous stop review, and verified direct delivery. Use for improving a model on a user-defined task or continuing an existing study.
metadata:
  version: "0.2.6"
---

# Iterative ML research

Improve model performance against the user's complete task objective. Preserve
their method restrictions, data and evaluation requirements, resource limits,
budget and requested deliverables. Use this Skill directly with a task or an
existing project. The Agent conducts the research; the scripts record evidence,
derive history and support decisions. There is no separate research controller.

The five activities are **method design → experiment design → code
implementation → experiment execution → result analysis**. They form an
iterative research loop. A failed execution can return to implementation;
an informative negative can change the hypothesis. Completing an activity or
obtaining one improvement does not establish that research is finished.

Read [research-workflow.md](references/research-workflow.md) for detailed
scientific and operational guidance. Read [project-profile.md](references/project-profile.md)
when initializing, restoring or calling the tools, and
[evidence.md](references/evidence.md) for evidence, reuse and stop-review contracts.

## Start or resume

1. Read the actual user task and supplied project, data, baseline and scorer.
   Establish the goal, allowed inputs, fixed split and metrics before comparison.
   Follow the user's data usage and division requirements. Where details are
   absent, use the supplied project/scorer convention; clarify a consequential
   gap rather than inventing an incompatible evaluation.
2. Recover an existing study before creating another one. Read its configuration,
   latest continuation, pending launches, Search/Full evidence, Memory and
   Pareto/UCT state. Preserve its clock, budget and history.
3. If a baseline is provided, use its supplied implementation and retain its
   original version, recipe and results. There is no independent baseline
   review or reviewer approval before execution. A tuned derivative is a new
   candidate, not a replacement for the original reference. A task without a
   baseline does not require constructing one as a Skill prerequisite.
4. Configure only the datasets, repeats and evaluation scopes needed by the
   task. Full is optional: define it when the task has a final evaluation or
   larger verification protocol. The Skill does not create an extra held-out
   split or mandate multiple seeds/datasets.

The study stores one append-only ledger plus bound run records and artifacts.
The tool generates IDs, fingerprints, snapshots, execution status, comparison
keys and selection state. Supply scientific hypotheses, mechanisms, interventions,
falsifiers, actual dependency paths and interpretation; do not hand-fill computed
fields or maintain another factual Memory.

## Design methods and experiments

Begin **Method design** by reading comparable Pareto/UCT state and relevant
history from `context`. Use the current UCT recommendation as the default actual
implementation parent and starting point for reasoning. If no eligible measured
parent exists, use the supplied starting method or task evidence. Its default Memory contains candidate
summaries and shared `findings` referenced by
`analysis_ids`. Look for mechanisms already tested, trustworthy positive and
negative results, failure causes, uncertainties and promising unexecuted ideas.

Memory preserves actual conclusions, not just scores. An excerpt is quoted text,
not a complete scientific summary. Use `inspect` when `detail_required` marks
information needed for a decision; narrow the query/protocol or read parents
separately if the budget cannot cover them. Do not re-read full history when
the relevant information is already available.
The default `context` budgets the entire compact response, including population
and Memory. All eligible parent IDs remain visible; omitted statistics and source
details are presentation omissions, not exclusions. Use `inspect` for candidate
details or `context` with `full:true` for the complete population/history.

Pareto retains methods with different measured advantages. UCT recommends
which existing method to explore using real completed child outcomes. Its default
active pool contains **at most eight eligible measured versions per comparison
group**: fill successive Pareto layers, then use normalized crowding distance
if the boundary layer will not fit. With eight or fewer, retain every eligible
version, including dominated and equal-score methods. Recompute from current
evidence on each context read; retain the full frontier, history and UCT statistics.
`active_ids` is the UCT pool; `eligible_parent_ids` is the complete set of valid
potential parents. Follow a user's requested pool size through the study's
optional `parent_pool_size` setting. See the workflow for tie handling.

Default to inheriting the recommended parent's real measured implementation.
Choose another eligible parent or a new root only when the user's instruction
or concrete, traceable evidence justifies departing from that recommendation.
Compare a viable recommendation-based option with the alternative, or explain
why none is feasible. Record the reason before implementation; without sufficient
grounds, use the recommendation.
See the workflow's exception criteria. Inheritance permits substantial changes
to architecture, objectives and training, including mechanisms from other methods.

Use prior evidence to guide innovation within the user's allowed space. When
uncertainty is high, consider substantively different credible mechanisms;
as evidence strengthens, concentrate on promising directions while retaining
valuable alternatives. The first workable method must not collapse open-ended
research to minor variants. Explain an all-local plan when credible high-value
alternatives remain; mechanism diversity does not itself require changing parents.
No fixed diversity quota applies.

Within Method design, **choose a parent → brainstorm with Memory → compare with
Memory → select methods → design experiments**. Default to **four candidate
methods and one selected for execution**; follow a user-requested alternative
count. Use the parent's experience and relevant history across other methods to
generate the candidates, then use Memory again to reason about their supporting
and contrary evidence, overlap with prior work, potential, information value and
cost. Reuse already-read evidence; retrieve more only for a material gap.
Brainstorm across mechanisms and methods, then apply the default-inheritance
rule when selecting what to implement. Switching the actual parent or starting
a new method requires the evidence-based exception described above.
Keep a compact comparison and selection rationale in the existing shared
analysis, with useful deferred directions in its questions; see the workflow's
brainstorm step. Formulate the selected mechanism, intervention, expected effect
and falsifier before **Experiment design**.

Initial methods and justified new methods can be roots without an extra
permission or `root_reason` field; explain departures in the existing analysis.
If the method inherits a measured implementation, record its actual parent and restore that
parent's Git snapshot before editing. A root does not receive a fictional UCT
parent; combination sources can be described in the scientific proposal without
inventing extra ancestry fields.

Design comparable experiments under the user's protocol. Identify the actual
intervention and useful diagnostics/ablations/repeats for the claim. Respect
which labels and inputs are available at prediction time. Do not change splits,
metrics or eligible data to improve the reported number. A deliberate protocol
change must be disclosed and compared separately.

Choose experiments for performance potential and information value under the
actual resource limits. Cheap execution alone does not justify a weak proxy or
method. Select the scientific work before deciding safe concurrency; use suitable
available hardware without filling capacity with low-value experiments.

## Implement, run and learn

The Agent writes or adapts training and evaluation programs and chooses argv
commands. The small `run` operation invokes them, captures logs and automatically
binds evidence. There is no separate execution framework or training algorithm
inside the Skill.

- Bind the code, actual recipe files, configuration, command, data and scorer
  dependencies. One candidate denotes one immutable executed method. A draft
  can be replaced before launch; changing an executed method requires a new
  candidate. A retry retains that method and receives a new run ID.
- Before an expensive run, smoke the actual interpreter and complete
  training → predictions → serialization → scorer path. Check finite values,
  IDs/coverage and task-specific layout. Smoke checks engineering operability
  only; its scores and loss changes must not judge method effectiveness or
  select/reject scientific directions. Scientific pilots and mechanism diagnostics
  are separate experiments: they may inform priorities, but an unconfirmed
  mechanism or a small proxy's lack of gain is not an automatic veto on task-
  protocol training/evaluation. Do not invent minimum-gain or diagnostic-score
  admission gates. Preserve user-declared decision rules and genuine correctness,
  data-boundary and feasibility checks; not every proposal must be executed.
- `prepare` captures real material and a recoverable Git version. `run` verifies
  the prepared material, chooses training/exact reuse/rescoring, executes the
  necessary commands, then verifies material again and binds outputs/metrics/logs.
  The scorer recomputes metrics from raw outputs and the declared data.
- Estimate output size and concurrent temporary copies before costly execution.
  Use the smallest representation sufficient for scoring, rescoring and necessary
  diagnostics. Completed identical outputs can share immutable storage after
  byte verification. Never modify a shared completed artifact in place.
- The built-in runner is synchronous with a targeted child timeout. Long research
  controllers must use the host's native live-steering interface and managed
  inspection. Follow project process/monitoring requirements. Do not replay a
  healthy or unknown launch blindly.
- `settle` records genuine completed comparisons or engineering failures.
  `analyze` records what the results establish, what remains uncertain and what
  evidence to obtain next. Actual completed child exploration updates UCT once;
  retries, cached scores and rescoring do not create new visits.

Distinguish four situations: a valid comparable negative, an engineering failure,
insufficient comparable evidence and an unexecuted hypothesis. Interpret multiple
metrics and datasets together. A direction that fails under one condition may be
worth retesting under a materially different condition; preserve why it failed.
Default Search Memory and selection exclude Full metrics.

Memory retains complete facts and scientific analysis, including qualified negatives
and source links. Its bounded context prioritizes the selected parent, query relevance,
recorded open questions, comparable measurements, supplied mechanism/uncertainty
evidence and distinct mechanisms. Read shared `findings` and the derived
`reason` and any additional `selection_reasons`; inspect omitted or excerpted material before relying on it.
Use retained future directions in the next design and check later evidence before
repeating them. These priorities do not decide scientific support or stop research.

## Continue, stop and deliver

Default to continuing useful innovation against the whole user objective.
Autonomous stopping needs evidence that the user's actual end conditions are
supported, or that substantive exploration and evidence-based treatment of
remaining credible allowed directions justify ending research, including an
honest unmet conclusion. Before claiming saturation, account for credible
task-appropriate untested directions or explain why each is not worth pursuing.

Do not infer overall saturation from many variants of one family, a completed
branch, one gain, local negative results, a stable frontier or resolving previous
reviewer objections. Scope negatives to the tested intervention and conditions;
one local decline may not refute a wider direction. If the current direction is
refuted and a concrete feasible high-value alternative remains, continue or pivot
through another parent, a combination or a new root. A different mechanism does
not by itself create a different user task.

Neither Pareto nor UCT declares success or decides when to stop. Do not invent
gain targets, time budgets, trial/family quotas or mandatory switching ratios.
Do not require exhaustive search or proof of global optimality. Conditions that
require Full remain unconfirmed until Full; missing final confirmation alone does
not require more invention. See the workflow for the whole-task review questions.

Autonomous closure follows **propose ending Search → independent Search-stop
review → fix real selected versions → planned Full/necessary supplements → final
analysis → direct delivery**. The reviewer assesses whether the exploration and
evidence justify ending innovation. It can support a substantiated result or an
honest unmet conclusion after sufficient exploration. Unfinished Full alone is
not a reason to continue inventing methods.

- `stop-request` produces the exact goal, real selected versions, evidence hash,
  Memory summary, derived task constraints/objectives and candidate index.
  Delegate its exact task independently using the native read-only reviewer.
  Require reasons about the actual end conditions, substantive mechanism coverage,
  remaining task-appropriate directions and their value. Addressing previous FAIL
  findings does not replace reassessing the whole goal. Inspect the original report.
- `finish` records autonomous/user/budget stop sources separately. Autonomous
  requires an independently completed PASS bound to this request. User stop
  cites the actual instruction; budget closure uses the original clock and the
  justified reserve for this task. No source automatically proves scientific success.
- Run the selected version under the user's planned Full protocol when present.
  Respect held-out access rules if that protocol has them. Without a separately
  planned Full scope, deliver the verified selected Search evidence and state its
  limits rather than creating a new data split.
- Write final scientific analysis; `export` checks selected evidence and produces
  real tables, appropriate Pareto figures, Memory and a source index. Missing or
  changed evidence remains pending. Describe uncertainty and negative outcomes
  accurately. Delivery is direct; this package does not route to M1 or M3.
- An explicit continuation uses `resume` with the instruction source, quote and
  current goal. It preserves history/budget, supersedes the old stop and requires
  fresh review for the next autonomous closure. Disclose previously exposed Full
  results while using Search evidence for further selection.

Hashes establish identity and provenance, not scientific correctness. The Agent
owns the scientific reasoning. Separate fixture verification, actual CPU execution,
Agent behavior and same-budget research effectiveness in any validation report.
