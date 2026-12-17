"""Top-level CLI entry point with subcommand routing.

Dispatches to:
  chat      → interactive REPL  (new)
  resume    → select and restore a saved session
  run       → stateless one-shot task  (existing behaviour)
  serve     → API server  (existing --api)
  scheduler → standalone scheduler  (existing --scheduler)
  version   → print version
"""

import sys


KNOWN_SUBCOMMANDS = {"chat", "resume", "run", "serve", "scheduler", "version", "help"}


def _resolve_subcommand(argv: list[str]) -> str:
    """Determine which subcommand to dispatch to."""
    if len(argv) == 0:
        return "chat"
    if argv[0] in {"-h", "--help"}:
        return "help"
    if argv[0] in KNOWN_SUBCOMMANDS:
        return argv[0]
    # Legacy flag-based modes
    if "--api" in argv:
        return "serve"
    if "--scheduler" in argv:
        return "scheduler"
    if argv[0].startswith("-"):
        # Flags without a task → probably chat with flags
        # But if there's a positional arg later, it's a run
        for a in argv:
            if not a.startswith("-"):
                return "run"
        return "chat"
    # Positional arg that isn't a subcommand → legacy one-shot run
    return "run"


def main() -> None:
    """Entry point installed by ``pyproject.toml`` as ``copanion``."""
    argv = sys.argv[1:]
    subcmd = _resolve_subcommand(argv)

    if subcmd == "chat":
        from copanion.cli.chat import start_chat

        # Strip the "chat" keyword if it was explicit
        chat_argv = argv[1:] if argv and argv[0] == "chat" else argv
        start_chat(chat_argv)

    elif subcmd == "resume":
        from copanion.cli.resume import start_resume

        start_resume(argv[1:])

    elif subcmd == "serve":
        # Translate: copanion serve [args] → main.py --api [args]
        rest = argv[1:] if argv and argv[0] == "serve" else argv
        sys.argv = [sys.argv[0], "--api"] + rest
        _legacy_cli()

    elif subcmd == "scheduler":
        rest = argv[1:] if argv and argv[0] == "scheduler" else argv
        sys.argv = [sys.argv[0], "--scheduler"] + rest
        _legacy_cli()

    elif subcmd == "run":
        # Translate: copanion run "task" → main.py "task"
        rest = argv[1:] if argv and argv[0] == "run" else argv
        sys.argv = [sys.argv[0]] + rest
        _legacy_cli()

    elif subcmd == "version":
        _print_version()

    elif subcmd == "help":
        _print_help()

    else:
        _legacy_cli()


def _legacy_cli() -> None:
    """Delegate to the existing ``main.py:cli()`` for backwards compat."""
    from copanion.main import cli as legacy_cli_func

    legacy_cli_func()


def _print_version() -> None:
    try:
        from importlib.metadata import version

        v = version("copanion")
    except Exception:
        v = "unknown"
    print(f"copanion {v}")


def _print_help() -> None:
        print(
                """usage: copanion [command] [options]

Copanion generalist AI agent

commands:
    chat [prompt ...]   Start the interactive chat REPL (default with no command)
    resume [SESSION_ID] Select a previous session or restore it directly (--last)
    run TASK            Run one task and exit
    serve [options]     Start the API server and WebUI
    scheduler           Start the standalone scheduler
    version             Print the installed version
    help                Show this help message

legacy compatibility:
    copanion TASK       Equivalent to `copanion run TASK`
    copanion --api      Equivalent to `copanion serve`
    copanion --scheduler

Use `python -m copanion.main --help` for the complete legacy flag reference.
"""
        )
