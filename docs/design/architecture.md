# System Architecture

This document outlines the system architecture of the Copanion, a generalist AI agent designed for complex task automation.

> **See also**: [conventions.md](conventions.md) for development principles and design conventions that guide feature development.

Free-form task controls follow one shared architecture: semantic LLM
interpretation, typed intent fields, deterministic validation, then selective
module activation. See [Semantic intent routing](intent-routing.md).

## Core Components

The system is composed of several key components that work together to provide a flexible and powerful agentic framework.

### 1. Agent Core

-   **`Agent` Class**: The user-facing facade and wiring hub. `Agent.run()` and `Agent.run_stream()` are compatibility/convenience wrappers over the canonical `Agent.run_events()` stream. Cohesive method groups are composed in via mixins to keep `core/agent.py` focused on wiring: `PlanningMixin` (`core/agent_planning_mixin.py`: first-step planning, repetitive-action detection) and `PromptMixin` (`core/agent_prompt_mixin.py`: system-prompt + per-turn context builders).
-   **`AgentLoop`**: The strategy router and outer terminal owner in `core/agent_loop.py`. For every run it builds a `RunRequest`, `RunState`, and `LoopServices` bundle, selects the active `LoopStrategy`, binds the runtime, reconciles terminal `success`/`reason`, performs root time cleanup, and forwards the canonical event stream.
-   **Profiles and Loop Strategies**: Profiles in `core/runtime/profiles.py` select both policy and control flow. `super_assistant` uses `ReActLoop`, `social_companion` uses `BoundedConversationLoop`, and `realtime_interviewer` uses `FixedWorkflowLoop`. All strategies emit the same event vocabulary, so surfaces do not need profile-specific code.
-   **Agentic Loop**: The default `ReActLoop` operates in a loop of thinking, acting, and observing:
    1.  **Think**: The agent analyzes the current task and context, and with the help of the LLM, decides on the next action to take.
    2.  **Act**: The agent executes the chosen action, which is typically a tool call.
    3.  **Observe**: The agent observes the result of the action and updates its context.
-   **Runtime Services**: `core/runtime/` contains the seam vocabulary (`RunRequest`, `RunState`, `LoopServices`) and compatibility adapters for prompts, model calls, tool execution, lifecycle, guards, completion, output, and steering. The adapters preserve current `Agent` behavior while allowing future loops to depend on smaller service protocols.
-   **`Context` Manager**: Maintains the state of the agent, including conversation history, action history, and environment state.
-   **Time Awareness**: `core/time_awareness.py` provides a dormant-by-default typed wall-clock ledger activated only by typed LLM decisions/tool calls. The root projects the earliest typed or operational limit onto a shared monotonic deadline; subprocesses receive read-only task-local snapshots. See [time-awareness.md](time-awareness.md).
-   **Completion Safety**: `core/completion/` returns typed `PASS`, `CONTINUE_WITH_FEEDBACK`, or terminal `BLOCKED` decisions. Reflection caps stop additional judge calls without implying success; repeated stable validator codes plus unchanged artifact content trigger the generic no-progress breaker.
-   **Output and Telemetry**: `AgentOutputService` owns final response sanitation and bounded best-effort artifact attestation. Terminal events carry explicit outcome metadata and named telemetry counters rather than conflating requests, executions, subagents, and emitted events.

### 2. LLM Interface

-   **Provider-Agnostic Design**: The LLM interface is designed to be provider-agnostic, with a base `LLMClient` class defining the common interface.
-   **OpenAI Integration**: A concrete implementation for the OpenAI API (`OpenAIClient`) is provided, supporting both standard and vision models.
-   **Azure Support**: Full support for Azure OpenAI with both API Key and Entra ID (Azure AD) authentication.
-   **Context Management**: Built-in token estimation, tool output compression, and automatic message truncation.
-   **Extensibility**: New LLM providers can be integrated by creating a new class that inherits from `LLMClient`.

