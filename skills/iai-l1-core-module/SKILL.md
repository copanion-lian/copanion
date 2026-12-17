---
name: iai-l1-core-module
aliases:
  - iai-l0-core-protocol
description: "Use when: routing research scope confirmation, literature evidence review, or immutable research progress through the IAI L1-L4 chain."
---

# Layer 1 - Research IAI Router

## Authority and inputs

Route the supplied state to exactly one L2 planner. Do not write reports, choose
widgets, render UI, interpret user decisions, or modify research artifacts.
Preserve the complete input and prior returns in conversation, including task,
problem, report and source-snapshot identities. Do not create a second workflow,
LSM records, or a parallel paper registry.

| Supplied state | Planner | Next skill |
| --- | --- | --- |
| Frozen `progress_snapshot`, including `report_kind: progress_detail_report` | `research-progress` | `iai-l2-research-progress` |
| A bound `steering_return` | The planner bound to that original interaction | Its corresponding L2 skill |
| Unresolved scope, deliverable, workflow-selection or resource decision in the current request/context | `research-topic-scope` | `iai-l2-research-topic-scope` |
| Unresolved paper-selection, evidence coverage or closest-prior-work decision in the current request/context | `research-literature-evidence` | `iai-l2-research-literature-evidence` |

Calling research skills activate only L1. They need not supply a planner ID,
an L2 name or a preclassified gap. Infer the route from the actual unresolved
decision and available artifacts, not just the owner stage: Problem Formulation
can require either planner. Preserve the owner/request identity, recording a
stable request ID when none was supplied. L1 assigns `planner_id` to the routed
steering context; only internal IAI handoffs and returns carry that binding.

A progress snapshot has priority only in its isolated read-only sidecar. Never
open a blocking scope or literature interaction there. Reject unknown or
ambiguous decisions explicitly; retain the owner stage and request the
missing context instead of guessing. Pure explanations bypass this chain.

A bound `steering_return` takes precedence over the original unresolved request.
Route the actual return to its bound planner for validation; do not reopen the
answered gap or allocate a new request ID. Preserve the complete envelope in
`state_snapshot.steering_return` and in nonempty `prior_returns`, alongside the
original steering context. The empty `prior_returns` example below is only for
an initial request with no return, never for a submitted or dismissed widget.

## Shared IAI contracts

These are conversation handoffs, separate from the framework's skill-transition
message and the host's four-argument publication API. Preserve the required
fields; optional confidence/trigger diagnostics are not routing prerequisites.

L1 emits a `core_handoff` before the transition:

```json
{
  "handoff_type": "core_handoff",
  "decision": "route_to_planner",
  "selected_planner": "research-progress",
  "state_snapshot": {"user_text": "", "prior_returns": []}
}
```

Replace the example planner, retain supplied user text and returns, and carry
the complete `progress_snapshot` or `steering_context`/`steering_return` inside
`state_snapshot`. Never emit an empty placeholder in place of supplied state.
For `decision: bypass`, omit `selected_planner`.

L2's `gap_open` output requires `handoff_type: planner_handoff`, `planner_id`,
`planner_decision`, `widget_composition: sequential`, nonempty `gap_requests`,
and `return_to: iai-l1-core-module`. Each gap requires `gap_type`,
`interaction_goal`, `iai_binding` (`source_nodes`, `maps_to_edge`, `target_node`,
`reason`), `expected_return`, `order`, and `depends_on_previous`. Carry proposals,
reports, evidence references, defaults and warnings in `display_context`.
Never put widget types, modality, L3 names, renderer instructions or code in a
planner handoff. A separate framework transition can name the capability-matched
next skill; it is not part of the planner's semantic contract.

For `instruction_ready`, use `execution_instruction` instead of `gap_requests`:
`executor: {kind: main_model, name: <owner_skill>}`, `parameters` containing the
validated contract and unresolved limitations, and `purpose`. The owner is
already suspended, not a workflow stage to re-activate. L3 validates/releases
this execution handoff; L2 never applies artifacts or directly skips to execution.

L3 realization outputs a complete renderer-independent semantic `widget_contract`
(the separate L3 execution skill validates an execution handoff, not a widget):

- `widget_id`, `widget_type`, `surface`, `planner_id`, `purpose`,
  `interaction_goal`, `display`, `controls`, and `expected_return`.
