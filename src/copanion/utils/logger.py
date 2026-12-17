"""Logging setup."""

import sys
from typing import Optional

from loguru import logger


def _ensure_utf8_console() -> None:
    """Force stdout/stderr to UTF-8 with a `replace` error handler.

    On Windows the default console encoding is cp1252 (or cp936/cp950
    on CJK locales); emoji and other BMP+ characters in log messages
    crash with `'charmap' codec can't encode character '\\U0001f604'`.
    Observed in scheduler `_run_loop` when a scheduled task delivered
    a joke containing 😄. Calling reconfigure with errors='replace'
    swaps any unencodable characters for the U+FFFD replacement
    character instead of raising, which keeps the agent alive while
    still showing the full message in any UTF-8-capable consumer.

    Idempotent and safe across platforms; on POSIX where stdout is
    already UTF-8 it's a no-op.
    """
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            # Some redirected streams (test runners, pytest capture,
            # IDE consoles) don't support reconfigure — skip silently.
            pass


def setup_logging(
    level: str = "INFO",
    format_type: str = "json",
    log_file: Optional[str] = None,
    sink=None,
    file_level: Optional[str] = None,
) -> None:
    """Setup logging configuration.

    Args:
        level: Log level for console output
        format_type: Log format (json or text)
        log_file: Optional log file path
        sink: Output stream for console logging (default: sys.stdout).
            Pass ``False`` to disable console logging while keeping file logs.
        file_level: Log level for file output (default: same as ``level``)
    """
    # Make stdout/stderr UTF-8 capable BEFORE attaching loguru sinks.
    # See `_ensure_utf8_console` for rationale.
    _ensure_utf8_console()

    # Remove default handler
    logger.remove()

    # Add console handler
    if format_type == "json":
        log_format = (
            "<green>{time:YYYY-MM-DD HH:mm:ss.SSS ZZ}</green> | "
            "<level>{level: <8}</level> | "
            "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
            "<level>{message}</level>"
        )
    else:
        log_format = (
            "<green>{time:YYYY-MM-DD HH:mm:ss.SSS ZZ}</green> | "
            "<level>{level: <8}</level> | "
            "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
            "<level>{message}</level>"
        )

    if sink is not False:
        logger.add(
            sink or sys.stdout,
            format=log_format,
            level=level,
            colorize=True,
        )

    # Add file handler if specified
    if log_file:
        # Daily-rolled log files so a single file does not balloon
        # forever. The previous setup wrote everything to one
        # ``copanion.log`` with size-based rotation (500 MB chunks),
        # which for long-lived agent installs accumulates many GB and
        # makes any individual file too big to grep / tail.
        #
        # We rewrite a path like ``.../logs/copanion.log`` to
        # ``.../logs/copanion.{time:YYYY-MM-DD}.log``. Loguru
        # substitutes the ``{time}`` token at sink-creation AND on
        # every rotation, so each calendar day gets its own file:
        #   .../logs/copanion.2026-05-17.log
        #   .../logs/copanion.2026-05-18.log
        # ``rotation="00:00"`` rolls at local midnight; ``retention``
        # is in days because each file IS a day.
        #
        # Custom user-supplied paths that already contain ``{time}``
        # (or any loguru token) are passed through unchanged, so
        # advanced users can override the naming scheme via the
        # ``LOG_FILE`` env var.
        from pathlib import Path as _Path

        log_path = str(log_file)
        if "{time" not in log_path and "{name" not in log_path:
            p = _Path(log_path)
            stem = p.stem  # e.g. "copanion"
            suffix = p.suffix or ".log"  # e.g. ".log"
            log_path = str(p.with_name(f"{stem}.{{time:YYYY-MM-DD}}{suffix}"))

        logger.add(
            log_path,
            format=log_format,
            level=file_level or level,
            rotation="00:00",     # roll at local midnight
            retention="30 days",  # keep 30 daily files
            encoding="utf-8",
        )


def get_logger(name: str):
    """Get logger instance.

    Args:
        name: Logger name

    Returns:
        Logger instance
    """
    return logger.bind(name=name)
