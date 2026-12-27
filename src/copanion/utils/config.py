"""Configuration management."""

import functools
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional

from loguru import logger
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings


@functools.lru_cache(maxsize=1)
def _resolve_env_file() -> Optional[str]:
    """Find the first existing ``.env`` using a cwd-independent search path.

    pydantic-settings's default ``env_file=".env"`` is resolved against
    the current working directory at ``Settings()`` instantiation. That
    silently fails when ``copanion run "..."`` is invoked from anywhere
    other than the repo (or another dir that happens to hold a ``.env``):
    no settings load, ``api_type`` falls back to ``"APIKey"``, and the
    user gets the misleading error
    ``"OPENAI_API_KEY is required for APIKey authentication"`` even though
    their ``.env`` says ``API_TYPE=EntraID``. Resolving the file
    explicitly here makes the CLI work from any cwd.

    Search order (first match wins):
      1. ``COPANION_ENV_FILE`` env var — explicit override.
      2. ``./.env`` in the current working directory — preserves the
         pre-existing project-local convention. A user running from a
         repo checkout still picks up that repo's ``.env``.
      3. ``~/.config/copanion/.env`` (XDG-style user config).
      4. ``~/.copanion/.env`` (alternate user config dir).
      5. The nearest ``.env`` walking up from the installed package's
         source directory — covers ``pip install -e .`` so a dev
         install invoked from arbitrary cwd still picks up the repo
         ``.env``.

    Returns absolute path of the chosen file, or ``None`` if no
    candidate exists.
    """
    ensure_home_directory()
    explicit = os.environ.get("COPANION_ENV_FILE", "").strip()
    if explicit and os.path.isfile(explicit):
        return os.path.abspath(explicit)

    candidates: list[str] = [
        os.path.abspath(".env"),
        os.path.expanduser("~/.config/copanion/.env"),
        os.path.expanduser("~/.copanion/.env"),
    ]

    here = Path(__file__).resolve().parent
    for ancestor in [here, *here.parents]:
        candidate = ancestor / ".env"
        if candidate.is_file():
            candidates.append(str(candidate))
            break

    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


# Module-global flag so the "no settings loaded" warning fires at most
# once per process even though ``get_settings()`` is called many times.
_warned_no_env_file = False


def ensure_home_directory() -> str:
    """Return a usable home path and repair sparse service environments.

    Some service/container launchers omit ``HOME`` and user-database lookup may
    also be unavailable. Python then raises ``RuntimeError: Could not determine
    home directory`` from otherwise harmless ``~`` expansion. Establish one
    process-wide fallback before settings, child agents, and third-party clients
    resolve user paths.
    """
    for name in ("HOME", "USERPROFILE"):
        if name in os.environ and not os.environ[name].strip():
            os.environ.pop(name)
    if sys.platform == "win32":
        configured = os.environ.get("USERPROFILE") or os.environ.get("HOME")
        if configured:
            os.environ.setdefault("USERPROFILE", configured)
            os.environ.setdefault("HOME", configured)
            return configured
    else:
        configured = os.environ.get("HOME")
        if configured:
            return configured
    try:
        resolved = str(Path.home())
    except RuntimeError:
        resolved = tempfile.mkdtemp(prefix="copanion-home-")
    if sys.platform == "win32":
        os.environ.setdefault("USERPROFILE", resolved)
    os.environ["HOME"] = resolved
    return resolved


def _default_file_base_path() -> str:
    """Default data dir. Uses %USERPROFILE%\\.copanion\\data on Windows,
    /tmp on Unix for backwards compatibility with existing deployments.
    Overridden by FILE_BASE_PATH in .env or --file-base-path.
    """
    if sys.platform == "win32":
        return str(Path.home() / ".copanion" / "data")
    return "/tmp"


# Field-name substrings that mark a setting as credential-bearing. Matching by
# substring covers provider-specific names (``serper_api_key``,
# ``teams_app_secret``) and any credential field added later, without having to
# enumerate every one.
_SECRET_NAME_MARKERS = (
    "_key",
    "_token",
    "secret",
    "password",
    "credential",
)

_REDACTED = "***redacted***"


def _is_secret_field(name: str) -> bool:
    """True when a settings field name looks credential-bearing."""
    lowered = name.lower()
    return any(marker in lowered for marker in _SECRET_NAME_MARKERS)


