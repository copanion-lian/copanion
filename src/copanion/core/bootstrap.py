"""
Unified bootstrap module for Copanion.

This module provides shared initialization logic for both CLI and API server modes.
It handles LLM client, memory manager, tools, and agent initialization in a consistent way.
"""

import os
from typing import Any, Dict, List, Optional, Tuple
from dataclasses import dataclass, field
from loguru import logger

from copanion.core.agent import Agent
from copanion.core import cleanup as _cleanup
from copanion.llm.openai_client import OpenAIClient
from copanion.memory import MemoryManager
from copanion.skills.executor import SkillExecutor
from copanion.skills.registry import SkillRegistry
from copanion.utils.config import get_settings, Settings
from copanion.utils.token_tracker import TokenTracker


@dataclass
class AgentComponents:
    """Container for all initialized agent components."""
    llm_client: Optional[OpenAIClient] = None
    memory_manager: Optional[MemoryManager] = None
    skill_executor: Optional[SkillExecutor] = None
    agent: Optional[Agent] = None
    tools: List[Any] = field(default_factory=list)
    settings: Optional[Settings] = None
    mcp_manager: Optional[Any] = None  # MCPManager instance
    scheduler: Optional[Any] = None  # SchedulerManager instance
    user_preferences: Optional[Any] = None  # UserPreferencesManager instance
    token_tracker: Optional[TokenTracker] = None  # Token usage tracker
    experience_store: Optional[Any] = None  # ExperienceStore instance
    experience_updater: Optional[Any] = None  # ExperienceUpdateSubagent instance
    soul_manager: Optional[Any] = None  # SoulManager instance (companion)


@dataclass
class CompositionOverrides:
    """Pre-built components that replace ``bootstrap_agent``'s default factories.

    This is the composition root's swap-by-config lever (refactor spec §5).
    ``bootstrap_agent`` keeps its single linear init order; each step first
    checks for an override and only runs its default factory when none is
    supplied. An auto-harness — or a test — can therefore replace a single
    component (a fake memory provider, a stub LLM, a custom tool set, extra
    event observers) with **zero edits to the harness**.

    Any field left ``None`` (or empty) uses the normal initialization path.
    Each slot is typed against the matching ``copanion.contracts`` protocol.
    """
    llm_client: Optional[Any] = None        # ModelProvider — skips LLM init + validation
    memory_manager: Optional[Any] = None    # MemoryProvider — skips memory init
    tools: Optional[List[Any]] = None        # list[ToolProvider] — replaces built-ins; exact set (disables MCP augmentation)
    skill_executor: Optional[Any] = None     # skill runtime — skips skill init
    event_observers: List[Any] = field(default_factory=list)  # EventObserver spine hooks


def _bind_auxiliary_usage_accounting(llm_client: Any, agent: Agent) -> None:
    """Charge model calls made inside tools to the active task meter."""
    bind_auxiliary_usage = getattr(llm_client, "set_auxiliary_usage_callback", None)
    if callable(bind_auxiliary_usage):
        bind_auxiliary_usage(
            lambda usage: agent._account_llm_cost({"usage": usage})
        )


async def initialize_llm_client(settings: Optional[Settings] = None, on_usage=None) -> Optional[OpenAIClient]:
    """
    Initialize the LLM client with settings.

    Args:
        settings: Optional settings object. If None, will load from environment.
        on_usage: Optional callback(prompt_tokens, completion_tokens) for tracking.

    Returns:
        Initialized OpenAIClient or None if initialization fails.
    """
    if settings is None:
        settings = get_settings()

    _check_llm_config(settings)

    # Select the LLM API wire protocol / client adapter. Only the
    # OpenAI-compatible protocol is implemented today; it already covers
    # OpenAI, OpenRouter, Azure, Together, vLLM/Ollama, and any other
    # OpenAI-compatible endpoint (so Claude/Gemini/GLM via OpenRouter use it
    # too). Native-API protocols are reserved seams: selecting one fails fast
    # with a clear message rather than silently behaving like ``openai``.
    protocol = (getattr(settings, "llm_protocol", "openai") or "openai").strip().lower()
    _OPENAI_COMPATIBLE = {"openai", "openai_compatible", "openrouter", "azure", ""}
    if protocol not in _OPENAI_COMPATIBLE:
        known_future = {"anthropic", "anthropic_native", "gemini", "gemini_native"}
        if protocol in known_future:
            logger.error(
                f"LLM_PROTOCOL={protocol!r} selects a native-API client that is "
                f"not implemented yet. Use the OpenAI-compatible protocol "
                f"(LLM_PROTOCOL=openai) — e.g. via OpenRouter, which exposes "
                f"Anthropic/Gemini models through the OpenAI wire format."
            )
        else:
            logger.error(
                f"Unknown LLM_PROTOCOL={protocol!r}. Supported: 'openai' "
                f"(OpenAI-compatible wire format, the only one implemented)."
            )
        return None

    # Resolve LLM_MAX_*_TOKENS. ``0`` (or unset) means "auto-detect
    # from the model"; any positive value is treated as an explicit
    # override and used as-is. The lookup uses the same longest-prefix
    # match as cost estimation, so the OpenRouter slug
    # ``anthropic/claude-opus-4.6`` resolves to its 1M / 128K limits.
    max_context, max_output, ctx_source, out_source = _resolve_token_limits(
        settings.openai_model,
        settings.llm_max_context_tokens,
        settings.llm_max_output_tokens,
    )

    try:
        llm_client = OpenAIClient(
            api_key=settings.openai_api_key,
            model=settings.openai_model,
            base_url=settings.openai_base_url,
            timeout=settings.llm_timeout,
            api_type=settings.api_type,
            azure_api_version=settings.azure_api_version,
            max_context_tokens=max_context,
            max_output_tokens=max_output,
            default_temperature=settings.agent_temperature,
            on_usage=on_usage,
            max_retries=settings.llm_max_retries,
        )
        logger.info(
            f"LLM client initialized (model={settings.openai_model}, "
            f"api_type={settings.api_type}, "
            f"max_context={max_context} [{ctx_source}], "
            f"max_output={max_output} [{out_source}])"
        )
        completion_timeout = float(
            getattr(settings, "completion_judge_timeout_seconds", 450.0) or 0
        )
        provider_timeout = float(llm_client._hard_deadline_seconds())
        watchdog_timeout = float(
            getattr(settings, "agent_no_progress_timeout", 1800) or 0
        )
        hierarchy = (
            completion_timeout > 0
            and provider_timeout > 0
            and watchdog_timeout > 0
            and completion_timeout < provider_timeout < watchdog_timeout
        )
        log_timeout_hierarchy = logger.info if hierarchy else logger.warning
        log_timeout_hierarchy(
            "Runtime timeout hierarchy: completion_judge={}s, "
            "provider={}s total, no_progress_watchdog={}s, sdk_retries=0 "
            "({})",
            completion_timeout,
            provider_timeout,
            watchdog_timeout,
            "ordered" if hierarchy else "not safely ordered",
        )
        return llm_client
    except Exception as e:
        logger.error(f"Failed to initialize LLM client: {e}")
        return None


