# Interactive CLI Design

**Status:** Implemented.

The interactive CLI is a long-lived, in-process surface over the same agent
runtime used by API, ACP, channels, scheduler, and one-shot jobs. It does not
own a second agent loop.

## Entry Points

The installed `copanion` command routes through `copanion.cli.entry:main`.
Supported shapes include:

```bash
copanion                 # interactive chat when attached to a TTY
copanion chat            # explicit interactive chat
copanion run "task"      # one-shot task
copanion --api            # API/WebUI
copanion --scheduler      # scheduler daemon
python -m copanion.main "task"  # compatibility one-shot entry
```

Non-interactive and legacy flags remain supported. See `copanion --help` for the
current surface.

## Architecture

```text
CLI entry
  -> mode routing
  -> bootstrap_agent()
  -> ChatREPL or one-shot main()
  -> Agent.run_events()
  -> renderer consumes canonical events
```

The CLI package contains:

```text
src/copanion/cli/
  entry.py
  chat.py
  turn_executor.py
  input_handler.py
  hydration.py
  commands/
  rendering/
```

The CLI reuses the model, tools, skills, memory, session/workspace runtime,
completion policy, time/cost state, and event stream. It must not call a loop
strategy directly.

## Session and Continuity

The CLI uses the repository's session model, not memory alone:

- `--session-id` binds an existing session;
- `--new-session` creates an isolated session;
- `--set-current-session` changes the default interactive pointer;
- interactive `/new_session` creates and selects a session;
- transcript hydration restores recent turns;
- memory supplies semantic and procedural recall beyond the transcript window.

Session-local state lives under `FILE_BASE_PATH/sessions/<session_id>/`. Task
workspaces are nested below the session. See
[session-workspace-maintenance-spec.md](session-workspace-maintenance-spec.md).

## Turn Lifecycle

For each user turn:

1. pause prompt input ownership;
2. call `Agent.run_events()`;
3. render start, plan, thinking, tool, progress, steering, and terminal events;
4. preserve terminal `success` and `reason` independently from event type;
5. restore the input prompt after cleanup.

A failed best-effort `final_result` may include useful text. The renderer may
show that content, but machine-readable output and status must remain failed.

## Input

`prompt_toolkit` owns the interactive prompt, history, keybindings, and command
completion. Important invariants:

- Ctrl+C cancels an active task; at an idle prompt it exits according to the
  REPL command policy.
- Prompt-safe asynchronous output uses `patch_stdout(raw=True)`.
- Slash-command completion remains active; history autosuggest is not shown in
  the primary prompt.
- Live steering is opt-in because it opens input while a task is active.
- `@file` and path handling resolve through the current task/session policy.

## Rendering

TTY mode uses a Rich renderer; non-TTY mode uses a plain renderer. The live
status zone is ephemeral and height-bounded:

- spinner, plan, and progress rows are redrawn in place;
- permanent output is reserved for user-visible results, errors, and explicit
  commands;
- terminal-width truncation uses display-cell width;
- backend log records never become user-facing status text;
- `/download` browser URLs are rewritten to local paths for terminal display.

## Commands

Slash commands are registered through the CLI command framework. Categories
include lifecycle/session, display/debug, model/profile, memory, skills/tools,
files, compaction, and scheduler operations. Commands should call public runtime
or service APIs rather than mutate loop internals.

Use `/help` in the current build for the authoritative command list.

## Streaming and Scripting

`--json-events` writes one JSON object per line using the canonical event
vocabulary. `--output PATH` writes a terminal wrapper for parent processes.
Machine consumers must use explicit terminal `success`, `reason`, and telemetry;
they must not infer success from a non-empty result.

One-shot CLI may detach heavy post-finalization experience work when explicitly
configured. API and chat are long-lived and keep normal in-process background
lifecycle.

## Cancellation and Cleanup

Cooperative abort sets the agent abort flag. Hard task cancellation propagates
`CancelledError`, writes a best-effort task log, interrupts active time state,
and returns control to the prompt. Browser, MCP, scheduler, and background-task
cleanup remain owned by bootstrap/main lifecycle.

## Extension Rules

- Add commands through the command registry.
- Add rendering behavior through the renderer protocol.
- Consume registered events only.
- Preserve terminal outcome metadata.
- Keep session identity in runtime state, not prompt conventions.
- Add focused CLI tests for redraw, prompt safety, cancellation, command
  completion, and terminal outcomes.

See [Implementation Guide](../development/implementation-guide.md),
[Extending Copanion](../development/extending.md), and
[Conventions](conventions.md).
