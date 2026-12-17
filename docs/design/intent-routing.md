# Semantic Intent Routing

Copanion uses one general path for optional controls embedded in free-form user
instructions:

```text
Current user instruction + conversation context
                    |
                    v
          LLM semantic interpretation
                    |
                    v
        Optional typed planner fields
                    |
                    v
       Deterministic field validation
                    |
                    v
       Activate only matching behavior
```

Python does not infer free-form intent with regexes, keyword lists, currency
rules, or time-unit matching. The LLM determines meaning from the whole current
request and recent context. Python is responsible for validating and applying
the resulting structured values.

## Current Typed Controls

| Typed output | Meaning | Runtime effect when valid |
|---|---|---|
| `mode`, `goal`, `steps` | Direct task or multi-step work | Execute directly or persist a task plan |
| `cost_constraint` | Limit Copanion's model/API/tool execution spend | Re-cap the existing task cost meter; optionally persist the future default |
| `temporal_intent: current_task_budget` plus `time_constraint` | Duration or deadline for work being performed now | Create or revise advisory time feedback backed by the enforced task-time ceiling |
| `temporal_intent: deferred_execution` | Perform or deliver work at a future time | Plan schedule creation and confirmation; do not activate current-task time awareness |

Missing fields do nothing. Invalid fields are rejected by their owning
validator and do not partially activate the corresponding control.

## Activation Invariants

- **Cost baseline:** A fresh cost meter is created before semantic planning from
  the persisted user preference or `MAX_TASK_COST_USD`. This is a safety
  exception to strict dormancy because the planner call itself must be measured.
  A typed cost decision may re-cap that meter while preserving spend already
  incurred. A ceiling of `0` disables enforcement, not measurement.
- **Cost meaning:** A monetary constraint is an execution-cost budget only when
  it governs what Copanion may spend operating models, APIs, or tools. Money
  governing the task's subject matter, resources, purchases, prices, or
  deliverables is ordinary task data.
- **Time dormancy:** Without valid explicit current-task time intent, no time
  service, checkpoint, subprocess snapshot, or prompt frame is created.
- **Deferred scheduling:** Future execution is not a current-task time budget.
  Scheduler infrastructure may remain available to execute and manage existing
  jobs, but request-specific schedule creation occurs only after semantic
  interpretation directs the agent to scheduler tooling.
- **Durable plans:** A loaded task plan is never replaced merely to process a
  new control instruction. The current message is still interpreted, valid
  typed controls are applied, and the existing work plan is preserved.
- **Root ownership:** Subagents inherit root controls but cannot create or
  revise root cost/time intent independently.

## Revisions

The first-step planner handles controls explicitly present in the current
top-level message. During execution, later user revisions use typed tools:

- `set_cost_budget` changes or removes the live cap and can request a persistent
  default for future tasks;
- `set_time_budget` sets or replaces a total, extends it, sets a deadline, or
  disables user-scoped time awareness and its contribution to the effective
  deadline; an independently configured operational timeout remains active;
- scheduler tools create, inspect, modify, or cancel deferred jobs.

Persistent writes report their actual outcome. If an all-future cost preference
cannot be stored, the current cap may still apply, but its effective scope is
recorded as `this_task` rather than falsely claiming persistence. The underlying
`max_task_cost_usd` preference key is reserved: generic preference tools cannot
write or delete it, so validation and root ownership cannot be bypassed.

## Failure Boundary

Semantic interpretation is probabilistic; activation is not. Every typed field
has deterministic shape, value, scope, provenance, and ownership checks. A
malformed or untrusted field is ignored or rejected locally while unrelated
controls retain their existing state. This keeps language understanding in the
LLM and safety/state mutation in ordinary code.

See also [Cost Budget Cascade](conventions.md#cost-budget-cascade),
[Time Awareness](time-awareness.md), and [Scheduler](scheduler.md).