# Fallback when neither the env var nor the bundled capability table
# can resolve a value. Conservative — covers GPT-3.5/legacy Llama
# without spending tokens on unsupported context.
_DEFAULT_MAX_CONTEXT = 128_000
_DEFAULT_MAX_OUTPUT = 4_096


def _resolve_token_limits(
    model: str,
    requested_context: int,
    requested_output: int,
) -> tuple[int, int, str, str]:
    """Resolve effective max-context / max-output token limits.

    Resolution order, per limit:
      1. Explicit env-var value (``> 0``) — wins, used verbatim.
      2. Bundled capability hint from ``model_rates.json``.
      3. Built-in fallback (``_DEFAULT_MAX_*``).

    Returns ``(max_context, max_output, ctx_source, out_source)``
    where each ``*_source`` is one of ``"env"``, ``"auto"``, or
    ``"default"`` — used purely for logging / debuggability.
    """
    from copanion.utils.token_tracker import resolve_model_capabilities

    caps = resolve_model_capabilities(model)

    if requested_context and requested_context > 0:
        ctx, ctx_source = requested_context, "env"
    elif caps["context"]:
        ctx, ctx_source = caps["context"], "auto"
    else:
        ctx, ctx_source = _DEFAULT_MAX_CONTEXT, "default"
        if model:
            logger.warning(
                f"No context-length hint for model {model!r} and "
                f"LLM_MAX_CONTEXT_TOKENS is not set; falling back to "
                f"{_DEFAULT_MAX_CONTEXT}. Add an entry to "
                f"model_rates.json or set LLM_MAX_CONTEXT_TOKENS to "
                f"silence this warning."
            )

    if requested_output and requested_output > 0:
        out, out_source = requested_output, "env"
    elif caps["max_output"]:
        out, out_source = caps["max_output"], "auto"
    else:
        out, out_source = _DEFAULT_MAX_OUTPUT, "default"
    return ctx, out, ctx_source, out_source


def _check_llm_config(settings: Settings) -> None:
    """Surface common ``.env`` mistakes BEFORE the SDK fails with a
    cryptic 401/404. All issues are logged as warnings; only blocking
    issues (no key on APIKey mode) raise inside the client itself.

    Catches:
      * ``API_TYPE=EntraID`` paired with a non-Azure ``OPENAI_BASE_URL``.
      * OpenAI / OpenRouter / Together / Anthropic-routed base URL with
        a model name that lacks the ``provider/`` prefix those services
        require (e.g. ``gpt-5.4`` instead of ``openai/gpt-5.4``).
      * Anthropic base URL set without the matching API_TYPE.
    """
    base_url = (settings.openai_base_url or "").lower()
    api_type = (settings.api_type or "").strip()
    model = (settings.openai_model or "").strip()

    is_azure = ("azure" in base_url) or ("cognitiveservices" in base_url) or ("trapi.research.microsoft.com" in base_url)

    if api_type == "EntraID" and base_url and not is_azure:
        logger.warning(
            f"API_TYPE=EntraID is only supported on Azure endpoints, but "
            f"OPENAI_BASE_URL={settings.openai_base_url!r} doesn't look "
            f"like one. Set API_TYPE=APIKey for OpenRouter / OpenAI / "
            f"Together / Anthropic etc., or point OPENAI_BASE_URL at "
            f"an Azure resource."
        )

    # OpenRouter (and most aggregators) require the ``provider/`` prefix.
    aggregator_hosts = ("openrouter.ai", "together.xyz", "fireworks.ai", "deepinfra.com")
    if model and "/" not in model and any(h in base_url for h in aggregator_hosts):
        logger.warning(
            f"OPENAI_MODEL={model!r} but OPENAI_BASE_URL points to an "
            f"aggregator that expects a `provider/model` slug "
            f"(e.g. `openai/gpt-5.4`, `anthropic/claude-opus-4.6`, "
            f"`deepseek/deepseek-v4-pro`). The current name will likely "
            f"return 404 — check the provider's model catalog."
        )

    # If the user provided an Anthropic API key but didn't configure
    # the base URL, it's almost certainly a mis-configuration.
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if (
        anthropic_key
        and not base_url.startswith("https://api.anthropic.com")
        and "openrouter" not in base_url
        and not is_azure
    ):
        logger.info(
            "ANTHROPIC_API_KEY is set but OPENAI_BASE_URL is not pointing "
            "at the Anthropic API. If you want to use Anthropic directly, "
            "set OPENAI_BASE_URL=https://api.anthropic.com/v1 and "
            "OPENAI_API_KEY=$ANTHROPIC_API_KEY (Anthropic's API is "
            "OpenAI-compatible via that path)."
        )


async def initialize_memory_manager(
    llm_client: OpenAIClient,
    settings: Optional[Settings] = None,
    load_working_memory: bool = True,
) -> Optional[MemoryManager]:
    """
    Initialize the memory manager if enabled in settings.

    Args:
        llm_client: The LLM client for memory operations.
        settings: Optional settings object. If None, will load from environment.
        load_working_memory: Whether to load working memory on initialization.
        
    Returns:
        Initialized MemoryManager or None if disabled or initialization fails.
    """
    if settings is None:
        settings = get_settings()
    
    if not settings.memory_enabled:
        logger.info("Memory system is disabled")
        return None
    
    try:
        logger.info("Initializing memory manager")
        memory_manager = MemoryManager(
            openai_api_key=settings.openai_api_key,
            persist_directory=settings.memory_persist_directory,
            embedding_model=settings.memory_embedding_model,
            openai_base_url=settings.memory_embedding_base_url or settings.openai_base_url,
            api_type=settings.api_type,
            azure_api_version=settings.azure_api_version,
            llm_client=llm_client,
            max_memories_to_retrieve=settings.memory_max_retrieve,
            enable_reflection=settings.memory_enable_reflection,
            reflection_episodes_threshold=settings.memory_reflection_threshold,
            # Chunking settings
            chunk_max_size=settings.memory_chunk_max_size,
            chunk_min_size=settings.memory_chunk_min_size,
            chunk_overlap=settings.memory_chunk_overlap,
            outcome_chunk_threshold=settings.memory_chunk_max_size,
            metadata_max_length=settings.memory_metadata_max_length,
            # Working memory settings
            working_memory_size=settings.memory_working_size,
            working_memory_hours=settings.memory_working_hours,
        )
        
        if load_working_memory:
            await memory_manager.load_working_memory()
            
        logger.info(f"Memory manager initialized (persist_dir={settings.memory_persist_directory})")
        return memory_manager
    except Exception as e:
        logger.warning(f"Failed to initialize memory manager: {e}. Continuing without memory.")
        return None