- `iai` preserves the gap and edge with `gap_type`, `maps_to_edge`,
  `source_nodes`, `target_node`, `state_update_target`, `merge_strategy` and
  `next_planner_action`.
- `presentation.profile` includes `archetype`, `summary`, `content`,
  `interaction`, `appearance`, and `signature_features`.
- `safety.allow_html` and `safety.allow_script` are both false: L3 supplies
  semantics, never code. L4 implements the approved presentation.

For progress, the semantic contract stays in conversation. It does not replace
the preserved `blocks` template or add tool arguments. The host's saved
`card.iai.widget_contract` is its compatibility/action envelope, not a model-
authored replacement for the semantic planning contract.
Use the supplied snapshot/widget identity, `surface: progress_card`,
`iai.state_update_target: human_awareness`, `merge_strategy: no_task_state_merge`
and `next_planner_action: end_progress_sidecar`. The single
`iai-l3-presentation-design` pass selects a reference profile for L2's gap,
builds the semantic contract and copies the L2 report into `display`. Declare
`expected_return: {}` because this pass never waits, and describe the three
fixed controls as host-owned without inventing their identities or limits.
Use `interaction_mode: asynchronous`, `response_policy: optional`,
`update_policy: upsert`, and `safety.read_only: true`. Emit the complete semantic
contract before the transition; a profile or transition message alone is not
the contract. Use the selected reference's `dev-inflak` presentation profile,
including its anatomy, responsive layout and section labels where declared.
The same L3 derives the preserved template's blocks and hands directly to L4;
there is no profile-skill activation or L3-to-L3 handoff. It must not rediagnose
the gap or change the goal/edge, return schema or ownership.
Preserve the selected profile's archetype, anatomy,
responsive order and section terminology. Map its header and controls to the
existing research shell; do not generate replacements.

Steering's canonical return envelope includes `widget_id`, `planner_id`,
`action`, `values`, `freeform_note`, and an ISO-8601 `timestamp`, plus the
declared request/owner/status binding. `values` contains only the L3-declared
structured fields in `expected_return`. L4 preserves those values without
interpreting approval or changing artifacts; L2 validates the domain decision.
Use interactive scope/review widgets through `render_html_widget`, not a
plain-text `ask_human` substitute. Missing widget transport is an explicit
error, never evidence that a widget was displayed or a decision approved.
Progress actions instead retain the research branch's existing host envelope
and dispatch, described below; do not generate a competing return protocol.

## Research-branch compatibility

- The research stages own their existing templates, artifacts, validators and
  completion handoffs. IAI collects a decision; only the resumed owner applies
  it. Never overwrite `user/initial_instruction.md`.
- Progress uses `progress/current.json` frozen by the host, not donor
  `progress_context` candidate collections. Read evidence only through
  `read_progress_artifact(path="<original-workspace-relative-path>")`, using
  continuation offsets when truncated.
- Historical Query Details uses the selected report's text and original frozen
  evidence, publishes a separate derived card, and never substitutes live state.
- Keep the host's confirmed Abort, original-text Suggest, and Query Details
  dispatch. These actions deliberately do not require a new LLM validation pass.
  Historical suggestions are context for current work, not permission to roll
  back workflow state.

## Transitions

Output a transition message, then actually activate the next skill:

```json
{
  "current": "iai-l1-core-module",
  "next": "iai-l2-research-progress",
  "reason": "Route the supplied immutable report snapshot."
}
```

An agent-triggered overview or accepted detail question starts a new L1 pass.
In a sidecar, call `activate_skill(skill_name=next)` directly; publication ends
the pass. Ordinary evidence-tool results continue within the active layer.

On the primary research agent, these standalone atomic skills are temporary
helpers. Before moving from one IAI helper to the next, call
`deactivate_skill()` once to restore the suspended owner, then activate `next`.
Keep state in the conversation. Do not stack helpers or reactivate a suspended
L1; doing so blocks the executor. When `iai-l3-research-steering-execution`
releases an `instruction_ready` handoff, deactivate that helper and continue
the restored owner without
marking it complete or activating an unrelated workflow stage.

Steering follows L1 -> L2 -> L3 -> L4 -> L1 -> L2 -> L3 execution -> owner. L4 collects the
original response, including dismissal; L2 alone validates and interprets it.
Progress follows L1 -> L2 -> a semantic L3 -> template-based L3 design -> L4.
