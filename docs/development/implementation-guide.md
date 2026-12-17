# Implementation Guide

This guide is a map of the current implementation. Architectural rationale lives
in `docs/design/`; detailed user instructions live in `docs/usage/`.

## Runtime Entry Points

`bootstrap_agent()` is the composition root. It wires the model client, memory,
skills, tools, scheduler, MCP, and the `Agent` facade.

The canonical execution contract is:

```text
Agent.run_events(task)
  -> AgentLoop builds RunRequest, RunState, LoopServices
  -> profile selects LoopStrategy
  -> strategy binds RunRuntime
  -> strategy emits events
  -> outer AgentLoop reconciles terminal outcome and lifecycle
  -> surfaces consume the same terminal event
```

`Agent.run()` returns terminal text for compatibility. `Agent.run_stream()`
forwards the event stream. New surfaces should consume `run_events()`.

## Runtime Vocabulary

- `RunRequest`: immutable task/profile/session input.
- `RunState`: mutable per-run state and metadata.
- `LoopServices`: prompt, model, tool, guard, lifecycle, output, completion, and
  control adapters.
- `RunRuntime`: idempotent setup/finalize/cleanup owner.
- `LoopStrategy`: control-flow implementation (`ReActLoop`,
  `BoundedConversationLoop`, or `FixedWorkflowLoop`).
- `ExecutionContext`: task-scoped workspace, session, permissions, budget,
  time-awareness, subprocess environment, and tool runtime state.

## Terminal Outcomes

Terminal event type and success are separate. `final_result` may carry a
best-effort unsuccessful result. The outer loop stamps every terminal event with:

```json
{"type": "final_result", "success": false, "reason": "..."}
```

Surfaces, ACP, CLI output, task logs, and schedulers must use `success` and
`reason`; never infer success from event type. The lifecycle stores `FinalOutcome`
and resets `AgentState` for each task.

## Prompt Assembly

Stable system instructions and cacheable dynamic frames are separated from
volatile trailing frames. The prompt composer and runtime model adapter rebuild
provider input after compaction, image degradation, or retry so volatile state
appears exactly once.

Volatile context includes current runtime/user facts, cost state, and active time
awareness. Do not append changing clocks to the cacheable system prefix.

## Planning

The first-step planner classifies direct versus multi-step work and may produce a
`TaskPlan`. Plans are persisted in the active task workspace. An explicit time
constraint may add a model-authored `time_strategy`; ordinary plans remain
backward compatible when the field is absent.

## Completion and Loop Safety

Completion is a policy boundary, not a string check:

1. collect runtime and skill policy signals;
2. optionally run semantic reflection;
3. return `PASS`, `CONTINUE_WITH_FEEDBACK`, or terminal `BLOCKED`;
4. apply deterministic contract checks before successful finalization.

`max_reflections` stops additional judge calls; it does not imply success. A
shared no-progress breaker stops repeated stable validator codes with unchanged
artifact content. Repetitive action hints and forced `deep_think` help active
loops, while max steps, operational timeout, cost, and abort remain hard
backstops.

## Cost and Time

`BudgetMeter` is cost-only and is shared with subagents. Runtime guards enforce
the configured cost ceiling.

`TimeAwarenessService` is dormant without explicit user time intent. It provides
one UTC wall-clock ledger to planning, prompts, completion, resume, subagents,
and subprocess snapshots; the root projects it onto the shared monotonic
effective deadline. See [Time awareness](../design/time-awareness.md).

## Sessions and Workspaces

`core/session_runtime.py` is the path authority for session/task workspaces.
Each task receives a manifest and workspace under:

```text
FILE_BASE_PATH/sessions/<session_id>/workspaces/<task_id>__<slug>/
```

Subagents nest under the parent workspace. `task.json` records logical identity,
request history, and optional trusted time-ledger reference. Tools receive
resolved paths through `ExecutionContext` and enforce write policy at runtime.

## Tools and Shell Execution

`ToolRunner` normalizes model tool calls, applies concurrency partitioning,
executes tools, records typed results, persists large outputs, and emits events.
Shell tools merge task-local `ExecutionContext.subprocess_env` without mutating
global environment state. Experiment execution and validation receipts bind
runs to validated code state.

## Skills

Skills own domain workflow and validation. `SkillExecutor` persists workflow
state, runs stage transitions, and exposes deterministic validation as typed
policy signals. Generic core modules must not know paper sections, benchmark
matrices, or other skill-domain artifacts.

## Output, Artifacts, and Telemetry

`AgentOutputService` sanitizes final text and performs bounded, best-effort
attestation of advertised trusted local artifacts. Attestation runs off-thread,
cannot replace a valid terminal answer with an exception, and writes a current
manifest when applicable.

Terminal telemetry names rather than conflates:

- parent model-requested tool calls;
- parent recorded executions;
- emitted starts/results/errors;
- blocked, aborted, and framework-forced calls;
- recursively aggregated subagent calls.

## Where to Change Things

| Goal | Owner |
|---|---|
| New user surface | `cli/`, `api/`, or `channels/`; consume events |
| New control flow | `LoopStrategy` |
| Shared loop behavior | `core/runtime/` service seam |
| New capability | tool/provider substrate |
| Domain workflow | skill package |
| Completion decision | `core/completion/` |
| Session/workspace path | `core/session_runtime.py` |
| Configuration | `utils/config.py` plus `.env.example` |

See [Extending Copanion](extending.md) and [Testing](testing.md) before changing a
cross-cutting runtime contract.
