# Research workflow

Use this reference to decide what evidence an activity needs and what to do with
its outcome. The five activities are research work conducted by the Agent,
not a program-enforced sequence of phases. Use [project-profile.md](project-profile.md)
for calls and [evidence.md](evidence.md) for the evidence contract.

## Recover the task and history

Read the user's objective in full. A useful experiment on one parent is a step
towards the task, not a substitute objective. Preserve restrictions on methods,
inputs, data use, evaluation, resources and deliverables.

For an existing study, recover `study.json`, the latest continuation, launch/result
events, selected versions and stop status. Obtain comparable Pareto/UCT groups
and relevant Memory. A launch without a terminal result is unresolved; inspect
the actual command/process/artifacts before deciding to retry. Never reset the
initial timestamp or silently discard history to obtain another budget.

For a new study, understand the supplied code/scorer and configure the user's
data and protocol. Do not create a second study merely because the implementation
changes. User-authorized protocol changes remain separate comparison groups.

## Understand data, scoring and the original baseline

Identify the prediction target, allowed features and information available at
prediction time. Understand sample IDs, label alignment, sequence/group boundaries,
scorer output semantics and any relevant sampling convention. Reuse existing
trustworthy data exploration; inspect uncertain assumptions rather than repeatedly
dumping large arrays.

Use the user's supplied split, metric and data restrictions. If the task leaves a
detail unspecified, prefer the existing project's explicit convention. Ask about
a consequential unresolved choice before producing incompatible claims. Do not
assume every task needs random splits, cross-validation or a separate test set.
Search and Full are scopes in the recorded protocol; they do not grant access to
otherwise prohibited data.

When a baseline is supplied, preserve its original implementation, configuration
and result source. Bind reused scores only to intact, compatible evidence. If a
rerun is necessary, execute that supplied version under the same evaluation.
There is no independent fidelity-review gate. Ordinary engineering diagnosis
still applies if the code fails or its output is malformed.

Label tuning or changing the baseline as a candidate intervention. Keep the
original reference in the comparison table; do not redefine it using the best
later configuration. Without a supplied baseline, the Skill does not mandate
constructing one before research can begin.

## 1. Method design

### Select the next exploration

Start each iteration by reading the current comparable Pareto frontier, all
eligible measured parents, UCT recommendation and relevant research Memory.
Consider the whole user goal, not just the last score increase. Use measured
trade-offs, previous findings and unresolved questions to plan exploration from
the UCT recommendation, the default actual parent and brainstorming starting point.
If there is no eligible measured parent yet, start from the supplied method or
task evidence. Keep protocol groups
separate; do not use Full metrics to tune Search.

UCT recommends where more exploration may be useful within the active measured
pool. Default to inheriting its recommended measured implementation; Pareto
explains measured trade-offs. Substantial architectural, objective or training
changes and mechanisms borrowed from other methods can use that same parent.
Keep this round's recommendation while comparing ideas; do not change the seed
or repeatedly request recommendations to obtain a preferred parent. Refresh it
when new evidence or task constraints materially change the selection context.

Depart only when the user's instruction or concrete evidence supports an
exception: the recommended implementation conflicts with an actual task
constraint, or a specific alternative has stronger supported task benefit,
information value or feasibility than a viable recommendation-based option.
Use relevant Memory, measurements, diagnostics or verified implementation facts
to explain why the alternative is worth prioritizing now. If no viable inherited
option exists, explain the specific obstacle. Choosing a new design first and
then citing its incompatibility with the parent is not sufficient justification.
Neither a higher current score, familiarity, generic novelty/diversity, nor a
single engineering failure or non-improvement alone establishes an exception.
Without sufficient grounds, use the recommended parent. Record the comparison
before implementation in the existing design analysis below; no additional
reviewer, approval, mandatory switching ratio or new reason field is required.

The default pool has at most eight methods per comparison group. Take the first
non-dominated layer, remove it from consideration, then take the next layer until
the pool is full. Layers describe measured dominance, not method generations.
Only eligible methods participate. With at most eight eligible methods, all stay
active, even a worse new child. When a layer exceeds the remaining slots, prefer
larger crowding distance: normalize neighbor gaps within each objective, preserve
extreme trade-offs, and ignore constant objectives. Cover distinct metric vectors
before filling with exact duplicates from that layer; break remaining ties by
candidate ID. This is metric diversity, not a claim about mechanism diversity.

