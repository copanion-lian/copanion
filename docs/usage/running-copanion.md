# Running Copanion

The terminal, WebUI, and HTTP API use the same agent runtime. Choose the surface
that fits your task after completing [installation](../../QUICKSTART.md) and
[model configuration](model-connections.md).

## Terminal

| Command | Purpose |
| --- | --- |
| `copanion chat` | Open the interactive terminal. This is also the default when no command is supplied. |
| `copanion chat --new-session` | Start a fresh conversation. |
| `copanion resume` | Choose a saved session to restore. |
| `copanion resume --last` | Restore the most recently updated session. |
| `copanion run "Your task"` | Execute a task and return to the shell. |
| `copanion serve` | Start the API server and WebUI. |
| `copanion scheduler` | Run the scheduler as a persistent process. |
| `copanion help` | Show the command overview. |

For a streamed task or a machine-readable result file:

```bash
copanion run --stream --new-session "Inspect this repository and explain its architecture."
copanion run --output result.json --new-session "Summarize the files in this workspace."
```

Single-task runs also accept `--debug` for diagnostic logging and `--json-events`
for structured event output. Use `--session-id <id>` to address an existing
session. The [context resume guide](context-resume.md) explains saved history,
session selection, and restoration behavior.

The Python module remains available if the executable is not on your PATH:

```bash
python -m copanion.main --chat
python -m copanion.main --api --host 127.0.0.1 --port 8000
python -m copanion.main --help
```

For single-task runs, `--detach-background` lets post-run experience extraction
finish in a separate process. It does not detach the task itself. API and chat
surfaces manage their own post-run bookkeeping.

## Agent profiles

Set `AGENT_PROFILE` in `.env` to select a built-in profile:

| Profile | Focus |
| --- | --- |
| `super_assistant` | General-purpose tool use and research workflows; the default profile. |
| `social_companion` | Conversational assistance and ongoing companion interactions. |
| `realtime_interviewer` | Real-time interview conversations. |

Start a message with `/switch_profile <name>` to select a profile, for example
`/switch_profile super_assistant`. Profiles configure the loop, tools,
memory, and completion behavior. See [Configuration](../configuration.md) and
[Companion mode](companion.md) for related settings.

## WebUI and HTTP API

```bash
copanion serve --host 127.0.0.1 --port 8000
```

| URL or endpoint | Purpose |
| --- | --- |
| `http://127.0.0.1:8000/chat` | Main WebUI. |
| `http://127.0.0.1:8000/simple` | Minimal chat interface. |
| `http://127.0.0.1:8000/docs` | Interactive API schema. |
| `GET /health` | Server health. |
| `GET /tools` | Available tools. |
| `POST /run` | Run a task through HTTP. |
| `/ws` | WebSocket connection for streamed interaction. |

Example HTTP request from a Bash-compatible shell:

```bash
curl -X POST http://127.0.0.1:8000/run \
  -H "Content-Type: application/json" \
  -d '{"task": "Explain the architecture of this repository."}'
```

In PowerShell, use its native request command:

```powershell
Invoke-RestMethod -Uri http://127.0.0.1:8000/run -Method Post `
  -ContentType 'application/json' `
  -Body '{"task": "Explain the architecture of this repository."}'
```

The API also exposes [files](files.md) and [scheduled tasks](scheduling.md).
For agent interoperability through the Agent Communication Protocol, see
[ACP](../design/acp.md). Its endpoints support agent discovery, synchronous,
asynchronous, and streamed runs, status polling, and cancellation.

## Separate instances

Use separate ports and data roots for independent instances. Run these commands
in separate terminals:

```bash
copanion serve --host 127.0.0.1 --port 8000 --file-base-path ./data-research
copanion serve --host 127.0.0.1 --port 8001 --file-base-path ./data-personal
```

To use different model configurations, set `COPANION_ENV_FILE` to an existing
configuration file in each terminal before launching. Process environment values
take precedence over the file. See [Configuration](../configuration.md).

## Add capabilities

- [Auto Research](auto-research.md) for staged research studies.
- [Memory and experience](memory-and-experience.md) for history and learned procedures.
- [Channels](channels/channels.md) for Feishu and Teams.
- [Skills](skills.md) and [MCP](../design/mcp.md) for additional workflows and tools.
