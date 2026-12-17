"""list_workspaces and open_canvas tools — on-demand workspace discovery.

Called by the LLM when it needs to find existing workspaces for resume,
continuation, or status checks. Keeps the system/planner prompts lean
by loading workspace context only when actually needed.
"""

from __future__ import annotations

import glob
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger

from copanion.core.agent import Tool


class ListWorkspacesTool(Tool):
    """List existing workspaces under FILE_BASE_PATH.

    Use this tool when you need to find, resume, or check the status of
    previous tasks. It scans for workspace directories created by skills
    (auto-research, deep-research, ml-trainer, etc.) and returns their
    paths, topics, last-modified timestamps, and file listings.
    """

    # pure filesystem scan; safe to parallelize.
    is_read_only = True

    def __init__(
        self,
        log_dir: str,
        get_workspace_patterns: Optional[Any] = None,
    ):
        """
        Args:
            log_dir: FILE_BASE_PATH — the root directory to scan.
            get_workspace_patterns: Optional callable that returns a list of
                glob patterns from registered skills. Falls back to defaults
                if not provided.
        """
        self._log_dir = log_dir
        self._get_workspace_patterns = get_workspace_patterns

    @property
    def name(self) -> str:
        return "list_workspaces"

    @property
    def description(self) -> str:
        return (
            "List existing task workspaces. Call this when the user wants to "
            "resume, continue, consume, or check the status of a previous task. "
            "Also useful when starting a new task to check if a workspace already "
            "exists for the topic. Returns workspace paths, topics, timestamps, "
            "and file listings sorted by most recently modified first."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "filter": {
                    "type": "string",
                    "description": (
                        "Optional keyword filter. Only workspaces whose name "
                        "or topic contains this string (case-insensitive) are "
                        "returned. Omit to list all workspaces."
                    ),
                },
                "max_results": {
                    "type": "integer",
                    "description": (
                        "Maximum number of workspaces to return (default 10). "
                        "Results are sorted by most recently modified first."
                    ),
                },
            },
            "required": [],
        }

    async def execute(
        self,
        filter: str = "",
        max_results: int = 10,
    ) -> str:
        if not self._log_dir or not os.path.isdir(self._log_dir):
            return "No workspaces found (FILE_BASE_PATH not configured)."

        # Collect workspace patterns from skills + generic default
        patterns: List[str] = []
        if self._get_workspace_patterns:
            try:
                patterns = self._get_workspace_patterns()
            except Exception:
                pass
        # Generic catch-all: any {area}/{slug}/workspace under FILE_BASE_PATH.
        # This follows the workspace convention (see docs/conventions.md) and
        # automatically discovers workspaces from new skills or user tasks
        # without needing to enumerate skill-specific patterns.
        default_pattern = "*/*/workspace"
        if default_pattern not in patterns:
            patterns.append(default_pattern)

        # Scan for matching directories
        seen_paths: set = set()
        workspaces: List[dict] = []
        for pattern in patterns:
            full_pattern = os.path.join(self._log_dir, pattern)
            for ws in glob.glob(full_pattern):
                ws = os.path.realpath(ws)
                if not os.path.isdir(ws) or ws in seen_paths:
                    continue
                seen_paths.add(ws)

                # Derive display name
                try:
                    rel = os.path.relpath(ws, self._log_dir)
                except ValueError:
                    rel = ws
                display_name = str(Path(rel))
                if Path(display_name).parts[-1:] == ("workspace",):
                    display_name = str(Path(*Path(display_name).parts[:-1])) if len(Path(display_name).parts) > 1 else display_name

                # Read topic from goal.md or query.md
                topic = ""
                for goal_name in ("goal.md", "query.md"):
                    goal_path = os.path.join(ws, goal_name)
                    try:
                        with open(goal_path, "r", encoding="utf-8", errors="ignore") as f:
                            for line in f:
                                line = line.strip()
                                if line and not line.startswith("#"):
                                    topic = line[:200]
                                    break
                        if topic:
                            break
                    except OSError:
                        pass

                # Latest mtime (cap depth to 2)
                try:
                    mtime = os.path.getmtime(ws)
                    for root, _dirs, files in os.walk(ws):
                        depth = root[len(ws) :].count(os.sep)
                        if depth > 2:
                            _dirs.clear()
                            continue
                        for fname in files:
                            try:
                                t = os.path.getmtime(os.path.join(root, fname))
                                if t > mtime:
                                    mtime = t
                            except OSError:
                                pass
                except OSError:
                    mtime = 0

                # Top-level file listing
                files_list: List[str] = []
                try:
                    for entry in sorted(os.listdir(ws)):
                        full = os.path.join(ws, entry)
                        if os.path.isdir(full):
                            files_list.append(f"{entry}/")
                        else:
                            files_list.append(entry)
                except OSError:
                    pass

                workspaces.append(
                    {
                        "name": display_name,
                        "path": ws,
                        "topic": topic,
                        "mtime": mtime,
                        "files": files_list,
                    }
                )

        # Apply keyword filter
        if filter:
            kw = filter.lower()
            workspaces = [
                w
                for w in workspaces
                if kw in w["name"].lower() or kw in w["topic"].lower()
            ]

        if not workspaces:
            if filter:
                return f"No workspaces found matching '{filter}'."
            return "No workspaces found."

        # Sort by mtime descending
        workspaces.sort(key=lambda w: w["mtime"], reverse=True)
        total = len(workspaces)
        shown = workspaces[:max_results]
        hidden = total - len(shown)

        lines = [f"Found {total} workspace(s):\n"]
        for i, ws_info in enumerate(shown):
            mtime_str = (
                datetime.fromtimestamp(ws_info["mtime"]).strftime("%Y-%m-%d %H:%M")
                if ws_info["mtime"]
                else "unknown"
            )
            marker = " ← most recent" if i == 0 else ""
            lines.append(f"## {ws_info['name']}{marker}")
            lines.append(f"- Path: {ws_info['path']}")
            lines.append(f"- Last modified: {mtime_str}")
            if ws_info["topic"]:
                lines.append(f"- Topic: {ws_info['topic']}")
            if ws_info["files"]:
                lines.append(f"- Files: {', '.join(ws_info['files'][:15])}")
            lines.append("")

        if hidden > 0:
            lines.append(f"({hidden} older workspace(s) not shown)")

        return "\n".join(lines)