`active_ids` is the bounded UCT pool; `eligible_parent_ids` retains every valid
potential parent. The complete `frontier_ids` is not truncated to eight. Each
context read rebuilds the pool from current recorded evidence, independently of
the recommendation seed or display budget. A full pool need not admit every new
child. A method outside the pool retains its Memory, real ancestry and cumulative
UCT statistics, and can reenter when the evidence or requested capacity changes.
Pool membership never creates a visit or changes past rewards; rewards still use
the complete then-visible comparison history. Keep the full lineage so a pooled
descendant remains reachable through an ancestor outside the pool.

Memory and brainstorming remain global to the relevant study. A different real
implementation may be inherited outside the pool under the exception above;
record and restore that actual parent. The pool does not restrict method direction
or force a new root to inherit its thinking starting point. Respect a user-requested
capacity via `parent_pool_size` (positive integer; `null` for all eligible parents).

Keep evidence-conditioned follow-ups and valuable deferred ideas alongside new
directions. Compare performance potential, information value, uncertainty, cost
and downstream options. With high uncertainty, favor substantively different
credible mechanisms; with stronger evidence, focus progressively while keeping
valuable alternatives. Do not let the first workable method collapse an open
task to minor variants. If a credible high-value direction remains untested,
explain an all-local plan with evidence rather than a fixed quota or cheapness.
Mechanism diversity can come from substantial changes to the recommended parent;
considering alternatives does not waive the exception requirement for switching.
The Agent should identify equivalent scientific changes even when their wording
differs; Memory's exact grouping does not perform semantic deduplication for it.

Retrieve the chosen starting parent's experience:
related positive/negative results, mechanistic explanations, known engineering
failures and unresolved questions. Also use relevant experience from other
methods to inform alternatives. The recommended parent focuses reasoning and
is the default implementation base, while hypotheses may explore any allowed
mechanism. Record actual ancestry from implementation inheritance, not inspiration.
Use `context` and resolve its shared `findings`; read `inspect` for important
truncated information. Calling the tool without using its conclusions is not
research memory in practice.

### Brainstorm and select with Memory

After choosing the starting parent, default to **brainstorming four candidate
methods and selecting one for execution**. Follow a different count requested by
the user; this is a per-round design default, not a total experiment budget or a
stopping rule. Selected methods each proceed through experiment design and actual
execution; repair or retry of an unchanged method does not require a new brainstorm.

Use Memory twice in the reasoning:

1. **Generate alternatives.** Use the parent's weaknesses, successful mechanisms,
   qualified negatives and unresolved questions, together with relevant history
   elsewhere in the study. Propose distinct, concrete methods rather than renamed
   copies. Consider modifications of the recommended parent, combinations and
   other methods. Seriously assess a viable recommendation-based option, or
   explain why none is feasible; do not fill the comparison with straw alternatives.
   There is no required quota for any route. State each idea's mechanism and
   the effect or question it tests.
2. **Compare and select.** Revisit relevant Memory for each candidate: what supports
   or contradicts it, under which conditions, and whether later work already
   answered its question. Compare expected task benefit, uncertainty, information
   value, feasibility and cost. Explain why the selected method is preferable now
   and why each alternative is deferred or excluded. Missing evidence is uncertainty,
   an engineering failure is not a scientific refutation, and a past negative does
   not prohibit testing a meaningfully different condition. Use existing source
   references for material claims; retrieve additional detail only when needed.
   Apply the exception criteria above before selecting another actual parent or
   a new root; otherwise select a method inheriting the recommended implementation.

UCT supplies the default parent, not an automatic ranking of untested ideas.
Memory informs both generation and selection, including evidence for a justified
departure from the recommended implementation. Neither an invented numeric score
nor a separate reviewer is needed to choose among these hypotheses.

After registering the selected proposal(s) and before implementation, save one
compact shared `analyze` record with this round's UCT-recommended ID(s) copied
from the tool response, the actual parent or new-root choice, candidate comparison
and selection reasons. For a departure, cite the supporting evidence and explain
why the recommendation-based option is deferred. Label this as pre-execution
design reasoning, not a measured result; do not invent reasons after seeing results.
Use its existing `questions` for valuable deferred directions and conditions for revisiting them;
an unselected idea is not a negative result or a completed exploration. Keep each
alternative concise rather than creating four full proposal records just to meet
the brainstorm count. This reuses the existing ledger and Memory without another
database, new identity fields or repeated copies of the comparison. Later result
analysis updates the evidence for the next round.