def initialize_tools(
    browser_context: Optional[Any] = None,
    settings: Optional[Settings] = None,
    include_browser_tools: bool = True,
    include_shell_tools: bool = True,
    include_file_tools: bool = True,
    include_search_tools: bool = True,
    llm_client: Optional[Any] = None,
    get_active_workspace: Optional[Any] = None,
) -> List[Any]:
    """
    Initialize agent tools based on settings and available contexts.
    
    Args:
        browser_context: Playwright browser context for browser tools.
        settings: Optional settings object. If None, will load from environment.
        include_browser_tools: Whether to include browser automation tools.
        include_shell_tools: Whether to include shell command tools.
        include_file_tools: Whether to include file operation tools.
        include_search_tools: Whether to include web search tools.
        llm_client: Optional LLM client for tools that need it (e.g., ask_human
            human-simulator when BYPASS_APPROVALS is enabled).
        
    Returns:
        List of initialized tools.
    """
    if settings is None:
        settings = get_settings()
    
    tools = []
    
    # Search tools
    if include_search_tools:
        try:
            from copanion.tools.search import WebSearchTool
            hosted_search = None
            if callable(getattr(llm_client, "hosted_web_search", None)):
                async def hosted_search(query: str, max_results: int = 5) -> str:
                    # Looked up per call, not bound here: the shared client
                    # resolves the model of the run that is searching.
                    return await llm_client.hosted_web_search(query, max_results)
            tools.append(
                WebSearchTool(
                    serper_api_key=settings.serper_api_key,
                    backend=settings.web_search_backend,
                    hosted_search=hosted_search,
                )
            )
            logger.debug("Initialized search tools")
        except ImportError as e:
            logger.warning(f"Search tools not available: {e}")
    
    # Browser tools
    if include_browser_tools and browser_context is not None:
        try:
            from copanion.tools.browser import (
                NavigateTool, ClickTool, FillTool, 
                GetTextTool, GetPageMarkdownTool,
                ScreenshotTool, FetchPDFTool,
                ScrollTool, PressKeyTool, GoBackTool, GoForwardTool,
                HoverTool, TabManagementTool, ListInteractiveElementsTool,
                SelectOptionTool, SetCheckboxTool, WaitForElementTool,
            )
            import os
            # Create a tmp subdirectory under FILE_BASE_PATH for intermediate files
            base_path = settings.file_base_path or "/tmp"
            tmp_dir = os.path.join(base_path, "tmp")
            os.makedirs(tmp_dir, exist_ok=True)
            
            tools.extend([
                NavigateTool(browser_context=browser_context),
                ClickTool(browser_context=browser_context),
                FillTool(browser_context=browser_context),
                GetTextTool(browser_context=browser_context),
                GetPageMarkdownTool(browser_context=browser_context),
                ScreenshotTool(browser_context=browser_context, output_dir=tmp_dir),
                FetchPDFTool(output_dir=tmp_dir),
                # Web-agent primitives (scroll / keypress / history /
                # tabs / hover / element listing). Added to close the
                # gap with WebArena-style benchmarks while keeping the
                # generalist agent surface area small.
                ScrollTool(browser_context=browser_context),
                PressKeyTool(browser_context=browser_context),
                GoBackTool(browser_context=browser_context),
                GoForwardTool(browser_context=browser_context),
                HoverTool(browser_context=browser_context),
                TabManagementTool(browser_context=browser_context),
                ListInteractiveElementsTool(browser_context=browser_context),
                # Form / async helpers — needed for many real web forms.
                SelectOptionTool(browser_context=browser_context),
                SetCheckboxTool(browser_context=browser_context),
                WaitForElementTool(browser_context=browser_context),
            ])
            logger.debug(f"Initialized browser tools (tmp_dir={tmp_dir})")
        except ImportError as e:
            logger.warning(f"Browser tools not available: {e}")
    
    # Shell tools
    if include_shell_tools:
        try:
            from copanion.tools.shell import (
                ExecuteCommandTool, ListDirectoryTool, FindFileTool,
                StartBackgroundCommandTool, CheckBackgroundCommandTool,
                WaitForBackgroundCommandTool, StopBackgroundCommandTool,
                ListBackgroundJobsTool, ReattachBackgroundJobTool,
            )
            log_dir = settings.file_base_path or "/tmp"
            tools.extend([
                ExecuteCommandTool(
                    timeout=settings.shell_timeout,
                    safe_mode=settings.shell_safe_mode,
                ),
                ListDirectoryTool(base_path=settings.file_base_path),
                FindFileTool(base_path=settings.file_base_path),
                StartBackgroundCommandTool(
                    log_dir=log_dir,
                    safe_mode=settings.shell_safe_mode,
                ),
                CheckBackgroundCommandTool(),
                WaitForBackgroundCommandTool(),
                StopBackgroundCommandTool(),
                ListBackgroundJobsTool(),
                ReattachBackgroundJobTool(),
            ])
            logger.debug("Initialized shell tools (including background command tools)")
        except ImportError as e:
            logger.warning(f"Shell tools not available: {e}")
    
    # File tools
    if include_file_tools:
        try:
            from copanion.tools.file import ReadFileTool, WriteFileTool, DeleteFileTool
            tools.extend([
                ReadFileTool(
                    base_path=settings.file_base_path,
                    max_size=settings.file_max_size,
                    get_active_workspace=get_active_workspace,
                ),
                WriteFileTool(
                    base_path=settings.file_base_path,
                    max_size=settings.file_max_size,
                    get_active_workspace=get_active_workspace,
                ),
                DeleteFileTool(
                    base_path=settings.file_base_path,
                    get_active_workspace=get_active_workspace,
                ),
            ])
            logger.debug("Initialized file tools")
        except ImportError as e:
            logger.warning(f"File tools not available: {e}")

    # Human-AI communication primitives — registered globally (useful for any skill/task)
    ask_human_tool = None
    try:
        from copanion.tools.human_ai_coo import AskHumanTool, RespondToHumanTool
        from copanion.tools.iai_widget import RenderHtmlWidgetTool
        ask_human_tool = AskHumanTool(llm_client=llm_client)
        tools.append(ask_human_tool)
        tools.append(RespondToHumanTool())
        tools.append(RenderHtmlWidgetTool())
        logger.debug("Initialized human-AI communication tools (global)")
    except ImportError as e:
        logger.warning(f"Human-AI communication tools not available: {e}")

    # Human-assisted login tool — requires both browser_context and ask_human
    if include_browser_tools and browser_context is not None and ask_human_tool is not None:
        try:
            from copanion.tools.browser.human_login import RequestHumanLoginTool
            tools.append(RequestHumanLoginTool(
                browser_context=browser_context,
                ask_human_tool=ask_human_tool,
            ))
            logger.debug("Initialized request_human_login tool")
        except ImportError as e:
            logger.warning(f"request_human_login tool not available: {e}")

    # Research tools
    # validate_experiment_code is always available (referenced by skills, no API key needed)
    try:
        from copanion.tools.research.validate_code import ValidateExperimentCodeTool
        tools.append(ValidateExperimentCodeTool())
        logger.debug("Initialized validate_experiment_code tool (global)")
    except ImportError as e:
        logger.warning(f"validate_experiment_code tool not available: {e}")

    # academic_search requires API credentials
    if settings.s2_api_key or settings.openalex_email:
        try:
            from copanion.tools.research.academic_search import AcademicSearchTool
            tools.append(
                AcademicSearchTool(
                    s2_api_key=settings.s2_api_key,
                    openalex_email=settings.openalex_email,
                ),
            )
            logger.debug("Initialized academic_search tool")
        except ImportError as e:
            logger.warning(f"academic_search tool not available: {e}")

    # Vision / figure tools
    if settings.text2image_enabled:
        try:
            from copanion.tools.vision import TextToImageTool
            tools.append(
                TextToImageTool(
                    base_path=settings.file_base_path,
                    model=settings.text2image_model,
                    responses_model=settings.text2image_responses_model or settings.openai_model,
                    api_mode=settings.text2image_api_mode,
                    responses_endpoint=settings.text2image_responses_endpoint or settings.openai_base_url,
                    responses_api_type=settings.api_type,
                    responses_api_key=settings.openai_api_key,
                    responses_api_version=settings.azure_api_version,
                    azure_image_deployment=settings.text2image_azure_image_deployment,
                    endpoint=settings.text2image_endpoint or settings.openai_base_url,
                    api_type=settings.text2image_api_type or settings.api_type,
                    api_key=settings.text2image_api_key or settings.openai_api_key,
                    azure_api_version=settings.text2image_azure_api_version or settings.azure_api_version,
                    default_size=settings.text2image_size,
                    llm_client=llm_client,
                    get_active_workspace=get_active_workspace,
                )
            )
            logger.debug("Initialized text2image tool")
        except ImportError as e:
            logger.warning(f"text2image tool not available: {e}")

    if settings.image2text_enabled:
        try:
            from copanion.tools.vision import ImageToTextTool
            tools.append(
                ImageToTextTool(
                    base_path=settings.file_base_path,
                    model=settings.image2text_model or settings.openai_model,
                    endpoint=settings.image2text_endpoint or settings.openai_base_url,
                    api_type=settings.image2text_api_type or settings.api_type,
                    api_key=settings.image2text_api_key or settings.openai_api_key,
                    azure_api_version=settings.image2text_azure_api_version or settings.azure_api_version,
                    llm_client=llm_client,
                )
            )
            logger.debug("Initialized image2text tool")
        except ImportError as e:
            logger.warning(f"image2text tool not available: {e}")

    # Artifact registry tools
    if getattr(settings, "artifact_registry_enabled", True):
        try:
            from copanion.tools.artifact_tools import (
                RegisterArtifactTool,
                ListArtifactsTool,
                ValidateArtifactsTool,
            )
            tools.extend([
                RegisterArtifactTool(),
                ListArtifactsTool(),
                ValidateArtifactsTool(),
            ])
            logger.debug("Initialized artifact registry tools")
        except ImportError as e:
            logger.warning(f"Artifact registry tools not available: {e}")
    
    logger.info(f"Initialized {len(tools)} tools")
    return tools


