"""Terminal branding helpers for Copanion.

The WebUI uses PNG logo assets, but CLI surfaces need a representation
that survives SSH, logs, old terminals, and CI.  This module provides a
small Unicode mark with ASCII fallback and optional ANSI color.
"""

from __future__ import annotations

import locale
import os
import re
import sys
import threading
from typing import Iterable, TextIO


COPANION_LOGO_UNICODE: tuple[str, ...] = (
    "⢀⡴⠛⠻⣦⡀⢀⣴⠿⠛⢦⡀",
    "⣿⡄  ⠘⡇⢼⠃  ⢠⣿",
    "⠈⠻⠶⠤⠄⠁⠈⠠⠤⠶⠟⠁",
    "⢀⣴⠶⠓⠂⡀⢀⠔⠚⠶⣦⡀",
    "⣿⠃  ⢠⡗⢺⡄  ⠘⣿",
    "⠈⠳⣤⣶⠟⠁⠈⠻⣶⣤⠞⠁",
)

COPANION_LOGO_ASCII: tuple[str, ...] = (
    " .----.   .----.",
    "(      ) (      )",
    " '----'   '----'",
    " .----.   .----.",
    "(      ) (      )",
    " '----'   '----'",
)

_ANSI_RESET = "\033[0m"
_ANSI_BOLD = "\033[1m"
_ANSI_GREEN = "\033[32m"
_ANSI_BRIGHT_GREEN = "\033[92m"
_ANSI_CYAN = "\033[36m"
_ANSI_DIM = "\033[2m"
_ANSI_HIDE_CURSOR = "\033[?25l"
_ANSI_SHOW_CURSOR = "\033[?25h"
_ANSI_CLEAR_SCREEN = "\033[2J\033[3J\033[H"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def stream_supports_unicode(stream: TextIO | None = None) -> bool:
    """Return whether *stream* is likely to render the Unicode logo.

    The check intentionally stays conservative.  If the stream encoding is
    not UTF-capable, the caller should use the ASCII fallback instead.
    """
    stream = stream or sys.stdout
    encoding = getattr(stream, "encoding", None) or locale.getpreferredencoding(False)
    return "UTF" in (encoding or "").upper()


def stream_supports_color(stream: TextIO | None = None) -> bool:
    """Return whether ANSI color should be emitted for *stream*."""
    stream = stream or sys.stdout
    term = os.environ.get("TERM", "")
    if os.environ.get("NO_COLOR") is not None:
        return False
    if term.lower() == "dumb":
        return False
    return bool(getattr(stream, "isatty", lambda: False)())


def logo_lines(*, unicode: bool | None = None) -> tuple[str, ...]:
    """Return terminal-safe logo lines."""
    use_unicode = stream_supports_unicode() if unicode is None else unicode
    return COPANION_LOGO_UNICODE if use_unicode else COPANION_LOGO_ASCII


def colorize_lines(lines: Iterable[str], *, color: bool | None = None) -> list[str]:
    """Apply ANSI color to logo lines when appropriate."""
    use_color = stream_supports_color() if color is None else color
    plain = list(lines)
    if not use_color:
        return plain
    return [f"{_ANSI_GREEN}{line}{_ANSI_RESET}" for line in plain]


def format_cli_banner(
    *,
    model: str | None = None,
    tool_count: int | None = None,
    memory_on: bool | None = None,
    skill_count: int | None = None,
    unicode: bool | None = None,
    color: bool | None = None,
) -> str:
    """Build a compact human-facing CLI banner.

    The output is plain text plus optional ANSI.  It is suitable for the
    startup of interactive or human-facing command-line modes, but should
    not be used in JSON/event protocol output.
    """
    use_color = stream_supports_color() if color is None else color
    lines = logo_lines(unicode=unicode)

    brand = "Copanion"
    if use_color:
        brand = f"{_ANSI_BOLD}{brand}{_ANSI_RESET}"

    meta_parts: list[str] = []
    if model:
        meta_parts.append(model)
    if memory_on is not None:
        meta_parts.append("memory on" if memory_on else "memory off")
    if tool_count is not None:
        meta_parts.append(f"{tool_count} tools")
    if skill_count:
        meta_parts.append(f"{skill_count} skills")

    meta = " · ".join(meta_parts)
    if meta and use_color:
        meta = f"{_ANSI_DIM}{meta}{_ANSI_RESET}"

    width = max(len(line) for line in lines)
    text_lines = [brand, meta]

    rendered: list[str] = []
    for idx, raw_mark in enumerate(lines):
        mark = raw_mark.ljust(width)
        if use_color:
            mark = f"{_ANSI_GREEN}{mark}{_ANSI_RESET}"
        text = text_lines[idx] if idx < len(text_lines) else ""
        rendered.append(f"{mark}  {text}".rstrip())
    return "\n".join(rendered)