### Design the intervention

Identify a mechanism that could improve the user's task and a falsifiable
expected effect. Explain how the intervention addresses observed weaknesses
or uncertainty on the chosen route and what information the experiment could
add. Preserve conditions under which a previous idea failed; do not turn one
negative into a universal prohibition.

For inherited implementations, use the recommended parent unless the documented
exception supports another actual parent, and restore its captured revision. For a
new method, leave `parent_id` empty; inspiration alone creates no parent visit.
Record scientific motivation in the proposal's existing
hypothesis/mechanism/intervention fields;
do not invent a parent relationship to satisfy the selector.

## 2. Experiment design

Choose a comparison that can test the mechanism under the fixed user protocol.
State what changes and what stays comparable. When appropriate, separate a
method change from recipe tuning so the observed effect can be interpreted.

Set experiment fidelity and resources proportionally to the question. Distinguish
engineering smoke, scientific pilots/diagnostics and measurement under the task's
declared protocol. A valid Search result can inform rejection under its tested
conditions; a small proxy or unconfirmed mechanism cannot automatically veto a
task-protocol experiment. Stronger claims may need repeats, a targeted ablation
or diagnostics. Do not invent minimum-gain, diagnostic-score or mechanism-proof
admission gates, fixed experiment counts or maximal GPU-use requirements.
User-declared decision rules remain authoritative. Prioritize by reliable
evidence, uncertainty, cost and scientific value; there is no obligation to run
every proposal. Correctness, data-boundary and feasibility failures still justify
repairing or excluding an experiment.

Optimize the user's scientific objective rather than launch convenience. A weak
proxy needs a task-specific scientific justification. Choose valuable experiments
first, then resolve safe concurrency and suitable hardware. Do not add filler
trials to occupy capacity or default to CPU solely because it is easier to launch.
Respect any actual user decision thresholds, uncertainty requirements or
multiplicity plan; a positive point estimate alone does not establish those claims.

Declare all planned dataset/seed cells for a complete result. Partial cells remain
observations, not a full multi-dataset method score. Do not assemble a vector by
choosing the best seed or mixing different code versions.

Choose compact raw outputs that are sufficient for the supplied scorer and any
necessary later rescoring/diagnostics. Estimate dimensions × dtype bytes, model
checkpoints and temporary copies. Do not retain an enormous dense representation
when a smaller valid output contract would support the same required evaluation.
Do not delete existing bound evidence to conceal storage costs.

## 3. Code implementation

Adapt a credible available implementation when that serves the hypothesis.
For a child, restore the real measured parent before editing and keep subsequent
commits on that branch. Follow the project's branch convention and preserve
user changes. Snapshotting uses a temporary Git index and does not reset the
working checkout.

Implement the actual train/predict/score interface and save the real recipe.
Declare executable dependencies and configuration files based on their roles,
not filename suffixes. Include execution-side evaluation code in implementation
dependencies and independent saved-output scoring code in scorer dependencies.
Avoid a single opaque script that cannot be diagnosed.

The Agent supplies command arrays and scientific settings. The tool derives IDs,
Git snapshots, file identities, comparison keys and statuses. A draft binding can
change before launch; after launch, a different method gets a new candidate.
An implementation repair that changes executed bytes is still a new version,
even if the scientific hypothesis is unchanged.

## Smoke and actual environment

Before costly execution, smoke the actual interpreter, checkpoint/model,
prediction serialization and scorer. Verify finite tensors/metrics and the
task's IDs, shape, ordering and coverage. Check dtype/device consistency when
relevant. A synthetic stand-in does not verify the real integration.

Read the failure at its source. Separate environment/import errors, shape/ID
issues, output-contract errors and model instability. Repair the responsible
boundary; do not repeatedly rerun the full training job to discover the same
scoring or serialization error. Smoke results do not enter the formal score table.
They are operability evidence only: finite but unimproved scores or losses are
not a failed smoke and cannot justify rejecting a method, selecting a parent,
stopping exploration or withholding a formal experiment.
If a small run is intended to test effectiveness or a mechanism, describe it as
a scientific pilot/diagnostic rather than smoke, and retain its tested conditions
and limitations. Failure to support the proposed explanation is distinct from
failure to improve the task metric; neither becomes an engineering exception
merely because an expected diagnostic score was not reached.

