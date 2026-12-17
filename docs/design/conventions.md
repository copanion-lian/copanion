# Development Conventions & Design Principles

This document captures the design decisions and conventions that govern the Copanion codebase. **Read this before developing new features** to keep the design coherent.

See also: [architecture.md](architecture.md) for system structure overview.

---

## Table of Contents

- [Development Conventions \& Design Principles](#development-conventions--design-principles)
  - [Table of Contents](#table-of-contents)
  - [Agent Behavior Principles](#agent-behavior-principles)
  - [Runtime Human Interaction](#runtime-human-interaction)
  - [Code Change Workflow](#code-change-workflow)
    - [Before editing](#before-editing)
    - [While editing](#while-editing)
    - [Validation and tests](#validation-and-tests)
    - [Commits](#commits)
  - [Framework Layering \& Seam Contracts](#framework-layering--seam-contracts)
  - [Core Agent vs. Skill Boundaries](#core-agent-vs-skill-boundaries)
    - [What belongs in core](#what-belongs-in-core)
    - [What belongs in a skill](#what-belongs-in-a-skill)
    - [Completion validation split](#completion-validation-split)
    - [Policy providers](#policy-providers)
  - [Workspace \& File Conventions](#workspace--file-conventions)
    - [Deliverables Directory](#deliverables-directory)
    - [FILE\_BASE\_PATH Injection](#file_base_path-injection)
    - [Self-Healing Directory Creation](#self-healing-directory-creation)
    - [Experience and Memory Storage](#experience-and-memory-storage)
    - [CLI Session and Batch-Run Isolation](#cli-session-and-batch-run-isolation)
  - [Download \& Artifact Pipeline](#download--artifact-pipeline)
    - [How download links flow](#how-download-links-flow)
    - [Key rules](#key-rules)
    - [Image extraction](#image-extraction)
  - [Frontend Rendering](#frontend-rendering)
    - [Conversation persistence](#conversation-persistence)
    - [formatContent() processing order](#formatcontent-processing-order)
    - [fixImageUrl() path rewriting](#fiximageurl-path-rewriting)
  - [Interactive CLI Rendering](#interactive-cli-rendering)
    - [Live status is ephemeral](#live-status-is-ephemeral)
    - [Prompt-toolkit owns input](#prompt-toolkit-owns-input)
    - [Prompt-safe asynchronous output](#prompt-safe-asynchronous-output)
    - [Backend logs are not terminal UI](#backend-logs-are-not-terminal-ui)
    - [Plan headers show the goal](#plan-headers-show-the-goal)
    - [Cancellation behavior](#cancellation-behavior)
  - [Self-Reflection \& Loop Safety](#self-reflection--loop-safety)
    - [Completion and validator caps](#completion-and-validator-caps)
    - [Reflection hierarchy](#reflection-hierarchy)
  - [Semantic Intent Routing](#semantic-intent-routing)
  - [Cost Budget Cascade](#cost-budget-cascade)
  - [Workspace Convention](#workspace-convention)
  - [Resume \& Workspace Matching](#resume--workspace-matching)
    - [LLM-driven resume (no keyword matching)](#llm-driven-resume-no-keyword-matching)
    - [How to declare workspace awareness](#how-to-declare-workspace-awareness)
  - [Write-File Safety Guards](#write-file-safety-guards)
  - [System Prompt Design](#system-prompt-design)
  - [Framework Context Fragments](#framework-context-fragments)
  - [Planner JSON Parsing](#planner-json-parsing)
  - [API \& Security](#api--security)
    - [/download endpoint](#download-endpoint)
    - [/agent-files static mount](#agent-files-static-mount)
  - [CSS Theming](#css-theming)
  - [Adding New Conventions](#adding-new-conventions)

---

## Agent Behavior Principles

- **Generalist agent**: The agent is not hard-coded to any specific task. All task-specific behavior comes from skills.
- **Agent-decided outputs**: The agent decides what to show the user (download links, images, summaries). Do NOT auto-enumerate or force-attach artifacts to responses.
- **Always continue**: On error or ambiguity, the agent should self-heal and continue rather than stopping.
- **Skills are authoritative for their own workflows**: Skill instructions, completion criteria, and validation scripts define skill-specific behavior. Core agent code should provide generic execution, reflection, memory, policy, and workspace primitives.
- **Do not narrow the agent identity**: Auto-research, custom workflows, coding, planning, and simple Q&A are all capabilities of the same generalist agent. Do not refactor the framework into a research-only system to fix one research-skill bug.

## Runtime Human Interaction

Long-horizon tasks must remain steerable without replacing the active job by accident. Human input that arrives while the agent is already working is runtime input for the active loop, not a new top-level prompt by default.

Rules:

- Queue mid-task human messages through the runtime input/steering path. Do not start a fresh agent task unless the user explicitly stops, cancels, or replaces the current objective.
- Inject runtime input into the agent context without classifying it in framework code. The model should decide whether the message is steering, a side request, a scheduling request, a reply, or unrelated conversation.
- Preserve the primary objective unless the user clearly asks to abandon it.
- Use `response_to_human` for visible, non-final messages that do not require a reply. The tool sends a `human_response` event and the agent continues working.
- Use `ask_human` only when the agent needs the user's answer before it can continue.
- If runtime input asks for future work, create the schedule but do not execute the scheduled work immediately. Acknowledge with `response_to_human` if useful, then continue the primary objective.
- Standalone scheduling requests still complete after schedule creation and confirmation.
- Surface `human_response` on every user-facing stream consumer that renders agent output: WebUI, interactive CLI, plain CLI, and JSON/event consumers.
- Keep completion reflection aware of runtime inputs, but treat them as requirements only when they clearly modify the primary objective. Side requests handled separately should not cause the primary-task answer to fail reflection.

**Where implemented**:
- Runtime input queueing in `Agent.steer()` in `src/copanion/core/agent.py` and injection through `AgentLoopControlService.inject_live_steers()` in `src/copanion/core/runtime/services.py`
- Runtime interaction prompt rules and schedule-continuation hints in `src/copanion/core/runtime/services.py` and `src/copanion/core/agent_prompt_mixin.py`
- `response_to_human` in `src/copanion/tools/human_ai_coo/respond_to_human.py`
- Generic tool stream-event hook in `BaseTool.stream_events()` and `ToolRunner._stream_tool_events()`
- WebUI handling in `frontend/app.js`
- CLI handling in `src/copanion/cli/rendering/*_renderer.py` and `src/copanion/main.py`
- Completion reflection handling in `src/copanion/core/completion/` (decision in `reflection.py`, agent glue in `adapter.py`, orchestration in `controller.py`)
- Regression coverage in `tests/test_steering.py` and `tests/test_tool_runner.py`

## Code Change Workflow

Use this workflow for ordinary code changes, bug fixes, and agent-driven refactors. The goal is to make changes that are general, reviewable, and easy to verify.

### Before editing

- Start from the existing design. Read the nearby code, tests, skill files, and docs before deciding where the fix belongs.
- Check `git status --short` before editing. The worktree may contain user changes; never revert unrelated files or reset the tree unless explicitly asked.
- Prefer `rg` / `rg --files` for code search. Use targeted file reads rather than broad dumps.
- Identify the ownership boundary first: core primitive, skill workflow, tool behavior, CLI/API plumbing, frontend, or test-only fixture.
- Fix the root cause, not the observed task string. Do not hard-code task names, task IDs, workspace names, or one-off benchmark prompts.
- When a bug was found in an E2E run, use logs and artifacts as evidence, but design the fix for the class of failure.

### While editing

- Keep edits narrowly scoped to the affected boundary. Avoid drive-by refactors, formatting churn, or unrelated renames.
- Preserve public behavior unless the change intentionally updates it and tests/docs are adjusted.
- Prefer existing helpers and patterns over new abstractions. Add an abstraction only when it removes real duplication or clarifies a shared contract.
- Keep Python validators and shell helpers deterministic. They should return clear error messages and avoid hidden side effects except for documented build/export steps.
- Do not put skill-tailored logic in generic modules. If code mentions paper sections, citations, experiment baselines, organization research, or any domain artifact, it probably belongs in a skill.
- Avoid background processes that outlive the command unless the feature explicitly manages them. If a process is launched, ensure cleanup and timeout behavior are clear.
- Use structured parsing where reasonable: JSON/YAML/TOML/AST parsers are preferred over fragile regex when the input has a real format.
- Keep comments useful and sparse. Comment surprising invariants, not obvious assignments.
- Default to ASCII in code and docs unless the file already uses non-ASCII or the user-facing text needs it.

### Validation and tests

- Match test scope to risk. Small localized changes should get focused tests; shared agent/session/validation changes need broader slices.
- Add or update regression tests for the failure mode when practical. Prefer tests that assert the generalized behavior, not the exact previous prompt.
- Run `python -m py_compile` for edited Python entry points when syntax risk exists.
- Run `git diff --check` before committing.
- For skill validator changes, test both the script-level behavior and the skill criteria/docs that the LLM judge will read.
- For core agent changes, include at least the relevant completion/session/agent tests. If a live-loop test is slow or environment-dependent, report that honestly rather than hiding it.
- Do not run the full E2E task pool after every edit. Reserve expensive E2E runs for milestones or when the bug requires end-to-end verification.

### Commits

- Commit coherent milestones locally with descriptive messages. Do not push without explicit approval.
- Do not use `--no-verify` or skip hooks.
- A good commit can be explained in one sentence: what boundary changed and why.
- Keep docs and tests in the same commit as the behavior change when they describe or protect that behavior.

## Framework Layering & Seam Contracts

The codebase is organized into three layers plus a cross-cutting spine. See [architecture.md](architecture.md#framework-layering) for the full table; the rules that govern day-to-day development are:

- **Place new code by the mechanism-vs-provider rule.** A class is *harness* (Layer B) if it encodes policy/strategy; it is *substrate* (Layer C) if it encodes a backend. Surfaces (CLI/API/channels/scheduler) are Layer A. Cross-cutting concerns (composition root, observability, security, the event stream) are the spine.
- **Respect the one-way dependency A → B → C.** Nothing in `llm/`, `memory/store.py`, or `tools/<backend>/` may import the agent loop; nothing in `core/` may import `api/` or `channels/`. Surfaces consume the event stream; the harness consumes provider protocols.
- **Program against the seam, not the implementation.** When a subsystem is consumed across a layer boundary, type against the matching protocol in `copanion.contracts` rather than the concrete class:

  | Protocol | Layer | Satisfied today by |
  |---|---|---|
  | `ModelProvider` | C | `OpenAIClient` |
  | `EmbeddingProvider` | C | `OpenAIEmbedder` |
  | `MemoryProvider` | C | `MemoryManager` |
  | `MemoryStore` | C | `ChromaMemoryStore` (injectable into `MemoryManager`) |
  | `ToolProvider` | C | `BaseTool` (every tool) |
  | `CapabilityAdapter` | C | `MCPManager` |
  | `WorkflowRegistry` | B | `SkillRegistry` |
  | `CompletionPolicy` | B | `CompletionController` |
  | `LoopRuntime` | B | `Agent`, `AgentLoop`, `ReActLoop` |
  | `BudgetResolver` | B | `TaskBudget` (per-task cost cascade) |
  | `Event`, `EventObserver` | spine | the loop's streamed event dicts |

- **Contracts are additive — keep them that way.** The protocols deliberately match the *current* public method names so existing classes conform with no edits. `tests/test_contracts.py` enforces conformance; if you remove or rename a method a protocol depends on, that test fails and you must update both the implementation and the protocol together (and confirm the change is intended).
- **Don't break the event vocabulary.** Every `{"type": "..."}` value yielded by the agent loop must be registered in `copanion.contracts.events.AGENT_EVENT_TYPES` (run-event stream) or `SIDE_CHANNEL_EVENT_TYPES` (mid-execution tool progress pushed via `ExecutionContext.on_tool_event`). `test_loop_emits_only_known_event_types` and `test_side_channel_event_types_registered` guard this. Add new types to the right frozenset in the same change that emits them.
- **Surfaces consume `run_events()`, not loop internals.** Every surface — CLI, API/WebSocket, ACP, channels, scheduler — should drive the agent through the single event stream `Agent.run_events()` yields, or through a wrapper that only consumes that stream. `ChannelManager._run_agent_events` is the channel-side consumer (it mirrors `Agent.run()`'s terminal-event handling and keeps final-response delivery). Do not add new surfaces that call loop strategies or `Agent` internals directly.
- **Terminal type is not terminal success.** `final_result` may carry an
  unsuccessful best-effort result. Every surface must preserve and consume the
  terminal event's explicit `success` and `reason`; never infer success from the
  event type or the presence of result text.
- **Attach cross-cutting hooks via `EventObserver`, not the `Agent` class.** Tracing, evaluation, and replay register a spine observer with `Agent.register_event_observer(obs)` (a callable or an object with `on_event(event)`). Observers are read-only and isolated — a raising observer can never break a run. Wire them at bootstrap via `CompositionOverrides.event_observers`.
- **Swap the memory backend at the store seam, not in orchestration.** `MemoryManager` owns retrieval/ranking/reflection *policy* (Layer B); the vector backend lives behind the `MemoryStore` protocol (Layer C). `MemoryManager(store=..., embedder=...)` accepts injected backends — pass a `MemoryStore` / `EmbeddingProvider` to use PGVector / LanceDB / an in-memory fake without editing the manager. Left unset, it builds the default `ChromaMemoryStore` + `OpenAIEmbedder`.
- **Change the control flow via a `LoopStrategy`, not by editing the loop body.** The reason→act→observe cycle is a pluggable strategy (`core/agent_loop.py`): `ReActLoop` is the default `super_assistant` strategy, `BoundedConversationLoop` is used by `social_companion`, and `FixedWorkflowLoop` supports workflow-style profiles. The `_STRATEGIES` registry + `build_loop_strategy()` factory are the extension point for future variants. `AgentLoop` selects one from the active profile, config, or an explicit harness override. A new strategy subclasses `LoopStrategy`, registers in `_STRATEGIES`, and **must emit only `AGENT_EVENT_TYPES`** so surfaces/tools/memory are unaffected. Strategies depend on `RunRequest`, `RunState`, and `LoopServices`; they own only control flow.
- **Keep the layer map (`copanion.layers`) in sync when you add a layer component.** The physical package layout is unchanged; `copanion.layers.LAYER_MAP` is a declarative shim mapping each layer (platform/harness/substrate/spine) to its concrete classes for navigability and auto-harness enumeration. When you add a new replaceable component (a channel, a provider, a loop strategy), add it to the right layer in `LAYER_MAP`. `tests/test_layers.py` fails if a mapped target stops resolving or is mis-placed. Placement follows the contracts: provider classes (satisfying `copanion.contracts.providers`) go in `substrate`; mechanism in `harness`.
- **Architectural invariants** (lint-able): only `core/session_runtime.py` constructs `FILE_BASE_PATH/sessions/<id>/…` paths; only `core/bootstrap.py` decides which concrete provider fills each seam; surfaces never reach into loop internals.

### Composition root & swap-by-config

`bootstrap_agent()` is the single wiring point. It runs a fixed linear init order but each step is overridable through `CompositionOverrides` (`core/bootstrap.py`):

```python
from copanion.core.bootstrap import bootstrap_agent, CompositionOverrides

components = await bootstrap_agent(
    overrides=CompositionOverrides(
        memory_manager=my_fake_memory,     # MemoryProvider — skips default init
        llm_client=my_stub_model,          # ModelProvider — skips init + validation
        tools=[...],                       # replaces built-in tools
        skill_executor=my_runtime,         # skips skill init
        event_observers=[tracer],          # spine hooks registered on the agent
    )
)
```

- A slot left unset (`None` / empty) uses the normal factory — existing callers are unaffected (the param defaults to `None`).
- This is the seam an auto-harness (or a test) uses to replace one component with **zero edits to the harness**. Each slot is typed against its `copanion.contracts` protocol.

**Where implemented**: `src/copanion/contracts/` (`events.py`, `providers.py`, `runtime.py`), `Agent.register_event_observer` / `run_events` in `core/agent.py`, `ChannelManager._run_agent_events` in `channels/manager.py`, `CompositionOverrides` + `bootstrap_agent(overrides=...)` in `core/bootstrap.py`, `tests/test_contracts.py`, `tests/test_composition.py`, [architecture.md](architecture.md#framework-layering).

### Agent mixins (keeping `core/agent.py` focused)

`Agent` composes cohesive method groups from mixins so `agent.py` stays the wiring hub rather than a monolith:
- `PlanningMixin` (`core/agent_planning_mixin.py`) — `_maybe_plan_first`, `_detect_repetitive_actions`.
- `PromptMixin` (`core/agent_prompt_mixin.py`) — `_build_system_prompt`, `_build_dynamic_context_hint`, `_build_user_context_hint`, `_build_subagent_outputs_hint`.

Rules for mixins:
- They are **behavior-preserving relocations**: methods move verbatim, `self` is the live `Agent`, so every `self.*` reference (including helpers that stay on `Agent`) resolves unchanged. No logic is altered during a move.
- A mixin method may call helpers that live on `Agent` (and vice-versa) — the MRO resolves them at runtime. Keep a method on whichever class makes the grouping cohesive.
- When relocating prompt builders, **verify byte-identity**: compare `inspect.getsource` of the old vs. new method (or sha256 the deterministic output, e.g. `_build_system_prompt`) before and after. A silent one-character change to an LLM prompt is a behavior change. The `Agent(PlanningMixin, PromptMixin)` MRO means a stray duplicate left in `agent.py` would shadow the mixin — grep to confirm zero leftover copies.

## Core Agent vs. Skill Boundaries

The core agent must stay domain-general. A good core change improves task execution across many skills; a good skill change improves one workflow without leaking its assumptions into unrelated tasks.

### What belongs in core

Core code may own primitives such as:

- Agent loop, tool execution, subagent orchestration, cleanup, and timeouts.
- Session and workspace allocation, routing, and persistence.
- Generic memory retrieval and experience storage.
- Generic reflection, completion controller plumbing, policy aggregation, and loop-safety caps.
- Generic file, shell, browser, MCP, and workspace tools.
- Skill loading, activation, deactivation, and dispatch.

Core code must not inspect artifacts using assumptions from one skill domain. For example, `agent.py` should not contain checks for LaTeX build logs, BibTeX citation keys, paper section counts, experiment matrix coverage, smoke datasets, benchmark curves, or venue-specific paper structure.

### What belongs in a skill

Skill-owned files should carry workflow-specific logic:

- `SKILL.md`: activation behavior, workflow shape, tool-use instructions, and user-facing expectations.
- Stage files: stage-by-stage instructions for multi-step skills.
- `completion_criteria.md`: semantic quality rubric for the LLM judge.
- `scripts/validate_completion.py`: small, deterministic checks that can be evaluated without semantic judgment.
- Skill templates and helper scripts: domain-specific artifact generation, formatting, compilation, and verification.

When a bug appears only because of a skill's workflow, fix it in the skill unless the root cause is a generic primitive failure.

### Completion validation split

Use a hybrid validation design:

| Check type | Location | Examples |
|------------|----------|----------|
| Objective artifact existence | `scripts/validate_completion.py` | Required file exists, non-empty JSONL has at least one line, PDF exists and has an EOF marker |
| Objective command/build side effect | `scripts/validate_completion.py` | Run a compiler/export script, copy required support files, verify a generated artifact can be opened |
| Semantic quality judgment | `completion_criteria.md` judged by LLM | Whether citations are real and relevant, whether experiments cover the promised matrix, whether metrics are plausible, whether a paper meets venue expectations |
| Workflow-specific remediation hints | `completion_criteria.md` and stage docs | What files to inspect, what evidence counts, how to repair missing baselines or broken bibliography wiring |

Keep `validate_completion.py` simple. It should block only on facts that are mechanically knowable and very unlikely to be false positives. If a check requires reading context, comparing intent, judging adequacy, or interpreting research quality, put it in `completion_criteria.md` and ensure the judge is instructed to inspect the relevant files.

Do not encode a long semantic rubric in Python just because it caught a real bug once. Prefer making the rubric explicit and evidence-based so the LLM judge can apply it flexibly across tasks.

For persisted orchestrator workflows, `.workflow_state.json` is the canonical
completion record. Mirror status into `plan.json` only after the canonical state
has been written successfully; a dashboard or plan update must never get ahead
of durable workflow state.

Terminal blocked-step actions are control-flow decisions. `defer_to_next_run`
and `abort_plan` stop the current run after recording diagnostics, while
`skip_step` remains the explicit continue-without-this-step action. An unchanged
deterministic hard block also has a finite retry budget and must terminate with
the stage still incomplete when that budget is exhausted.

Time-aware workflow adaptation remains model-owned. Framework checkpoints may
surface live time, unfinished work, changing validation failures, and evidence
eligibility, but must not impose universal phase percentages, fixed repair
durations, or mandatory paper production. Invalid or stale evidence is
quarantined deterministically and cannot support analysis, claims, or
publication until rematerialized as eligible.

### Policy providers

Policy providers in `src/copanion/core` should be generic adapters, not hidden homes for skill logic. A provider may aggregate typed signals or adapt an explicitly supplied hook, but it should not scan for skill-specific artifacts by default.

If a skill needs non-overridable behavior, first ask whether it is truly a framework invariant. Core non-overridable mandatory signals should be rare and generic, such as forced activation and unvisited required stages. Skill-specific false positives must remain overridable by the judge or be handled inside the skill.

**Where implemented**:
- `src/copanion/core/agent_loop.py` - loop strategies and control-flow dispatch
- `src/copanion/core/runtime/` - runtime service adapters used by loop strategies
- `src/copanion/core/agent.py` - Agent facade, wiring, and compatibility helpers
- `src/copanion/core/completion/providers.py` - generic policy provider adapters
- `skills/*/completion_criteria.md` - skill-owned semantic completion criteria
- `skills/*/scripts/validate_completion.py` - skill-owned deterministic validation

## Workspace & File Conventions

### Deliverables Directory

Finished files go in the active workflow's export directory, defaulting to
`<workspace>/deliverables/`. At final export, also copy the requested artifacts to
any destination the user specified and verify the copies. Drafts and intermediate
files stay in their working directories.

**Why**: The download link auto-generation in `WriteFileTool` keys on paths containing `deliverables/` or `paper/`. Without this convention, download links won't be generated.

**Where implemented**:
- System prompt: "Workspace & Deliverables Convention" section in `agent_prompt_mixin.py`
- `WriteFileTool.description` in `tools/file/tools.py`
- `_extract_downloadable_deliverables()` regex in `agent.py`

### FILE_BASE_PATH Injection

The system prompt injects `FILE_BASE_PATH = /absolute/path` as a literal string. The LLM must use this path directly — never shell variable syntax like `$FILE_BASE_PATH`.

**Where**: `_build_system_prompt()` in `agent.py`

### Self-Healing Directory Creation

If a path component that should be a directory is actually a regular file (e.g., the LLM first wrote `"workspace"` as a flat file, then tries `"workspace/goal.md"`), `WriteFileTool` renames the blocking file to `.bak` and creates the directory.

**Where**: `WriteFileTool.execute()` in `tools/file/tools.py`

### Experience and Memory Storage

Task workspaces are for task artifacts. Long-term experience/procedural memory is not a task deliverable and should not be written under a session workspace or `workspace/lessons_learned.md` as the source of truth.

Use the experience system for reusable lessons:

- Markdown experience files live under `settings.experience_dir`, defaulting to `<FILE_BASE_PATH>/experience`.
- The searchable metadata index shares `settings.memory_persist_directory`, defaulting to `<FILE_BASE_PATH>/memory`.
- Experience extraction reads agent logs from `<FILE_BASE_PATH>/agent-logs` and stores reusable procedural lessons through `ExperienceStore`.

It is fine for a task to write an internal note or report about what happened inside its own workspace, but that note is an artifact of the task. It must not replace the global experience store, and core code should not require skills to write session-local "lessons" files for memory to work.

**Where implemented**:
- `Settings.finalize_paths()` in `utils/config.py`
- `ExperienceStore` in `memory/experience/store.py`
- `ExperienceUpdateSubagent` in `memory/experience/updater.py`
- Experience startup wiring in `core/bootstrap.py`

### CLI Session and Batch-Run Isolation

Interactive CLI sessions and one-shot CLI jobs have different state expectations:

- Interactive sessions may reuse the current session so the user can continue a conversation.
- `--output PATH` only selects where the result JSON is written. It does NOT imply or fabricate a session, and it never changes the interactive current-session pointer on its own.
- One-shot batch/evaluation jobs that need isolation from the interactive session (and from each other) must request it explicitly with `--new-session` (fresh isolated session) or `--session-id` (a specific session). There is no implicit "one-shot isolation" — a run with no session flag uses the current/default session, exactly like a run without `--output`.
- Reusing a session across concurrent tasks is only valid when the caller explicitly passes a deliberate session option such as `--session-id`, `--new-session`, or an equivalent "set current session" flag.

When changing CLI/session code, verify:

- Each parallel task gets an isolated workspace and active workspace state.
- `active_workspace_root` cannot be overwritten by a sibling task.
- Session selection behavior is explicit in help text or tests.
- Batch-mode fixes do not break interactive resume behavior.

**Where implemented**:
- CLI argument handling in `main.py`
- Session workspace allocation in `core/agent.py`
- Workspace persistence in `skills/executor.py` and `skills/workspace_registry.py`

## Download & Artifact Pipeline

### How download links flow

1. **Write-time**: `WriteFileTool.execute()` writes a file. If the path matches `deliverables/` or `paper/` + deliverable extensions (`.pdf`, `.tex`, `.md`, `.docx`, `.bib`), it appends a download link to the tool output: `Download link: [📥 filename](/download?path=<url-encoded>)`
2. **Agent response**: The agent references generated files using the delivery policy injected in `[[AGENT_HINT: UserContext]]`.
3. **WebUI render**: `formatContent()` in `app.js` converts `[text](url)` → `<a href="url" target="_blank">text</a>`.
4. **Server**: The `/download` endpoint in `server.py` serves the file with path traversal protection.
5. **CLI render**: interactive CLI does not own the HTTP `/download` route. Its renderers rewrite `/download` markdown links into visible local filesystem paths instead of showing clickable-looking browser links.
6. **Attachment channels**: channels with `supports_file_attachments = True` extract deliverable refs from the final text, strip browser-only `/download` URLs from the text summary, and send files as `OutboundMessage(file_path=...)`.

### Key rules

- Download links are **agent-decided** — `_attach_renderable_artifacts_to_response()` does NOT auto-append them.
- Artifact facts are **runtime-attested** when the final response advertises
  trusted local files. This does not choose links or files for the agent; it
  appends bounded current hash/size/PDF-page facts and writes a best-effort
  manifest. Attestation must never replace a valid terminal answer with an
  exception, trust paths outside allowed roots, or perform unbounded event-loop
  work.
- Images use `![description](url)` for **inline display**.
- WebUI/API downloads use `[📥 filename](url)` for **clickable links**.
- CLI output must not display `/download?...` as a clickable terminal link. Convert it to the local path the user can open or copy. Interactive CLI supports `/open <path>` and `/reveal <path>` as optional helpers for local files/folders.
- Feishu deliverables should be sent as uploaded file attachments with a short text summary. Do not rely on Feishu users being able to open backend `/download?...` links.
- Links must be **raw markdown** — never wrapped in backticks or code blocks (backtick-wrapped URLs render as `<code>`, not `<a>`).

### Deliverable channel policies

The backend knows the active delivery channel and injects a per-turn `deliverable_policy` in `[[AGENT_HINT: UserContext]]`. Keep channel-specific behavior out of task tools and model prompts where possible; use primitive file refs and channel adapters.

Supported policies:

- **WebUI/API**: raw markdown `/download?path=...` links for downloadable files; markdown image embeds for renderable images/screenshots.
- **CLI**: local filesystem paths in final answers; `/open <path>` opens a local file/folder and `/reveal <path>` opens its containing folder when the host desktop supports it.
- **Feishu**: short text summary plus uploaded file attachments. `ChannelManager` extracts deliverable refs and sends each file as `OutboundMessage(file_path=...)`; `FeishuChannel` uploads the file and sends a `file` message.

Implementation rules:

- Use `copanion.utils.deliverables` for parsing and rewriting deliverable refs. Do not duplicate `/download` regex logic in channel adapters.
- Add generic channel capabilities such as `supports_file_attachments`; avoid hardcoding task names or deliverable filenames.
- The system prompt may describe the stable concept of deliverables, but per-channel delivery decisions belong in dynamic `UserContext` so prompt caching stays stable.
- When adding a new channel, document its policy here and add tests for text rendering plus file delivery behavior.

### Image extraction

`_extract_renderable_artifacts()` scans tool outputs for image URLs. It:
- Only accepts `/agent-files/` URLs or existing absolute file paths
- Skips tool outputs from `activate_skill`, `deactivate_skill`, `plan_task` (these contain example image refs from skill docs that would render as broken icons)

**Where**: `_extract_renderable_artifacts()` and `_attach_renderable_artifacts_to_response()` in `agent.py`

## Frontend Rendering

### Conversation persistence

Conversation history is shared across tabs in `localStorage`; the selected
session is kept per tab in `sessionStorage` so refresh preserves that tab's
selection. The existing `localStorage` session ID remains the default for new
tabs and older browser data. History writes merge the changed conversation into
the latest saved list, retaining the existing 50-conversation limit.

After the server confirms permanent deletion, a `copanion.deletedSession.<id>`
marker prevents stale saves or events from restoring that session. These small
markers remain in browser storage because another tab can stay suspended
indefinitely. Other tabs update their sidebar and leave a deleted active session
without issuing a server context-clear request.

### formatContent() processing order

The order of regex processing in `formatContent()` **matters** — changing it can break rendering:

1. **HTML escape** — prevent XSS
2. **Images** `![alt](url)` → `<img>` — must precede links (both use `[]()` syntax)
3. **Links** `[text](url)` → `<a>` — processed after images
4. **Code blocks** `` ``` `` → `<pre><code>` — before inline code
5. **Inline code** `` ` `` → `<code>` — after links (otherwise backtick-wrapped links become `<code>` instead of `<a>`)
6. **Bold**, **italic**, **line breaks**

**Where**: `formatContent()` and `formatStepContent()` in `frontend/app.js`

### fixImageUrl() path rewriting

LLMs emit disk paths; the browser needs web routes. `fixImageUrl()`:
- Strips `sandbox:` prefix
- Rewrites `/tmp/filename.png` → `/agent-files/filename.png`

**Where**: `fixImageUrl()` in `frontend/app.js`

## Interactive CLI Rendering

The interactive CLI uses a terminal renderer, not a scroll-style event log, while an agent task is running. The spinner, plan, and progress display form a small live status area at the bottom of the terminal.

### Live status is ephemeral

The Rich CLI renderer treats plan/status/spinner output as an ephemeral zone:

- `_redraw_ephemeral()` prints the current plan rows, progress rows, and one spinner row.
- `_erase_ephemeral()` must remove the entire previous zone before permanent output or the next redraw.
- Spinner redraws must erase the previous spinner line. Do not convert the previous spinner into a permanent success/failure line during ordinary status updates.
- Permanent output is reserved for final answers, summaries, errors, verbose tool panels, and explicit slash-command messages.
- Every ephemeral row must fit on one terminal row. Use terminal cell-width truncation for status text, plan steps, progress notes, and spinner previews; do not rely on `len()` when text can include icons, CJK characters, or other wide glyphs.
- Keep `_ephemeral_lines` accurate. It should count plan/progress rows that advanced the cursor with newlines, not the spinner row that is drawn with carriage return.
- The live status area must be height-bounded. If a plan is taller than the terminal can safely erase, collapse it around the active step rather than printing all rows.

Avoid adding compact permanent tool-status lines just to show activity. They look useful in short runs, but in long tasks they make the status panel grow forever and can leave stale fragments on screen.

**Where implemented**:
- `RichRenderer._erase_ephemeral()` and `RichRenderer._redraw_ephemeral()` in `src/copanion/cli/rendering/rich_renderer.py`
- `_Spinner.start()` and `_Spinner.stop()` in `src/copanion/cli/rendering/rich_renderer.py`

### Prompt-toolkit owns input

`prompt_toolkit` controls terminal redraw while a user input prompt is active. Raw ANSI spinner/status writes must not run at the same time as an active prompt-toolkit prompt.

Rules:

- Pause live status before opening any prompt-toolkit prompt during an in-flight task.
- Resume live status after the prompt exits, if the task is still running.
- Mid-turn CLI steering is enabled by default in interactive terminals. Input is queued through `Agent.steer` and incorporated into the next LLM request at the runtime steering checkpoint. The same decorated input composer remains available while idle and working; prompt-toolkit renders live status above its separator without competing terminal cursor writes. The active prompt and unfinished draft survive turn completion. Use `--no-live-steer` or `COPANION_CLI_LIVE_STEER=0` to disable it; JSONL and non-TTY modes do not open a concurrent prompt.
- Do not enable history autosuggest for the main chat prompt. Autosuggest can make the previous user instruction appear as if it was pasted into the next prompt after a task finishes.
- Slash-command completion should remain enabled while typing. Entering `/` at the start of an input line should immediately show available commands such as `/exit` and `/help`, and prefixes such as `/ex` should keep the menu open and filtered under that prefix; this is command discovery, not history autosuggest.
- History storage is fine; inline history suggestions are not part of the interactive CLI design.

**Where implemented**:
- `ChatREPL._read_prompt_input()` in `src/copanion/cli/chat.py`
- `ChatREPL._supports_live_steer_prompt()` and `_live_steer_prompt_loop()` in `src/copanion/cli/chat.py`
- `RendererProtocol.pause_live_status()` / `resume_live_status()` in `src/copanion/cli/rendering`
- `InputHandler` prompt-session configuration in `src/copanion/cli/input_handler.py`

### Prompt-safe asynchronous output

Scheduled-task delivery, standard-library logging, and other background callbacks may print while the user is sitting at an idle prompt. These messages must be routed through prompt-toolkit's stdout proxy so they appear above the prompt and the partially typed input is redrawn cleanly.

Rules:

- Read the idle prompt through `ChatREPL._read_prompt_input()`, not by calling `InputHandler.read_input()` directly.
- Use `patch_stdout(raw=True)` for prompt-safe output. `raw=True` is required because the Rich renderer writes ANSI color sequences; the default `raw=False` escapes those sequences and displays literal fragments such as `?[32m`.
- Let `patch_stdout()` patch both stdout and stderr. Do not separately redirect stderr unless there is a specific reason; prompt-toolkit already points both streams at the same proxy inside the context.
- Background callbacks such as scheduled-task CLI delivery should render through the normal renderer methods. They may write a leading/trailing newline for separation, but they must not bypass prompt-toolkit while a prompt is active.
- Add a focused prompt-safety test when changing this path. The regression should assert that the active stdout is a raw `StdoutProxy` and that stderr is also routed through it.

**Where implemented**:
- `ChatREPL._read_prompt_input()` and `_on_scheduled_result()` in `src/copanion/cli/chat.py`
- `RichRenderer.render_slash_result()` in `src/copanion/cli/rendering/rich_renderer.py`
- `TestPromptSafety` in `tests/test_cli.py`

### Backend logs are not terminal UI

Interactive CLI output must stay user-facing. Backend diagnostics such as
`ERROR | copanion.core.agent:_execute_tool:... - Tool execution failed: ...`
belong in logs, agent context, and debug artifacts, not in the visible spinner,
tool preview, progress note, final answer, or error line.

Rules:

- Do not render raw loguru records, Python module paths, internal method names,
  or framework wrapper text directly to the interactive terminal.
- At the renderer boundary, sanitize text that may contain backend wrappers and
  keep only the actionable message, such as the command failure itself.
- In normal interactive chat mode, disable the loguru console sink. Tool
  failures and framework recovery logs must go to the log file, not directly to
  stderr/stdout. Debug mode may opt back into console diagnostics.
- Preserve unsanitized diagnostics in logs and tool context when needed for
  recovery; this rule is about the human-facing CLI surface, not suppressing
  debuggability.
- Do not sanitize final assistant content just because it quotes a backend-log
  shaped string. Users may ask about logs; preserve assistant answers and only
  clean backend diagnostic surfaces.
- Add focused renderer tests whenever changing CLI error, tool preview,
  progress-note, or verbose tool-output rendering.

**Where implemented**:
- `_chat_console_log_config()` in `src/copanion/cli/chat.py`
- `/debug` handling in `src/copanion/cli/commands/display_cmds.py`
- `setup_logging(..., sink=False)` in `src/copanion/utils/logger.py`
- `sanitize_cli_text()` and `_tool_input_preview()` in `src/copanion/cli/rendering/rich_renderer.py`
- Plain renderer reuse in `src/copanion/cli/rendering/plain_renderer.py`
- Renderer regression tests in `tests/test_cli.py`

### Plan headers show the goal

The interactive CLI plan display should show the plan theme/goal in the header, followed by progress, for example `📋 Find current leadership  (3/3 done)`. Steps and statuses are not enough; a blank plan header makes completed plans hard to scan in the terminal transcript.

Rules:

- Pass the live `TaskPlan.goal` through CLI-enriched `plan_task` events together with the live render text and progress summary.
- Normalize whitespace in the displayed goal and cap it at 80 characters before terminal-width truncation.
- Keep terminal-width cell truncation as a second layer so the header still fits narrow terminals.
- If no goal is available, display `Plan` rather than an empty header.
- Parse the goal from `TaskPlan.render()` as a fallback when only rendered plan text is available.

**Where implemented**:
- `ChatREPL._run_turn()` event enrichment in `src/copanion/cli/chat.py`
- `_plan_goal_label()`, `_parse_plan_goal()`, and plan rendering paths in `src/copanion/cli/rendering/rich_renderer.py`
- Renderer regression tests in `tests/test_cli.py`

### Cancellation behavior

Ctrl+C during an active task should interrupt the current task and return to the prompt. Ctrl+C at the idle prompt exits the CLI.

During an active task:

- The signal handler sets the CLI cancel event.
- The agent abort flag is set so tool orchestration can stop cooperatively.
- The active REPL turn task is cancelled so the UI returns promptly even if the agent is waiting inside a long model or tool call.
- The renderer clears live status and prints a cancelled state.
- The agent stream should mark runtime state as not running before propagating cancellation.

Cancellation should not be represented as successful task completion. It is an operator action that returns control to the user.

**Where implemented**:
- `ChatREPL._run_turn()` in `src/copanion/cli/chat.py`
- `execute_turn()` in `src/copanion/cli/turn_executor.py`
- `ReActLoop.run_events()` cancellation cleanup in `src/copanion/core/agent_loop.py`

## Self-Reflection & Loop Safety

### Completion and validator caps

To prevent infinite loops when skill validation keeps rejecting:

| Parameter | Value | Purpose |
|-----------|-------|---------|
| `max_reflections` | 2 | Max LLM self-reflection rounds (skills can raise, never lower) |
| Repeated blocker threshold | 3 | Stop after the same stable blocker recurs with unchanged artifact content |
| Rejection history window | 8 | Bound retained completion-rejection state |

### Reflection hierarchy

Task completion and stage transitions use related but distinct checks:

1. **Deterministic validator** — if the skill has `scripts/validate_completion.py`,
   run it. It emits objective `HARD BLOCK:` / soft messages.
2. **Semantic completion-reflection (LLM judge)** — gated on the skill having a
   `completion_criteria.md` rubric:
   - **No `completion_criteria.md`** → skip the judge. A passing deterministic
     validator (or no validator at all) advances directly; a stage with neither
     validator nor criteria passes through with no reflection round.
   - **Has `completion_criteria.md`** → after deterministic stage gates pass,
     the judge scores the stage's deliverables against the rubric
     (`validation_already_passed=True`). Soft validator feedback may also be
     interpreted by the judge. Deterministic `HARD BLOCK:` stage transitions
     remain fail-closed and do not invoke semantic override.

Key rules for the judge:

- **HARD stage gates are authoritative.** A `HARD BLOCK:` prevents forward or
  terminal stage transition until the producer artifact is repaired. At the
  whole-task completion boundary, stale deterministic feedback may still be
  presented as high-priority evidence to the semantic judge; that does not
  bypass an active stage transition gate.
- **Scope** — a stage checkpoint is judged with `completion_scope="skill"`: only
  whether *this stage's* deliverables are good enough to advance, not whether
  the whole task is finished.
- **Caps** — `max_reflections` bounds LLM judge calls. At the cap, clean state
  may pass; open plans or blocking policy signals terminate unsuccessfully
  without another judge call. The repeated-no-progress breaker independently
  bounds deterministic repair loops.
- **Progress identity** — generic completion loop detection keys on stable
  policy codes plus trusted workspace artifact content. Timestamp-only rewrites
  do not count as progress. Policy providers should emit stable, domain-neutral
  codes; skill-specific rules remain inside skills.

**Disabling reflection**: set `DISABLE_COMPLETION_REFLECTION=true`
(`Settings.disable_completion_reflection`) to turn the feature off entirely. The
LLM's response is returned as soon as it stops calling tools, skill stages pass
through on the deterministic validator alone, and the deterministic
final-answer contract gate stands down too. Default is `false`.

**Where**: decision in `src/copanion/core/completion/reflection.py`
(`SelfReflection`); agent-state gathering in `completion/adapter.py`
(`CompletionReflectionAgent`); orchestration + the disable toggle in
`completion/controller.py` (`CompletionController`); per-stage gate in
`src/copanion/tools/skill_tools.py`; final-task checkpoint in
`src/copanion/core/agent_loop.py` (`ReActLoop`).

## Time Awareness and Enforcement

Time awareness is a generic typed ledger that provides advisory planning
feedback backed by an enforced task ceiling. It remains semantically distinct
from the configured operational timeout, but the root runtime projects both
onto one effective deadline.

- Activate only from a typed LLM planner decision or top-level
  `set_time_budget` call based on explicit current user intent.
- Do not parse raw task text with regexes, keyword lists, or unit matching.
- Keep the no-budget path fully dormant: no service, checkpoint, subprocess
  snapshot, or prompt frame.
- Persist one UTC root anchor for the logical task. Resume never silently
  rebaselines or extends it.
- Share the service with in-process subagents for observation, but hide the
  revision tool from them.
- Export only a read-only task-local `COPANION_TIME_AWARENESS_SNAPSHOT` to
  subprocesses; never pass a writable checkpoint path or mutate global
  `os.environ`.
- Render time as an uncached trailing frame rebuilt on every provider call.
- Use that frame as feedback for adapting plans and actions as progress,
  validation, and remaining time change.
- Inject one explicit, domain-neutral finishing hint before exhaustion; do not
  wait until zero remaining to ask the agent to assemble required deliverables.
- Keep finishing work inside the existing deadline. Do not create an implicit
  grace period or a separate repair budget.
- Treat remaining time as a ceiling, not a quota. Valid work finishes early.
- Let only the root context reconfigure the shared monotonic deadline; children
  observe the same object.
- At zero remaining, guards stop continuation and terminal guidance converges
  truthfully; it must not mandate another repair/tool cycle.
- Keep cost guards, max steps, abort, and circuit breakers as separate
  termination controls.

See [time-awareness.md](time-awareness.md).

## Semantic Intent Routing

Free-form control intent follows one framework-wide path:

1. the first-step LLM planner interprets the current user message in context;
2. it emits only the typed fields whose intent is actually present;
3. Python validates those fields without re-parsing the user's prose; and
4. only the matching request-specific behavior is activated.

Cost has one deliberate safety exception: a baseline meter exists before the
planner call so that call is measured and guarded by the configured default.
Time awareness remains absent without valid current-task time intent. Deferred
execution does not activate time awareness; it produces a schedule-creation
plan, and the main agent invokes scheduler tooling. Scheduler infrastructure may
remain running to execute or manage existing jobs even when the current request
contains no scheduling intent.

If a durable work plan is loaded, semantic control-intent routing still runs for
the current message, but the loaded plan is preserved. Later in-task revisions
use typed tools such as `set_cost_budget` and `set_time_budget`.

Do not add regexes, keyword tables, currency rules, or unit parsers for
free-form intent. Add a typed planner field, deterministic validator, and
module-specific activation path instead. See
[intent-routing.md](intent-routing.md) for the canonical flow and invariants.

## Cost Budget Cascade

Every task runs under a USD cost ceiling. This is a first-class framework concern (Budget & Policy, Layer B), distinct from the step/reflection limits in `core/budget_policy.py`.

### Resolution cascade (highest precedence wins)

| Precedence | Source | Scope | Where stored |
|---|---|---|---|
| 1 | Per-task budget from a typed LLM planner decision or `set_cost_budget(scope="this_task")` | This task only | Live meter plus task-local metadata; never a global preference |
| 2 | User preference `max_task_cost_usd` (set by a typed planner decision or `set_cost_budget(scope="all_future_tasks")`) | All future tasks | `UserPreferencesManager` |
| 3 | Config default `MAX_TASK_COST_USD` (default `200`) | Fallback | `.env` / `Settings` |

A ceiling of `0` (or negative) means **unlimited** — enforcement is dormant.

At task start the cascade resolves the persistent layers (preference > config
default) into a fresh `BudgetMeter`. Reused task workspaces restore their
persisted ceiling and accounted spend after workspace binding. The first-step
LLM planner then interprets the current request and may re-cap the meter with a
typed per-task decision; later revisions are applied by `set_cost_budget`.

### Intent detection and typed activation

Free-form cost intent is never parsed with regexes, keyword tables, or numeric
clause rules. The LLM interprets the whole request semantically and asks what
the money governs. Only money governing Copanion's model/API/tool operation is
an execution-cost budget; money governing the task's subject matter, resources,
purchases, prices, or deliverables remains task data. The LLM converts currency
when needed and emits a typed planner decision. Python validates the structured
operation, amount, and scope before changing the meter. For later changes, the LLM calls
`set_cost_budget(amount_usd=…, scope=…)`:

- **`scope="this_task"`** → updates the live `BudgetMeter` and task-local
  metadata for the current task only (shared on `ExecutionContext`, so
  subagents and resumed runs retain the same cap). It does not modify the
  global user preference.
- **`scope="all_future_tasks"`** → persists `max_task_cost_usd` via the
  `TaskBudget` controller **and** updates the current meter, so it applies now
  and to every future task. If durable preference storage fails, the live cap
  remains effective but task metadata falls back truthfully to `this_task`.
- **`amount_usd=0`** → removes the cap (unlimited).

Ambiguous intent remains unset until the LLM can resolve it from conversation
context or a user clarification.

### Enforcement

- **Accumulator**: `BudgetMeter` (on `ExecutionContext.budget`) tracks `spent_usd`. The main loop adds each LLM call's cost in `Agent._call_llm` using `cost_of_usage()` — the same `estimate_cost` math that drives `TokenTracker`. The meter is **shared with subagents** via `ExecutionContext.child()`, so orchestrator→worker fan-out accrues against one ceiling.
- **Guard**: checked once per loop iteration before new work. On breach it emits a `budget` event, then either finishes-and-summarizes gracefully (`BUDGET_BREACH_BEHAVIOR=graceful`, default) or aborts (`hard`). An absolute hard stop at `ceiling × BUDGET_HARD_STOP_MULTIPLIER` guards against a single oversized call.
- **Awareness**: the active ceiling / spent / remaining is surfaced per-turn in the dynamic context hint (not the cacheable prefix) so the agent can self-pace.

> Scope note: centralized response accounting covers main-loop, continuation,
> planning, reflection, and final-summary model calls. Research workflows also
> reconcile generated experiment and evaluation calls in the combined ledger.

**Where**: `core/budget.py` (`BudgetMeter`, `TaskBudget`, `cost_of_usage`), `tools/budget_tool.py` (`SetCostBudgetTool`), `core/execution_context.py` (`budget` field), `Agent.__init__` / `_call_llm` / `_build_dynamic_context_hint` in `core/agent.py`, `AgentRuntimeGuards.before_step()` in `core/runtime/guards.py`, `ReActLoop.run_events()` in `core/agent_loop.py`, `MAX_TASK_COST_USD` + `BUDGET_*` in `utils/config.py`, `max_task_cost_usd` in `utils/user_preferences.py` `WELL_KNOWN_KEYS`. Tested in `tests/test_budget.py`.

## Workspace Convention

Core/session code owns the real task workspace path. Skill instructions
should treat that active task workspace as the current root and use
workspace-relative artifact paths.

### Convention

In skill docs, write artifact paths without an extra workspace directory
component:

```
topic.md
literature/candidates.md
experiment/results.md
paper/revised.md
deliverables/paper.pdf
```

Do not write examples such as `workspace/topic.md` in skill instructions.
That can cause the agent to create a literal nested directory named
`workspace` under the active task workspace.

### Why

1. **Clear boundary**: Core allocates and injects the active workspace; skills
   describe artifacts relative to it.
2. **Isolation**: Each task still gets an isolated session workspace, but the
   skill does not need to know the session id, slug, or storage layout.
3. **Resumability**: Resume/workspace awareness belongs in framework code and
   metadata, not in stage prose that asks the model to create project roots.
4. **Deliverables sub-convention**: Final user-facing outputs go in
   `deliverables/` relative to the active task workspace.

### How to declare workspace awareness

If a skill needs workspace discovery outside the active task workspace, add
`workspace_pattern` to its YAML frontmatter. The pattern is interpreted by
framework code relative to `FILE_BASE_PATH`; it is not a path-writing
instruction for the model.

```yaml
---
name: my-skill
description: ...
workspace_pattern: "my-area/*/workspace"
---
```

### Rules

- In skill instructions, use paths relative to the active task workspace.
- All scripts, data, checkpoints, and intermediate files go inside that
  active task workspace.
- Follow the [deliverables directory convention](#deliverables-directory) for final exports.
- Create subdirectories with `mkdir -p` via `execute_command`, not
  `write_file`.
- Do not ask a skill to create or reuse top-level project roots under
  `FILE_BASE_PATH`; workspace allocation and resume routing are framework
  responsibilities.

**Where implemented**:
- Session/workspace allocation and routing in `core/session.py`,
  `core/workspace_context.py`, and `main.py`
- Workspace awareness injection in `agent.py`
- `workspace_pattern` field in `SkillMetadata` (`skills/loader.py`)

## Resume & Workspace Matching

### LLM-driven resume (no keyword matching)

Resume detection is fully LLM-driven. The agent has a `list_workspaces` tool that returns existing workspace metadata (path, topic, last-modified timestamp, file listing) on demand. The LLM naturally calls this tool when it detects a resume/continuation intent — "continue", "my last task was interrupted", "consume results", etc.

### list_workspaces tool

The `list_workspaces` tool scans for workspaces using:
1. Skill-declared `workspace_pattern` from YAML metadata
2. Default patterns: `research/*/workspace`, `ml-experiments/*/workspace`

It returns results sorted by most recently modified, with optional keyword filtering and result capping. This keeps prompts lean — workspace context is loaded only when needed, not injected into every LLM call.

**Where**: `ListWorkspacesTool` in `tools/workspace_tool.py`, registered in `agent.py` `_register_workspace_tool()`

## Write-File Safety Guards

`WriteFileTool.execute()` includes three regression guards for long-running tasks:

| Guard | Trigger | Why |
|-------|---------|-----|
| **draft.md shrink guard** | New content < 80% word count of existing | LLMs sometimes truncate on retry |
| **draft.md duplicate guard** | >25% of paragraphs are duplicated | LLMs sometimes double-paste on retry |
| **candidates.md count guard** | `###` heading count decreases | Prevents data loss in incremental search results |

All guards return an error message instead of writing, so the agent can self-correct.

**Where**: `WriteFileTool.execute()` in `tools/file/tools.py`

## System Prompt Design

- **Show format by example**: Provide explicit markdown examples for the LLM to mimic (e.g., `![desc](url)` for images).
- **Negative instructions matter**: LLMs copy formatting cues — if an example uses backticks, they'll use backticks. Explicitly say "Do NOT wrap in backticks" when needed.
- **Workspace path as literal**: Inject the absolute path directly, not as a variable reference.
- **Section organization**: The system prompt is built from sections. New conventions go in dedicated subsections (e.g., "Workspace & Deliverables Convention").
- **Skill context injection**: Active skill instructions are injected into the system prompt on every step. Workspace awareness is injected into the planner prompt only (one-time cost per task) to avoid bloating the per-step context.

## Framework Context Fragments

Every synthetic message the framework injects into the conversation (context
frames, plan status, loop alerts, system directives, scheduled deliveries,
steering echoes, …) is a **registered fragment**, not an anonymous string.

Why: "is this framework context or a real human turn?" used to be answered by
prefix-matching `[[AGENT_HINT:` in several places with subtly different rules,
and most families had no token ceiling, so any new hint silently enlarged every
later request.

Rules:

- **Register before you inject.** A new synthetic message adds a `FragmentSpec`
  to `core/fragments/catalog.py` declaring its kind, placement, lifetime, token
  budget, and whether compaction must preserve it.
- **Ask the registry, never the text.** Use `is_framework_context`,
  `is_real_user_turn`, `is_framework_only`, or `preserve_in_compaction`. Do not
  add another `startswith("[[AGENT_HINT:")` test.
- **Recognition prefers metadata.** Producers attach `spec.metadata(...)` to the
  message; rendered text is unchanged, so prompt wording and prompt-cache
  prefixes are untouched. Marker prefixes remain only as a fallback for
  histories written before the registry existed.
- **Close the tag only when the fragment shares a message.** A fragment that
  occupies its own message is already delimited by the message boundary. A
  fragment prepended to other content (`user_context` before the user's text,
  `stale_file_notice` before file content) MUST end with `HINT_SUFFIX`, because
  that closing tag is the only thing separating scaffolding from real content
  for `is_framework_only`.
- **Framework-generated is not the same as non-human.** Replayed dialogue
  (`hydration_replay`) is produced by the framework but carries real user
  intent, so it sets `is_framework_context=False` and still reaches planners and
  reflection.
- **Declare a budget for anything rebuilt per turn.** `apply_budget()` clamps a
  body to its family's ceiling and logs when it does. The volatile trailing hint
  is bounded this way; cached frames declare a ceiling scaled to the context
  window.
- **Layering.** `core/fragments/` is a leaf: it must not import the agent loop,
  compaction, or a provider. `llm/` (Layer C) must not import it — the provider
  client keeps its own prefix constant rather than reaching up into `core/`.

**Where implemented**:
- `src/copanion/core/fragments/` (`types.py`, `catalog.py`, `recognize.py`, `budget.py`)
- Consumers: `core/context.py`, `core/compaction/boundary.py`,
  `core/compaction/runner.py`, `core/completion/adapter.py`,
  `core/agent_planning_mixin.py`
- Producers: `core/agent_prompt_mixin.py`
- Coverage in `tests/test_context_fragments.py`

## Planner JSON Parsing

The first-step planner has an intentional fallback: if it cannot produce a structured JSON plan, the agent treats the task as direct and continues. Expected fallback paths must not surface JSON parse warnings to the user.

Rules:

- Before calling the JSON repair parser for the first-step planner, detect obvious non-JSON direct responses and classify them as `DIRECT`.
- For planner calls where parse failure is an expected fallback, call `robust_json_parse(..., warn_on_failure=False)` so diagnostics stay at debug level.
- Keep warning-level JSON repair logs for call sites where malformed JSON is unexpected and actionable.
- Do not make the planner fix depend on the exact text of one failed response. The invariant is "plain natural-language planner response means direct fallback," not "jokes are special."
- Add regression tests that assert no warning is emitted for plain direct planner responses.

**Where implemented**:
- `Agent._maybe_plan_first()` in `src/copanion/core/agent.py`
- `robust_json_parse()` in `src/copanion/utils/json_repair.py`
- `tests/test_trivial_task_fast_path.py` and `tests/test_json_repair.py`

## API & Security

### /download endpoint

- Uses `Path.resolve()` + `.relative_to(allowed_root)` to prevent path traversal
- Only serves files under `FILE_BASE_PATH`
- Returns 403 on traversal attempts, 404 on missing files
- CLI renderers resolve these URLs locally with `local_path_for_download_url()`
  and render filesystem paths instead of HTTP links.
- Attachment-capable channels resolve deliverable refs with `copanion.utils.deliverables`
  and send files through `OutboundMessage.file_path`.

### /agent-files static mount

- Serves the agent's temporary directory for inline images
- No-cache headers on `/chat-static` to ensure frontend updates are always picked up

**Where**: `server.py`

## CSS Theming

- **Dual theme**: Dark (default) and light, using CSS custom properties in `:root` and `[data-theme="light"]`
- **Theme persistence**: Stored in `localStorage`, toggled via `data-theme` HTML attribute
- **Link colors**: Dark mode `#58a6ff` (GitHub-style), light mode `#0969da` — always verify new UI elements are readable in both themes
- **Background**: Dark `#212121`, light `#ffffff`

**Where**: `frontend/styles.css`

---

## Adding New Conventions

When a design decision is made that future development should follow:

1. Add it to the relevant section above
2. If it's a new category, add a new section and update the ToC
3. Reference the specific files/functions where it's implemented
4. Include the "why" — rationale prevents well-intentioned but breaking changes
