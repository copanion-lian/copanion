"""Interactive REPL orchestrator.

Session-scoped context snapshots resume the effective conversation across
invocations. Workspace/workflow state remains independently persisted.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import sys
import time
from typing import Any

from loguru import logger

from copanion.cli.commands import SlashCommandRegistry
from copanion.cli.commands.base import SlashResult
from copanion.cli.input_handler import InputHandler
from copanion.cli.model_choice import ModelChoice
from copanion.cli.rendering import RendererProtocol, auto_select_renderer
from copanion.cli.turn_executor import execute_turn
from copanion.tools.human_ai_coo.ask_human import ask_human_input_fn_var


# ──────────────────────────────────────────────────────────────────────
# Command-line argument parsing for ``copanion chat``
# ──────────────────────────────────────────────────────────────────────

def _parse_chat_args(argv: list[str]) -> argparse.Namespace:
    return _chat_arg_parser().parse_args(argv)


def _chat_arg_parser(prog: str = "copanion chat", *, resume: bool = False) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=prog, add_help=resume)
    if not resume:
        parser.add_argument("prompt", nargs="*", help="Optional initial prompt")
    parser.add_argument("--exit-after", action="store_true", help="Exit after the first response")
    parser.add_argument("--no-memory", action="store_true", help="Disable memory for this conversation")
    parser.add_argument("--no-mcp", action="store_true", help="Skip MCP initialization")
    parser.add_argument("--no-browser", action="store_true", help="Skip Playwright browser")
    parser.add_argument("--model", default=None, help="Override LLM model")
    parser.add_argument("--stream", action="store_true", default=True, help="Enable streaming (default)")
    parser.add_argument("--no-stream", action="store_true", help="Disable streaming")
    parser.add_argument("--json-events", action="store_true", help="JSONL protocol mode")
    parser.add_argument("--plain", action="store_true", help="Disable colours/panels")
    parser.add_argument("--verbose", action="store_true", help="Show thinking + full tool output")
    parser.add_argument("--multiline", action="store_true", help="Default to multi-line input")
    parser.add_argument("--live-steer", action=argparse.BooleanOptionalAction, default=None,
                        help="Allow mid-turn CLI steering input (default: enabled)")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    parser.add_argument("--file-base-path", default=None, help="Override FILE_BASE_PATH")
    if not resume:
        parser.add_argument("--session-id", default=None, help="Bind chat to an existing session id")
        parser.add_argument("--new-session", action="store_true", help="Create a new chat session")
    parser.add_argument("--set-current-session", action="store_true", help="Make this chat session the global current session")
    # Hydration: replay recent task logs into context on startup
    parser.add_argument("--no-hydrate", action="store_true",
                        help="Skip legacy task-log hydration (session snapshots still resume)")
    parser.add_argument("--hydrate-turns", type=int, default=None,
                        help="Max turns to hydrate from task logs (default: 20)")
    return parser


def _chat_console_log_config(debug: bool) -> tuple[str, Any]:
    """Return interactive chat console log level and sink.

    Normal chat mode keeps backend records out of the terminal. User-facing
    errors are rendered by the CLI event renderer; full diagnostics remain in
    the log file. Debug mode intentionally restores chatty console logging.
    """
    if debug:
        return "DEBUG", None  # stdout; debug mode shows everything
    return "CRITICAL", False


# ──────────────────────────────────────────────────────────────────────
# Command registration
# ──────────────────────────────────────────────────────────────────────

def _build_command_registry() -> SlashCommandRegistry:
    """Register all built-in slash commands."""
    from copanion.cli.commands.lifecycle_cmds import (
        ExitCommand, ClearCommand, ResetCommand, NewSessionCommand,
        HistoryCommand, SaveCommand,
    )
    from copanion.cli.commands.display_cmds import (
        HelpCommand, VerboseCommand, DebugCommand, MultilineCommand,
        ContextCommand, EnvCommand, VersionCommand,
    )
    from copanion.cli.commands.agent_cmds import (
        ModelCommand, EffortCommand, ToolsCommand, SkillsCommand, MemoryCommand,
        McpCommand,
    )
    from copanion.cli.commands.edit_cmds import RetryCommand, RewindCommand, CopyCommand, SideQuestionCommand
    from copanion.cli.commands.file_cmds import OpenCommand, RevealCommand

    registry = SlashCommandRegistry()
    for cmd_cls in [
        ExitCommand, ClearCommand, ResetCommand, NewSessionCommand,
        HistoryCommand, SaveCommand,
        HelpCommand, VerboseCommand, DebugCommand, MultilineCommand,
        ContextCommand, EnvCommand, VersionCommand,
        ModelCommand, EffortCommand, ToolsCommand, SkillsCommand, MemoryCommand,
        McpCommand,
        RetryCommand, RewindCommand, CopyCommand, SideQuestionCommand,
        OpenCommand, RevealCommand,
    ]:
        registry.register(cmd_cls())
    return registry


# ──────────────────────────────────────────────────────────────────────
# REPL class
# ──────────────────────────────────────────────────────────────────────

class ChatREPL:
    """Interactive CLI REPL orchestrator."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.agent: Any = None
        self.components: Any = None
        self.renderer: RendererProtocol = None  # type: ignore[assignment]
        self.command_registry: SlashCommandRegistry = None  # type: ignore[assignment]
        self.input_handler: InputHandler = None  # type: ignore[assignment]
        self.model_choice: ModelChoice | None = None
        self.current_turn: int = 0
        self.total_tool_calls: int = 0
        self._cancel_event = asyncio.Event()
        self._last_user_input: str | None = None
        self._retry_input: str | None = None
        # What was typed, by what was sent, where @path references differ.
        self.typed_as: dict[str, str] = {}
        self._active_turn_task: asyncio.Task | None = None
        self._prompt_task: asyncio.Task | None = None
        # The ask_human question the next line typed answers, and the lock
        # that keeps a second one (from a subagent) waiting for its turn.
        self._question: asyncio.Future[str] | None = None
        self._question_lock = asyncio.Lock()

    def _supports_live_steer_prompt(self) -> bool:
        """Return whether this terminal can accept steering mid-turn."""
        live_steer = os.environ.get("COPANION_CLI_LIVE_STEER", "").strip().lower()
        enabled = self.args.live_steer
        if enabled is None:
            enabled = live_steer not in {"0", "false", "no", "off"}
        if not enabled:
            return False
        return (
            not self.args.json_events
            and sys.stdin.isatty()
            and sys.stdout.isatty()
            and self.input_handler is not None
        )

    # ── lifecycle ────────────────────────────────────────────────────

    async def run(self) -> None:
        """Full lifecycle: bootstrap → banner → loop → shutdown."""
        try:
            await self._bootstrap()
            self._print_banner()

            # If an initial prompt was given on the command line, run it first
            initial = " ".join(self.args.prompt) if self.args.prompt else None
            if initial:
                await self._run_turn(initial)
                if self.args.exit_after:
                    return

            await self._turn_loop()
        except KeyboardInterrupt:
            pass
        finally:
            await self._shutdown()

    async def _bootstrap(self) -> None:
        """Initialize agent via the existing ``bootstrap_agent()``."""
        from copanion.core.bootstrap import bootstrap_agent, create_browser_context
        from copanion.utils.config import get_settings
        from copanion.utils.logger import setup_logging

        # Apply overrides before settings are loaded
        if self.args.file_base_path:
            os.environ["FILE_BASE_PATH"] = self.args.file_base_path
        if self.args.model:
            os.environ["OPENAI_MODEL"] = self.args.model
        if self.args.no_memory:
            os.environ["MEMORY_ENABLED"] = "false"

        settings = get_settings()
        session_id_override = self.args.session_id
        if self.args.new_session:
            from copanion.core.session_runtime import new_session_id
            session_id_override = new_session_id()

        # In interactive chat mode:
        # 1. Normal mode disables the console log sink entirely. Tool
        #    failures are ordinary agent recovery signals and are rendered
        #    through the CLI event stream; raw backend log records go to
        #    the file.
        # 2. Debug mode opts back into console logs for developer diagnosis.
        console_level, log_sink = _chat_console_log_config(self.args.debug)

        setup_logging(
            level=console_level,
            format_type=settings.log_format,
            log_file=settings.log_file,
            sink=log_sink,
            file_level="DEBUG" if self.args.debug else settings.log_level,
        )

        # EntraID pre-flight — check Azure login before spending time on
        # bootstrap.  Mirrors the check in linux/launch.sh and
        # windows/launch.bat so users who run `copanion chat` directly
        # (without the launcher) don't hit 401 mid-conversation.
        if settings.api_type.lower() == "entraid":
            self._check_entraid_login()

        startup_animation = None
        if not self.args.json_events and not self.args.debug:
            from copanion.cli.branding import StartupLogoAnimation
            startup_animation = StartupLogoAnimation()
            startup_animation.start()

        try:
            # Browser context (optional)
            playwright = browser = browser_context = None
            if not self.args.no_browser:
                try:
                    playwright, browser, browser_context = await create_browser_context(
                        headless=True,
                        viewport_width=settings.browser_viewport_width,
                        viewport_height=settings.browser_viewport_height,
                    )
                    self._playwright = playwright
                    self._browser = browser
                    self._browser_context = browser_context
                except Exception as e:
                    logger.debug(f"Browser init skipped: {e}")

            # Suppress child-process stderr noise during bootstrap (e.g.
            # "Knowledge Graph MCP Server running on stdio") — it confuses
            # interactive users.  We redirect fd 2 at the OS level to catch
            # subprocess output.  Restore after bootstrap completes.
            _saved_stderr_fd = None
            if not self.args.debug:
                _saved_stderr_fd = os.dup(2)
                _devnull_fd = os.open(os.devnull, os.O_WRONLY)
                os.dup2(_devnull_fd, 2)
                os.close(_devnull_fd)

            try:
                self.components = await bootstrap_agent(
                    browser_context=browser_context,
                    settings=settings,
                    debug=self.args.debug,
                    include_search_tools=True,
                    validate_llm=True,
                    session_id=session_id_override,
                    publish_current_session=bool(
                        session_id_override
                        and self.args.set_current_session
                    ),
                )
            finally:
                if _saved_stderr_fd is not None:
                    os.dup2(_saved_stderr_fd, 2)
                    os.close(_saved_stderr_fd)
        finally:
            if startup_animation is not None:
                startup_animation.stop(clear=True)

        if not self.components.agent:
            print("Error: Failed to initialize agent. Check your .env configuration.", file=sys.stderr)
            sys.exit(1)

        self.agent = self.components.agent
        if session_id_override:
            self.agent.set_session_id(session_id_override)
        self.agent.context.channel_info = {
            "channel": "cli",
            "delivery": "local_paths",
            "supports_open": "true",
            "supports_reveal": "true",
        }

        # Start the scheduler background loop so scheduled tasks actually
        # fire.  In API mode this is done by the server; CLI must do it too.
        if self.components.scheduler:
            await self.components.scheduler.start()
            # Register CLI delivery callback so scheduled results print to
            # the terminal (the scheduler otherwise has no way to reach the
            # REPL — WebSocket/channel paths don't apply here).
            if hasattr(self.components.scheduler, "delivery"):
                self.components.scheduler.delivery.cli_callback = self._on_scheduled_result

        # Hydrate context from recent task logs so the agent "remembers"
        # verbatim turns from the last invocation.
        if (not getattr(self.args, "no_hydrate", False)
                and not self.agent.context.snapshot_restored
                and not self.args.new_session):
            from copanion.cli.hydration import hydrate_context_from_logs
            max_turns = getattr(self.args, "hydrate_turns", None) or 20
            self._hydrated_turns = hydrate_context_from_logs(
                self.agent,
                settings.file_base_path,
                max_turns=max_turns,
                session_id=self.agent._session_id,
            )
        else:
            self._hydrated_turns = 0

        # CLI-specific init
        self.renderer = auto_select_renderer(
            plain=self.args.plain,
            verbose=self.args.verbose,
            json_events=self.args.json_events,
        )
        self.command_registry = _build_command_registry()
        self.model_choice = ModelChoice(self.agent.llm_client)

        from copanion.cli.completers import build_completer
        self.input_handler = InputHandler(
            history_file=os.environ.get("CLI_HISTORY_FILE", "~/.copanion/history"),
            multiline=self.args.multiline,
            completer=build_completer(self.command_registry, self._slash_context),
            completes_argument=self.command_registry.completes_argument,
        )
        if self._supports_live_steer_prompt() and hasattr(self.renderer, "enable_prompt_status"):
            self.renderer.enable_prompt_status()
            self.input_handler.status_provider = self.renderer.prompt_status


    @staticmethod
    def _check_entraid_login() -> None:
        """Check if the user is logged in to Azure (for EntraID auth).

        If ``az account show`` fails, offer to run ``az login``.
        Mirrors the check in ``linux/launch.sh`` / ``windows/launch.bat``.
        """
        import shutil
        import subprocess as _sp

        az_path = shutil.which("az")
        if not az_path:
            print(
                "\n  [WARN] API_TYPE=EntraID but 'az' command was not found.\n"
                "         Install the Azure CLI: https://aka.ms/InstallAzureCLIDeb\n",
                file=sys.stderr,
            )
            return

        try:
            _sp.run([az_path, "account", "show"],
                    stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, timeout=10, check=True)
            # Logged in — nothing to do
        except (_sp.CalledProcessError, _sp.TimeoutExpired):
            print("\n  API_TYPE=EntraID requires an Azure login.")
            try:
                answer = input("  Run 'az login' now? [Y/n] ").strip().lower()
            except EOFError:
                answer = "n"
            if answer in ("", "y", "yes"):
                ret = _sp.call([az_path, "login"])
                if ret != 0:
                    print(
                        "\n  [ERROR] az login failed. The agent may not authenticate.\n",
                        file=sys.stderr,
                    )
            else:
                print(
                    "  Skipped. You may encounter 401 errors.\n",
                    file=sys.stderr,
                )

    def _print_banner(self) -> None:
        if self.args.json_events:
            return

        from copanion.utils.config import get_settings
        settings = get_settings()
        tool_count = len(getattr(self.agent, "tools", {}))
        memory_on = settings.memory_enabled and not self.args.no_memory
        skill_count = 0
        if self.components and self.components.skill_executor:
            registry = getattr(self.components.skill_executor, "registry", None)
            if registry:
                skill_count = len(getattr(registry, "skills", {}))
        # Clear the host terminal (and scrollback) so the chat REPL
        # feels like a dedicated console instead of a continuation of
        # whatever shell history was on screen. No-op under non-TTY
        # paths (plain renderer / piped output).
        self.renderer.clear_screen()
        self.renderer.render_banner(settings.openai_model, tool_count, memory_on, skill_count)
        if getattr(self.agent.context, "snapshot_restored", False):
            self.renderer.render_slash_result(
                f"  ↻ Resumed session {self.agent._session_id} "
                f"({len(self.agent.context.conversation_history)} context messages)"
            )
        # Show legacy hydration status
        hydrated = getattr(self, "_hydrated_turns", 0)
        if hydrated > 0:
            self.renderer.render_slash_result(
                f"  ↻ Hydrated {hydrated} recent turns from task logs"
            )
        if getattr(self.agent.context, "snapshot_restored", False) or hydrated > 0:
            from copanion.cli.history import render_dialogue

            render_dialogue(self.agent.context, self.renderer, turns=20)

    # ── turn loop ────────────────────────────────────────────────────

    async def _turn_loop(self) -> None:
        """Main REPL loop: read → dispatch → render.

        Ctrl+C behavior:
        - During a turn: cancels the in-flight task, returns to prompt
        - At the idle prompt: exits the agent
        """
        while True:
            try:
                # Check for retry from /retry command
                if self._retry_input:
                    user_input = self._retry_input
                    self._retry_input = None
                else:
                    prompt_text = self._format_input_prompt()
                    user_input = await self._next_prompt_input(prompt_text)
            except EOFError:
                break  # Ctrl+D
            except KeyboardInterrupt:
                break  # Ctrl+C at idle prompt → exit

            if not user_input.strip():
                continue

            stripped = user_input.strip()
            if stripped.startswith("/") and self.command_registry.is_known_command(stripped):
                result = await self._dispatch_slash(stripped)
                if result.should_exit:
                    break
                continue

            await self._run_turn(user_input)

            if self.args.exit_after:
                break

    def _format_input_prompt(self) -> str:
        """Use the same decorated composer while idle and while working."""
        from copanion.utils.config import get_settings
        settings = get_settings()
        return self.renderer.format_prompt(
            settings.openai_model,
            len(getattr(self.agent, "tools", {})),
            settings.memory_enabled and not self.args.no_memory,
        )

    def _spinner_stop(self) -> None:
        """Stop the renderer's spinner (if any) — safe to call from signal handler."""
        if self.renderer and hasattr(self.renderer, "_spinner"):
            try:
                self.renderer._spinner.stop(erase=True)
            except Exception:
                pass

    async def _read_prompt_input(self, prompt_text: str) -> str:
        """Read prompt input while keeping async console output prompt-safe."""
        from prompt_toolkit.patch_stdout import patch_stdout

        with patch_stdout(raw=True):
            return await self.input_handler.read_input(prompt_text)

    async def _next_prompt_input(self, prompt_text: str) -> str:
        """Keep the active input (including its draft) across turn completion."""
        if self._prompt_task is None:
            async def read():
                # KeyboardInterrupt must be handled inside the child task;
                # otherwise asyncio propagates it out of the entire REPL.
                try:
                    return await self._read_prompt_input(prompt_text)
                except KeyboardInterrupt as exc:
                    return exc

            self._prompt_task = asyncio.create_task(read())
        task = self._prompt_task
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            # The live steering consumer ends with the turn, but the prompt
            # belongs to the REPL. The idle loop will pick up the same read.
            raise
        except BaseException:
            self._prompt_task = None
            raise
        else:
            self._prompt_task = None
            if isinstance(result, KeyboardInterrupt):
                raise result
            return result

    async def _ask_human(self, question: str) -> str:
        """Show the agent's question and return the next line typed.

        The prompt stays open while a turn runs, so a second reader on stdin
        would lose the answer to it.
        """
        async with self._question_lock:
            self._question = asyncio.get_running_loop().create_future()
            try:
                self.renderer.render_question(question)
                return await self._question
            finally:
                self._question = None

    async def _live_steer_prompt_loop(self, done: asyncio.Event) -> None:
        """Accept live steering input while a turn is running.

        This is intentionally line-oriented. The normal idle prompt remains
        responsible for full slash-command handling; during a running task we
        only need two generic actions: queue steering or abort the task.
        """
        if done.is_set():
            return
        while not done.is_set():
            try:
                raw = await self._next_prompt_input(self._format_input_prompt())
            except asyncio.CancelledError:
                raise
            except EOFError:
                # Ctrl-D: no answer to an open question. Go on reading, or a
                # later question could not be answered. The pause is for a
                # terminal that is gone and ends every read at once.
                if self._question is not None and not self._question.done():
                    self._question.set_exception(EOFError("no answer was given"))
                await asyncio.sleep(0.1)
                continue
            except KeyboardInterrupt:
                self._cancel_event.set()
                self.agent.abort()
                if self._active_turn_task is not None:
                    self._active_turn_task.cancel()
                return
            text = (raw or "").strip()
            if not text:
                continue
            lowered = text.lower()
            if lowered in {"/abort", "/stop", "/cancel"}:
                self._cancel_event.set()
                self.agent.abort()
                self._spinner_stop()
                if self._active_turn_task is not None:
                    self._active_turn_task.cancel()
                self.renderer.render_slash_result(
                    "  ⚠ Stop requested from live steer prompt."
                )
                continue
            if self._question is not None and not self._question.done():
                self._question.set_result(text)
                self.renderer.render_slash_result("  ↪ Answer sent.")
                continue
            if text.startswith("/") and self.command_registry.works_while_running(text):
                await self._dispatch_slash(text)
                continue
            if text.startswith("/") and self.command_registry.is_known_command(text):
                # Meant for the CLI, not for the model.
                self.renderer.render_slash_result(
                    f"  {text.split()[0]} works once the task is done. /stop ends it now."
                )
                continue
            try:
                self.agent.steer(text, source="cli")
                self.renderer.render_slash_result("  ↪ Steer queued.")
            except Exception as exc:
                self.renderer.render_slash_result(f"  Could not queue steer: {exc}", True)

    async def _run_turn(self, user_input: str) -> None:
        """Execute a single agent turn."""
        self.agent.context.channel_info = {
            "channel": "cli",
            "delivery": "local_paths",
            "supports_open": "true",
            "supports_reveal": "true",
        }
        # Expand @path references before sending to the agent
        from copanion.cli.at_path import expand_at_paths
        typed = user_input
        user_input, path_count = expand_at_paths(user_input)
        if path_count:
            self.typed_as[user_input] = typed
            self.renderer.render_slash_result(f"  📎 Expanded {path_count} file reference(s)")

        self.current_turn += 1
        self._last_user_input = user_input
        self._cancel_event.clear()
        turn_tool_calls = 0
        turn_steps = 0
        start_time = time.time()
        cancelled = False
        steer_done = asyncio.Event()
        steer_task: asyncio.Task | None = None
        ask_token = None
        self._active_turn_task = asyncio.current_task()

        # Install Ctrl-C handler for this turn.
        # Signal the agent first so tool orchestration can stop cooperatively,
        # then cancel the REPL turn task so Ctrl-C returns control promptly
        # even if the agent is waiting inside a long model/tool call.
        original_handler = signal.getsignal(signal.SIGINT)
        loop = asyncio.get_running_loop()

        def _cancel_handler(signum, frame):
            nonlocal cancelled
            if not cancelled:
                cancelled = True
                self._cancel_event.set()
                self.agent.abort()
                # Immediate visual feedback
                self._spinner_stop()
                if not self._supports_live_steer_prompt():
                    sys.stdout.write("\r\033[K")
                    sys.stdout.flush()
                self.renderer.render_slash_result("  ⚠ Cancelling… (waiting for current action)")
                active = self._active_turn_task
                if active is not None:
                    loop.call_soon_threadsafe(active.cancel)

        try:
            signal.signal(signal.SIGINT, _cancel_handler)
            if self._supports_live_steer_prompt():
                ask_token = ask_human_input_fn_var.set(self._ask_human)
                steer_task = asyncio.create_task(
                    self._live_steer_prompt_loop(steer_done)
                )

            # Start an immediate spinner so the user gets feedback even
            # before the first event arrives from agent.run_stream().
            # The renderer takes over the spinner label on the first
            # 'start' / 'step_start' / 'tool_start' event.
            if self.renderer and hasattr(self.renderer, "_redraw_ephemeral"):
                try:
                    self.renderer._redraw_ephemeral("preparing", "…")
                except Exception:
                    pass

            async for event in execute_turn(
                self.agent,
                user_input,
                self._cancel_event,
                reasoning_effort=self.model_choice.run_effort() if self.model_choice else None,
                context_settings=self.model_choice.run_context() if self.model_choice else None,
            ):
                etype = event.get("type", "")

                # Enrich plan_task results with the agent's live plan data
                if etype == "tool_result" and event.get("tool_name") == "plan_task":
                    plan = getattr(self.agent, "_current_plan", None)
                    if plan:
                        event = dict(event)
                        event["_plan_render"] = plan.render()
                        event["_plan_progress"] = plan.progress_summary()
                        event["_plan_goal"] = plan.goal
                if etype == "tool_result":
                    skill_executor = getattr(self.agent, "skill_executor", None)
                    workflow_context = ""
                    workflow_status = {}
                    if skill_executor is not None:
                        get_workflow_status = getattr(
                            skill_executor, "get_active_workflow_status", None
                        )
                        if callable(get_workflow_status):
                            try:
                                workflow_status = get_workflow_status() or {}
                            except Exception:
                                workflow_status = {}
                        get_workflow_context = getattr(
                            skill_executor, "get_active_workflow_context", None
                        )
                        if callable(get_workflow_context):
                            try:
                                workflow_context = get_workflow_context() or ""
                            except Exception:
                                workflow_context = ""
                    if workflow_status or workflow_context:
                        event = dict(event)
                    if workflow_status:
                        event["_workflow_status"] = workflow_status
                    if workflow_context:
                        event["_workflow_render"] = workflow_context

                # Handle the agent's own abort event
                if etype == "aborted":
                    self.renderer.render_cancelled()
                    break

                self.renderer.render_event(event)
                if etype == "tool_result":
                    turn_tool_calls += 1
                elif etype == "step_start":
                    turn_steps = event.get("step", turn_steps)

        except asyncio.CancelledError:
            cancelled = True
            self._cancel_event.set()
            self.agent.abort()
            self.renderer.render_cancelled()
        except Exception as e:
            if not cancelled:
                self.renderer.render_error(e)
                logger.error(f"Turn error: {e}", exc_info=True)
        finally:
            if ask_token is not None:
                ask_human_input_fn_var.reset(ask_token)
            steer_done.set()
            if steer_task is not None:
                steer_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await steer_task
            signal.signal(signal.SIGINT, original_handler)
            # Ensure abort flag is reset so the agent works on the next turn
            self.agent.reset_abort()
            self._active_turn_task = None

        duration = time.time() - start_time
        self.total_tool_calls += turn_tool_calls

        # Token estimates (rough)
        tokens_in = tokens_out = 0
        if hasattr(self.agent, "_last_token_usage"):
            usage = self.agent._last_token_usage or {}
            tokens_in = usage.get("prompt_tokens", 0)
            tokens_out = usage.get("completion_tokens", 0)

        self.renderer.render_turn_summary(turn_steps, turn_tool_calls, duration, tokens_in, tokens_out)

    def _on_scheduled_result(self, task_name: str, result: str) -> None:
        """Callback invoked by the scheduler when a task completes.

        Prints the result to the terminal so the user sees it, even if
        they're sitting at an idle prompt.
        """
        if not self.renderer:
            return
        import sys
        # Print a visible notification above the prompt
        sys.stdout.write("\n")
        self.renderer.render_slash_result(f"  ⏰ Scheduled task completed: {task_name}")
        if result:
            preview = result[:500] + "…" if len(result) > 500 else result
            self.renderer.render_slash_result(f"  {preview}")
        sys.stdout.write("\n")
        sys.stdout.flush()

    def _slash_context(self) -> dict[str, Any]:
        """What slash commands and their completions can reach."""
        return {
            "agent": self.agent,
            "model_choice": self.model_choice,
            "components": self.components,
            "renderer": self.renderer,
            "command_registry": self.command_registry,
            "input_handler": self.input_handler,
            "repl": self,
            "debug": self.args.debug,
            "memory_manager": getattr(self.components, "memory_manager", None) if self.components else None,
            "skill_executor": getattr(self.components, "skill_executor", None) if self.components else None,
            "mcp_manager": getattr(self.components, "mcp_manager", None) if self.components else None,
        }

    async def _dispatch_slash(self, raw: str) -> SlashResult:
        """Run a slash command and render the result."""
        result = await self.command_registry.dispatch(raw, self._slash_context())
        if result.text:
            self.renderer.render_slash_result(result.text, result.is_error)
        return result

    # ── shutdown ─────────────────────────────────────────────────────

    async def _shutdown(self) -> None:
        """Clean up resources. Memory persists automatically via ChromaDB."""
        if self._prompt_task is not None:
            self._prompt_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, EOFError, KeyboardInterrupt):
                await self._prompt_task
            self._prompt_task = None
        if self.renderer:
            self.renderer.render_goodbye(self.current_turn, self.total_tool_calls)

        if self.components:
            if getattr(self.components, "mcp_manager", None):
                try:
                    await self.components.mcp_manager.shutdown()
                except Exception as e:
                    logger.debug(f"MCP shutdown: {e}")

            if getattr(self.components, "scheduler", None):
                try:
                    await self.components.scheduler.stop()
                except Exception as e:
                    logger.debug(f"Scheduler shutdown: {e}")

            # Drain in-flight background jobs (e.g. experience batch updater
            # spawned by `_finalize_task`). Configurable via
            # ``BACKGROUND_DRAIN_TIMEOUT_SECONDS`` (default 300s); set to
            # 0 for unbounded wait. Default is generous enough to absorb
            # heavy auto-research extractions without dropping writes.
            if getattr(self.components, "agent", None):
                try:
                    from copanion.utils.config import get_settings
                    drain_timeout = get_settings().background_drain_timeout_seconds
                    await self.components.agent.wait_for_background_tasks(
                        timeout=drain_timeout if drain_timeout > 0 else None
                    )
                except Exception as e:
                    logger.debug(f"Background task drain: {e}")

        # Browser cleanup
        try:
            from copanion.core.bootstrap import cleanup_browser
            playwright = getattr(self, "_playwright", None)
            browser = getattr(self, "_browser", None)
            browser_ctx = getattr(self, "_browser_context", None)
            if any([playwright, browser, browser_ctx]):
                await cleanup_browser(playwright, browser, browser_ctx)
        except Exception as e:
            logger.debug(f"Browser cleanup: {e}")