## 4. Experiment execution

Prepare the chosen version and run its actual command. The tool binds the
pre-run snapshot, declared data/scorer, command, logs, raw output and measured
metrics, then checks material again after execution. Baseline/control candidates
use the same execution path without an independent review.

Use valid cached scores for identical execution/scoring material. If only the
scorer changed, rescore intact predictions; if training material or required
output evidence changed, training cannot be skipped. Reuse is a deterministic
evidence decision, not a score copied from an Agent message.

Observe model-appropriate validation, convergence and checkpoint behavior.
Use the task's existing early-stopping or checkpoint rule; do not inspect a
restricted final test set for Search decisions. Diagnose divergence, non-finite
values, device failures or lack of progress through actual logs.

The built-in command wrapper is synchronous. Use the host's managed execution
and native interactive steering for long research controllers. Verify that a
message can be applied at a supported step boundary. Follow project monitoring
rules and preserve healthy jobs. An unresolved launch is not permission to
launch a duplicate.

## 5. Result analysis and Memory

Answer four questions with evidence:

1. Did the implementation and evaluation run correctly under the declared protocol?
2. What evidence supports or contradicts the proposed mechanism?
3. What happened to the required metrics, trade-offs and uncertainty?
4. What evidence or experiment would best resolve the remaining question?

Compare against the actual parent and original baseline when present. Evaluate
all required datasets/metrics; avoid selecting convenient cells or claiming
statistical significance from a small mean difference. Report seed variability
as variability, not an automatically derived confidence interval.

Keep implementation correctness, mechanism activation and metric effect separate.
Evidence of an effect does not by itself establish its proposed causal explanation.
Scope a negative to the actual mapping, configuration and conditions tested;
non-monotonic responses and alternative mechanisms may remain worth exploring.

Distinguish a valid scientific negative from an engineering failure, partial
coverage, changed evidence or an unexecuted proposal. A negative can be useful
without becoming a selectable parent; a valid measured dominated method can
still be selected by UCT.

Settle completed joint comparisons and save interpretation using `analyze`.
Put substantive conclusions and open questions into its existing fields; attach
longer diagnostic material as evidence when useful. Shared analysis is stored
once and referenced by candidate. No separate manual lesson database is required.

Only real settled child outcomes update exploration statistics. Requesting
recommendations, retrying, using cached scores and rescoring existing predictions
do not create visits. A new root has no inherited-parent visit.

The next proposal should use this experience: retain a successful mechanism,
address a failure cause, test a new condition or resolve a competing explanation.
Explain why a repeated experiment is informative if its mechanism or conditions
have been tried already. Do not treat Memory as a list of forbidden ideas.

### Retrieve experience for the next design

The full ledger, occurrence versions, normalized intervention groups and shared
analyses remain complete. The compact context is only a budgeted view; omitted
records are not deleted. Read an item's `analysis_ids` through shared `findings`
to recover the actual conclusion and future directions, with source artifacts
available through `inspect`. A parent's qualified negative must retain the tested
conditions and reason, not collapse to a bare score or a prohibition.

Selection prioritizes the chosen parent, query relevance, recorded questions,
comparable measured evidence, supplied mechanism measurements/uncertainty, then
recency. It also reserves representation for unexecuted ideas, unresolved attempts
and different mechanisms. Priorities are derived from existing facts and analysis;
there is no new Agent-authored importance score, identity field or lesson database.
An older analysis with a concrete future direction may be more useful than recent
variants with no new question. The existing `reason` explains the main selection;
optional `selection_reasons` identifies supplied mechanism/uncertainty signals
without repeating facts already visible in the item.

Recorded questions are reminders to investigate, not proof that later work has
left them unanswered. Check later analyses and related experiments before repeating
a direction; compare mechanism, intervention and conditions rather than wording
alone. Exact grouping does not recognize arbitrary paraphrases. The Skill does not
add an embedding service or let text similarity merge real experimental versions.

