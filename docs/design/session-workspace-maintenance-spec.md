# Session And Workspace Maintenance

This spec defines Copanion's session and workspace maintenance model. It is
designed for a long-lived companion process that can be accessed from WebUI,
CLI, Feishu, scheduler, and batch jobs without cross-task workspace
contamination.

## Goals

- Keep one long-lived companion session as the default interactive target.
- Allow explicit new sessions for batch jobs, clean experiments, or user reset.
- Keep session-local immediate artifacts separate from global persistent data.
- Give each concrete task a stable workspace root that can span many user turns.
- Force subagents and background jobs to inherit their parent task boundary.
- Make session and workspace ids visible to the model but authoritative in runtime.

## Session Semantics

`session_id` is the durable conversation/runtime container. It is the routing
unit for immediate artifacts, uploaded files, tool results, command output,
task workspaces, and buffered WebUI task streams.

`FILE_BASE_PATH/current_session.json` stores the default active session for
interactive channels. It is not a global singleton runtime lock. A process
reads it at startup only when no explicit session was supplied. When no
pointer exists, bootstrap keeps a generated id in memory and does not create
session directories until the first task or file write.

Channels use sessions as follows:

- WebUI new chat creates a new session and sets it current when its first task
  starts.
- WebUI history click loads a viewed session, but does not automatically set it
  current. Resuming or sending in that history tab must explicitly bind that
  session for the new work.
- CLI without session flags uses the current session at startup.
- CLI `--new-session` creates a new session for that process/job. It does not
  replace current unless `--set-current-session` is also supplied.
- CLI `--session-id <id>` binds the process/job to that session.
- CLI `/new_session` creates a new interactive session and sets it current for
  the REPL.
- Feishu and scheduler default to the current active session unless the channel
  supplies an explicit session id.

Read-only lookups do not materialize sessions. In particular, listing uploaded
files for a browser-history id returns an empty result when no directory exists.
Uploads, task execution, and explicit interactive session selection create the
layout. Layout checks do not advance `last_run_datetime`; only real activity
does.

At startup, taskless non-current sessions with no files, jobs, workspaces, or
other payload are pruned after a grace period. Current sessions and sessions
with any durable data are never removed by this cleanup.

## Directory Layout

Session-local immediate artifacts live under:

```text
FILE_BASE_PATH/
  current_session.json
  sessions/
    <session_id>/
      status.json
      conversation.jsonl
      context.json
      context.previous.json
      context_media/
      cmd_output/
      tool_results/
      user-files/
      scripts/
      workspaces/
        T001__semantic-slug/
          task.json
          turns.jsonl
          subagents/
            SA001__semantic-slug/
```

Global persistent data remains outside `sessions/`:

```text
FILE_BASE_PATH/
  time_ledgers/
  agent-jobs/
  bg_jobs/
  logs/
  memory/
  scheduler/
  experience/
  skills/
  user_preferences.json
```

The global job registries stay authoritative because stop-all, watchdogs, and
WebUI job views need to find jobs across all sessions. Every job record must
include `session_id`, `task_id`, `parent_task_id`, `workspace_root`, and
`working_dir` when available.

## Conversation Context Snapshots

Root agents save the effective conversation after user, assistant, and tool
messages, before backbone requests (including in-place compaction), on session
switch, and at run exit. `context.json` is atomically replaced; the previous
valid generation is retained in `context.previous.json`. Opening a session in
a new process loads the matching snapshot. Cached contexts remain session-local
within a running process. Subagents use independent contexts and do not load or
overwrite the parent session's snapshot.

Snapshots preserve message/tool/reasoning metadata, compaction summaries,
human/assistant interaction history, and JSON-compatible Context state. They
exclude the full uncompressed audit transcript, historical action records,
current system prompts/tool schemas, live callbacks, and process handles.
Inline media is deduplicated in `context_media/`; both snapshot generations must
be moved together with their media when migrating a session.

Loading context does not resume task execution. Unanswered tool calls receive
an explicit unknown-outcome result so that a subsequent user turn forms a valid
provider conversation, without automatically replaying tools. CLI task-log
hydration is only a fallback when no snapshot exists and only imports logs
explicitly belonging to the selected session. Clearing/resetting context saves
the cleared state and removes the old backup.

## Task Semantics

A task is a concrete work objective, not a single user turn. Followup
instructions that refine, debug, evaluate, or continue the same deliverable
reuse the same task workspace. New independent deliverables or explicit "new
task" requests get a new task id.

Task ids are opaque stable ids such as `T001`; directory names append a slug for
human scanability:

```text
T001__train-sasrec-feature-model/
```

The `task.json` file is the durable manifest:

```json
{
  "task_id": "T001",
  "logical_task_uuid": "<opaque uuid>",
  "slug": "train-sasrec-feature-model",
  "title": "Train SASRec feature-aware model",
  "workspace_root": ".../sessions/<session_id>/workspaces/T001__train-sasrec-feature-model",
  "parent_task_id": null,
  "status": "active",
  "created_at": "...",
  "updated_at": "...",
  "initial_request": "...",
  "latest_request": "...",
  "time_awareness": {
    "ledger_id": "<opaque ledger id>",
    "logical_task_uuid": "<same uuid>",
    "activation_payload_hash": "<sha256>",
    "typed_time_activation": {"operation": "activate", "kind": "max_duration"}
  }
}
```

`time_awareness` is optional. It is written only after typed explicit-user time
activation. The private checkpoint lives under `FILE_BASE_PATH/time_ledgers/`,
not in the task workspace. The manifest stores a provenance-bearing reference,
never a writable checkpoint path.

## Runtime Context

The authoritative source of session/workspace identity is runtime context, not
prompt text. The runtime threads these fields into tools, subagents, and jobs:

- `session_id`
- `session_root`
- `task_id`
- `task_slug`
- `workspace_root`
- `parent_task_id`
- `parent_workspace_root`
- `time_awareness`
- `subprocess_env`

The system prompt may include a concise runtime block so the model can reason
and search paths, but tools must enforce the runtime context even if the model
forgets or fabricates a path.

## Isolation Rules

- Mutating file and shell tools must default to `workspace_root`.
- Shell `working_dir` must be inside `workspace_root` unless explicitly granted.
- Background job metadata must record the task ownership fields.
- Subagents inherit the parent session and get a nested workspace:

```text
<parent_workspace_root>/subagents/SA001__semantic-slug/
```

- Subagents inherit parent environment policy. They may diverge only through an
  explicit runtime-approved override.
- Subagents share active time facts but cannot revise or finalize the parent
  constraint.
- Task-local subprocess environment values are copied through
  `ExecutionContext.subprocess_env`; they must not be published through global
  `os.environ`.
- Prompt-level instructions are guidance only. Path escape is a runtime error.

## Time-Aware Resume Rules

- A genuine unfinished `pipeline_resume` may restore the prior ledger only when
  ledger ID, logical-task UUID, activation-payload hash, and typed activation
  all validate.
- A new task, answer-only follow-up, or ordinary workspace edit does not inherit
  an old countdown.
- Resume preserves the original UTC anchor and physical downtime. Only an
  explicit top-level user revision may extend, replace, or disable the
  constraint.
- Successful completion removes the durable resume reference after terminal
  persistence. Failure, cancellation, or interruption leaves resumable state
  when persistence succeeds.

## Migration And Compatibility

During migration, readers may check legacy locations such as
`FILE_BASE_PATH/user-files/<session_id>` or `FILE_BASE_PATH/tool_results/<session_id>`
as fallback. New writes should use the session-local layout.

