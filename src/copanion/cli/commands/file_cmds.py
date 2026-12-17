"""File navigation commands: /open and /reveal."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from copanion.cli.commands.base import SlashCommand, SlashResult


class OpenCommand(SlashCommand):
    name = "open"
    description = "Open a local file or folder with the system default app"
    usage = "/open <path>"
    category = "Files"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        path = _parse_path(args)
        if path is None:
            return SlashResult(text="Usage: /open <path>", is_error=True)
        if not path.exists():
            return SlashResult(text=f"Path not found: {path}", is_error=True)
        ok, detail = _launch_path(path)
        if ok:
            return SlashResult(text=f"Opened: {path}")
        return SlashResult(text=detail, is_error=True)


class RevealCommand(SlashCommand):
    name = "reveal"
    aliases = ["show"]
    description = "Reveal a local file in the system file manager"
    usage = "/reveal <path>"
    category = "Files"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        path = _parse_path(args)
        if path is None:
            return SlashResult(text="Usage: /reveal <path>", is_error=True)
        if not path.exists():
            return SlashResult(text=f"Path not found: {path}", is_error=True)
        target = path if path.is_dir() else path.parent
        ok, detail = _launch_path(target)
        if ok:
            return SlashResult(text=f"Revealed: {path}")
        return SlashResult(text=detail, is_error=True)


def _parse_path(args: str) -> Path | None:
    raw = (args or "").strip()
    if not raw:
        return None
    raw = _strip_wrapping_marks(raw)
    whole_path = Path(os.path.expandvars(raw)).expanduser()
    if whole_path.exists():
        return whole_path.resolve()
    # A long path printed by the agent may be soft-wrapped by the terminal,
    # so pasting it back inserts stray whitespace/newlines mid-path. If the
    # path with all internal whitespace removed exists on disk, prefer it.
    if any(ch.isspace() for ch in raw):
        collapsed = "".join(raw.split())
        collapsed_path = Path(os.path.expandvars(collapsed)).expanduser()
        if collapsed_path.exists():
            return collapsed_path.resolve()
    try:
        parts = shlex.split(raw)
    except ValueError:
        parts = [raw]
    if not parts:
        return None
    return Path(os.path.expandvars(_strip_wrapping_marks(parts[0]))).expanduser().resolve()


def _strip_wrapping_marks(value: str) -> str:
    text = value.strip()
    pairs = (("`", "`"), ("'", "'"), ('"', '"'))
    for left, right in pairs:
        if len(text) >= 2 and text.startswith(left) and text.endswith(right):
            return text[1:-1].strip()
    return text


def _launch_path(path: Path) -> tuple[bool, str]:
    command: list[str] | None
    if sys.platform == "darwin":
        command = ["open", str(path)]
    elif os.name == "nt":
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True, ""
        except Exception as exc:
            return False, f"Could not open {path}: {exc}"
    else:
        opener = shutil.which("xdg-open")
        command = [opener, str(path)] if opener else None

    if command is None:
        return (
            False,
            "No desktop opener was found. Copy the path manually or install xdg-open.",
        )

    try:
        subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True, ""
    except Exception as exc:
        return False, f"Could not open {path}: {exc}"
