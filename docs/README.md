# Copanion Documentation

Find the guide for the task you want to complete. Start with the
[project overview](../README.md) or [installation guide](../QUICKSTART.md).

## Research

| Guide | Covers |
| --- | --- |
| [Auto Research](usage/auto-research.md) | Starting a study, M1/M2/M3, evidence, exploration, and deliverables. |
| [Live research viewer](usage/live-research-viewer.md) | Method trees, performance history, remote access, and supported study layouts. |
| [Recommendation reproduction](../examples/recommendation/README.md) | Pinned code and data, baseline verification, task prompt, and saved replay. |
| [Benchmark results](benchmarks.md) | General-purpose agent evaluations and full result tables. |

## Setup and everyday use

| Guide | Covers |
| --- | --- |
| [Quick start](../QUICKSTART.md) | Source installation, first run, and troubleshooting. |
| [Model connections](usage/model-connections.md) | Hosted providers, gateways, local servers, and embeddings. |
| [Configuration](configuration.md) | Settings, precedence, storage, and runtime controls. |
| [Running Copanion](usage/running-copanion.md) | CLI, WebUI, HTTP API, profiles, and separate instances. |
| [Context resume](usage/context-resume.md) | Saved conversations and execution checkpoints. |
| [Files](usage/files.md) | Documents, images, uploads, OCR, and legacy formats. |
| [Memory and experience](usage/memory-and-experience.md) | Retained context, reusable lessons, research findings, and preferences. |
| [Scheduling](usage/scheduling.md) | Recurring tasks, timing, and execution history. |

Platform guides: [Windows](../windows/README.md) · [Linux](../linux/README.md) ·
[Docker](../DOCKER_README.md).

## Workflows and integrations

### Messaging channels

Use Copanion from the chat platforms where you already work. The adapters share
the agent runtime and provide separate conversation sessions, configurable access
policies, and automatic splitting of long replies.

| Channel | Connection | Setup guide |
| --- | --- | --- |
| **Feishu / Lark** | WebSocket or HTTP webhook for bot conversations. | [Feishu setup](usage/channels/channels-feishu.md) |
| **Microsoft Teams** | Bot Framework HTTP webhook for direct and group conversations. | [Teams setup](usage/channels/channels-teams.md) |

Configure the selected channel's credentials, access policy, and callback where
required, then enable it in `.env`. Enabled channels start with `copanion serve`.
The [channels guide](usage/channels/channels.md) includes configuration fields
and chat commands such as `/status`, `/reset`, `/compact`, and `/help`.

### APIs and extensions

- **HTTP and WebSocket:** submit tasks, stream progress, and manage files through
  the [API server](usage/running-copanion.md#webui-and-http-api).
- **ACP (Agent Communication Protocol):** discover the agent and create
  synchronous, asynchronous, or streamed runs. The
  [ACP guide](design/acp.md) covers status polling, events, and cancellation.
- **Skills and MCP:** add domain workflows with [Skills](usage/skills.md), connect
  external [MCP tool servers](design/mcp.md), or implement a
  [custom tool](development/extending.md#add-a-tool).

For ongoing personal assistance, see [Companion mode](usage/companion.md) and
[relationship rituals](usage/relationship-rituals.md).

## Development

- [Contributing](../CONTRIBUTING.md): contribution workflow.
- [Implementation guide](development/implementation-guide.md): current runtime map.
- [Extending Copanion](development/extending.md): tools, skills, surfaces, and runtime services.
- [Testing](development/testing.md): environments and relevant checks.
- [Development conventions](design/conventions.md): ownership and code conventions.

## Architecture and design

- [System architecture](design/architecture.md)
- [Semantic intent routing](design/intent-routing.md)
- [Time awareness](design/time-awareness.md)
- [Interactive CLI](design/cli-interactive-design.md)
- [Session and workspace maintenance](design/session-workspace-maintenance-spec.md)
- [Scheduler](design/scheduler.md)
- [Memory](design/memory.md)
- [Deep-think tool](design/think-tool-spec.md)

## Documentation conventions

- Put user-facing guides in `docs/usage/`, architecture in `docs/design/`, and
  contributor procedures in `docs/development/`.
- Keep configuration guidance in `docs/configuration.md`; `.env.example` is the
  exhaustive key reference.
- Link to the owning guide rather than maintaining duplicate instructions.
- Update affected documentation when changing a public API, event contract,
  runtime invariant, setting, or directory layout.