Evidence priority does not infer significance, causal activation or family-wide
failure. Valid negatives remain useful; engineering failures do not gain scientific
authority from a claim saying "supported". Supplied uncertainty is quoted, not
automatically recomputed or certified. Preserve scope/protocol separation and obey
`detail_required`, `knowledge_coverage`, omission and missing-parent indicators.

## Search stopping and continuation

Default to continuing useful innovation under the complete user objective.
Distinguish satisfying the user's actual end conditions, completing a local branch
and substantiating an end to the overall allowed research. Autonomous stopping
requires evidence for the actual conditions, or substantive exploration with
evidence-based treatment of remaining credible directions, which may justify an
honest unmet conclusion. Do not invent a condition such as any positive gain.

Before declaring scientific saturation, account for credible task-appropriate
allowed directions that remain untested, or record the evidence-based reason each
is not worth pursuing. Do not infer saturation from many variants of one family.
Seeds, retries, caches, engineering failures and renamed variants do not establish
independent mechanism coverage. A stable frontier or resolving all prior reviewer
objections also cannot alone justify stopping the whole task.

Consider other eligible parents, combinations, new mechanisms and new roots
within the user's actual boundary. A different mechanism is not automatically
a separate study. If only the current direction was refuted and a concrete,
feasible high-value alternative remains, continue or pivot. Explain exclusions
using the user's scope, reliable evidence, feasibility or expected research value.
Do not require exhaustive search, a fixed family count or proof of global optimality;
abstract possibilities without concrete value must not create an infinite loop.

Use the existing rationale, analyses and Memory to support these judgments; do
not introduce another hand-maintained hypothesis or stop-fact ledger.

Send the exact `stop-request` to an independent native read-only reviewer.
Include the complete task goal, actual selected versions, important negatives,
uncertainties and promising unexecuted directions. The reviewer checks whether
ending innovation is justified, not whether all final experiments already exist.
Keep its original report, receipt and trace; a main-Agent verdict is not independent.

Its findings should answer these questions with decisive evidence references:

1. What are the complete goal, constraints and actual user end conditions? Which
   are supported, unmet or pending final confirmation?
2. What do the selected real versions, gains, negatives and uncertainty establish?
   Does that evidence support only a local conclusion?
3. Is coverage substantive across mechanisms, or mainly variants of one family?
   Are other parents, combinations or new roots still credible within this task?
4. Were deferred, unexecuted and unresolved Memory directions excluded by facts,
   or merely omitted, relabeled or absent from the main Agent's shortlist?
5. Why is each remaining credible allowed direction not worth pursuing under the
   actual constraints? Closing earlier review objections is not that reason.
6. What is the most valuable feasible next step, or why does the overall allowed
   space justify stopping? Do not endorse closure just because the local branch ends.

Keep this review Search-only. A user condition defined on Full remains unconfirmed
until Full. Search evidence may justify fixing the method for that confirmation,
without claiming final attainment; missing Full or figures alone is not a reason
for more invention. Never inspect restricted Full evidence to decide Search closure.

Treat scientific FAIL separately from report delivery/locator failures. Address
scientific findings when necessary; recover the original outcome for a delivery
problem rather than commissioning a broad repeat review. Bind PASS to unchanged
request material. No fixed gain percentage or minimum trial count applies.

User and budget stopping have their own recorded sources and do not require
an autonomous reviewer verdict. Respect the actual original budget and only
reserve time for requested deliverables. None of these sources implies success.

For an explicit continuation, preserve the ledger and budget, read Memory and
UCT, and record `resume` with the instruction. Disclose prior Full exposure.
Resume against the full updated user objective.

## Final version, Full and direct delivery

Fix the real selected version before final verification. Run the user's planned
Full or necessary supplemental experiments with that method. If there is no
separate Full protocol, use the selected verified evidence and explain what it
does and does not establish; do not create a new data split as a prerequisite.

Interpret final results, uncertainty, mechanism evidence and limitations.
`export` produces tables, appropriate frontier projections, rebuildable Memory
and the source index using a single verified fact view. Original baseline and
later tuned candidates must remain distinguishable.

Check `ready_for_delivery` and its concrete issues. Evidence missing, changed
or incompatible with the selected version cannot be reported as complete.
Provide the user's requested results/artifacts directly. This independent Skill
does not introduce M1/M3 stages or paper-delivery requirements.
