# Context Resume

Copanion automatically saves and restores the effective conversation for each
session. The feature is enabled by default. It restores dialogue context,
including tool results and compacted history, without automatically starting
the previous task or restarting background processes.

## CLI

Open the current session with `copanion chat`, or restore an existing session:

```bash
copanion resume                     # searchable session picker
copanion resume <session_id>        # restore a specific session
copanion resume --last              # most recently updated session
copanion resume --file-base-path /path/to/copanion-data
```

The picker lists recent sessions with their title, update time, and ID. Type to
search by title or ID, use Up/Down to select, Enter to open, or Esc/Ctrl-C to
cancel. It reads sessions from `FILE_BASE_PATH/sessions/` and does not alter
them while browsing. In a non-interactive terminal, provide an ID or `--last`.
Chat options such as `--model`, `--plain`, and `--no-mcp` also work with resume.
Sessions marked `legacy` have workspace records but no saved Context; only
available session-specific task logs can be hydrated for those sessions.
`copanion chat --session-id <session_id>` remains supported.

The startup banner reports when a context snapshot was loaded. Ask a new
question or say what you want to continue. Restored sessions display their
latest 20 user turns and the associated assistant replies, with full text.
Use `/history 40` to display more turns, or `/history all` for all saved dialogue.
This display limit does not truncate the saved dialogue or model context.
Tool logs and injected framework messages are excluded from the transcript;
image attachments appear as markers in the terminal.
Use `--new-session` or `/new_session`
for a fresh conversation. `/clear` clears message history; `/reset` also clears
Context environment/memory fields. These changes persist across restarts.

`--no-hydrate` skips legacy task-log hydration; it does not disable snapshot
resume. Set `AGENT_CONTEXT_PERSISTENCE_ENABLED=false` to disable both snapshot
loading and saving. Existing snapshot files are left intact.

## Web and Harness

In the WebUI, loading a historical conversation retains its session ID. The
next question loads the matching Context even after the backend has restarted,
provided the same `FILE_BASE_PATH` and session files are available. Browser
history remains a separate display cache; a conversation created before this
feature may have no Context snapshot yet.

Harnesses that call `bootstrap_agent(session_id=...)` use the same restoration
path. They must reuse the original session ID and data root with a runtime
containing this feature. An already-submitted job using an older pinned runtime
does not gain it automatically.

## Execution checkpoints for harness recovery

The root ReAct loop also saves a separate execution checkpoint before each
model turn. `execution.json` and `execution.previous.json` contain the effective
conversation, original task/system instructions, plan, active skills and workflow
progress, loop counters, file fingerprints, recent tool evidence, and task
budget. Inline media lives in `execution_media/`. Terminal summaries do not
overwrite these checkpoints. `AGENT_CONTEXT_PERSISTENCE_ENABLED=false` disables
both kinds of snapshots.

For a stopped producer, bootstrap a new attempt under the same `FILE_BASE_PATH`,
then call:

```python
agent.prepare_execution_resume(previous_session_id)
async for event in agent.run_stream(agent.context.state.current_task):
    ...
```

Copanion validates the checkpoint, reaps registered ordinary background jobs
(including detached workers), binds the original workspace, and restores live
workflow/plan state without reactivating stages or running first-step planning.
It appends a short factual interruption notice. Persistent services are retained
and reported. Cleanup failures stop recovery rather than permit duplicate work.
Workspace files are never rolled back, and saved tool calls are never replayed.
Process handles, subagent processes and browser pages are not restored. The next
model action may differ from the interrupted run.

The harness owns failure classification, a default **300-second** retry delay,
the bounded retry count, and cumulative active-runtime accounting. It tries a
checkpoint first; missing, invalid or incompatible checkpoints and restore/setup
errors cause a clean workspace-based fallback. A new API error after successful
restoration follows the usual cooldown/retry policy. Explicit budget extensions
start with workspace recovery, so old task limits do not override the extension.
Existing configured retry counts and explicit delay overrides remain effective.

## Files and Recovery

```text
FILE_BASE_PATH/sessions/<session_id>/
├── context.json             # latest effective Context
├── context.previous.json    # previous valid snapshot, when available
└── context_media/           # deduplicated inline images/media
```

Messages trigger saves; a background timer is not required. System prompts and
tool definitions are generated by the current runtime. The uncompressed audit
history stays in `agent-logs/` rather than being copied into every snapshot.
Snapshots are local JSON files written atomically. If the latest snapshot is
invalid, the loader tries the previous one; if both are unavailable, it starts
with empty context and logs any invalid files.

If a tool had no saved result when the process stopped, its restored result
states that the outcome is unknown. Copanion can inspect evidence when asked
to continue, but restoration itself does not execute the tool again.
