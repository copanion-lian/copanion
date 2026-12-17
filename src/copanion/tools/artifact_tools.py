"""Tools exposing the generic artifact registry."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from copanion.core.artifacts import ArtifactRegistry
from copanion.tools.base import BaseTool, create_json_schema, create_string_property


def _workspace(exec_ctx: Any, explicit: str | None = None) -> str:
    if explicit:
        return str(Path(explicit).expanduser().resolve())
    if exec_ctx is not None and getattr(exec_ctx, "cwd", None):
        return str(Path(exec_ctx.cwd).expanduser().resolve())
    return str(Path.cwd().resolve())


class RegisterArtifactTool(BaseTool):
    @property
    def name(self) -> str:
        return "register_artifact"

    @property
    def description(self) -> str:
        return "Register a produced artifact with kind, producer, inputs, and checksum so later work can detect stale or missing deliverables."

    @property
    def input_schema(self) -> dict:
        return create_json_schema(
            properties={
                "path": create_string_property(description="Artifact file or directory path."),
                "kind": create_string_property(
                    description="Artifact kind.",
                    enum=["checkpoint", "metrics", "report", "figure", "dataset", "log", "selection", "directory", "other"],
                    default="other",
                ),
                "producer": create_string_property(description="Tool, command, or workflow that produced the artifact."),
                "inputs": {"type": "array", "items": {"type": "string"}, "description": "Input artifact ids or paths."},
                "metadata": {"type": "object", "description": "Optional structured metadata."},
                "workspace": create_string_property(description="Registry workspace. Defaults to current task workspace."),
            },
            required=["path", "kind"],
        )

    async def execute_with_context(self, exec_ctx: Optional[Any], **kwargs: Any) -> str:
        workspace = _workspace(exec_ctx, kwargs.get("workspace"))
        record = ArtifactRegistry(workspace).register(
            path=kwargs["path"],
            kind=kwargs.get("kind") or "other",
            producer=kwargs.get("producer") or self.name,
            inputs=list(kwargs.get("inputs") or []),
            metadata=dict(kwargs.get("metadata") or {}),
        )
        return json.dumps({"artifact": record.__dict__}, indent=2, sort_keys=True)

    async def execute(self, **kwargs: Any) -> str:
        return await self.execute_with_context(None, **kwargs)


class ListArtifactsTool(BaseTool):
    is_read_only = True

    @property
    def name(self) -> str:
        return "list_artifacts"

    @property
    def description(self) -> str:
        return "List registered artifacts, optionally filtered by kind or status."

    @property
    def input_schema(self) -> dict:
        return create_json_schema(
            properties={
                "workspace": create_string_property(description="Registry workspace. Defaults to current task workspace."),
                "kind": create_string_property(description="Optional kind filter."),
                "status": create_string_property(description="Optional status filter.", enum=["current", "stale", "missing"]),
            },
            required=[],
        )

    async def execute_with_context(self, exec_ctx: Optional[Any], **kwargs: Any) -> str:
        records = ArtifactRegistry(_workspace(exec_ctx, kwargs.get("workspace"))).list(
            kind=kwargs.get("kind"),
            status=kwargs.get("status"),
        )
        return json.dumps({"artifacts": [r.__dict__ for r in records]}, indent=2, sort_keys=True)

    async def execute(self, **kwargs: Any) -> str:
        return await self.execute_with_context(None, **kwargs)


class ValidateArtifactsTool(BaseTool):
    is_read_only = True

    @property
    def name(self) -> str:
        return "validate_artifacts"

    @property
    def description(self) -> str:
        return "Validate registered artifacts and report current/stale/missing status."

    @property
    def input_schema(self) -> dict:
        return create_json_schema(
            properties={
                "workspace": create_string_property(description="Registry workspace. Defaults to current task workspace."),
            },
            required=[],
        )

    async def execute_with_context(self, exec_ctx: Optional[Any], **kwargs: Any) -> str:
        records = ArtifactRegistry(_workspace(exec_ctx, kwargs.get("workspace"))).validate()
        return json.dumps({"artifacts": [r.__dict__ for r in records]}, indent=2, sort_keys=True)

    async def execute(self, **kwargs: Any) -> str:
        return await self.execute_with_context(None, **kwargs)
