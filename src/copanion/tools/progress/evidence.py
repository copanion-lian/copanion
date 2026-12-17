"""Snapshot-scoped, read-only access to progress evidence."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from copanion.tools.base import (
    BaseTool,
    create_integer_property,
    create_json_schema,
    create_string_property,
)

_MAX_FROZEN_TEXT_BYTES = 2 * 1024 * 1024


class ReadProgressArtifactTool(BaseTool):
    """Read only frozen files declared by one immutable progress snapshot."""

    def __init__(self, workspace_root: Path | None, allowed_refs: Iterable[str]) -> None:
        self._root = workspace_root.resolve() if workspace_root else None
        self._allowed = {str(ref) for ref in allowed_refs if str(ref)}

    @property
    def name(self) -> str:
        return "read_progress_artifact"

    @property
    def description(self) -> str:
        return (
            "Read a frozen artifact declared in the progress snapshot. The tool "
            "cannot access the live research workspace. Use it only when its "
            "contents materially improve the progress report. Results are bounded."
        )

    @property
    def is_read_only(self) -> bool:
        return True

    @property
    def max_result_chars(self) -> int:
        return 24_000

    @property
    def input_schema(self) -> dict[str, Any]:
        return create_json_schema(
            properties={
                "path": create_string_property(
                    description="Original workspace-relative path from evidence_manifest"
                ),
                "offset": create_integer_property(
                    description="Character offset for bounded pagination",
                    minimum=0,
                    default=0,
                ),
                "limit": create_integer_property(
                    description="Characters to return; maximum 20000",
                    minimum=1,
                    maximum=20000,
                    default=12000,
                ),
            },
            required=["path"],
        )

    def _resolve(self, value: Any) -> Path | None:
        text = str(value or "").strip()
        if self._root is None or text not in self._allowed:
            return None
        candidate = (self._root / text).resolve()
        try:
            candidate.relative_to(self._root)
        except ValueError:
            return None
        return candidate

    def read_page(self, path: str, offset: int = 0, limit: int = 12000) -> dict[str, Any]:
        """Shared bounded reader for the agent tool and the GUI evidence viewer."""
        path = self._resolve(path)
        if path is None:
            raise ValueError("Access denied: path is not declared by this progress snapshot.")
        if path.is_dir():
            entries = sorted(item.name for item in path.iterdir())
            suffix = "\n[Directory listing truncated.]" if len(entries) > 100 else ""
            return {"content": "\n".join(entries[:100]) + suffix, "next_offset": None}
        if not path.is_file():
            raise ValueError("Artifact is unavailable in the frozen snapshot.")
        if path.stat().st_size > _MAX_FROZEN_TEXT_BYTES:
            raise ValueError("Artifact is too large for the progress reporter.")
        limit = min(max(int(limit), 1), 20000)
        offset = max(int(offset), 0)
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise ValueError("Artifact is not a readable UTF-8 text file.")
        result = content[offset : offset + limit]
        return {"content": result, "next_offset": offset + limit if offset + limit < len(content) else None}

    async def execute(self, **kwargs: Any) -> str:
        try:
            page = self.read_page(kwargs.get("path"), kwargs.get("offset") or 0, kwargs.get("limit") or 12000)
        except (ValueError, OSError) as exc:
            return str(exc)
        result = page["content"]
        if page["next_offset"] is not None:
            result += f"\n\n[Truncated. Continue at offset {page['next_offset']}.]"
        return result