### 3. Memory System

The agent features a human-like memory system for long-term context retention:

-   **`MemoryManager`**: Central orchestrator for all memory operations, coordinating storage, retrieval, and reflection.
-   **Memory Types**:
    -   **Episodic Memory**: Stores past experiences and conversations with task, outcome, and success status.
    -   **Semantic Memory**: Stores learned facts, insights, and user preferences extracted from episodes.
    -   **Procedural Memory**: Stores learned patterns and strategies for task execution.
    -   **Working Memory**: Recent conversation history loaded on startup for immediate context.
-   **`ChromaMemoryStore`**: Vector database using ChromaDB with SQLite persistence for semantic search.
-   **`OpenAIEmbedder`**: Generates embeddings using OpenAI's text-embedding-3-small model.
-   **`MemoryReflector`**: Periodically analyzes episodic memories to extract semantic insights.
-   **`TextChunker`**: Splits long content into semantically meaningful chunks for fine-grained retrieval.
-   **`TemporalQueryParser`**: Parses natural language time expressions (e.g., "yesterday", "last week").

### 4. Tool System

-   **`Tool` Base Class**: All tools inherit from a `BaseTool` class, which defines a common interface for tool execution and metadata.
-   **Tool Registry**: A `ToolRegistry` manages all available tools, allowing for dynamic registration and discovery.
-   **Function Calling**: The agent leverages the function-calling capabilities of modern LLMs to determine which tool to use and with what arguments.
-   **Built-in Tools**: A suite of built-in tools is provided for common tasks:
    -   **Browser** (6): navigate, click, fill, get_text, screenshot, fetch_pdf
    -   **Shell** (3): execute_command, list_directory, find_file (with safe_mode)
    -   **File** (3): read_file, write_file, delete_file (with PDF/Excel/Word/OCR support)
    -   **Search** (1): web_search (DuckDuckGo via ddgs)
    -   **Skills** (5): activate_skill, deactivate_skill, list_skills, run_skill_script, get_skill_reference

### 5. Skills System

