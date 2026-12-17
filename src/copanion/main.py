"""Main entry point for Copanion."""

import asyncio
import json
import sys
from typing import Optional

from loguru import logger

from copanion.core.bootstrap import (
    bootstrap_agent,
    create_browser_context,
    cleanup_browser,
)
from copanion.utils.config import get_settings
from copanion.utils.logger import setup_logging


def _record_interrupted_run(
    *,
    task: str,
    json_events: bool,
    output_file: Optional[str],
    reason: str,
) -> None:
    """Best-effort synchronous terminal record for cancellation paths."""
    event = {
        "type": "aborted",
        "success": False,
        "reason": reason,
        "message": "Task interrupted before completion.",
    }
    if json_events:
        try:
            sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        except Exception:
            pass
    if output_file:
        try:
            import os

            os.makedirs(
                os.path.dirname(os.path.abspath(output_file)) or ".",
                exist_ok=True,
            )
            temporary = output_file + ".tmp"
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump({
                    "task": task,
                    "result": "Task interrupted before completion.",
                    "success": False,
                    "reason": reason,
                }, handle, ensure_ascii=False, indent=2)
                handle.flush()
            os.replace(temporary, output_file)
        except Exception:
            pass


async def main(
    task: str,
    debug: bool = False,
    stream: bool = False,
    json_events: bool = False,
    output_file: Optional[str] = None,
    session_id: Optional[str] = None,
    set_current_session: bool = False,
):
    """Run Copanion on a task.

    Args:
        task: Task description
        debug: Enable debug mode
        stream: Enable streaming output mode
        json_events: Emit each event as a single JSON line to stdout (for subprocess IPC)
        output_file: Optional path to write a final-result JSON object to.
            When set, after the agent finishes, a single JSON document
            ``{"task": ..., "result": ..., "success": bool, "steps": int,
            "tool_calls": int, "duration_s": float}`` is written to this
            path. Used by parent agents that launch ``copanion run`` as a
            subprocess and want to parse the outcome without scraping
            stdout. See ``copanion run --output result.json``.
    """
    # Setup logging — in json_events mode, route logs to stderr to keep stdout
    # reserved for the machine-readable JSON event stream.
    settings = get_settings()
    setup_logging(
        level=settings.log_level,
        format_type=settings.log_format,
        log_file=settings.log_file,
        sink=sys.stderr if json_events else None,
    )

    logger.info("Starting Copanion")
    logger.debug(f"Settings: {settings}")

    components = None
    playwright, browser, browser_context = None, None, None
    try:
        # Browser creation is inside the protected execution boundary so a
        # startup cancellation still emits/persists an aborted terminal record.
        if settings.browser_enabled:
            playwright, browser, browser_context = await create_browser_context(
                headless=True,
                viewport_width=1920,
                viewport_height=1080,
            )
        else:
            logger.info(
                "Browser disabled via settings (BROWSER_ENABLED=false) — "
                "skipping Playwright init"
            )

        # Bootstrap agent with all components using shared logic
        components = await bootstrap_agent(
            browser_context=browser_context,
            settings=settings,
            debug=debug,
            include_search_tools=True,
            validate_llm=True,
            session_id=session_id,
            publish_current_session=set_current_session,
        )
        
        if not components.agent:
            # Surface bootstrap failure to the OS-level exit code so
            # wrapper scripts (CI, watchdogs) can detect it. Returning
            # silently produces exit 0 and hides credential / config
            # problems behind a successful-looking process.
            logger.error("Failed to initialize agent")
            sys.exit(1)
        
        agent = components.agent
        if session_id:
            agent.set_session_id(session_id)

        if (
            not json_events
            and not output_file
            and sys.stdout.isatty()
        ):
            from copanion.cli.branding import print_cli_banner
            tool_count = len(getattr(agent, "tools", {}) or {})
            print_cli_banner(
                model=settings.openai_model,
                tool_count=tool_count,
                memory_on=settings.memory_enabled,
            )
            print()

        # Run task
        logger.info(f"Running task: {task} (stream={stream})")
        
        terminal_telemetry = None
        terminal_success = None
        terminal_reason = None
        if json_events or stream:
            if stream and not json_events:
                print("\n" + "=" * 80)
                print("STREAMING MODE - Real-time Progress")
                print("=" * 80 + "\n")
            
            result = None
            async for event in agent.run_stream(task):
                event_type = event.get("type")

                if json_events:
                    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
                    sys.stdout.flush()
                    if event_type in {"final_result", "error", "aborted"}:
                        terminal_success = bool(event.get("success", False))
                        terminal_reason = event.get("reason")
                        terminal_telemetry = event.get("telemetry")
                    if event_type == "final_result":
                        result = event.get("content", "")
                    continue
                
                if event_type == "start":
                    print(f"🚀 Starting task: {event['task'][:100]}...")
                    print()
                elif event_type == "step_start":
                    print(f"\n📍 Step {event['step']}/{event['max_steps']}")
                elif event_type == "thinking":
                    content = event.get("content", "")
                    if content:
                        preview = content[:200] + "..." if len(content) > 200 else content
                        print(f"🤔 Thinking: {preview}")
                elif event_type == "tool_start":
                    print(f"🔧 Executing: {event['tool_name']}")
                    if event.get('tool_input'):
                        input_preview = str(event['tool_input'])[:100]
                        print(f"   Input: {input_preview}")
                elif event_type == "tool_result":
                    status = "✅" if event.get("success") else "❌"
                    print(f"{status} {event['tool_name']} completed")
                elif event_type == "human_response":
                    content = event.get("content", "")
                    if content:
                        print(f"\n{content}\n")
                        reporter = getattr(agent, "_progress_reporter", None)
                        if reporter is not None:
                            reporter.record_delivery(event, status="cli_printed")
                elif event_type == "forcing_continuation":
                    print(f"⚠️  Response incomplete, continuing...")
                elif event_type == "max_steps_reached":
                    print(f"\n⚠️  Max steps ({event['steps']}) reached")
                elif event_type == "final_result":
                    result = event.get("content", "")
                    terminal_success = bool(event.get("success", False))
                    terminal_reason = event.get("reason")
                    terminal_telemetry = event.get("telemetry")
                    print(f"\n" + "=" * 80)
                    label = "COMPLETED" if terminal_success else "STOPPED"
                    print(f"{label} in {event.get('steps', '?')} steps, {event.get('tool_calls', '?')} tool calls")
                    print("=" * 80)
                    print(result)
                    print("=" * 80)
                elif event_type == "error":
                    terminal_success = False
                    terminal_reason = event.get("reason") or "error"
                    terminal_telemetry = event.get("telemetry")
                    print(f"\n❌ Error: {event.get('message', 'Unknown error')}")
                elif event_type == "aborted":
                    terminal_success = False
                    terminal_reason = event.get("reason") or "aborted"
                    terminal_telemetry = event.get("telemetry")
                    result = event.get("message", "Task aborted.")
        else:
            # Normal mode
            run_stream = getattr(agent, "run_stream", None)
            if callable(run_stream):
                result = None
                async for event in run_stream(task):
                    event_type = event.get("type")
                    if event_type == "human_response":
                        content = event.get("content", "")
                        if content:
                            print(f"\n{content}\n")
                            reporter = getattr(agent, "_progress_reporter", None)
                            if reporter is not None:
                                reporter.record_delivery(event, status="cli_printed")
                    elif event_type == "final_result":
                        result = event.get("content", "")
                        terminal_success = bool(event.get("success", False))
                        terminal_reason = event.get("reason")
                        terminal_telemetry = event.get("telemetry")
                    elif event_type == "aborted":
                        result = event.get("message", "Task aborted.")
                        terminal_success = False
                        terminal_reason = event.get("reason") or "aborted"
                        terminal_telemetry = event.get("telemetry")
                    elif event_type == "error":
                        raise RuntimeError(
                            str(event.get("message") or "Agent execution failed")
                        )
                if result is None:
                    raise RuntimeError("Agent execution ended without a final result")
            else:
                result = await agent.run(task)
            try:
                terminal = agent._agent_loop.current_state.terminal_event or {}
                terminal_telemetry = terminal.get("telemetry")
                terminal_success = terminal.get("success")
                terminal_reason = terminal.get("reason")
            except Exception:
                terminal_telemetry = None

            logger.info("Agent run returned final response")
            print("\n" + "=" * 80)
            print("RESULT:")
            print("=" * 80)
            print(result)
            print("=" * 80)

        # Print context summary
        context = agent.get_context()
        final_success = True
        finalization_issue = None
        try:
            state = context.get('state') or {}
            state_is_mapping = hasattr(state, "get")
            final_success = (
                bool(terminal_success)
                if terminal_success is not None
                else bool(state.get("is_completed")) if state_is_mapping else True
            )
        except Exception as e:
            logger.debug(f"Final-success computation skipped after internal error: {e}")

        if json_events:
            sys.stdout.write(json.dumps({
                "type": "context_summary",
                "conversation_messages": len(context['conversation_history']),
                "tool_calls": len(context['action_history']),
                "telemetry": terminal_telemetry,
                "agent_state": context['state'],
            }, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        else:
            print("\nCONTEXT SUMMARY:")
            print(f"- Conversation messages: {len(context['conversation_history'])}")
            print(f"- Tool calls: {len(context['action_history'])}")
            print(f"- Agent state: {context['state']}")

        # When --output PATH is given, also write a single JSON document
        # describing the run so a parent agent that launched this process
        # as a subprocess can parse the outcome cleanly. Stdout may still
        # contain log lines, banners, or streaming events depending on
        # mode; this file is the canonical result.
        if output_file:
            try:
                import os as _os
                _os.makedirs(_os.path.dirname(_os.path.abspath(output_file)) or ".",
                             exist_ok=True)
                with open(output_file, "w", encoding="utf-8") as f:
                    state = context.get('state') or {}
                    json.dump({
                        "task": task,
                        "result": result if result is not None else "",
                        "success": final_success,
                        "reason": terminal_reason,
                        **({"finalization_error": finalization_issue} if finalization_issue else {}),
                        "tool_calls": (
                            terminal_telemetry.get(
                                "parent_model_requested_tool_calls"
                            )
                            if terminal_telemetry
                            else len(context.get('action_history') or [])
                        ),
                        "telemetry": terminal_telemetry,
                        "agent_state": state,
                    }, f, ensure_ascii=False, indent=2, default=str)
                logger.info(f"Wrote result JSON to {output_file}")
            except Exception as e:
                logger.error(f"Failed to write --output {output_file}: {e}")

        # Full history is saved by agent.run/run_stream in context.save_full_history_to_log()
        if finalization_issue:
            sys.exit(2)

    except (KeyboardInterrupt, asyncio.CancelledError):
        _record_interrupted_run(
            task=task,
            json_events=json_events,
            output_file=output_file,
            reason="interrupted",
        )
        raise
    except SystemExit as exc:
        try:
            signal_exit = int(exc.code or 0) >= 128
        except (TypeError, ValueError):
            signal_exit = False
        if signal_exit:
            _record_interrupted_run(
                task=task,
                json_events=json_events,
                output_file=output_file,
                reason="signal_interrupted",
            )
        raise
    except Exception as e:
        logger.error("Agent execution failed: {}", str(e), exc_info=True)
        # When --output is set, still emit a failure record so the
        # parent orchestrator can detect & retry instead of having to
        # parse stderr.
        if output_file:
            try:
                with open(output_file, "w", encoding="utf-8") as f:
                    json.dump({
                        "task": task,
                        "result": None,
                        "success": False,
                        "error": str(e),
                    }, f, ensure_ascii=False, indent=2, default=str)
            except Exception:
                pass
        sys.exit(1)
    finally:
        if components and components.mcp_manager:
            try:
                await components.mcp_manager.shutdown()
            except Exception as e:
                logger.debug(f"MCP manager shutdown in CLI cleanup: {e}")

        # Drain in-flight background jobs (e.g. experience batch updater).
        # CLI run-once mode: the user is already blocked on this command's
        # exit, so a generous timeout (configurable via
        # ``BACKGROUND_DRAIN_TIMEOUT_SECONDS``; default 300s) is preferred
        # to silently dropping the experience write on heavy tasks. Set
        # the setting to 0 for unbounded wait.
        #
        # When ``BACKGROUND_DETACH_AT_EXIT=true`` / ``--detach-background``
        # is set (CLI-only — cleared earlier for --api/--chat/--scheduler
        # modes), the heavy experience updater has already been spawned as
        # a detached child process by ``_post_finalize_task``. The only
        # remaining bg work is fast (memory store + subprocess reaper) and
        # asyncio cleans up safely on exit, so we skip the drain wait
        # entirely.
        if components and components.agent:
            try:
                cli_settings = get_settings()
                if cli_settings.background_detach_at_exit:
                    logger.debug(
                        "background_detach_at_exit set — skipping background-task drain"
                    )
                else:
                    drain_timeout = cli_settings.background_drain_timeout_seconds
                    await components.agent.wait_for_background_tasks(
                        timeout=drain_timeout if drain_timeout > 0 else None
                    )
            except Exception as e:
                logger.debug(f"Background task drain in CLI cleanup: {e}")

        # Cleanup browser using shared logic (no-op when --no-browser
        # skipped Playwright init).
        if playwright is not None:
            await cleanup_browser(playwright, browser, browser_context)


async def _run_scheduler_standalone(debug: bool = False):
    """Run the scheduler in standalone mode (no API server).

    Bootstraps the agent, starts the scheduler background loop,
    and runs until interrupted (Ctrl+C).
    """
    settings = get_settings()
    setup_logging(
        level=settings.log_level,
        format_type=settings.log_format,
        log_file=settings.log_file,
    )

    if not settings.scheduler_enabled:
        logger.warning("Scheduler is not enabled. Set SCHEDULER_ENABLED=true in .env")
        settings.scheduler_enabled = True
        logger.info("Force-enabling scheduler for standalone mode")

    logger.info("Starting scheduler standalone mode...")

    # Bootstrap agent (no browser context needed for scheduler)
    components = await bootstrap_agent(
        settings=settings,
        debug=debug,
        include_search_tools=True,
        validate_llm=True,
    )

    if not components.agent:
        logger.error("Failed to initialize agent")
        sys.exit(1)

    if not components.scheduler:
        logger.error("Scheduler not initialized")
        sys.exit(1)

    # Start scheduler
    await components.scheduler.start()
    logger.info("Scheduler running. Press Ctrl+C to stop.")

    try:
        # Run forever until interrupted
        while True:
            await asyncio.sleep(1)
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Shutting down scheduler...")
    finally:
        await components.scheduler.stop()
        logger.info("Scheduler stopped")


def _build_chat_argv(args) -> list[str]:
    """Build argv list for ``start_chat()`` from legacy argparse Namespace."""
    chat_argv: list[str] = []
    if getattr(args, "debug", False):
        chat_argv.append("--debug")
    if getattr(args, "no_memory", False):
        chat_argv.append("--no-memory")
    if getattr(args, "file_base_path", None):
        chat_argv.extend(["--file-base-path", args.file_base_path])
    if getattr(args, "session_id", None):
        chat_argv.extend(["--session-id", args.session_id])
    if getattr(args, "new_session", False):
        chat_argv.append("--new-session")
    if getattr(args, "set_current_session", False):
        chat_argv.append("--set-current-session")
    return chat_argv


def cli():
    """Command line interface."""
    import argparse

    parser = argparse.ArgumentParser(description="Copanion CLI")
    parser.add_argument("task", nargs="?", help="Task description (not needed for API mode)")
    parser.add_argument("--debug", action="store_true", help="Enable debug mode")
    parser.add_argument("--stream", action="store_true", help="Enable streaming output (show real-time progress)")
    parser.add_argument("--json-events", action="store_true", help="Emit events as JSON lines to stdout (for subprocess IPC)")
    parser.add_argument("--api", action="store_true", help="Start API server")
    parser.add_argument("--scheduler", action="store_true", help="Start scheduler standalone (no API server)")
    parser.add_argument("--host", default=None, help="API server host (default: from .env or 0.0.0.0)")
    parser.add_argument("--port", type=int, default=None, help="API server port (default: from .env/API_PORT or 8000)")
    parser.add_argument("--file-base-path", default=None, help="Base path for agent data (default: from .env/FILE_BASE_PATH or /tmp)")
    parser.add_argument("--no-memory", action="store_true", help="Disable memory system for this run (no loading or storing of memories)")
    parser.add_argument("--no-skills", action="store_true",
                        help="Disable the skill executor for this run (no auto-research / paper-reviewer / etc.). Use for one-shot subagent jobs.")
    parser.add_argument("--no-mcp", action="store_true",
                        help="Disable MCP server connections for this run (skips knowledge-graph / memory MCP and similar). Saves cold-start latency.")
    parser.add_argument("--no-browser", action="store_true",
                        help="Disable browser/Playwright init for this run. Saves ~3-5 s of cold-start latency. Use when the task doesn't need a browser.")
    parser.add_argument("--detach-background", action="store_true",
                        help="CLI ONE-SHOT MODE ONLY. After the final result is printed, spawn the post-run experience-batch updater as a detached subprocess and exit immediately instead of waiting 20-75s for it in-process. Equivalent to BACKGROUND_DETACH_AT_EXIT=true. Has no effect (and is automatically cleared) under --api/--chat — those are long-lived processes that already deliver the result before the batch updater blocks anything. Leave off for batch jobs that need bookkeeping to be durable before the parent process exits.")
    parser.add_argument("--output", default=None, metavar="PATH",
                        help="Write a JSON result file with {task, result, success, tool_calls, agent_state} to PATH after the run. Used by parent agents that launched this as a subprocess.")
    parser.add_argument("--session-id", default=None,
                        help="Bind this CLI/API process to an existing session id")
    parser.add_argument("--new-session", action="store_true",
                        help="Create a new session for this process/job. Does not replace the global current session unless --set-current-session is supplied.")
    parser.add_argument("--set-current-session", action="store_true",
                        help="When used with --new-session or --session-id, make that session the default interactive current session.")
    parser.add_argument("--open-browser", action="store_true", help="Open the default browser to the Web UI once the API server is ready (use with --api)")
    parser.add_argument("--chat", action="store_true", help="Start interactive chat mode (REPL)")

    args = parser.parse_args()

    # Resolve overrides early: CLI flag > env var / .env > hardcoded default
    # This must happen before get_settings() is called elsewhere, so downstream
    # code (bootstrap, server, agent) all see the overridden value.
    import os
    if args.file_base_path is not None:
        os.environ["FILE_BASE_PATH"] = args.file_base_path
    if args.no_memory:
        os.environ["MEMORY_ENABLED"] = "false"
    if args.no_mcp:
        os.environ["MCP_ENABLED"] = "false"
    if args.no_skills:
        os.environ["SKILLS_ENABLED"] = "false"
    if args.no_browser:
        os.environ["BROWSER_ENABLED"] = "false"
    if args.detach_background:
        os.environ["BACKGROUND_DETACH_AT_EXIT"] = "true"

    # ``BACKGROUND_DETACH_AT_EXIT`` is a one-shot CLI optimisation. In
    # API / chat / scheduler mode the process is long-lived (or
    # serves multiple turns), and the experience updater is awaited
    # AFTER the user has already been handed the result — there is
    # nothing to gain by detaching, and detaching would spawn one
    # subprocess per request (API) or per turn (chat). Clear the flag
    # explicitly so an exported env var or stale .env value doesn't
    # silently regress those modes.
    _long_lived_mode = (
        args.api
        or args.chat
        or args.scheduler
        or args.task in (None, "chat")
    )
    if _long_lived_mode and os.environ.pop("BACKGROUND_DETACH_AT_EXIT", None):
        if args.detach_background:
            logger.warning(
                "--detach-background ignored: only meaningful in one-shot "
                "CLI mode (where the parent process exits after the task)."
            )
        else:
            logger.debug(
                "BACKGROUND_DETACH_AT_EXIT cleared for long-lived mode "
                "(api/chat/scheduler) — flag only applies to one-shot CLI runs."
            )

    session_id_override = args.session_id
    # ``--output`` only controls where the result JSON is written; it does not
    # imply a session. A run selects its session explicitly (``--session-id`` /
    # ``--new-session``) or falls back to the current/default session, exactly
    # like a run without ``--output``. Callers that need an isolated session for
    # a one-shot job pass ``--new-session`` themselves.
    if args.new_session:
        from copanion.core.session_runtime import new_session_id
        session_id_override = new_session_id()

    if args.chat:
        # Interactive chat mode — forward relevant flags
        from copanion.cli.chat import start_chat
        start_chat(_build_chat_argv(args))
    elif args.api:
        # Start API server (scheduler auto-starts if scheduler_enabled=True in settings)
        from copanion.api.server import run_server

        # Resolve host/port: CLI flag > env var / .env > hardcoded default
        settings = get_settings()
        host = args.host or settings.api_host
        port = args.port if args.port is not None else settings.api_port

        # Optionally auto-open a browser after the server starts.  We spawn a
        # background thread that polls /health and opens the default browser
        # once it responds — avoids opening too early (before uvicorn binds).
        if args.open_browser:
            import threading, time, urllib.request, webbrowser

            browser_host = "localhost" if host in ("0.0.0.0", "") else host
            url = f"http://{browser_host}:{port}/"

            def _wait_and_open():
                ready = False
                for _ in range(60):  # up to ~30 s
                    try:
                        with urllib.request.urlopen(
                            f"http://{browser_host}:{port}/health", timeout=1
                        ) as r:
                            if r.status == 200:
                                ready = True
                                break
                    except Exception:
                        time.sleep(0.5)
                if not ready:
                    logger.warning(f"Health check never succeeded — skipping browser open")
                    return
                try:
                    webbrowser.open(url)
                    logger.info(f"Opened browser to {url}")
                except Exception as e:
                    logger.warning(f"Could not open browser: {e}")

            threading.Thread(target=_wait_and_open, daemon=True).start()

        logger.info(f"Starting API server on {host}:{port}")
        run_server(host=host, port=port)
    elif args.scheduler:
        # Start scheduler standalone (no API server, no interactive prompt)
        asyncio.run(_run_scheduler_standalone(debug=args.debug))
    else:
        # Run task - require task argument for non-API mode
        if not args.task:
            # No task and no mode flag → launch interactive chat
            from copanion.cli.chat import start_chat
            start_chat(_build_chat_argv(args))
            return
        if args.task == "chat":
            # User ran: python -m copanion.main chat
            from copanion.cli.chat import start_chat
            start_chat(_build_chat_argv(args))
            return
        asyncio.run(main(
            args.task,
            debug=args.debug,
            stream=args.stream,
            json_events=args.json_events,
            output_file=args.output,
            session_id=session_id_override,
            set_current_session=args.set_current_session,
        ))

## how to launch the WebUI: python -m copanion.main --api
if __name__ == "__main__":
    # Top-level crash handler: catch *anything* that slips past
    # the normal exception handlers so we get a traceback in the log.
    # Signal + atexit handlers are installed centrally by
    # copanion.core.cleanup.install(), which bootstrap_agent() calls on
    # every startup. That coordinator runs registered cleanups (MCP,
    # result store, ChromaDB, child-process reap) on SIGTERM / SIGINT /
    # SIGHUP / atexit — a superset of what this module previously did.
    from copanion.core import cleanup as _cleanup
    _cleanup.install()
    sys.excepthook = lambda *a: (logger.error(f"Uncaught exception: {a[1]}", exc_info=a), sys.__excepthook__(*a))
    cli()