class OpenCanvasTool(Tool):
    """Open a specific directory in the Canvas panel.

    Use this when the user explicitly asks to view a folder in Canvas, or
    when you know the workspace path for the current task and want the user
    to see it. The path is validated against FILE_BASE_PATH before opening.
    """

    def __init__(self, log_dir: str):
        self._log_dir = log_dir

    @property
    def name(self) -> str:
        return "open_canvas"

    @property
    def description(self) -> str:
        return (
            "Open a directory in the Canvas panel so the user can browse and edit "
            "files there. Use this when the user asks to 'open Canvas at path X', "
            "'show me the files in folder Y', or when you know the workspace path "
            "for the current task. Path can be absolute or relative to FILE_BASE_PATH."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "The directory path to open in Canvas. Can be absolute "
                        "or relative to FILE_BASE_PATH. Must be a directory that "
                        "exists under FILE_BASE_PATH."
                    ),
                },
                "message": {
                    "type": "string",
                    "description": "Optional message to show the user explaining what they are viewing.",
                },
            },
            "required": ["path"],
        }

    async def execute(self, path: str, message: str = "") -> str:
        if not self._log_dir:
            return json.dumps({"status": "error", "message": "FILE_BASE_PATH not configured"})

        base = Path(self._log_dir).resolve()
        path_obj = Path(path)
        target = path_obj.resolve() if path_obj.is_absolute() else (base / path).resolve()

        # Security: must be within FILE_BASE_PATH
        try:
            relative = target.relative_to(base)
        except ValueError:
            return json.dumps({
                "status": "error",
                "message": f"Access denied: path is outside FILE_BASE_PATH",
            })

        if not target.exists():
            return json.dumps({"status": "error", "message": f"Path does not exist: {path}"})

        if not target.is_dir():
            # If a file was given, use its parent directory
            target = target.parent
            relative = target.relative_to(base)

        rel_str = str(relative)
        return json.dumps({
            "status": "ok",
            "canvas_action": "open",
            "path": rel_str,
            "message": message or f"Opened Canvas at {rel_str}",
        })