async def initialize_mcp(
    settings: Optional[Settings] = None,
) -> Optional[Any]:
    """
    Initialize MCP (Model Context Protocol) connections and discover tools.
    
    Looks for mcp_config.json (or path in MCP_CONFIG_PATH env var) and connects
    to all configured MCP servers.
    
    Args:
        settings: Optional settings object. If None, will load from environment.
        
    Returns:
        Initialized MCPManager or None if MCP is disabled or no config found.
    """
    if settings is None:
        settings = get_settings()
    
    if not settings.mcp_enabled:
        logger.info("MCP support is disabled")
        return None
    
    try:
        from copanion.mcp import MCPConfig, MCPManager
        
        # Load config
        config = None
        if settings.mcp_config_path:
            config = MCPConfig.from_file(settings.mcp_config_path)
        else:
            config = MCPConfig.discover()
        
        if config is None or config.is_empty():
            logger.info("No MCP servers configured")
            return None
        
        # Initialize manager and connect to servers
        manager = MCPManager()
        await manager.initialize(config)
        
        if manager.total_tool_count > 0:
            logger.info(
                f"MCP initialized: {manager.connected_server_count} server(s), "
                f"{manager.total_tool_count} tool(s)"
            )
        else:
            logger.info("MCP servers connected but no tools discovered")
        
        return manager
    except ImportError:
        logger.warning(
            "MCP package not installed. Install with: pip install 'mcp>=1.0.0'"
        )
        return None
    except Exception as e:
        logger.warning(f"Failed to initialize MCP: {e}. Continuing without MCP.")
        return None