-   **File-Based Skills**: Skills are instruction packages following the [Anthropic Skills specification](https://github.com/anthropics/skills), each defined by a `SKILL.md` file with YAML frontmatter.
-   **`SkillLoader`**: Parses `SKILL.md` files, extracting metadata, instructions, scripts, and references.
-   **`SkillRegistry`**: Auto-discovers skills from configured directories, supports keyword and semantic matching.
-   **`SkillExecutor`**: Manages skill lifecycle — activation, deactivation, script execution, and reference loading.
-   **LLM-Facing Tools**: 5 tools allow the agent to dynamically discover and activate skills during task execution.
-   **Built-in Skills**: This branch bundles `auto-research`, its 12 research stages and 10 IAI helpers. Method optimization includes the embedded `ml-trainer-light` resources. Custom skill directories remain supported.

### 6. Environment Adapters

-   **Decoupled Environments**: The agent's interaction with the external world is abstracted through environment adapters.
-   **Browser Environment**: Manages the browser instance (using Playwright) and provides a context for browser tools.
-   **Shell Environment**: Provides a safe and isolated environment for executing shell commands.
-   **File System Environment**: Manages file system access with security checks to prevent unauthorized access.

### 7. Multi-Channel Messaging (`channels/`)

-   **Plugin Architecture**: A `BaseChannel` abstract class defines the interface; each messaging platform implements it.
-   **`ChannelManager`**: Central orchestrator — registers channels, routes inbound messages through `Agent.run_events()` via `ChannelManager._run_agent_events()`, routes terminal responses back, and manages per-chat sessions.
-   **Session Isolation**: Each `(channel, chat_id)` pair gets its own `Context` instance, so conversations don't bleed across chats or platforms.
-   **Access Control**: Per-channel policies (open, allowlist, pairing, disabled) with persistent pairing store.
-   **`FeishuChannel`**: Connects via WebSocket long-connection using `lark-oapi` SDK; sends via Bot API.
-   **Text Commands**: Unified `/status`, `/reset`, `/new`, `/compact`, `/model`, `/help` across all channels.
-   **Long Message Chunking**: Automatic splitting at paragraph/sentence boundaries for platform message-length limits.

### 8. Bootstrap (`core/bootstrap.py`)

-   **Unified Initialization**: Single entry point for both CLI and API modes.
-   **Component Wiring**: Creates and connects LLM client, memory manager, skill executor, and all tools.
-   **Browser Lifecycle**: Manages Playwright browser startup and cleanup.
-   **Configuration**: Reads all settings from environment variables via Pydantic Settings.

### 9. API and UI

-   **FastAPI Server**: A FastAPI application exposes the agent's functionality through a RESTful API.
-   **Routes**: `/run` (POST), `/chat` (GET — chat UI), `/simple` (GET — simple UI), `/health`, `/tools`, `/context`, `/files`.
-   **WebSocket Support**: A `/ws` endpoint allows for real-time, streaming communication with the agent.
-   **File Management**: Upload, list, download, and delete files via REST endpoints.
-   **Swagger UI**: Auto-generated API documentation at `/docs`.
-   **Web UI**: A chat-style frontend (`frontend/index.html`, `app.js`, `styles.css`) served as static files.

### 10. MCP Client (`mcp/`)

-   **Model Context Protocol**: Implements an MCP client following the [Model Context Protocol](https://modelcontextprotocol.io/) standard by Anthropic.
-   **`MCPConfig` / `MCPServerConfig`**: Loads configuration from JSON in Claude Desktop / Cursor compatible format (`mcpServers` key).
-   **`MCPManager`**: Central lifecycle manager that connects to multiple MCP servers, discovers their tools, and manages connections.
-   **Transport Support**: Supports **stdio** (subprocess), **SSE**, and **Streamable HTTP** transports with automatic fallback.
-   **`MCPProxyTool`**: Wraps each remote MCP tool as a native `BaseTool` instance, so MCP tools are indistinguishable from built-in tools.
-   **Bootstrap Integration**: MCP initialization runs between tool registration and skill initialization; discovered tools are merged into the agent's tool registry.
-   **Graceful Degradation**: If the `mcp` package is not installed or a server connection fails, the agent continues with built-in tools only.

## Framework Layering

The codebase is organized into **three layers plus a cross-cutting spine**. The
governing rule is: **mechanism lives in the harness; the provider/resource
lives in the substrate.** (E.g. tool *runtime* = harness, tool *backends* =
substrate; memory *orchestration* = harness, memory *store* = substrate.)

| Layer | Identity | Answers | Examples (modules) |
|---|---|---|---|
| **A · Platform Infrastructure** | Delivers the agent to users & the world | *where / when / who* | `cli/`, `api/`, `frontend/`, `channels/`, `scheduler/`, `core/session_runtime.py` |
| **B · Agent Harness** | Turns a model into an agent | *how it thinks & acts* | `core/agent.py`, `core/agent_loop.py`, `core/runtime/`, `core/prompt_composer.py`, `core/tool_runner.py`, `core/completion_*`, `core/budget_policy.py`, `skills/`, memory *orchestration* |
| **C · Substrate** | Resources the harness composes | *what it runs on* | `llm/`, `memory/store.py` + `embedder.py` + `experience/` + `soul.py`, `tools/{file,shell,browser,…}`, `mcp/` |
| **⟂ Spine** | Cross-cutting; owned by none | *observe / configure / secure* | `core/bootstrap.py`, `utils/logger.py`, `utils/token_tracker.py`, `core/write_permission.py`, the event stream |

**Dependency direction is one-way: A → B → C**, and the spine is orthogonal to
all three. Surfaces (A) talk to the harness (B) only through the **event
stream**; the harness (B) talks to the substrate (C) only through **provider
protocols**.

### Seam contracts (`copanion.contracts`)

The seams between layers are pinned as `typing.Protocol` interfaces in the
`copanion.contracts` package. They add no behavior — existing classes already
satisfy them structurally (enforced by `tests/test_contracts.py`):

| Protocol | Layer | Satisfied today by |
|---|---|---|
| `ModelProvider` | C | `llm.openai_client.OpenAIClient` |
| `EmbeddingProvider` | C | `memory.embedder.OpenAIEmbedder` |
| `MemoryProvider` | C | `memory.manager.MemoryManager` |
| `MemoryStore` | C | `memory.store.ChromaMemoryStore` (injectable into `MemoryManager`) |
| `ToolProvider` | C | `tools.base.BaseTool` (every tool) |
| `CapabilityAdapter` | C | `mcp.manager.MCPManager` |
| `ExperienceProvider`, `IdentityProvider` | C | procedural-experience / soul (forward-looking) |
| `WorkflowRegistry` | B | `skills.registry.SkillRegistry` |
| `CompletionPolicy` | B | `core.completion.controller.CompletionController` |
| `LoopRuntime` | B | `core.agent.Agent`, `core.agent_loop.AgentLoop`, `core.agent_loop.ReActLoop` |
| `BudgetResolver` | B | `core.budget.TaskBudget` (per-task cost cascade) |
| `Event`, `EventObserver` | spine | the loop's streamed event dicts |
| `UsageObserver` | spine | `utils.token_tracker.TokenTracker` (token/cost sink) |
| `WriteGuard` | spine | `core.write_permission.DefaultWriteGuard` (write-permission policy) |

**Architectural invariants** (treated as lint-able rules):
- **Single path authority** — only `core/session_runtime.py` builds
  `FILE_BASE_PATH/sessions/<id>/…` paths; everything else receives resolved
  paths via `ExecutionContext`.
- **Single wiring point** — only `core/bootstrap.py` decides which concrete
  provider fills each seam. Each step is overridable via
  `CompositionOverrides` (swap-by-config) without changing init order.
- **Single output stream** — surfaces consume only the events
  `Agent.run_events()` yields; they never reach into `Agent`/loop internals.
  Channels drive the agent through `ChannelManager._run_agent_events`; the
  CLI/API/ACP/scheduler consume the same stream. Cross-cutting hooks
  (tracing/eval/replay) attach as spine `EventObserver`s via
  `Agent.register_event_observer`, not by subclassing `Agent`.
- **Explicit terminal outcomes** — `final_result` is a delivery shape, not a
  success signal. Surfaces use terminal `success` and `reason`; blocked
  best-effort output may still contain useful content.
- **One temporal truth** — a task has either no typed clock or one shared
  `TimeAwarenessService`, projected with the operational timeout onto one
  root-owned monotonic deadline. Cost enforcement remains separate.

> Replacement playbook: to swap a component (memory store, LLM vendor, a
> channel, the loop strategy), implement the matching protocol and inject it
> through `CompositionOverrides` (or register it in `bootstrap.py`). The rest
> of the framework is untouched. This is also what makes the codebase safe for
> an automated harness to evolve one component at a time.

### Layer map (`copanion.layers`)

The physical package layout is unchanged — files keep living in `core/`,
`llm/`, `memory/`, `tools/`, `channels/`, etc. The three-layer + spine structure
is instead exposed as a **declarative, lazily-resolved map** in
`copanion.layers` (an import shim, not a physical move). It maps each layer to
its concrete components so the structure is navigable and programmatically
enumerable without relocating any file:

```python
from copanion.layers import resolve, import_layer, layer_of, members, LAYER_MAP

layer_of("Agent")            # -> "harness"
resolve("ChromaMemoryStore") # -> the class (lazy import)
import_layer("substrate")    # -> {symbol: class, ...}  (best-effort)
```

Importing `copanion.layers` has zero side effects (the map is pure data); a
symbol's module is imported only when that symbol is resolved. `tests/test_layers.py`
guards the map against drift (every target must resolve) and against
mis-classification (provider classes stay in substrate, mechanism in harness).
Provider classification follows `copanion.contracts` — e.g. `MemoryManager`
(a `MemoryProvider`) is substrate.

## Data Flow

A typical interaction with the agent follows this data flow:

1.  A user sends a task to the agent via the API or UI.
2.  The surface consumes `Agent.run_events()` directly, or uses `Agent.run()` / `Agent.run_stream()` as wrappers over that same event stream.
3.  `AgentLoop` creates `RunRequest`, `RunState`, and `LoopServices`, selects the profile's `LoopStrategy`, and binds the runtime.
4.  The run lifecycle adapter prepares the `Context`, task workspace, memory context, prompt state, skill state, budget state, and initial plan.
5.  The selected strategy drives control flow. For `super_assistant`, `ReActLoop` prepares messages and tool definitions, calls the model, executes requested tools, observes results, and repeats.
6.  **Context Management**: the model/runtime adapters handle compaction, provider-specific retry/degradation behavior, cache/thinking policy, and token/cost accounting.
7.  **Completion Control**: the completion service decides whether a no-tool response is complete, should continue with feedback, or must terminate unsuccessfully. Reflection limits and the no-progress breaker bound repair loops.
8.  Tool outputs and assistant/user turns are added to the context through the conversation/tool-runtime services.
9.  The strategy emits typed events (`start`, `step_start`, `thinking`, `tool_*`, `final_result`, `error`, etc.) throughout the run.
10. **Memory Storage / Finalization**: lifecycle finalization stores the episode and task log with explicit success state. The outer loop finishes successful time state or interrupts unsuccessful state before delivery.
11. **Output Integrity**: advertised trusted local artifacts are optionally attested through a bounded, non-fatal manifest path.
12. The terminal event, including `success`, `reason`, and telemetry, is converted into the surface's response format and sent back to the user.

## Memory Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                        MemoryManager                            │
├─────────────────────────────────────────────────────────────────┤
│  ┌─────────────┐  ┌─────────────┐  ┌─────────────────────────┐  │
│  │  Embedder   │  │   Store     │  │      Reflector          │  │
│  │  (OpenAI)   │  │ (ChromaDB)  │  │  (Insight Extraction)   │  │
│  └─────────────┘  └─────────────┘  └─────────────────────────┘  │
├─────────────────────────────────────────────────────────────────┤
│  ┌──────────────────────────────────────────────────────────┐   │
│  │                    Memory Types                          │   │
│  │  ┌─────────┐  ┌─────────┐  ┌──────────┐  ┌─────────────┐ │   │
│  │  │Episodic │  │Semantic │  │Procedural│  │Memory Chunks│ │   │
│  │  │ (Past   │  │ (Facts, │  │(Patterns,│  │(Fine-grained│ │   │
│  │  │ events) │  │insights)│  │strategies│  │  retrieval) │ │   │
│  │  └─────────┘  └─────────┘  └──────────┘  └─────────────┘ │   │
│  └──────────────────────────────────────────────────────────┘   │
├─────────────────────────────────────────────────────────────────┤
│  ┌──────────────┐  ┌───────────────┐  ┌─────────────────────┐   │
│  │Working Memory│  │Temporal Parser│  │    Text Chunker     │   │
│  │(Recent 5 eps)│  │("yesterday")  │  │(Smart text splitting│   │
│  └──────────────┘  └───────────────┘  └─────────────────────┘   │
└─────────────────────────────────────────────────────────────────┘
```

## Context Management

The LLM client includes automatic context management:

```
┌─────────────────────────────────────────────────────────────────┐
│                     OpenAIClient.call()                         │
├─────────────────────────────────────────────────────────────────┤
│  1. Process Tool Outputs                                        │
│     ├── Estimate tokens for each tool output                    │
│     └── If > tool_output_max_tokens: Compress with LLM          │
├─────────────────────────────────────────────────────────────────┤
│  2. Truncate Old Messages                                       │
│     ├── Calculate token budget (context - output - system)      │
│     ├── If messages exceed budget: Remove oldest                │
│     └── Preserve tool call chains (assistant + tool together)   │
├─────────────────────────────────────────────────────────────────┤
│  3. Call LLM API                                                │
│     └── Return response with context_management stats           │
└─────────────────────────────────────────────────────────────────┘
```

## Completion Reflection

Completion reflection runs before successful finalization when policy says a
semantic judge is useful. `CompletionController` receives bounded runtime,
plan, skill, artifact, tool-error, and time evidence and returns a typed
decision. A deterministic validator is high-priority evidence but remains
separate from semantic judgment. Reaching `max_reflections` prevents more judge
calls; it does not convert an open plan or blocker into success.

The generic completion rejection history tracks stable blocker identity and
artifact content. Repeating the same blocker without progress produces a
terminal unsuccessful best-effort result instead of an unbounded repair loop.

## Streaming

The canonical execution contract is the event stream:

-   **`agent.run_events(task)`**: Yields the typed run-event stream consumed by surfaces and `EventObserver`s.
-   **`agent.run(task)`**: Compatibility/convenience wrapper that consumes `run_events()` and returns the terminal result as a string.
-   **`agent.run_stream(task)`**: Compatibility/convenience wrapper that forwards the same stream for callers that still use the older streaming name.

Terminal consumers must inspect `success` and `reason`. `Agent.run()` preserves
best-effort terminal text for compatibility, while machine-facing surfaces use
the explicit outcome.

## Task Abort

Long-running tasks can be cancelled via `agent.abort()`, which sets an internal `_abort_flag`. The agent checks this flag at each iteration of the agentic loop and exits gracefully if set.

For a *hard* cancellation — an `asyncio.CancelledError` raised into the run (e.g. on process shutdown) rather than a cooperative abort — the loop's cancellation handler writes a best-effort **partial task log** to the agent-logs directory before re-raising, so an interrupted long task still leaves a discoverable record.
## Extensibility

The architecture is designed to be highly extensible:

-   **Custom Tools**: New tools can be easily created and registered with the agent.
-   **Custom LLM Providers**: Support for new LLM providers can be added by implementing the `LLMClient` interface.
-   **Custom Environments**: New environments can be integrated to expand the agent's capabilities.
-   **Custom Memory Types**: New memory types can be added by extending the base memory classes.
-   **Custom Skills**: New skills can be added by creating a folder with a `SKILL.md` file in the skills directory.
-   **MCP Servers**: External tools can be integrated by connecting to MCP-compatible servers via `mcp_config.json`.
-   **Loop Strategies**: The reason→act→observe control flow is a pluggable `LoopStrategy` (`core/agent_loop.py`). `AgentLoop` selects one from the active profile (or an explicit test/harness override): `react` for `super_assistant`, `bounded_conversation` for `social_companion`, and `fixed_workflow` for workflow-style profiles. Add a strategy by subclassing `LoopStrategy` and registering it in `_STRATEGIES`; surfaces and tools are unaffected because every strategy emits the same event vocabulary.

## Multi-Agent Deployment

The agent uses a **unified data directory** rooted at `FILE_BASE_PATH`.  All persistent data
(memory, scheduler, logs, preferences) is stored as subdirectories under this path.

To host N dedicated agents on a single server, launch N processes with different
`FILE_BASE_PATH` and `API_PORT` values:

```bash
FILE_BASE_PATH=/data/agents/user1 API_PORT=8001 python -m copanion.main --api
FILE_BASE_PATH=/data/agents/user2 API_PORT=8002 python -m copanion.main --api
```

Each instance is fully isolated (memory, scheduler, preferences, logs).  The LLM client
is stateless and can safely share the same API key and endpoint across all instances.