def print_cli_banner(
    *,
    model: str | None = None,
    tool_count: int | None = None,
    memory_on: bool | None = None,
    skill_count: int | None = None,
    stream: TextIO | None = None,
) -> None:
    """Print the CLI banner to *stream*."""
    stream = stream or sys.stdout
    print(
        format_cli_banner(
            model=model,
            tool_count=tool_count,
            memory_on=memory_on,
            skill_count=skill_count,
        ),
        file=stream,
    )


def _visible_len(text: str) -> int:
    """Visible length with ANSI escapes ignored."""
    return len(_ANSI_RE.sub("", text))


def _center_block(lines: Iterable[str], *, width: int | None = None) -> list[str]:
    """Center a block of plain text lines in the terminal."""
    if width is None:
        try:
            width = os.get_terminal_size().columns
        except OSError:
            width = 80
    result = []
    for line in lines:
        pad = max(0, (width - _visible_len(line)) // 2)
        result.append(" " * pad + line)
    return result


def _startup_logo_frame(lines: tuple[str, ...], frame: int, *, color: bool) -> list[str]:
    """Return an animated logo frame by pulsing one row at a time."""
    if not color:
        return list(lines)

    active = frame % len(lines)
    rendered: list[str] = []
    for idx, line in enumerate(lines):
        if idx == active:
            rendered.append(f"{_ANSI_BRIGHT_GREEN}{line}{_ANSI_RESET}")
        elif idx in ((active - 1) % len(lines), (active + 1) % len(lines)):
            rendered.append(f"{_ANSI_GREEN}{line}{_ANSI_RESET}")
        else:
            rendered.append(f"{_ANSI_DIM}{_ANSI_GREEN}{line}{_ANSI_RESET}")
    return rendered


def format_startup_animation_frame(
    frame: int,
    *,
    message: str = "Launching Copanion",
    unicode: bool | None = None,
    color: bool | None = None,
    width: int | None = None,
) -> str:
    """Build one centered startup animation frame."""
    use_color = stream_supports_color() if color is None else color
    mark = logo_lines(unicode=unicode)
    logo = _startup_logo_frame(mark, frame, color=use_color)

    dots = "." * ((frame % 4) + 1)
    status = f"{message}{dots}"
    hint = "Preparing tools, memory, and workspace"
    if use_color:
        status = f"{_ANSI_BOLD}{status}{_ANSI_RESET}"
        hint = f"{_ANSI_DIM}{hint}{_ANSI_RESET}"

    # Center using the plain logo width before ANSI coloring is applied.
    logo_width = max(len(line) for line in mark)
    status_pad = max(0, (logo_width - len(f"{message}...")) // 2)
    hint_pad = max(0, (logo_width - len("Preparing tools, memory, and workspace")) // 2)

    block = [
        "",
        *logo,
        "",
        " " * status_pad + status,
        " " * hint_pad + hint,
    ]
    return "\n".join(_center_block(block, width=width))


class StartupLogoAnimation:
    """Small centered terminal animation for interactive CLI startup."""

    def __init__(
        self,
        *,
        message: str = "Launching Copanion",
        stream: TextIO | None = None,
        interval: float = 0.16,
    ):
        self.message = message
        self.stream = stream or sys.stdout
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._enabled = bool(
            getattr(self.stream, "isatty", lambda: False)()
            and os.environ.get("COPANION_NO_STARTUP_ANIMATION") is None
        )

    @property
    def enabled(self) -> bool:
        return self._enabled

    def start(self) -> None:
        if not self._enabled or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self, *, clear: bool = True) -> None:
        if not self._thread:
            return
        self._stop.set()
        self._thread.join(timeout=1.0)
        self._thread = None
        if self._enabled:
            if clear:
                self.stream.write(_ANSI_CLEAR_SCREEN)
            self.stream.write(_ANSI_SHOW_CURSOR)
            self.stream.flush()

    def _run(self) -> None:
        frame = 0
        self.stream.write(_ANSI_HIDE_CURSOR)
        self.stream.flush()
        while not self._stop.is_set():
            self.stream.write(_ANSI_CLEAR_SCREEN)
            self.stream.write(
                format_startup_animation_frame(
                    frame,
                    message=self.message,
                    unicode=stream_supports_unicode(self.stream),
                    color=stream_supports_color(self.stream),
                )
            )
            self.stream.write("\n")
            self.stream.flush()
            frame += 1
            self._stop.wait(self.interval)