class Settings(BaseSettings):
    """
    Application settings.
    Don't forget to update the .env and .env.example files when adding new settings.

    **Unified Data Directory**

    All agent data files (memory, scheduler, logs, preferences, etc.) are stored
    under ``FILE_BASE_PATH``. The directory tree is::

        FILE_BASE_PATH/
        ├── memory/               # ChromaDB vector store
        ├── scheduler/            # Scheduler SQLite + state
        ├── logs/                 # Log files
        ├── tmp/                  # Intermediate files (screenshots, etc.)
        ├── user-files/           # Uploaded user files
        ├── skills/               # Learned skills
        └── user_preferences.json # User preferences

    Individual path settings (``MEMORY_PERSIST_DIRECTORY``,
    ``SCHEDULER_STORE_PATH``, ``USER_PREFERENCES_PATH``, ``LOG_FILE``) can
    still be set explicitly to override the defaults. When left empty (or at
    their default value) they auto-derive from ``FILE_BASE_PATH``.

    **Multi-Agent Deployment**

    To run N isolated agents on one server, launch N processes with different
    ``FILE_BASE_PATH`` and ``API_PORT`` values::

        FILE_BASE_PATH=/data/agents/alice API_PORT=8001 python -m copanion.main --api
        FILE_BASE_PATH=/data/agents/bob   API_PORT=8002 python -m copanion.main --api
    """

    # LLM Configuration
    # Selects the LLM API *wire protocol* / client adapter — i.e. which request
    # & response schema the client speaks, NOT which company makes the model.
    #   "openai"  → OpenAI Chat Completions schema (``OpenAIClient``). Covers
    #               OpenAI, OpenRouter, Azure, Together, vLLM/Ollama, and any
    #               OpenAI-compatible endpoint — so Claude/Gemini/GLM via
    #               OpenRouter all use this. This is the only protocol
    #               implemented today.
    #   "anthropic" / "gemini" → reserved for future native-API clients
    #               (Anthropic Messages / Gemini generateContent). Selecting
    #               them raises a clear "not implemented" error at startup.
    # Legacy env var ``LLM_PROVIDER`` is still honoured as an alias.
    llm_protocol: str = Field(
        default="openai",
        validation_alias=AliasChoices("llm_protocol", "llm_provider"),
    )
    openai_api_key: Optional[str] = None
    openai_model: str = "gpt-4-turbo"
    openai_base_url: str = "https://api.openai.com/v1"
    # 0 (or unset) → auto-resolve from the bundled model_rates.json
    # via ``copanion.core.bootstrap._resolve_token_limits``. Any
    # positive value is treated as an explicit override.
    llm_max_context_tokens: int = 0
    llm_max_output_tokens: int = 0
    llm_timeout: int = 600   # HTTP operation timeout; streaming reads bound inter-chunk idle time
    llm_max_retries: int = 3 # Max retries for transient LLM API errors (timeout, rate limit, server error)

    # API Authentication Configuration
    api_type: str = "APIKey" # "EntraID" or "APIKey"
    azure_api_version: str = "2024-12-01-preview"
    # Use the Responses API for the main tool loop where required.
    openai_use_responses_api: bool = False

    # Agent Configuration
    agent_max_steps: int = 1000
    agent_timeout: int = 0  # Unlimited by default; typed user budgets and other guards still apply.
    # Independent stall guard for a model/tool call that emits no progress.
    agent_no_progress_timeout: int = 2100
    # Upper bound for the adaptive validation/finalization reserve. The actual
    # reserve scales with the configured task timeout; 0 disables it.
    agent_timeout_finalization_reserve_seconds: float = 120.0
    agent_temperature: Optional[float] = 1.0 # None = don't send temperature (for models like GPT-5+ that don't support it)
    agent_debug: bool = False
    # Declarative agent profile. Profiles select loop strategy, prompt policy,
    # tool packs, memory policy, and guard/completion policies. Users can also
    # switch at runtime with `/switch_role <profile>`.
    agent_profile: str = "super_assistant"
    # Loop strategy that drives the reason→act→observe cycle. "react" (default)
    # is the shipping strategy; the registry in copanion.core.agent_loop is the
    # extension point for future loop variants.
    agent_loop_strategy: str = "react"
    # When True, the agent auto-appends a "Here are the generated deliverables: <images>"
    # block to the final response if it produced renderable artifacts the user did not
    # explicitly reference. Useful for chat UIs; harmful for benchmarks/programmatic
    # callers that expect a clean answer string. Set False to suppress.
    agent_auto_append_artifacts: bool = True

    # Agent tool-execution parallelism
    agent_max_tool_concurrency: int = 10          # Max parallel calls within a concurrency-safe batch
    agent_disable_parallel_tools: bool = False    # Escape hatch: force batches of 1 (regression-safe)

    # ── Cost budget (Budget & Policy) ──────────────────────────────────
    # Per-task USD cost ceiling. Resolution cascade (highest precedence wins):
    #   1. a budget stated in the task prompt ("spend at most $50 on this")
    #   2. the persisted user preference ``max_task_cost_usd``
    #   3. this default.
    # Set to 0 to disable cost-budget enforcement entirely (unlimited).
    max_task_cost_usd: float = 200.0
    # Behavior when the ceiling is reached:
    #   "graceful" — stop taking new actions, produce a final summary
    #   "hard"     — abort immediately with the best response so far
    budget_breach_behavior: str = "graceful"
    # Absolute hard-stop is ``ceiling × this`` — protects against a single
    # oversized call (or runaway subagent fan-out) blowing far past the cap.
    budget_hard_stop_multiplier: float = 1.1

    # ── Completion reflection ──────────────────────────────────────────
    # When False (default), the completion-reflection feature runs: after the
    # LLM signals it is done (no tool calls) or tries to advance a multi-stage
    # workflow skill, a semantic judge double-checks completeness before the
    # result is returned / the stage advances.
    # When True, completion reflection is fully disabled: the LLM's own
    # judgement is trusted — its response is returned to the user as soon as it
    # stops calling tools, and skill stages pass through without a reflection
    # gate. Useful for benchmarks, latency-sensitive runs, or when the model is
    # trusted to self-terminate.
    disable_completion_reflection: bool = False

    # Tool result disk persistence.
    # Large outputs are stored on disk and represented in the model-visible
    # conversation by a compact handle plus preview. This preserves exact
    # retrieval via read_file(path=..., offset=..., limit=...) while keeping
    # long-session prompt prefixes stable for provider prompt caches.
    agent_tool_result_preview_chars: int = 4000           # Stored preview budget for persisted outputs
    agent_tool_result_conversation_max_chars: int = 12_000 # Persist above this LLM-visible size
    agent_tool_result_conversation_preview_chars: int = 2500 # Preview injected into conversation history
    agent_tool_result_session_budget_bytes: int = 500_000_000 # Hard cap; evict oldest on overflow

    # Prompt caching / fingerprint tracking
    agent_cache_policy_enabled: bool = True               # Emit fingerprint per-turn; future Anthropic hook-point

    # Reasoning / thinking-mode. Accepts:
    # disabled | low | medium | high | xhigh (extra high) | adaptive
    agent_reasoning_effort: str = "disabled"
    agent_thinking_max_tokens: Optional[int] = None       # Anthropic budget_tokens
    # Whether the active model/deployment accepts the reasoning-effort parameter.
    # Model NAMES are unreliable here (Azure deployment aliases are arbitrary), so
    # this is a capability OVERRIDE, not a guess. Accepts:
    #   auto  -> emit the parameter optimistically; on a parameter-specific 400 the
    #            client disables it for this model id for the rest of the process.
    #   true  -> always emit (force-on; skip the runtime probe).
    #   false -> never emit (force-off; known non-reasoning deployment).
    agent_reasoning_effort_supported: str = "auto"

    # Deep-think tool — Selective Deep Thinking as an Action (Sel.-Action).
    # When the model calls ``deep_think``, the agent runs a SEPARATE, longer
    # private deliberation pass over the current trajectory and returns a compact
    # memo that is appended to context (the long reasoning is discarded). This is
    # DISTINCT from ``agent_reasoning_effort`` above (provider-side thinking that
    # happens before every response). See docs/design/think-tool-spec.md.
    agent_enable_deep_think: bool = True       # Register the `deep_think` tool
    # Depth of the inner deep_think deliberation, expressed as a soft TOKEN
    # BUDGET for the model's VERBAL reasoning. deep_think is a prompt-steered
    # verbal pass (NOT the provider's reasoning_effort): the budget is realized
    # via s1-style "Wait" budget-forcing — the model is repeatedly nudged to keep
    # deliberating until ~this many tokens of reasoning accrue (or a round cap is
    # hit). 0 = derive from the deprecated ``deep_think_reasoning_effort`` enum
    # below. Higher = deeper (and costlier: more inner LLM calls).
    deep_think_token_budget: int = 0
    # DEPRECATED alias kept for back-compat. When ``deep_think_token_budget`` is
    # 0, low|medium|high map to 512|1500|4000 token budgets. (Previously this
    # mapped to the provider reasoning_effort for the deep_think call; that
    # coupling was removed — deep_think is now a model-agnostic verbal pass.)
    deep_think_reasoning_effort: str = "medium"
    deep_think_inject_prompt: bool = True      # Add system-prompt usage guidance + example
    # Rate limit: at most one `deep_think` call per this many consecutive agent
    # steps. 0 disables the limit. Default 5. The budget starts FULL at each task
    # boundary, so the first action of a task may be `deep_think` regardless of
    # this value; the limit only spaces out subsequent deliberations (after a
    # deep_think at step S, the next is allowed at step S+K).
    deep_think_step_window: int = 5
    # Force-trigger: when ``agent_enable_deep_think`` is on, if the agent has not
    # called ``deep_think`` for this many consecutive steps, the agent loop forces
    # one deliberation pass and resets the counter — so a long run that never
    # pauses to reconsider still gets a periodic step-back. 0 disables forcing.
    deep_think_force_trigger_window: int = 30
    # Whether to surface `deep_think` memos in chat channels (Teams/Feishu).
    # Default False: deliberation memos are internal and stay hidden from users.
    deep_think_show_in_channels: bool = False

    # Native multimodal: whether runtime visual observations (browser
    # screenshots) are auto-attached to the next model request as native image
    # input. Accepts: off | on_demand | always.
    #   off       — never auto-attach; tools still return text/path artifacts.
    #   on_demand — attach a screenshot the agent just captured (the capture is
    #               itself the explicit request for visual inspection). Default.
    #   always    — attach every captured screenshot (highest token cost).
    agent_screenshot_attach_policy: str = "on_demand"

    # How user-attached images are delivered to the backbone model.
    #   auto   — send images as NATIVE multimodal content parts; if the model
    #            rejects them (VisionNotSupportedError) fall back to converting
    #            them to text via the image2text VLM, and remember for the rest
    #            of the session so later image turns degrade up front instead of
    #            wasting another rejected round-trip. Default.
    #   native — always send native content parts and never auto-degrade
    #            (surface the provider error). Useful to verify / enforce that a
    #            vision-capable backbone is genuinely consuming images natively.
    #   text   — the backbone is known to be text-only: proactively convert
    #            every attached image to a text description before the call, so
    #            no native image part is ever sent.
    llm_vision_input: str = "auto"

    # Subagent spawning
    agent_enable_subagents: bool = True                   # Auto-register ``spawn_subagent`` tool
    # Refuse further spawns past this depth.
    # Stage-04 of the auto-research skill was observed to recurse to
    # depth=3 (parent → sub → sub-sub → sub-sub-sub) where each level
    # had its own max_steps budget; the deepest level routinely hit
    # max_steps before producing useful output, and the parent ran out
    # of steps ferrying results back up. Capping at 2 (top-level agent
    # spawns at most one level of sub-agents that can themselves spawn
    # one more level) keeps composition useful while preventing the
    # observed runaway recursion. Override in .env if a workload needs
    # deeper trees.
    agent_max_subagent_depth: int = 2

    # Two-tier compaction — entry / exit thresholds
    agent_compaction_enabled: bool = True
    # Entry gate: compaction pipeline activates when context exceeds this
    # fraction, the absolute cap, or the estimated uncached replay-cost cap.
    agent_compaction_entry_ratio: float = 0.85
    agent_compaction_entry_tokens: int = 320_000
    agent_compaction_max_replay_cost_usd: float = 0.35
    # Exit target: microcompact loops until tokens fall below this ratio
    # (or no eligible tool results remain). autocompact fires only if
    # tokens are still above this after microcompact is exhausted.
    agent_compaction_exit_ratio: float = 0.60
    agent_compaction_exit_tokens: int = 180_000
    # Tier 1a: deterministic poll-collapse (no LLM, runs every turn).
    # Older tool messages from known watchdog / heartbeat polling tools
    # (check_background_command, read_file on progress.json / *.log /
    # *.watchdog_state.json, list_directory on per_item/) get their
    # content replaced with a short marker. Latest ``keep_recent``
    # polls per bucket are left verbatim so the agent always sees
    # current state. See ``compaction/poll_collapse.py``.
    agent_compaction_poll_collapse_enabled: bool = True
    agent_compaction_poll_collapse_keep_recent: int = 2     # Latest N polls per bucket kept verbatim
    agent_compaction_poll_collapse_min_chars: int = 200     # Skip if message already shorter than this
    # Tier 1: per-tool-output LLM compression (microcompact).
    # Processes up to ``micro_batch_size`` oldest eligible tool results
    # per pass, repeating until the exit threshold is met.
    # Normal compaction keeps recent interactions verbatim; emergency recovery may shrink them.
    agent_compaction_protected_tail_turns: int = 3
    agent_compaction_micro_target_chars: int = 500          # Target compressed size per output
    agent_compaction_micro_min_size_chars: int = 2_000      # Tool outputs below this are skipped
    agent_compaction_micro_batch_size: int = 10             # Max compressions per loop pass
    agent_compaction_micro_concurrency: int = 10            # Parallel LLM calls per microcompact pass
    # Tier 2: LLM summariser for the oldest half of the conversation
    # (autocompact). Fires only when microcompact could not bring
    # context below the exit threshold.
    agent_compaction_autocompact_compress_fraction: float = 0.5
    agent_compaction_autocompact_target_chars: int = 2_000
    agent_compaction_on_skill_transition: bool = True
    agent_compaction_transition_keep_tail_turns: int = 4
    agent_compaction_transition_artifact_limit: int = 40
    # Emergency fallback: if both tiers leave us within ``headroom`` of
    # max_context_tokens, run autocompact once more with a minimal
    # kept tail so the next LLM call doesn't context_length_exceeded.
    agent_compaction_emergency_headroom: int = 13_000
    agent_compaction_emergency_keep_tail: int = 2
    # File staleness reporting. "refresh" silently reads fresh bytes with
    # a one-line notice; "warn" additionally injects an [[AGENT_HINT: StaleFile]]
    # block for downstream consumers. Currently only the silent/"refresh" path
    # is wired; the knob exists for future expansion.
    agent_file_staleness_mode: str = "refresh"
    plan_evidence_strict: bool = True
    artifact_registry_enabled: bool = True
    job_registry_enabled: bool = True
    subagent_typed_results: bool = True

    # Browser Configuration
    browser_headless: bool = True
    browser_timeout: int = 30000
    browser_viewport_width: int = 1920
    browser_viewport_height: int = 1080

    # Shell Configuration
    shell_timeout: int = 7200
    shell_safe_mode: bool = True
    shell_allowed_commands: str = "ls,cat,grep,find,curl,wget"

    # How often (seconds) ``execute_command`` checks for a ``progress.json``
    # file in the run cwd while the child is still alive, and emits a
    # ``map_progress`` event to the WebUI so long-running orchestrator
    # scripts don't appear hung. The orchestrator script writes JSON like
    # ``{"label": "resumes", "done": 42, "total": 180}`` (or a list of such
    # records for multi-bar progress); copanion polls the file, detects
    # changes, and broadcasts to the frontend. Set to 0 to disable.
    execute_command_heartbeat_interval: int = 10

    # Threshold (bytes) below which ``execute_command`` returns the
    # child's stdout/stderr verbatim to the agent. Above this, the agent
    # gets a structured summary (exit_code, byte/line counts, log path,
    # last 20 lines of stdout) and the full output is saved to disk for
    # on-demand inspection via ``read_file``. Keeps lightweight commands
    # (``cat``, ``ls``, ``grep``, ``jq``, ``--version``) returning their
    # full output as today, while long-running scripts (training runs,
    # test suites) no longer flood the conversation history with
    # progress bars and warnings. The full raw output is always saved
    # under ``<FILE_BASE_PATH>/cmd_output/<session_id>/`` regardless of
    # whether the verbatim or summary path is taken.
    execute_command_verbatim_cap_bytes: int = 8192

    # Timeout hierarchy: completion judge < provider < no-progress watchdog.
    # This lets an auxiliary completion check fail safely before it can make
    # the whole agent appear stalled, while still leaving the provider time to
    # recover ordinary long-running model turns.
    completion_judge_timeout_seconds: float = 450.0
    # The HTTP client timeout bounds socket operations; this outer deadline
    # bounds a whole provider call so trickling streams cannot monopolize an
    # agent slot indefinitely. Set 0 to restore the historical 3x
    # request-timeout ceiling.
    llm_hard_deadline_seconds: int = 1800
    # Maximum Copanion-owned attempts sharing the total provider deadline.
    # Fast transient failures may retry while budget remains; attempts never
    # extend the total deadline.
    llm_hard_deadline_max_attempts: int = 2
    llm_auth_preflight_interval_seconds: int = 60
    llm_auth_preflight_timeout_seconds: int = 15

    # File Configuration
    file_safe_mode: bool = True
    file_base_path: str = Field(default_factory=_default_file_base_path)
    file_max_size: int = 10485760 # 10MB

    # Workspace Resolution
    # Controls how the agent picks the working directory ("workspace")
    # for each task. Modes:
    #   - "auto" (default): use the multi-layer resolver in
    #     ``core/workspace_resolver.py`` (explicit-in-prompt → memory
    #     recall → LLM inference → auto-provision under
    #     ``FILE_BASE_PATH/workspaces`` → refuse-install-dir guard).
    #   - "cwd": always use the launch ``cwd`` (legacy behavior;
    #     opt-in for users who scripted around the old default).
    #   - "file_base_only": skip recall + LLM inference, always
    #     auto-provision under ``FILE_BASE_PATH/workspaces``. Useful
    #     for batch/CI runs where each task should get a fresh dir.
    workspace_resolution: str = "auto"

    # Write Permission Level
    # Unified policy applied to every mutating tool — ``write_file``,
    # ``delete_file``, ``execute_command``, ``start_background_command``.
    # Modes:
    #   - "restricted": writes allowed ONLY under ``FILE_BASE_PATH``.
    #     Workspace writes outside the data dir are refused. Use for
    #     shared servers / CI / untrusted prompts.
    #   - "whitelist" (default): adds the resolved task workspace to
    #     the writable set. The agent can extend this set at runtime
    #     via the ``grant_write_access`` tool when the user explicitly
    #     sanctions another path in the prompt (e.g. "patch
    #     /proj/foo/build.sh"). Realistic personal-companion default.
    #   - "full": no path restrictions; the agent can write anywhere
    #     the OS user can. Power-user opt-in.
    # Package installers (pip / conda / npm / apt / …) are always
    # allowed regardless of level — they install into well-known
    # system locations that the agent does not path-control. See
    # ``core/write_permission.py`` for the full policy and its limits
    # (this is a guard rail, not a sandbox).
    write_permission_level: str = "whitelist"

    # API Server Configuration
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    api_workers: int = 4
    api_reload: bool = False
    # Models offered by the WebUI model picker: comma-separated ids or globs
    # (e.g. "gpt-5.4,gpt-5.4-mini,claude-*"). Empty = every chat model the
    # endpoint lists. Ids spelled out in full are offered even if it does not
    # list them (Azure never lists deployments). OPENAI_MODEL is always offered.
    webui_models: str = ""
    research_viewer_enabled: bool = True  # Read-only links for recognized research workspaces

    # Logging Configuration
    log_level: str = "INFO"
    log_format: str = "json"
    log_file: Optional[str] = None # empty = <file_base_path>/logs/copanion.{time:YYYY-MM-DD}.log (auto-rolled daily, 30-day retention)
    # Per-task history JSON files are written under
    # ``<file_base_path>/agent-logs/<YYYY-MM-DD>/``. Date directories
    # older than this window are deleted at bootstrap. Set to 0 to
    # disable pruning (logs grow forever).
    agent_log_retention_days: int = 30
    # Save/load effective dialogue under sessions/<id>/context.json. This does
    # not restart tasks or background processes when a session is opened.
    agent_context_persistence_enabled: bool = True

    # Vision Configuration
    vision_enabled: bool = True
    vision_model: str = "gpt-4-vision-preview"
    screenshot_format: str = "png"
    screenshot_quality: int = 85

    # Text-to-Image Tool Configuration
    text2image_enabled: bool = True
    text2image_model: str = "gpt-image-1"      # image deployment name
    text2image_azure_image_deployment: str = "" # empty = reuse text2image_model
    text2image_responses_model: str = ""        # empty = reuse openai_model (mainline model)
    text2image_api_mode: str = "images"     # images = separate prompt understanding and drawing
    text2image_responses_endpoint: str = ""    # images mode: empty = reuse openai_base_url
    text2image_endpoint: str = ""               # Azure endpoint; empty = reuse openai_base_url
    text2image_api_type: str = ""               # empty = reuse api_type
    text2image_api_key: Optional[str] = None    # empty = reuse openai_api_key
    text2image_azure_api_version: str = "2025-04-01-preview" # Responses-capable Azure API
    text2image_size: str = "auto"          # 1024x1024, 1024x1536, 1536x1024, auto

    # Image-to-Text (VLM) Tool Configuration
    image2text_enabled: bool = True
    image2text_model: str = ""                  # VLM deployment name; empty = reuse openai_model
    image2text_endpoint: str = ""               # Azure endpoint; empty = reuse openai_base_url
    image2text_api_type: str = ""               # empty = reuse api_type
    image2text_api_key: Optional[str] = None    # empty = reuse openai_api_key
    image2text_azure_api_version: str = ""      # empty = reuse azure_api_version

    # Session Configuration
    session_timeout: int = 3600

    # Memory Configuration
    memory_enabled: bool = True
    memory_persist_directory: str = "" # empty = <file_base_path>/memory
    memory_embedding_model: str = "text-embedding-3-small"
    memory_embedding_base_url: str = "" # empty = reuse openai_base_url
    memory_max_retrieve: int = 5
    memory_enable_reflection: bool = True
    memory_reflection_threshold: int = 10 # Episodes before triggering reflection
    memory_context_max_tokens: int = 4000 # Max tokens for memory context in system prompt
    # Long-term memory consolidation ("forgetting"). A periodic pass keeps the
    # autobiographical store salient — forgetting here is a relevance function,
    # not a storage one. Decay is computed from access recency (not persisted)
    # and feeds dedup/prune. The full-history archive and audit logs are never
    # touched. Pruning (actual deletion of non-duplicates) is opt-in.
    memory_consolidation_enabled: bool = True        # Master switch for the pass
    memory_consolidation_interval_episodes: int = 50 # Check every N stored episodes (0=disable)
    memory_consolidation_min_interval_days: float = 30.0  # Run at most this often (CPU throttle; ~monthly)
    memory_decay_monthly_factor: float = 0.90        # Importance retained per 30 days of no access (0-1; 1=no decay; ~6.6mo half-life)
    memory_dedup_enabled: bool = True                # Merge near-duplicate semantic memories
    memory_dedup_similarity: float = 0.9             # Token-Jaccard dedup threshold (0-1)
    memory_prune_enabled: bool = False               # Delete decayed memories below floor (destructive; opt-in)
    memory_prune_importance_floor: float = 0.05      # Decayed-importance floor for pruning
    memory_prune_min_age_days: float = 180.0         # Only prune memories older than this
    # Full-history provenance archive. Persists each task's complete transcript
    # to a dedicated ChromaDB collection that is EXCLUDED from memory retrieval
    # — a durable record for future study/audit, never re-injected into context.
    full_history_archive_enabled: bool = True
    # Memory Chunking Configuration
    memory_chunk_max_size: int = 1000 # Maximum characters per chunk
    memory_chunk_min_size: int = 100   # Minimum characters per chunk
    memory_chunk_overlap: int = 100    # Overlap between chunks for context
    memory_summary_max_length: int = 2000 # Max length for episode summaries
    memory_metadata_max_length: int = 500 # Max length for metadata fields (ChromaDB limit)

    # Working Memory Configuration
    memory_working_size: int = 5       # Number of recent episodes in working memory
    memory_working_hours: int = 24     # Time window for working memory (hours)

    # Experience / Procedural Memory
    experience_enabled: bool = True            # Master switch
    experience_dir: Optional[str] = None       # Default: <file_base_path>/experience
    experience_auto_extract: bool = True        # Auto-extract from logs after tasks
    experience_max_per_extraction: int = 3      # Max experiences per log file
    experience_similarity_threshold: float = 0.4   # Min similarity for context injection
    experience_dedup_threshold: float = 0.7       # Similarity threshold for dedup
    experience_min_tool_calls: int = 5             # Min tool calls for auto-extraction
    experience_min_duration: int = 30              # Min seconds for auto-extraction
    experience_update_interval_days: int = 1       # Periodic batch update interval (days)
    experience_update_task_threshold: int = 50     # Trigger batch update every N tasks (0=disable; for CLI mode)
    # Experience → Skill promotion (self-evolving capability repertoire).
    # Opt-in: when a lesson is re-learned enough times and used enough, an LLM
    # judge decides whether it is an operationalizable procedure and, if so,
    # drafts a candidate SKILL.md. Candidates are written to a separate dir as
    # ``status: candidate`` and are NOT activated unless auto-activate is on.
    experience_skill_promotion_enabled: bool = True    # Master switch: draft candidate skills (gated; review required to activate)
    experience_promotion_min_reinforcement: int = 3    # Min times re-learned ("repeated")
    experience_promotion_min_uses: int = 2             # Min retrievals ("stable")
    experience_promotion_max_per_run: int = 2          # Cap candidates per background pass
    experience_promotion_auto_activate: bool = False   # Register candidates into the live registry
    experience_promotion_safety_check_enabled: bool = True  # Constitution safety gate before a candidate is written (fail-closed)
    skills_candidates_dir: Optional[str] = None        # Default: <file_base_path>/skills_candidates
    # Mid-task resume — persist skill workflow-stage state to disk so a
    # restarted process can pick a multi-stage skill pipeline back up without
    # redoing completed stages. Best-effort: state is written to a
    # ``.workflow_state.json`` dotfile in the task workspace and hydrated once
    # when that workspace is bound. The durable workflow plan is persisted
    # separately (plan.json); this covers the skill executor's stage tracking.
    skill_workflow_state_persistence_enabled: bool = True
    # Send only the latest non-skill dynamic frame per key. Skill instructions
    # always append in history order; the latest frame supersedes earlier ones.
    prompt_frame_dedupe_enabled: bool = True
    # Relationship rituals (Pillar 5).
    # Progress reports: task-local by default under
    # <workspace>/.copanion/progress-reports/. Agent-decided milestones and
    # persistent barriers trigger immediately. Timed reports are opt-in; only
    # those reports use the first-report floor, cooldown, and clock heartbeat.
    progress_reports_enabled: bool = True
    progress_report_auto_enabled: bool = False
    progress_report_min_task_seconds: int = 7200
    progress_report_min_interval_seconds: int = 3600
    progress_report_heartbeat_seconds: float = 60.0
    progress_report_dir: Optional[str] = None
    # Conflict -> apology -> repair: an agent-invoked tool the model uses
    # ONLY when it genuinely erred / ignored an instruction / crossed a
    # boundary. It delivers a proportionate (directness-aware) apology, performs
    # the correction, and stores a durable "don't repeat" lesson. It is NOT an
    # auto classifier — auto-detecting irritation would risk reflexive,
    # sycophantic apologies, which the anti-sycophancy layer exists to prevent.
    conflict_repair_enabled: bool = True
    # Integrity spine — immutable core-values layer (constitution).
    # Load-bearing principles the agent must never violate or rewrite
    # (corrigibility, honesty, anti-sycophancy, anti-manipulation, privacy,
    # user-primacy). Injected read-only into every system prompt. The file is
    # user-editable on disk but agent-immutable at runtime; if absent, a
    # built-in default is used so the layer is always active.
    constitution_enabled: bool = True                  # Master switch
    constitution_path: Optional[str] = None            # Default: <file_base_path>/constitution.md
    # Anti-sycophancy / healthy-boundaries behavioral guidance. Operationalizes
    # the constitution's "healthy boundaries" principle with concrete behavior
    # (disagree when warranted; don't flip a correct answer under pushback;
    # state uncertainty). Injected as a byte-stable system-prompt block.
    anti_sycophancy_guidance_enabled: bool = True
    # User-understanding / personalization. When True, the agent builds and uses
    # a light understanding of the user (relationship memory + the editable
    # soul.md "Who You Are" / "Things I've Noticed" sections) even in plain
    # assistant mode — without adopting a persona. Persona stays companion-only.
    user_understanding_enabled: bool = True
    background_drain_timeout_seconds: int = 90    # Max seconds to wait for fire-and-forget
                                                   # background tasks (e.g. the experience batch
                                                   # updater) to finish at process shutdown. The
                                                   # updater can take several minutes on heavy
                                                   # auto-research runs because it summarises the
                                                   # full agent log; the previous 15s cap silently
                                                   # dropped its writes for long tasks. Set to 0
                                                   # to wait indefinitely (CLI / batch jobs);
                                                   # interactive servers may want a smaller value.
    background_detach_at_exit: bool = False        # CLI ONE-SHOT MODE ONLY.
                                                   # When True (set via the
                                                   # --detach-background flag or
                                                   # BACKGROUND_DETACH_AT_EXIT
                                                   # env var), the experience
                                                   # batch update is spawned as
                                                   # a detached subprocess at
                                                   # task finalize instead of
                                                   # awaited in-process, so the
                                                   # CLI exits within ~1s of the
                                                   # final result instead of
                                                   # waiting 20-75s for the
                                                   # LLM-driven extraction.
                                                   # IGNORED in API/WebUI mode
                                                   # (--api) and chat mode
                                                   # (--chat): those processes
                                                   # are long-lived, so the
                                                   # in-process path already
                                                   # delivers the result first
                                                   # without blocking exit. The
                                                   # API server actively clears
                                                   # this flag at startup to
                                                   # avoid spawning one
                                                   # subprocess per request.
                                                   # Off by default to preserve
                                                   # the long-standing "result
                                                   # + bookkeeping is durable
                                                   # before exit" contract.
    # Bounded hard-exit on terminal signals (SIGHUP terminal-close / SIGTERM
    # supervisor-kill). After running the synchronous cleanup callbacks, a
    # daemon watchdog guarantees the process actually exits within this many
    # seconds even if a non-daemon thread or a pending event-loop task (e.g. a
    # background experience-update call blocked on the network) would otherwise
    # stall interpreter teardown. Without it a SIGHUP'd run could hang for
    # minutes, keeping its PID alive and blocking a supervisor slot. Does NOT
    # apply to SIGINT (Ctrl-C keeps the KeyboardInterrupt unwind so an
    # interactive user can still drain background work). Set to 0 to disable.
    shutdown_hard_exit_grace_seconds: float = 10.0

    # MCP Configuration
    mcp_enabled: bool = True           # Enable MCP server connections
    mcp_config_path: Optional[str] = None # Path to mcp_config.json (auto-discovers if None)

    # Skill executor — when False, ``initialize_skill_executor`` returns None
    # and no skills are loaded. Used by ``copanion run --no-skills`` so a
    # one-shot subagent job started by a parent agent's orchestration script
    # cannot accidentally activate auto-research / paper-reviewer / etc.
    skills_enabled: bool = True

    # Browser context — when False, the CLI / API server skips
    # ``create_browser_context`` and no Playwright-based tools are
    # registered. Used by ``copanion run --no-browser`` to cut ~3-5 s of
    # cold-start latency on subagent jobs that don't need a browser.
    browser_enabled: bool = True

    # Scheduler Configuration
    scheduler_enabled: bool = False          # Enable the scheduler
    scheduler_store_path: str = ""           # empty = <file_base_path>/scheduler
    scheduler_check_interval: int = 30       # Seconds between due-task checks
    scheduler_max_concurrent: int = 3        # Max concurrent scheduled executions
    scheduler_default_timeout: int = 600     # Default per-task timeout (seconds)
    scheduler_timezone: str = ""             # Default IANA timezone for new tasks;
                                             # empty string = auto-detect from OS
    scheduler_default_timing_mode: str = "execute_at" # "execute_at" or "deliver_at"
    scheduler_deliver_at_default_lead: int = 300       # Default lead time (seconds) for
                                                       # deliver_at tasks on first run
    scheduler_stale_threshold: int = 14400             # Skip tasks overdue by more than this many
                                                       # seconds (default 4h). 0 = never skip.

    # Web Search
    serper_api_key: str = ""                       # Serper.dev Google Search API key (primary; falls back to DuckDuckGo)
    web_search_backend: str = "auto"               # auto | hosted | serper | duckduckgo

    # Research / Academic Search
    s2_api_key: str = ""                          # Semantic Scholar API key (optional, higher rate limits)
    openalex_email: str = ""                      # Email for OpenAlex polite pool (50K/day vs 10K/day)
    bypass_approvals: bool = False                  # When True, skip all ask_human gates

    # HuggingFace Configuration
    hf_token: str = ""                            # HuggingFace API token for gated models/datasets

    # User Preferences
    user_preferences_path: str = "" # empty = <file_base_path>/user_preferences.json

    # CLI Interactive Mode
    cli_history_file: str = "~/.copanion/history" # prompt_toolkit input history
    cli_default_mode: str = "chat"                  # default subcommand when bare `copanion` is run

    # ── Channel Configuration ──────────────────────────────────────────

    # Feishu Channel
    feishu_enabled: bool = False
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_domain: str = "feishu"              # "feishu" or "lark" (international)
    feishu_connection_mode: str = "websocket" # "websocket" or "webhook"
    feishu_verification_token: str = ""        # Required for webhook mode
    feishu_encrypt_key: str = ""               # Required for webhook mode
    feishu_webhook_host: str = "127.0.0.1"
    feishu_webhook_port: int = 3000
    feishu_dm_policy: str = "allowlist"        # "open" | "allowlist" | "pairing" | "disabled"
    feishu_allow_from: str = ""                # Comma-separated open_id list
    feishu_group_policy: str = "open"          # "open" | "allowlist" | "disabled"
    feishu_group_require_mention: bool = True
    feishu_group_allow_from: str = ""          # Comma-separated group chat_id list
    feishu_text_chunk_limit: int = 2000
    feishu_media_max_mb: int = 30

    # Microsoft Teams Channel
    teams_enabled: bool = False
    teams_app_id: str = ""                      # Azure Bot / App Registration: Application (client) ID
    teams_app_secret: str = ""                  # Azure Bot / App Registration: Client secret
    teams_webhook_host: str = "127.0.0.1"
    teams_webhook_port: int = 3002
    teams_webhook_path: str = "/teams/callback"
    teams_dm_policy: str = "open"               # "open" | "allowlist" | "pairing" | "disabled"
    teams_allow_from: str = ""                  # Comma-separated AAD object IDs or user IDs
    teams_group_policy: str = "open"            # "open" | "allowlist" | "disabled"
    teams_group_require_mention: bool = True
    teams_group_allow_from: str = ""            # Comma-separated conversation IDs
    teams_text_chunk_limit: int = 4000          # Teams supports longer messages than most channels

    def resolve_paths(self) -> "Settings":
        """Resolve empty path settings to subdirectories under ``file_base_path``.

        Call once after loading settings. Mutates the instance in-place and
        returns ``self`` for convenience.

        Directory layout::

            file_base_path/
            ├── memory/
            ├── experience/
            ├── scheduler/
            ├── logs/copanion.{YYYY-MM-DD}.log  (daily; 30-day retention)
            ├── tmp/
            ├── user-files/
            ├── skills/
            └── user_preferences.json
        """
        base = self.file_base_path or "./tmp"

        if not self.memory_persist_directory:
            self.memory_persist_directory = os.path.join(base, "memory")

        if not self.experience_dir:
            self.experience_dir = os.path.join(base, "experience")

        if not self.skills_candidates_dir:
            self.skills_candidates_dir = os.path.join(base, "skills_candidates")

        if not self.scheduler_store_path:
            self.scheduler_store_path = os.path.join(base, "scheduler")

        if not self.user_preferences_path:
            self.user_preferences_path = os.path.join(base, "user_preferences.json")

        if not self.log_file:
            self.log_file = os.path.join(base, "logs", "copanion.log")

        # Export HF_TOKEN to environment so subprocesses (experiment scripts) inherit it
        if self.hf_token and not os.environ.get("HF_TOKEN"):
            os.environ["HF_TOKEN"] = self.hf_token

        return self

    def __repr_args__(self):
        """Mask credentials so ``repr``/``str``/f-strings are safe to log.

        Pydantic builds both ``__repr__`` and ``__str__`` from this, so every
        call site is covered. ``model_dump()`` is deliberately untouched — code
        that needs the real values still gets them.
        """
        for name, value in super().__repr_args__():
            # Only strings are masked, so numeric fields whose names contain a
            # marker (e.g. ``llm_max_context_tokens``) keep their values.
            if name and value and isinstance(value, str) and _is_secret_field(name):
                yield name, _REDACTED
            else:
                yield name, value

    class Config:
        """Pydantic config."""

        env_file = ".env"
        case_sensitive = False
        extra = "ignore" # Allow extra env vars in .env without raising errors


