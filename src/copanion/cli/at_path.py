"""Expand ``@path`` references in user input.

When the user types ``@/some/path`` in their prompt, this module reads
the referenced file or directory listing and injects the content inline
so the agent sees the actual data.

Syntax:
    @/absolute/path          → read file or list directory
    @relative/path           → resolved relative to cwd
    @~/path                  → expanded via os.path.expanduser

Multiple ``@path`` references in a single prompt are all expanded.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from loguru import logger

# Match @path — must start with @ followed by / or ~ or a word char,
# and continues until whitespace.  Doesn't match bare @ or @mentions.
_AT_PATH_RE = re.compile(r"@((?:[/~]|\.\.?/)\S+)")

# Size limits
_MAX_FILE_SIZE = 200_000       # 200 KB — truncate beyond this
_MAX_DIR_ENTRIES = 200         # max entries to list for a directory


def expand_at_paths(text: str) -> tuple[str, int]:
    """Expand all ``@path`` references in *text*.

    Returns ``(expanded_text, count)`` where *count* is the number of
    paths that were successfully expanded.
    """
    matches = list(_AT_PATH_RE.finditer(text))
    if not matches:
        return text, 0

    expanded = 0
    # Process matches in reverse order so indices stay valid
    result = text
    for match in reversed(matches):
        raw_path = match.group(1)
        resolved = os.path.expanduser(raw_path)
        resolved = os.path.abspath(resolved)

        replacement = _read_path(resolved, raw_path)
        if replacement is not None:
            result = result[:match.start()] + replacement + result[match.end():]
            expanded += 1

    return result, expanded


def _read_path(resolved: str, display_path: str) -> str | None:
    """Read a file or list a directory.  Returns the formatted content
    block, or ``None`` if the path doesn't exist."""
    p = Path(resolved)

    if not p.exists():
        logger.debug(f"@path: {display_path} does not exist")
        return None

    if p.is_file():
        return _read_file(p, display_path)
    elif p.is_dir():
        return _list_dir(p, display_path)
    else:
        return None


def _read_file(p: Path, display_path: str) -> str:
    """Read a file and wrap it in markers."""
    try:
        size = p.stat().st_size
        if size > _MAX_FILE_SIZE:
            content = p.read_text(encoding="utf-8", errors="replace")[:_MAX_FILE_SIZE]
            content += f"\n... (truncated, {size:,} bytes total)"
        else:
            content = p.read_text(encoding="utf-8", errors="replace")
        logger.debug(f"@path: read {display_path} ({len(content)} chars)")
        return f"[file: {display_path}]\n{content}\n[/file]"
    except Exception as e:
        logger.debug(f"@path: failed to read {display_path}: {e}")
        return f"[file: {display_path}]\n(error reading file: {e})\n[/file]"


def _list_dir(p: Path, display_path: str) -> str:
    """List directory contents."""
    try:
        entries = sorted(p.iterdir(), key=lambda e: (not e.is_dir(), e.name))
        lines = []
        for i, entry in enumerate(entries):
            if i >= _MAX_DIR_ENTRIES:
                lines.append(f"  ... and {len(entries) - _MAX_DIR_ENTRIES} more entries")
                break
            marker = "/" if entry.is_dir() else ""
            lines.append(f"  {entry.name}{marker}")
        listing = "\n".join(lines)
        logger.debug(f"@path: listed {display_path} ({len(entries)} entries)")
        return f"[directory: {display_path}]\n{listing}\n[/directory]"
    except Exception as e:
        logger.debug(f"@path: failed to list {display_path}: {e}")
        return f"[directory: {display_path}]\n(error listing directory: {e})\n[/directory]"