# ──────────────────────────────────────────────────────────────────────
# Public entry point
# ──────────────────────────────────────────────────────────────────────

def start_chat(argv: list[str] | None = None, *, args: argparse.Namespace | None = None) -> None:
    """Parse args and launch the async REPL."""
    args = args if args is not None else _parse_chat_args(argv or [])
    repl = ChatREPL(args)

    # Windows-only: silence harmless `Exception ignored in __del__` traces
    # from asyncio's ProactorEventLoop. Subprocess transports for
    # Playwright / MCP stdio are GC'd after `asyncio.run` closes the loop;
    # their `__del__` then calls `repr()` on a closed pipe and surfaces
    # `ValueError: I/O operation on closed pipe`. The program has already
    # exited cleanly at that point — these traces are pure noise.
    # See CPython issues gh-88050 / gh-100750.
    if sys.platform == "win32":
        def _silence_pipe_unraisable(unraisable, /):
            exc = unraisable.exc_value
            if isinstance(exc, ValueError) and "closed pipe" in str(exc):
                return  # swallow
            # Anything else: keep default behaviour
            sys.__unraisablehook__(unraisable)

        sys.unraisablehook = _silence_pipe_unraisable

    try:
        asyncio.run(repl.run())
    except KeyboardInterrupt:
        pass
