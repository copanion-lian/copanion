# Configuration

Copanion uses Pydantic settings populated from environment variables and `.env`
files. The exhaustive, versioned key reference is [.env.example](../.env.example),
with platform variants in `.env.linux.example` and `.env.windows.example`.

## Precedence

For normal launches, explicit process environment values override values loaded
from `.env`. CLI flags may override selected settings for one process. Some
paths are derived from `FILE_BASE_PATH` unless explicitly configured.

Never commit `.env` or credentials.

## Core Provider Settings

| Setting | Purpose |
|---|---|
| `LLM_PROTOCOL` | Provider wire protocol; OpenAI-compatible Chat Completions or opt-in Responses |
| `OPENAI_API_KEY` | Provider credential for API-key authentication |
| `OPENAI_BASE_URL` | Provider endpoint |
| `OPENAI_MODEL` | Model or deployment name |
| `OPENAI_USE_RESPONSES_API` | Use Responses when the endpoint supports it; default `false` |
| `API_TYPE` | `APIKey` or `EntraID` |
| `AZURE_API_VERSION` | Azure API version when applicable |
| `LLM_TIMEOUT` | Per-provider-call timeout |
| `LLM_MAX_RETRIES` | Retry count for transient provider failures |

Azure Entra ID requires an authenticated Azure identity in the launch
environment. Local OpenAI-compatible servers can use the same setting names.
See [Model connections](usage/model-connections.md) for API configuration and
a small connection check.

## Runtime Behavior

| Setting | Purpose |
|---|---|
| `AGENT_PROFILE` | Selects loop, prompt, tool, memory, guard, and completion policy |
| `AGENT_MAX_STEPS` | Absolute loop-step backstop |
| `AGENT_TIMEOUT` | Operational wall-clock timeout; `0` disables it |
| `AGENT_REASONING_EFFORT` | Provider-side reasoning mode |
| `BYPASS_APPROVALS` | Skip human approval gates for autonomous runs |
| `DISABLE_COMPLETION_REFLECTION` | Disable semantic completion reflection |
| `AGENT_CONTEXT_PERSISTENCE_ENABLED` | Save/load session context snapshots; defaults to `true` |
| `RESEARCH_VIEWER_ENABLED` | Automatically publish read-only research progress links; defaults to `true`; requires checkout viewer assets. See [live research viewer](usage/live-research-viewer.md) |

Profiles are defined in `src/copanion/core/runtime/profiles.py`. Prefer profiles
over directly forcing `AGENT_LOOP_STRATEGY` in production.

## Cost and Time

`MAX_TASK_COST_USD`, `BUDGET_BREACH_BEHAVIOR`, and
`BUDGET_HARD_STOP_MULTIPLIER` configure the cost meter. Initial free-form cost
intent is interpreted by the LLM into a typed planner decision; a user can
revise it through the typed `set_cost_budget` tool.

Time awareness is intentionally not activated from configuration. It is
dormant until an LLM semantically recognizes an explicit current-task
duration/deadline and emits a typed planner decision or calls
`set_time_budget`. `AGENT_TIMEOUT` remains a separate operational input; the
runtime enforces whichever typed or operational limit expires first.

See [Time awareness](design/time-awareness.md).

## Storage

`FILE_BASE_PATH` is the private data root. Current runtime data includes:

```text
FILE_BASE_PATH/
  sessions/<session_id>/
  time_ledgers/
  memory/
  scheduler/
  agent-jobs/
  bg_jobs/
  logs/
  experience/
  user_preferences.json
```

Task artifacts live under the task workspace in
`sessions/<session_id>/workspaces/<task_id>__<slug>/`. Time-ledger checkpoints
remain private under `time_ledgers/`, outside deliverable workspaces.

The effective conversation is saved in `sessions/<session_id>/context.json`,
with one previous snapshot and deduplicated inline-media sidecars. Opening the
same session restores its context; it does not launch its previous task. See
[Context resume](usage/context-resume.md).

`WRITE_PERMISSION_LEVEL` controls writable roots. This is a guard rail, not an
OS sandbox.

## Capabilities

Common capability groups include:

- browser: `BROWSER_*`;
- shell: `SHELL_*`;
- vision and image generation: `VISION_*`, `TEXT2IMAGE_*`, `IMAGE2TEXT_*`;
- memory and experience: `MEMORY_*`, `EXPERIENCE_*`;
- scheduler: `SCHEDULER_*`;
- MCP: `MCP_ENABLED`, `MCP_CONFIG_PATH`;
- API: `API_HOST`, `API_PORT` and related server settings;
- channels: platform-specific `FEISHU_*` and `TEAMS_*` settings.

Use `.env.example` for current defaults and comments. Avoid duplicating the
entire setting list in prose because it changes frequently.

## Task-Local Subprocess Environment

`ExecutionContext.subprocess_env` carries task-scoped values into shell tools
without mutating global `os.environ`. Time-aware tasks publish a read-only
`COPANION_TIME_AWARENESS_SNAPSHOT` through this channel. Subprocess consumers
must treat it as read-only input, never as a writable checkpoint. Runtime
enforcement remains owned by the root process's monotonic deadline.

## Troubleshooting

- Startup placeholder errors: replace `your_..._here` values in `.env`.
- Browser startup failures: run `playwright install chromium`.
- Missing MCP or SSE dependencies: reinstall the project with `python -m pip install -e .`; `mcp` and `sse-starlette` are included runtime dependencies. External MCP servers may have their own installation requirements.
- PDF presentation review: uses the required PyMuPDF package.
- LaTeX compilation: install Tectonic or the configured TeX toolchain.

See [Testing](development/testing.md) for environment-specific test guidance.
