"""Experience tools — search and load experiences (procedural memory)."""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from loguru import logger

from copanion.tools.base import BaseTool


class ExperienceSearchTool(BaseTool):
    """Search for relevant experiences by natural language query."""

    # pure vector-store read; safe to parallelize.
    is_read_only = True

    def __init__(self, experience_store):
        self._store = experience_store

    @property
    def name(self) -> str:
        return "experience_search"

    @property
    def description(self) -> str:
        return (
            "Search for relevant experiences (procedural memories) by describing "
            "what you need help with. Returns a list of matching experiences with "
            "names, descriptions, and relevance scores. Use load_experience to "
            "read the full content of a specific experience."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural language description of what you need help with",
                },
                "k": {
                    "type": "integer",
                    "description": "Max results to return (default: 3)",
                    "default": 3,
                },
            },
            "required": ["query"],
        }

    async def execute(self, **kwargs) -> str:
        query = kwargs.get("query", "")
        k = int(kwargs.get("k", 3))

        if not query:
            return json.dumps({"success": False, "error": "query is required"})

        try:
            matches = await self._store.search(query=query, k=k)
            results = []
            for m in matches:
                results.append({
                    "name": m.name,
                    "description": m.description,
                    "tags": m.tags,
                    "similarity": m.similarity,
                    "use_count": m.use_count,
                })
            return json.dumps({
                "success": True,
                "count": len(results),
                "experiences": results,
                "hint": "Use load_experience(name) to read full content" if results else "No matching experiences found",
            })
        except Exception as e:
            logger.warning(f"experience_search failed: {e}")
            return json.dumps({"success": False, "error": str(e)})


class LoadExperienceTool(BaseTool):
    """Load the full content of a specific experience."""

    # pure read; safe to parallelize.
    is_read_only = True

    def __init__(self, experience_store):
        self._store = experience_store

    @property
    def name(self) -> str:
        return "load_experience"

    @property
    def description(self) -> str:
        return (
            "Load a specific experience (procedural memory) by name. "
            "Returns the full markdown content with step-by-step instructions. "
            "Use experience_search first to find relevant experiences."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Experience name (e.g., 'scrape-paginated-api-results')",
                },
            },
            "required": ["name"],
        }

    async def execute(self, **kwargs) -> str:
        name = kwargs.get("name", "")

        if not name:
            return json.dumps({"success": False, "error": "name is required"})

        try:
            content = await self._store.load_content(name)
            if content is None:
                # Try listing available experiences for suggestion
                all_exp = await self._store.list_all()
                available = [e.name for e in all_exp[:10]]
                return json.dumps({
                    "success": False,
                    "error": f"Experience '{name}' not found",
                    "available": available,
                })
            return json.dumps({
                "success": True,
                "name": name,
                "content": content,
            })
        except Exception as e:
            logger.warning(f"load_experience failed: {e}")
            return json.dumps({"success": False, "error": str(e)})


def create_experience_tools(experience_store) -> list:
    """Create and return experience tools for registration with the agent."""
    return [
        ExperienceSearchTool(experience_store),
        LoadExperienceTool(experience_store),
    ]