def initialize_skill_executor(
    settings: Optional[Settings] = None,
) -> Optional[SkillExecutor]:
    """
    Initialize the skill executor with skills from the configured directory.
    
    Args:
        settings: Optional settings object. If None, will load from environment.
        
    Returns:
        Initialized SkillExecutor or None if no skills directory configured.
    """
    if settings is None:
        settings = get_settings()

    # Skills can be disabled per-run via SKILLS_ENABLED=false (set by
    # ``copanion run --no-skills``). Returns early so subagent jobs
    # launched by a parent agent's orchestration script don't auto-
    # activate long-running skills like auto-research or paper-reviewer.
    if not settings.skills_enabled:
        logger.info("Skills disabled via settings (SKILLS_ENABLED=false)")
        return None

    from pathlib import Path
    
    # Look for skills directory relative to project root
    # Try multiple possible locations
    possible_paths = [
        Path(settings.file_base_path) / "skills" if settings.file_base_path else None,
        Path.cwd() / "skills",
        Path(__file__).parent.parent.parent.parent / "skills",  # repo root
    ]
    
    skill_dirs = []
    seen_skill_dirs = set()
    for path in possible_paths:
        if path and path.exists() and path.is_dir():
            resolved = path.resolve()
            if resolved in seen_skill_dirs:
                logger.debug(f"Ignoring duplicate skills directory: {resolved}")
                continue
            seen_skill_dirs.add(resolved)
            skill_dirs.append(resolved)
            logger.debug(f"Found skills directory: {resolved}")
    
    if not skill_dirs:
        logger.info("No skills directory found, skills disabled")
        return None
    
    try:
        # Create registry and load skills
        registry = SkillRegistry(skill_dirs=skill_dirs)
        
        # Create executor (agent will be set later, pass None for now)
        executor = SkillExecutor(agent=None, registry=registry)
        
        skill_count = len(registry.list_skills())
        logger.info(f"Skill executor initialized with {skill_count} skills from {len(skill_dirs)} directories")
        
        if skill_count > 0:
            logger.debug(f"Available skills: {', '.join(registry.list_skills())}")
        
        return executor
    except Exception as e:
        logger.warning(f"Failed to initialize skill executor: {e}. Continuing without skills.")
        return None


def initialize_agent(
    llm_client: OpenAIClient,
    tools: List[Any],
    memory_manager: Optional[MemoryManager] = None,
    skill_executor: Optional[SkillExecutor] = None,
    settings: Optional[Settings] = None,
    debug: bool = False,
    session_id: Optional[str] = None,
    publish_current_session: bool = False,
) -> Agent:
    """
    Initialize the agent with all components.
    
    Args:
        llm_client: The LLM client for agent operations.
        tools: List of tools available to the agent.
        memory_manager: Optional memory manager for long-term memory.
        skill_executor: Optional skill executor for file-based skills.
        settings: Optional settings object. If None, will load from environment.
        debug: Enable debug mode.
        
    Returns:
        Initialized Agent instance.
    """
    if settings is None:
        settings = get_settings()
    
    agent = Agent(
        llm_client=llm_client,
        tools=tools,
        max_steps=settings.agent_max_steps,
        timeout=settings.agent_timeout,
        temperature=settings.agent_temperature,
        debug=debug,
        memory_manager=memory_manager,
        skill_executor=skill_executor,
        log_dir=settings.file_base_path,
        session_id=session_id,
        publish_current_session=publish_current_session,
    )
    
    skills_status = f"{len(skill_executor.registry.list_skills())} skills" if skill_executor else "disabled"
    logger.info(f"Agent initialized (max_steps={settings.agent_max_steps}, memory={'enabled' if memory_manager else 'disabled'}, skills={skills_status})")
    # Defensive: an injected (overridden) llm_client may be a stub that
    # doesn't expose the OpenAIClient token-limit attributes. Never let a
    # log line fail bootstrap.
    _max_ctx = getattr(llm_client, "max_context_tokens", None)
    _max_out = getattr(llm_client, "max_output_tokens", None)
    _model = getattr(llm_client, "model", "?")
    if isinstance(_max_ctx, int) and isinstance(_max_out, int):
        logger.info(
            f"Token limits: max_context={_max_ctx:,}, "
            f"max_output={_max_out:,} (model={_model})"
        )
    else:
        logger.info(f"Token limits: unavailable (model={_model}, injected client)")
    return agent


