# Time Awareness

Time awareness is a domain-general typed wall-clock ledger for one logical
task. It provides fresh advisory planning feedback so the agent can adapt its
plan and actions as time, progress, and validation results change. The runtime
projects it and any operational timeout onto one shared, monotonic effective
deadline; cost enforcement remains separate.

## Invariants

- No explicit user duration or deadline means no service, clock, checkpoint, or
  prompt hint.
- Free-form user text is interpreted by an LLM semantic path, never by a regex or
  unit parser.
- One UTC wall-clock anchor is authoritative for persistence and projection;
  one shared monotonic deadline is authoritative for runtime enforcement.
- Remaining time is a ceiling, not a quota. Valid work may finish early.
- The earliest active typed or operational limit controls the effective
  deadline. Runtime guards stop new work at exhaustion, and foreground and
  finite background work inherit its remaining allowance.

## Activation

The existing first-step planner may emit a typed `time_constraint` for an
explicit current-task duration or absolute deadline. A top-level model may also
call `set_time_budget` to set, extend, replace, set a deadline, or disable the
constraint.

A matching `set_time_budget` call in the same user request is idempotent: it
does not re-anchor or extend the planner-applied ceiling. Mid-task human
steering clears that deduplication marker so a genuine revision can still set,
extend, replace, or disable the active constraint.

The planner also emits a typed temporal intent when time is relevant:
`current_task_budget` or `deferred_execution`. Only `current_task_budget` may
activate time awareness. Requests such as "send me the weather in 10 minutes"
are deferred scheduler work and leave the current task unbudgeted.

Invalid typed output leaves time awareness dormant. Subagents cannot activate or
revise the root constraint.

On resume, a restored ledger retains its original anchor unless the current user
explicitly supplies a new duration or deadline. A valid top-level planner
decision may then replace the restored ledger as an explicit revision while the
durable work plan remains unchanged.

## Runtime State

`ExecutionContext.time_awareness` is either `None` or the shared
`TimeAwarenessService`. The service tracks:

- total seconds;
- UTC start anchor;
- elapsed and remaining wall time;
- source and revision;
- activation provenance;
- active/interrupted/completed/disabled status.

The root context alone creates, revises, or disables the shared
`ExecutionDeadline`. Subagents observe the same object and cannot reconfigure
it. Disabling a typed budget preserves object identity so all children
immediately observe the root's next effective limit or inactive state.

The private checkpoint is stored under
`FILE_BASE_PATH/time_ledgers/<ledger_id>.json`. A provenance-bearing reference in
the task's `task.json` permits trusted pipeline resume. New tasks, answer-only
follow-ups, and ordinary workspace edits do not inherit an old clock.

## Planning and Prompting

For an explicit time constraint, the planner may emit `time_strategy`, a concise
model-authored allocation that preserves verification and final-response time and
identifies optional work to compress if estimates slip. `TaskPlan` persists and
renders this strategy.

Every provider-bound turn rebuilds a volatile trailing time frame containing
fresh total, elapsed, and remaining values. The frame is not persisted in the
cacheable prompt prefix. Provider retries and compaction/degradation rebuilds
must include exactly one current frame.

The frame is advisory control feedback: it guides prioritization, scope,
checkpointing, validation, and convergence before exhaustion. The shared
deadline is the independent enforcement backstop if adaptation is insufficient.

Completion reflection and deterministic contract feedback use the same phase
signal. Once the finishing window begins, they stop commanding broad research
or repair loops and instead prioritize canonical deliverables, bounded essential
validation, checkpoint preservation, and truthful unresolved-check reporting.

On entering the advisory finalization window, the runtime also injects one
explicit main-agent hint to stop new discovery and switch to bounded finishing
work using existing verified evidence. This may include synthesizing findings,
writing or exporting the requested deliverable, essential validation, and
checkpoint preservation. It does not create extra time: the final-response
floor and zero-time stop remain authoritative.

For short typed budgets, the advisory window scales up to 40% of the total to
target roughly 60 seconds for at least one model turn, a bounded deliverable
write, and essential validation. Longer tasks retain the 20% threshold. This is
planning guidance only and never changes the effective deadline.

## Completion

The completion judge receives a structured `TimeSnapshot`; it does not parse the
prompt hint. With time remaining, it distinguishes feasible unfinished work from
work that cannot fit. At zero remaining, runtime guards stop continuation and
completion guidance must not simultaneously demand another repair cycle.
Terminal handling preserves verified work and reports unresolved checks without
treating unverified output as valid.

Exhaustion does not turn false claims into success. Completion still depends on
policy signals, deterministic contracts, open-plan state, reflection caps, and
the repeated-no-progress breaker.

## Subagents and Subprocesses

In-process subagents share the same service for observation and cannot expose
`set_time_budget`. Shell subprocesses receive a task-local read-only JSON copy in
`COPANION_TIME_AWARENESS_SNAPSHOT`; global `os.environ` is not mutated.

Subprocess consumers must distinguish:

- active shared time;
- exhausted shared time;
- no explicit time (`unbudgeted`);
- unavailable or malformed shared state (`persistence_degraded`).

Missing shared state must not silently become an invented budget.

## Auto-Research

Auto-research does not own an independent elapsed clock or implicit 48-hour
budget. Its LSM state projects the shared snapshot and retains only research
policy such as M3 reserve, attempt cost, and information-value decisions. Resume
never rebaselines the root clock without an explicit user revision.

## Terminal Lifecycle

The outer `AgentLoop` owns terminal cleanup. Terminal events carry explicit
`success` and `reason` fields:

- successful terminal outcome calls `finish()`;
- blocked, failed, aborted, or interrupted outcome calls `interrupt()`;
- cleanup happens before the terminal event is delivered;
- early stream closure uses an interruption fallback.

A `final_result` event is a delivery shape, not proof of success.

## Tests

Core coverage lives in `tests/test_time_awareness.py`, with integration coverage
in runtime, completion, session/workspace, CLI/ACP, shell, and LSM tests.
