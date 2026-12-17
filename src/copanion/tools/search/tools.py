"""Web search tools."""

import asyncio
import json
from typing import Any, Awaitable, Callable, Dict, Optional

import aiohttp
from loguru import logger

from copanion.tools.base import BaseTool, create_json_schema, create_string_property, create_number_property
from copanion.core.exceptions import ToolExecutionError


class WebSearchTool(BaseTool):
    """Search the web using Serper (Google) with DuckDuckGo fallback."""

    # pure HTTP read, safe to fan out in parallel.
    is_read_only = True

    def __init__(
        self,
        serper_api_key: str = "",
        *,
        backend: str = "auto",
        hosted_search: Optional[Callable[[str, int], Awaitable[str]]] = None,
    ):
        super().__init__()
        self._serper_api_key = serper_api_key
        self._backend = str(backend or "auto").strip().lower()
        self._hosted_search = hosted_search
        if self._backend not in {"auto", "hosted", "serper", "duckduckgo"}:
            raise ValueError(f"Unknown web search backend: {backend!r}")
        if self._backend == "hosted" and not callable(hosted_search):
            raise ValueError("hosted_search callback is required for hosted backend")

    @property
    def name(self) -> str:
        """Tool name."""
        return "web_search"

    @property
    def description(self) -> str:
        """Tool description."""
        if self._backend == "hosted":
            return "Search the live web using provider-hosted search. Returns sourced results."
        return "Search the web using Google (via Serper API). Returns search results with titles, URLs, and snippets."

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "query": create_string_property(description="Search query — keep it concise and natural like a human would type. "),
                "max_results": create_number_property(description="Maximum number of results to return (default: 5)"),
            },
            required=["query"],
        )

    async def execute(self, **kwargs) -> str:
        """Execute web search.

        Strategy: try Serper first (if API key provided), fall back to DuckDuckGo
        on failure or if no key is configured.

        Args:
            **kwargs: Tool parameters (query, max_results)

        Returns:
            Search results as formatted string
        """
        query = kwargs.get("query")
        max_results = kwargs.get("max_results", 5)

        if not query:
            raise ToolExecutionError("Search query is required")

        try:
            max_results = max(1, min(int(max_results or 5), 10))
        except (TypeError, ValueError):
            max_results = 5

        if self._backend == "hosted":
            try:
                return await self._hosted_search(query, max_results)  # type: ignore[misc]
            except Exception as exc:
                raise ToolExecutionError(f"Hosted web search failed: {exc}") from exc

        # Try Serper first
        if self._backend in {"auto", "serper"} and self._serper_api_key:
            try:
                return await self._search_serper(query, max_results)
            except Exception as e:
                if self._backend == "serper":
                    raise
                logger.warning(f"Serper search failed, falling back to DuckDuckGo: {e}")

        if self._backend == "serper":
            raise ToolExecutionError("SERPER_API_KEY is required for Serper backend")

        # Fallback to DuckDuckGo
        return await self._search_ddg(query, max_results)

    async def _search_serper(self, query: str, max_results: int) -> str:
        """Search using Serper.dev Google Search API."""
        url = "https://google.serper.dev/search"
        headers = {
            "X-API-KEY": self._serper_api_key,
            "Content-Type": "application/json",
        }
        payload = {"q": query, "num": max_results}

        logger.debug(f"Serper search: {query}")

        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    raise ToolExecutionError(f"Serper API returned {resp.status}: {body}")
                data = await resp.json()

        organic = data.get("organic", [])
        if not organic:
            return f"No results found for: {query}"

        formatted_results = []
        for i, result in enumerate(organic[:max_results], 1):
            title = result.get("title", "No title")
            url = result.get("link", "No URL")
            snippet = result.get("snippet", "No description")
            formatted_results.append(
                f"{i}. **{title}**\n   URL: {url}\n   {snippet}"
            )

        output = f"Search results for '{query}':\n\n" + "\n\n".join(formatted_results)
        logger.debug(f"Serper returned {len(organic)} results")
        return output

    async def _search_ddg(self, query: str, max_results: int) -> str:
        """Search using DuckDuckGo (free, no API key needed)."""
        try:
            from ddgs import DDGS
        except ImportError:
            raise ToolExecutionError(
                "No search backend available. Either set SERPER_API_KEY or install ddgs: pip install ddgs"
            )

        logger.debug(f"DuckDuckGo search: {query}")

        loop = asyncio.get_event_loop()
        results = await loop.run_in_executor(
            None,
            lambda: list(DDGS().text(query, max_results=max_results))
        )

        if not results:
            return f"No results found for: {query}"

        formatted_results = []
        for i, result in enumerate(results, 1):
            title = result.get("title", "No title")
            url = result.get("href", result.get("link", "No URL"))
            snippet = result.get("body", result.get("snippet", "No description"))
            formatted_results.append(
                f"{i}. **{title}**\n   URL: {url}\n   {snippet}"
            )

        output = f"Search results for '{query}':\n\n" + "\n\n".join(formatted_results)
        logger.debug(f"DuckDuckGo returned {len(results)} results")
        return output