async def bootstrap_agent(
    browser_context: Optional[Any] = None,
    settings: Optional[Settings] = None,
    debug: bool = False,
    include_search_tools: bool = True,
    validate_llm: bool = True,
    session_id: Optional[str] = None,
    publish_current_session: bool = False,
    overrides: Optional[CompositionOverrides] = None,
) -> AgentComponents:
    """
    Bootstrap the complete agent system with all components.
    
    This is the main entry point for initializing the agent in both CLI and API modes.
    
    Args:
        browser_context: Optional Playwright browser context for browser tools.
        settings: Optional settings object. If None, will load from environment.
        debug: Enable debug mode.
        include_search_tools: Whether to include web search tools.
        validate_llm: Whether to validate LLM configuration.
        overrides: Optional :class:`CompositionOverrides` injecting pre-built
            components (model / memory / tools / skills / observers). Any slot
            left unset uses the normal initialization path. This is the
            swap-by-config seam for tests and the auto-harness.
        
    Returns:
        AgentComponents containing all initialized components.
    """
    if settings is None:
        settings = get_settings()

    if overrides is None:
        overrides = CompositionOverrides()

    # Ensure FILE_BASE_PATH is in os.environ so that MCP config ${VAR}
    # expansion works.  pydantic-settings reads .env into the Settings
    # model but does NOT export values to os.environ.
    os.environ.setdefault("FILE_BASE_PATH", settings.file_base_path)

    from copanion.core.session_runtime import prune_empty_sessions

    try:
        removed_sessions = prune_empty_sessions(settings.file_base_path or "/tmp")
        if removed_sessions:
            logger.info("Pruned empty session scaffolds: " + ", ".join(removed_sessions))
    except Exception as exc:
        logger.warning(f"Empty-session pruning skipped: {exc}")

    # Install unified teardown (signal + atexit handlers). Idempotent, so
    # safe to call on every bootstrap — subsystems below register their
    # own cleanup callbacks as they come up. Pass the settings-driven
    # bounded hard-exit grace so a terminal signal can't hang the process
    # (an earlier bare install() in main.py left the default in place).
    _cleanup.install(
        hard_exit_grace_seconds=getattr(
            settings, "shutdown_hard_exit_grace_seconds", 10.0
        )
    )
    # Final-resort reap: if MCP / browser teardowns haven't finished by
    # the time atexit fires, walk our child-process tree and signal
    # SIGTERM → grace → SIGKILL. Registered first so it runs LAST in the
    # LIFO order.
    _cleanup.register("reap-child-processes", _cleanup.reap_process_children)

    # Prune stale task-history logs. Gated to run at most once per day
    # per FILE_BASE_PATH so repeated bootstraps in batch mode are cheap.
    try:
        from copanion.core.log_retention import prune_agent_logs
        retain_days = int(getattr(settings, "agent_log_retention_days", 30))
        if retain_days > 0 and settings.file_base_path:
            prune_agent_logs(settings.file_base_path, retain_days=retain_days)
    except Exception as e:
        logger.warning(f"agent-log retention pass failed: {e}")

    components = AgentComponents(settings=settings)
    
    # 0. Initialize token usage tracker
    token_tracker = TokenTracker(
        store_path=os.path.join(settings.file_base_path or "./tmp", "token_usage.json"),
        timezone_str=settings.scheduler_timezone,
    )
    components.token_tracker = token_tracker
    
    # 1. Initialize LLM client
    if overrides.llm_client is not None:
        # Injected model provider — skip default init and validation so a
        # stub/fake (which need not implement validate_config) works as-is.
        llm_client = overrides.llm_client
        logger.info("Using injected llm_client override (skipping default init/validation)")
    else:
        llm_client = await initialize_llm_client(settings, on_usage=token_tracker.record)
        if llm_client is None:
            logger.error("Failed to initialize LLM client")
            return components

        # Validate LLM configuration if requested
        if validate_llm and not llm_client.validate_config():
            logger.error("LLM configuration validation failed")
            return components

    from copanion.core.model_usage import AccountedModelClient

    if not isinstance(llm_client, AccountedModelClient):
        llm_client = AccountedModelClient(llm_client)
    components.llm_client = llm_client
    
    # 2. Initialize memory manager
    if overrides.memory_manager is not None:
        memory_manager = overrides.memory_manager
        logger.info("Using injected memory_manager override (skipping default init)")
    else:
        memory_manager = await initialize_memory_manager(llm_client, settings)
    components.memory_manager = memory_manager
    
    # 2.5 Initialize experience (procedural memory) system
    if settings.experience_enabled:
        try:
            from copanion.memory.experience.store import ExperienceStore
            from copanion.memory.experience.updater import ExperienceUpdateSubagent

            # Reuse the memory manager's embedder to avoid creating a duplicate
            # OpenAI client with identical config (same model, same credentials).
            # Use getattr so an injected memory provider that satisfies the
            # MemoryProvider protocol but does not expose a concrete ``embedder``
            # attribute falls back to a fresh embedder instead of raising.
            embedder = getattr(memory_manager, "embedder", None) if memory_manager else None
            if embedder is None:
                from copanion.memory.embedder import OpenAIEmbedder
                embedder = OpenAIEmbedder(
                    api_key=settings.openai_api_key,
                    model=settings.memory_embedding_model,
                    base_url=settings.memory_embedding_base_url or settings.openai_base_url,
                    api_type=settings.api_type,
                    azure_api_version=settings.azure_api_version,
                )

            experience_store = ExperienceStore(
                experience_dir=settings.experience_dir,
                chroma_persist_dir=settings.memory_persist_directory,
                embedder=embedder,
            )
            components.experience_store = experience_store

            # Attach to memory manager for retrieve_for_context integration
            if memory_manager is not None:
                memory_manager._experience_store = experience_store
                memory_manager._experience_similarity_threshold = settings.experience_similarity_threshold

            # Sync user-added/modified .md files from disk
            sync_report = await experience_store.sync_from_disk()
            if sync_report.added or sync_report.updated or sync_report.removed:
                logger.info(
                    f"Experience sync on startup: added={len(sync_report.added)}, "
                    f"updated={len(sync_report.updated)}, removed={len(sync_report.removed)}"
                )

            # Create the update subagent
            log_dir = os.path.join(settings.file_base_path or "/tmp", "agent-logs")

            # Optional: experience → candidate-skill promoter (opt-in).
            skill_promoter = None
            if settings.experience_skill_promotion_enabled:
                try:
                    from copanion.memory.experience.promoter import SkillPromoter
                    from copanion.memory.constitution import ConstitutionManager

                    # Load the constitution text now so the promoter's safety
                    # gate can reject candidates that risk violating it. (The
                    # agent's own ConstitutionManager is built later; this is a
                    # cheap read of the same file/default.)
                    _con_text = ConstitutionManager(
                        file_base_path=settings.file_base_path,
                        path=getattr(settings, "constitution_path", None),
                        enabled=getattr(settings, "constitution_enabled", True),
                    ).load_text()
                    skill_promoter = SkillPromoter(
                        experience_store=experience_store,
                        llm_client=llm_client,
                        candidates_dir=settings.skills_candidates_dir,
                        min_reinforcement=settings.experience_promotion_min_reinforcement,
                        min_uses=settings.experience_promotion_min_uses,
                        max_per_run=settings.experience_promotion_max_per_run,
                        auto_activate=settings.experience_promotion_auto_activate,
                        constitution_text=_con_text,
                        safety_check_enabled=settings.experience_promotion_safety_check_enabled,
                    )
                    logger.info(
                        "Skill promotion enabled "
                        f"(candidates_dir={settings.skills_candidates_dir}, "
                        f"auto_activate={settings.experience_promotion_auto_activate}, "
                        f"safety_gate={settings.experience_promotion_safety_check_enabled})"
                    )
                except Exception as e:
                    logger.warning(f"Failed to initialize skill promoter: {e}")

            experience_updater = ExperienceUpdateSubagent(
                experience_store=experience_store,
                llm_client=llm_client,
                log_dir=log_dir,
                max_per_extraction=settings.experience_max_per_extraction,
                min_tool_calls=settings.experience_min_tool_calls,
                min_duration=settings.experience_min_duration,
                dedup_threshold=settings.experience_dedup_threshold,
                update_interval_days=settings.experience_update_interval_days,
                skill_promoter=skill_promoter,
            )
            components.experience_updater = experience_updater

            # Check if periodic batch update is due
            if settings.experience_auto_extract:
                from datetime import datetime, timedelta, timezone as tz
                last_batch = await experience_store.get_last_batch_update_time()
                interval = timedelta(days=settings.experience_update_interval_days)
                if last_batch is None or (datetime.now(tz.utc) - last_batch) >= interval:
                    logger.info("Experience batch update triggered (periodic)")
                    try:
                        await experience_updater.run()
                        logger.info("Experience batch update completed (periodic)")
                    except Exception as e:
                        logger.warning(f"Periodic experience batch update failed: {e}")

            logger.info(
                f"Experience system initialized "
                f"(dir={settings.experience_dir}, count={experience_store.count()})"
            )
        except Exception as e:
            logger.warning(f"Failed to initialize experience system: {e}")
    
    # 3. Initialize tools
    # ``get_active_workspace`` is a lazy thunk: tools are constructed
    # before the agent exists, but ``execute()`` runs after, so the
    # closure resolves the live workspace at call time.
    def _get_active_workspace() -> Optional[str]:
        if components.agent is None:
            return None
        try:
            return components.agent.context.get_environment_state("active_workspace")
        except Exception:
            return None

    if overrides.tools is not None:
        # Skip default tool construction entirely — an injected tool set
        # replaces the built-ins (no wasted browser/search/shell init).
        tools = list(overrides.tools)
        logger.info(f"Using injected tools override ({len(tools)} tool(s))")
    else:
        tools = initialize_tools(
            browser_context=browser_context,
            settings=settings,
            include_search_tools=include_search_tools,
            llm_client=llm_client,
            get_active_workspace=_get_active_workspace,
        )
    components.tools = tools
    
    # 3.5 Initialize MCP tools
    # When the caller injected an explicit tool set, honor it as the EXACT,
    # complete tool list: skip MCP discovery so the override is deterministic
    # and not silently augmented with external capabilities. Callers wanting
    # MCP alongside custom tools should include MCP tools in their override
    # (or leave ``tools`` unset).
    if overrides.tools is not None:
        logger.info(
            "Skipping MCP tool augmentation because an explicit tools override "
            "was provided (exact tool set)."
        )
        mcp_manager = None
    else:
        mcp_manager = await initialize_mcp(settings)
    if mcp_manager:
        mcp_tools = mcp_manager.get_tools()
        tools.extend(mcp_tools)
        components.mcp_manager = mcp_manager
        logger.info(f"Added {len(mcp_tools)} MCP tool(s) to agent")

        # Register sync shutdown: on abnormal exit paths we can't await
        # the manager's async ``shutdown()`` (the loop may be closed), so
        # the child-process reap at the end of cleanup will catch any
        # stdio subprocess that survives. Flip the initialized flag so
        # the manager's own idempotent shutdown() becomes a no-op.
        def _mcp_sync_cleanup(m=mcp_manager) -> None:
            if getattr(m, "_initialized", False):
                m._initialized = False
        _cleanup.register("mcp-manager", _mcp_sync_cleanup)
    
    # 4. Initialize skill executor
    if overrides.skill_executor is not None:
        skill_executor = overrides.skill_executor
        logger.info("Using injected skill_executor override (skipping default init)")
    else:
        skill_executor = initialize_skill_executor(settings)
    components.skill_executor = skill_executor

    # Give the skill promoter (if any) a registry handle so auto-activate can
    # register a freshly-promoted candidate into the live skill set. The
    # promoter is created earlier (during experience init) when the skill
    # executor does not yet exist, so we wire the registry here.
    if (
        components.experience_updater is not None
        and getattr(components.experience_updater, "_skill_promoter", None) is not None
        and skill_executor is not None
    ):
        try:
            components.experience_updater._skill_promoter._registry = skill_executor.registry
        except Exception:
            logger.debug("Failed to wire registry into skill promoter", exc_info=True)

    # 5. Initialize agent
    agent = initialize_agent(
        llm_client=llm_client,
        tools=tools,
        memory_manager=memory_manager,
        skill_executor=skill_executor,
        settings=settings,
        debug=debug,
        session_id=session_id,
        publish_current_session=publish_current_session,
    )
    components.agent = agent

    _bind_auxiliary_usage_accounting(llm_client, agent)

    # 5.0 Register spine event observers (tracing / eval / replay). These
    # receive every event run_events() yields, read-only.
    for observer in overrides.event_observers:
        try:
            agent.register_event_observer(observer)
        except Exception as e:
            logger.warning(f"Failed to register event observer: {e}")
    if overrides.event_observers:
        logger.info(f"Registered {len(overrides.event_observers)} event observer(s)")
    
    # 5.5 Initialize user preferences
    try:
        from copanion.utils.user_preferences import UserPreferencesManager
        from copanion.tools.preferences import create_preference_tools

        prefs_path = settings.user_preferences_path  # already resolved by resolve_paths()
        prefs_manager = UserPreferencesManager(path=prefs_path)
        components.user_preferences = prefs_manager

        # Register preference tools with agent
        for tool in create_preference_tools(prefs_manager):
            agent.register_tool(tool)

        # Store reference on agent so the system prompt can access saved prefs
        agent._user_preferences = prefs_manager

        logger.info(f"User preferences initialized (path={prefs_path})")
    except Exception as e:
        logger.warning(f"Failed to initialize user preferences: {e}")

    # 5.6 Initialize soul manager + companion tools + companion reflector
    try:
        from copanion.memory.soul import SoulManager
        from copanion.memory.reflection import CompanionReflector
        from copanion.tools.companion import create_companion_tools

        soul_manager = SoulManager(file_base_path=settings.file_base_path)
        components.soul_manager = soul_manager
        agent._soul_manager = soul_manager

        # Attach soul_manager to memory_manager so retrieve_for_context can check it
        if memory_manager is not None:
            memory_manager._soul_manager = soul_manager

        # Always surface a soul.md on disk (like constitution.md) so the
        # user-editable interaction-style dial is available even outside
        # companion mode. The minimal default does NOT enable companion mode.
        soul_manager.ensure_initialized()

        for tool in create_companion_tools(soul_manager, memory_manager):
            agent.register_tool(tool)

        # Relationship rituals (Pillar 5): proactive progress reports
        # and the conflict→apology→repair tool.
        if getattr(settings, "progress_reports_enabled", True):
            try:
                from copanion.core.progress_report import ProgressReporter
                from copanion.tools.progress import ReportProgressTool

                agent._progress_reporter = ProgressReporter(agent)
                agent.register_tool(ReportProgressTool(agent))
                logger.info("Progress reporting active (long-horizon proactive sync)")
            except Exception as e:
                logger.warning(f"Progress reporting setup failed: {e}")
        if getattr(settings, "conflict_repair_enabled", True):
            try:
                from copanion.tools.repair import AcknowledgeAndRepairTool

                agent.register_tool(
                    AcknowledgeAndRepairTool(
                        memory_manager=memory_manager,
                        soul_manager=soul_manager,
                    )
                )
                logger.info("Conflict-repair tool registered (apology + learn)")
            except Exception as e:
                logger.warning(f"Conflict-repair setup failed: {e}")

        # CompanionReflector runs after each episode to extract relationship facts
        if llm_client is not None:
            companion_reflector = CompanionReflector(llm_client=llm_client)
            agent._companion_reflector = companion_reflector

        if soul_manager.is_companion_initialized():
            logger.info(f"Companion soul loaded: {soul_manager.get_path()}")
        else:
            logger.info(
                "Minimal soul.md active (companion mode inactive until "
                "init_companion is called); interaction-style dial available"
            )
    except Exception as e:
        logger.warning(f"Failed to initialize soul manager: {e}")
    # 5.6b Initialize constitution — immutable core-values layer (integrity spine)
    try:
        from copanion.memory.constitution import ConstitutionManager

        constitution_manager = ConstitutionManager(
            file_base_path=settings.file_base_path,
            path=getattr(settings, "constitution_path", None),
            enabled=getattr(settings, "constitution_enabled", True),
        )
        # Best-effort: surface the default file on disk so the user can edit it.
        constitution_manager.ensure_initialized()
        agent._constitution_manager = constitution_manager
        if constitution_manager.enabled:
            logger.info(
                f"Constitution (core-values) active: {constitution_manager.get_path()}"
            )
    except Exception as e:
        logger.warning(f"Failed to initialize constitution manager: {e}")

    # 5.7 Register experience tools and updater with agent
    if components.experience_store is not None:
        try:
            from copanion.tools.experience_tool import create_experience_tools
            for tool in create_experience_tools(components.experience_store):
                agent.register_tool(tool)
            # Attach updater so the counter-based batch trigger works in CLI mode
            if components.experience_updater is not None:
                agent._experience_updater = components.experience_updater
            logger.info("Experience tools registered with agent")
        except Exception as e:
            logger.warning(f"Failed to register experience tools: {e}")

    # 5.8 ACE Talk speaker tools (self-contained; manages its own DB)
    try:
        from copanion.tools.talker_tools import create_talker_tools
        talker_tools = await create_talker_tools(settings, memory_manager)
        for tool in talker_tools:
            agent.register_tool(tool)
        logger.info("Talker tools registered")
    except Exception as e:
        logger.warning(f"Failed to initialize Talker tools: {e}")

    if getattr(settings, "research_viewer_enabled", True):
        from copanion.research.live_viewer import ResearchViews
        agent._research_views = ResearchViews()
        _cleanup.register(f"research-views-{id(agent)}", agent._research_views.close)

    # 6. Initialize scheduler (if enabled)
    if settings.scheduler_enabled:
        try:
            from copanion.scheduler.manager import SchedulerManager
            from copanion.scheduler.tools import create_scheduler_tools
            
            scheduler = SchedulerManager(
                agent=agent,
                store_path=settings.scheduler_store_path,
                check_interval=settings.scheduler_check_interval,
                max_concurrent=settings.scheduler_max_concurrent,
                default_timeout=settings.scheduler_default_timeout,
                default_timing_mode=settings.scheduler_default_timing_mode,
                default_lead=settings.scheduler_deliver_at_default_lead,
                default_timezone=settings.scheduler_timezone,
                stale_threshold=settings.scheduler_stale_threshold,
            )
            components.scheduler = scheduler
            
            # Register scheduler tools with agent
            for tool in create_scheduler_tools(scheduler):
                agent.register_tool(tool)
            
            logger.info("Scheduler initialized (tools registered)")
        except Exception as e:
            logger.error(f"Failed to initialize scheduler: {e}")
    
    return components