def get_settings() -> Settings:
    """Get application settings.

    Loads ``.env`` from a cwd-independent search path
    (see ``_resolve_env_file``) so the CLI works regardless of which
    directory it was launched from. Falls back to defaults when no
    ``.env`` is found anywhere; in that case, emits a one-shot warning
    if the resulting settings look uninitialized (default ``api_type``
    AND no API key) so the user gets a clear hint instead of a
    downstream error like ``"OPENAI_API_KEY is required"``.

    Returns:
        Settings instance with all paths resolved.
    """
    global _warned_no_env_file
    env_file = _resolve_env_file()
    if env_file:
        s = Settings(_env_file=env_file).resolve_paths()
    else:
        s = Settings().resolve_paths()
        looks_uninitialized = (
            (s.api_type or "").strip() == "APIKey"
            and not (s.openai_api_key or "").strip()
        )
        if looks_uninitialized and not _warned_no_env_file:
            _warned_no_env_file = True
            logger.warning(
                "No .env file found. Searched: $COPANION_ENV_FILE, "
                "./.env, ~/.config/copanion/.env, ~/.copanion/.env, "
                "and the installed-package directory tree. Settings "
                "are running on defaults — if you intended to load "
                "credentials from a .env, set COPANION_ENV_FILE=<path> "
                "or place .env in one of the search locations."
            )
    return s


def load_config_from_file(filepath: str) -> Settings:
    """Load configuration from file.

    Args:
        filepath: Path to configuration file

    Returns:
        Settings instance
    """
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"Configuration file not found: {filepath}")

    return Settings(_env_file=filepath)
