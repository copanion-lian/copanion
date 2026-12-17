"""``grant_write_access`` — agent-callable tool to extend the per-task
write whitelist.

Used when the user explicitly sanctions a path that isn't
``FILE_BASE_PATH`` and isn't the resolved task workspace, e.g.
"patch the script at ``/proj/foo/build.sh``". The agent calls this
tool with the path(s) and a one-sentence rationale (what the user said
that justifies the grant). The new paths apply for the rest of the
current task only and are reset on the next task boundary.

Behaviour by ``WRITE_PERMISSION_LEVEL``:

  * ``restricted`` — refuses; restricted means restricted.
  * ``whitelist`` — grants the paths.
  * ``full`` — no-op (all paths are already writable); reports back
    that the grant is unnecessary so the agent stops asking.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from loguru import logger

from copanion.tools.base import (
    BaseTool,
    create_json_schema,
    create_string_property,
)
from copanion.core.write_permission import (
    LEVEL_FULL,
    LEVEL_RESTRICTED,
    LEVEL_WHITELIST,
    WritePolicy,
    normalize_level,
)

if TYPE_CHECKING:
    from copanion.core.execution_context import ExecutionContext


class GrantWriteAccessTool(BaseTool):
    """Add user-sanctioned absolute paths to the task's write whitelist."""

    is_destructive = False

    @property
    def name(self) -> str:
        return "grant_write_access"

    @property
    def description(self) -> str:
        return (
            "Extend this task's write whitelist with one or more "
            "absolute paths the USER explicitly told you to write or "
            "modify (e.g. 'edit the script at /proj/foo/build.sh'). "
            "Call this BEFORE attempting the write — file/shell write "
            "tools will reject the path otherwise under "
            "WRITE_PERMISSION_LEVEL=whitelist. Do NOT call for paths "
            "the user did not sanction; do NOT call to expand scope "
            "for your own convenience. Provide a one-sentence "
            "`rationale` quoting the user instruction. The grant "
            "applies to this task only and is cleared on the next "
            "task. Refused under WRITE_PERMISSION_LEVEL=restricted."
        )

    @property
    def is_read_only(self) -> bool:
        # Mutates the per-task whitelist (a policy decision, not a
        # filesystem write), but counts as a state change so the
        # parallel orchestrator serialises it.
        return False

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": (
                        "Absolute paths (or ``~``-expansions) to add "
                        "to the writable set. Relative paths are "
                        "rejected — they are ambiguous."
                    ),
                },
                "rationale": create_string_property(
                    description=(
                        "One sentence explaining why the user "
                        "sanctioned this path. Quote the user "
                        "instruction when possible."
                    ),
                ),
            },
            required=["paths", "rationale"],
        )

    async def execute_with_context(
        self,
        exec_ctx: "Optional[ExecutionContext]",
        **kwargs: Any,
    ) -> str:
        from copanion.utils.config import get_settings

        paths_raw = kwargs.get("paths") or []
        rationale = (kwargs.get("rationale") or "").strip()

        if not isinstance(paths_raw, list) or not paths_raw:
            return "Error: `paths` must be a non-empty list of absolute paths."
        if not rationale:
            return (
                "Error: `rationale` is required. Quote the user "
                "instruction that sanctioned this path."
            )

        # Validate each path is absolute (or ``~``).
        rejected: List[str] = []
        clean: List[str] = []
        for p in paths_raw:
            if not isinstance(p, str) or not p:
                rejected.append(repr(p))
                continue
            if not (os.path.isabs(p) or p.startswith("~")):
                rejected.append(p)
                continue
            clean.append(p)
        if not clean:
            return (
                "Error: no valid absolute paths supplied. Got: "
                f"{rejected}. Pass full paths like '/proj/foo/build.sh', "
                "not relative ones."
            )

        try:
            settings = get_settings()
            level = normalize_level(getattr(settings, "write_permission_level", None))
        except Exception:
            level = LEVEL_WHITELIST

        if level == LEVEL_RESTRICTED:
            return (
                "Refused: WRITE_PERMISSION_LEVEL=restricted. The "
                "operator has limited writes to FILE_BASE_PATH only; "
                "user-granted whitelist extensions are disabled in "
                "this mode. Tell the user the path cannot be granted "
                "without raising the permission level."
            )
        if level == LEVEL_FULL:
            return (
                "No-op: WRITE_PERMISSION_LEVEL=full — all paths are "
                "already writable. You do not need to call "
                "grant_write_access in this mode. Proceed with the "
                "write directly."
            )

        # Whitelist mode: actually extend.
        if exec_ctx is None:
            return (
                "Error: ExecutionContext is unavailable; cannot "
                "extend the task's write whitelist. This is a "
                "framework wiring issue — report it to the operator."
            )

        meta = exec_ctx.metadata
        existing = meta.get("write_extra_whitelist")
        if not isinstance(existing, set):
            existing = set()
            meta["write_extra_whitelist"] = existing
        # Build a one-shot policy snapshot and use its grant() helper
        # so canonicalisation matches what evaluate_command does.
        snap = WritePolicy(level=LEVEL_WHITELIST, extra_whitelist=existing)
        added = snap.grant(clean)

        # Append a structured record for audit / debug.
        history = meta.setdefault("write_grant_history", [])
        history.append({"paths": added, "rationale": rationale})

        logger.info(
            f"grant_write_access: added {len(added)} path(s) to "
            f"whitelist — {added} (rationale: {rationale[:120]})"
        )
        if not added:
            return (
                "All supplied paths were already in the whitelist. "
                "Proceed with the write."
            )
        return (
            f"Granted write access to {len(added)} path(s) for this "
            f"task: {', '.join(added)}. The grant is in effect until "
            f"the task ends."
        )

    async def execute(self, **kwargs: Any) -> str:
        # Cannot mutate the whitelist without ExecutionContext.
        return (
            "Error: grant_write_access requires execution context. "
            "Call via the agent's normal tool dispatcher."
        )


__all__ = ["GrantWriteAccessTool"]