async def initialize_channels(
    agent: "Agent",
    settings: "Settings",
) -> Optional["ChannelManager"]:
    """Initialize and start messaging channels (Feishu and Teams).

    Returns ``None`` if no channels are enabled.
    """
    feishu_on = getattr(settings, "feishu_enabled", False)
    teams_on = getattr(settings, "teams_enabled", False)
    if not feishu_on and not teams_on:
        return None

    from copanion.channels.manager import ChannelManager

    manager = ChannelManager(agent=agent, settings=settings)

    if feishu_on:
        try:
            from copanion.channels.feishu.channel import FeishuChannel
            feishu = FeishuChannel(config=settings)
            await manager.register_channel(feishu)
            logger.info("Feishu channel registered")
        except Exception as e:
            logger.error(f"Failed to register Feishu channel: {e}")

    if teams_on:
        try:
            from copanion.channels.teams.channel import TeamsChannel
            teams = TeamsChannel(config=settings)
            await manager.register_channel(teams)
            logger.info("Teams channel registered")
        except Exception as e:
            logger.error(f"Failed to register Teams channel: {e}")

    await manager.start_all()
    return manager


async def create_browser_context(
    headless: bool = True,
    viewport_width: int = 1920,
    viewport_height: int = 1080,
) -> Tuple[Any, Any, Any]:
    """
    Create a Playwright browser context with realistic fingerprint.
    
    Args:
        headless: Run browser in headless mode.
        viewport_width: Browser viewport width.
        viewport_height: Browser viewport height.
        
    Returns:
        Tuple of (playwright, browser, browser_context).
    """
    from playwright.async_api import async_playwright
    from copanion.tools.browser.launcher import chromium_launch_options
    
    playwright = await async_playwright().start()
    browser = await playwright.chromium.launch(
        **chromium_launch_options(
            headless=headless,
            args=[
            '--no-sandbox',
            '--disable-dev-shm-usage',
            '--disable-blink-features=AutomationControlled',
            '--disable-extensions',
            '--disable-plugins',
            # Font rendering for Chinese/CJK characters
            '--font-render-hinting=none',
            '--disable-font-subpixel-positioning',
            '--lang=zh-CN',
            ],
        )
    )

    browser_context = await browser.new_context(
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        viewport={"width": viewport_width, "height": viewport_height},
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        extra_http_headers={
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
    )
    
    logger.info("Browser context created")
    return playwright, browser, browser_context


async def cleanup_browser(playwright: Any, browser: Any, browser_context: Any) -> None:
    """
    Clean up browser resources.
    
    Args:
        playwright: Playwright instance.
        browser: Browser instance.
        browser_context: Browser context instance.
    """
    try:
        if browser_context:
            await browser_context.close()
        if browser:
            await browser.close()
        if playwright:
            await playwright.stop()
        logger.info("Browser resources cleaned up")
    except Exception as e:
        logger.error(f"Error during browser cleanup: {e}")
