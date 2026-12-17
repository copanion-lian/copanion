"""Agent-callable tools for workspace lookup and selection.

The agent uses these tools to *decide* — using its own LLM judgement —
whether to continue work in a previously-used workspace or start a
fresh one. Two tools are provided:

  * ``lookup_workspaces`` — read-only listing of recent workspaces
    with metadata (task description, path, timestamps). The agent
    inspects the result and reasons about which (if any) is a match
    for the current task.
  * ``set_current_workspace`` — declare the chosen workspace path so
    every downstream framework component (validators, file paths,
    etc.) sees the same answer. Acts as the agent's "working memory"
    write for this decision.

Together they replace the previous string-matching heuristic in the
executor with an LLM-judged path. The executor still keeps a
heuristic fallback in case the agent never calls these tools (e.g.
single-task runs that don't need workspace continuation).
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from loguru import logger

from copanion.tools.base import BaseTool as Tool
from copanion.skills.workspace_registry import (
    WorkspaceEntry,
    WorkspaceRegistry,
    _slug_from_path,
)


_DESC_LISTING_CHARS = 240

_NON_WORKSPACE_PATH_PARTS = {
    "agent-logs",
    "cmd_output",
    "run-control",
    "task-logs",
    "task-results",
    "task-status",
}


def workspace_path_rejection_reason(raw_path: str) -> Optional[str]:
    """Return a human-readable reason when ``raw_path`` is not a workspace.

    Workspace selection is a trust boundary for validators and artifact
    exports. The agent sometimes sees file references such as
    ``/path/to/T12.log:1194-1205`` in diagnostics; those should never be
    accepted as the active workspace even when they live under FILE_BASE_PATH.
    """
    path = str(raw_path or "").strip()
    if not path:
        return None
    if re.search(r":\d+(?:-\d+)?$", path):
        base = re.sub(r":\d+(?:-\d+)?$", "", path)
        if os.path.isfile(base) or any(
            part in _NON_WORKSPACE_PATH_PARTS
            for part in os.path.normpath(base).split(os.sep)
        ):
            return (
                "path looks like a file/log reference with a line number; "
                "choose the containing research workspace directory instead"
            )
    normalized_parts = set(os.path.normpath(path).split(os.sep))
    if normalized_parts & _NON_WORKSPACE_PATH_PARTS:
        return (
            "path is inside a runtime log/status/output directory, not a "
            "research workspace"
        )
    if os.path.isfile(path):
        return "path points to a file; choose the containing workspace directory"
    return None


def _format_age(seconds_ago: float) -> str:
    """Compact human-readable age string for the listing."""
    if seconds_ago < 60:
        return f"{int(seconds_ago)}s ago"
    if seconds_ago < 3600:
        return f"{int(seconds_ago / 60)}m ago"
    if seconds_ago < 86_400:
        return f"{int(seconds_ago / 3600)}h ago"
    return f"{int(seconds_ago / 86_400)}d ago"


class LookupWorkspacesTool(Tool):
    """Return recent workspaces from the registry for the agent to inspect.

    The output is JSON so the LLM can scan task descriptions and
    timestamps then pick a workspace via natural-language reasoning,
    rather than relying on slug-keyword overlap.
    """

    def __init__(
        self,
        registry: Optional[WorkspaceRegistry] = None,
    ) -> None:
        self._registry = registry or WorkspaceRegistry()

    @property
    def name(self) -> str:
        return "lookup_workspaces"

    @property
    def description(self) -> str:
        return (
            "List recently-used workspace folders (path, task "
            "description, last-used time). Read-only. "
            "Call when continuing prior work without an explicit path. "
            "SKIP for chat/Q&A tasks, when the user gave a path/slug "
            "(call set_current_workspace directly), or when the "
            "workspace is already set."
        )

    @property
    def is_read_only(self) -> bool:
        return True

    @property
    def is_concurrency_safe(self) -> bool:
        return True

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 20,
                    "description": "Max entries (most-recent first).",
                },
                "include_path_check": {
                    "type": "boolean",
                    "default": True,
                    "description": "Skip entries whose path is gone (default true).",
                },
            },
            "required": [],
        }

    async def execute(self, **kwargs: Any) -> str:
        limit = int(kwargs.get("limit", 20))
        check_path = bool(kwargs.get("include_path_check", True))
        if not self._registry.is_enabled:
            return json.dumps({
                "workspaces": [],
                "note": (
                    "FILE_BASE_PATH is unset; no workspace registry is "
                    "available. Decide based on the task itself."
                ),
            })
        entries = self._registry.load()
        listing: List[Dict[str, Any]] = []
        now = datetime.now(timezone.utc).timestamp()
        for entry in entries:
            if check_path and not os.path.isdir(entry.path):
                continue
            desc = entry.task_description or ""
            if len(desc) > _DESC_LISTING_CHARS:
                desc = desc[:_DESC_LISTING_CHARS - 1].rstrip() + "…"
            listing.append({
                "slug": entry.slug,
                "path": entry.path,
                "task_description": desc,
                "created_at": _iso(entry.created_at),
                "last_used_at": _iso(entry.last_used_at),
                "age": _format_age(max(0.0, now - entry.last_used_at)),
            })
            if len(listing) >= limit:
                break
        return json.dumps({"workspaces": listing}, ensure_ascii=False)


class SetCurrentWorkspaceTool(Tool):
    """Declare which workspace the current task should use from now on.

    Writes the path to ``agent.context.environment_state['active_workspace']``
    (the agent's working memory), records / refreshes the registry
    entry, and exposes the value to subsequent tools and validators.
    Calling with ``path=null`` clears the workspace (e.g. for a simple
    chat-only task that does not need a research workspace).
    """

    def __init__(
        self,
        set_active_workspace: Callable[[Optional[str]], None],
        get_task_text: Callable[[], str],
        get_task_hash: Callable[[], str],
        registry: Optional[WorkspaceRegistry] = None,
    ) -> None:
        self._set_active_workspace = set_active_workspace
        self._get_task_text = get_task_text
        self._get_task_hash = get_task_hash
        self._registry = registry or WorkspaceRegistry()

    @property
    def name(self) -> str:
        return "set_current_workspace"

    @property
    def description(self) -> str:
        return (
            "Bind the task to an existing workspace directory (path "
            "recorded in working memory + registry). "
            "Call when the user gave an explicit path/slug, when you "
            "picked an entry from lookup_workspaces, or right after "
            "creating a new workspace dir. "
            "SKIP for chat/Q&A tasks (do NOT call with path=null) or "
            "when activate_skill already resolved a workspace."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": ["string", "null"],
                    "description": "Absolute workspace path, or null to clear.",
                },
                "rationale": {
                    "type": "string",
                    "description": "One-sentence why (optional, logged).",
                },
            },
            "required": ["path"],
        }

    async def execute(self, **kwargs: Any) -> str:
        raw_path = kwargs.get("path")
        rationale = (kwargs.get("rationale") or "").strip()

        # Clearing the workspace.
        if raw_path is None or (isinstance(raw_path, str) and not raw_path.strip()):
            try:
                self._set_active_workspace(None)
            except RuntimeError as exc:
                return json.dumps({
                    "status": "error",
                    "error": str(exc),
                })
            logger.info(
                f"set_current_workspace: cleared "
                f"({rationale or 'no rationale provided'})"
            )
            return json.dumps({
                "status": "cleared",
                "current_workspace": None,
            })

        if not isinstance(raw_path, str):
            return json.dumps({
                "status": "error",
                "error": (
                    "`path` must be a string (absolute workspace path) "
                    "or null."
                ),
            })

        path = raw_path.strip()
        rejection = workspace_path_rejection_reason(path)
        if rejection:
            return json.dumps({
                "status": "error",
                "error": f"`path` is not a valid workspace: {rejection}.",
            })
        if not os.path.isabs(path):
            return json.dumps({
                "status": "error",
                "error": (
                    f"`path` must be absolute; got {path!r}. Resolve "
                    f"to an absolute path first."
                ),
            })
        if not os.path.isdir(path):
            return json.dumps({
                "status": "error",
                "error": (
                    f"`path` is not an existing directory: {path}. "
                    f"Create the workspace dir first, then call this "
                    f"tool."
                ),
            })

        # Cross-project contamination guard.
        #
        # Two failure modes are blocked here:
        #
        # 1. The current task ALREADY owns workspace X and is being
        #    asked to switch to a path owned by a *different* task
        #    (the classic "misrouted validator HARD-BLOCK" pattern).
        #
        # 2. A FRESH task with no prior entry of its own tries to bind
        #    to a path that is currently owned by another task whose
        #    recording process is still alive (concurrent collision —
        #    two parallel tasks both grabbing the same auto-provisioned
        #    workspace by topic-similarity).
        #
        # The legitimate "lookup_workspaces → resume an earlier run"
        # flow stays unblocked because a completed task's process has
        # exited; ``is_owned_by_other_live_task`` returns ``None`` in
        # that case and the rebind proceeds normally.
        task_hash = self._get_task_hash()
        try:
            self_owner = self._registry.get_by_task_hash(task_hash)
            path_owner = self._registry.get_by_path(path)
            live_other_owner = self._registry.is_owned_by_other_live_task(
                path, task_hash
            )
            already_owned_by_other = (
                path_owner is not None
                and path_owner.task_hash
                and path_owner.task_hash != task_hash
            )
            self_already_bound = (
                self_owner is not None
                and self_owner.path
                and os.path.normpath(self_owner.path) != os.path.normpath(path)
            )
            refuse = False
            reason = ""
            if already_owned_by_other and self_already_bound:
                refuse = True
                reason = (
                    "this task already owns a different workspace; "
                    "refuse to repoint into a peer task's directory"
                )
            elif live_other_owner is not None:
                refuse = True
                reason = (
                    "target workspace is currently owned by another "
                    "live task (concurrent collision)"
                )
            if refuse:
                owner_entry = live_other_owner or path_owner
                owner_slug = (
                    owner_entry.slug or _slug_from_path(owner_entry.path)
                )
                owner_pid = (
                    owner_entry.metadata.get("owner_pid")
                    if owner_entry.metadata else None
                )
                self_slug = (
                    self_owner.slug or _slug_from_path(self_owner.path)
                ) if self_owner else "(none)"
                logger.warning(
                    f"set_current_workspace: refusing path {path!r} — "
                    f"{reason}. owner_task={owner_entry.task_hash[:8]} "
                    f"slug={owner_slug!r} pid={owner_pid!r}; "
                    f"this_task={task_hash[:8]} self_slug={self_slug!r}."
                )
                return json.dumps({
                    "status": "error",
                    "error": (
                        f"Workspace {path!r} is owned by a different "
                        f"task (slug={owner_slug!r}, owner task hash "
                        f"prefix={owner_entry.task_hash[:8]}"
                        + (f", owner_pid={owner_pid}" if owner_pid else "")
                        + f"). {reason.capitalize()}. "
                        f"Create a fresh workspace directory for this "
                        f"task (e.g. a sibling folder under the same "
                        f"parent with your own slug) and bind to that "
                        f"instead."
                    ),
                })
        except Exception as e:  # pragma: no cover — guard must never crash
            logger.debug(f"set_current_workspace: ownership check failed: {e}")

        try:
            self._set_active_workspace(path)
        except RuntimeError as exc:
            return json.dumps({
                "status": "error",
                "error": str(exc),
            })

        # Ensure standard subdirectories exist inside the workspace so
        # that later stages (paper-draft, latex-export) don't accidentally
        # create them at the project root when using relative paths.
        for subdir in ("deliverables", "paper", "experiment"):
            sub_path = os.path.join(path, subdir)
            os.makedirs(sub_path, exist_ok=True)

        try:
            entry = self._registry.record(
                task_hash=task_hash,
                path=path,
                task_description=self._get_task_text(),
            )
            registry_status = "recorded" if entry else "skipped"
        except Exception as e:  # pragma: no cover — never fatal
            logger.debug(f"set_current_workspace: registry record failed: {e}")
            registry_status = "skipped"

        logger.info(
            f"set_current_workspace: {path} "
            f"({rationale or 'no rationale provided'}; "
            f"registry={registry_status})"
        )
        return json.dumps({
            "status": "ok",
            "current_workspace": path,
            "registry": registry_status,
        })


def _iso(timestamp: float) -> str:
    """ISO-8601 UTC string for a Unix timestamp."""
    try:
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return ""


__all__ = ["LookupWorkspacesTool", "SetCurrentWorkspaceTool"]
