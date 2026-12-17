"""Academic search tool — structured API client for OpenAlex, Semantic Scholar, and arXiv.

Provides structured paper metadata (titles, authors, DOIs, citation counts,
abstracts, venue names) that DuckDuckGo web_search cannot return.

Cascade order: Semantic Scholar → OpenAlex → arXiv.
"""

import asyncio
import json
import re
import time
from typing import Any, Dict, List, Optional

import httpx
from loguru import logger

from copanion.tools.base import (
    BaseTool,
    create_json_schema,
    create_integer_property,
    create_string_property,
)

# API endpoints
S2_API_URL = "https://api.semanticscholar.org/graph/v1"
OPENALEX_API_URL = "https://api.openalex.org"
ARXIV_API_URL = "https://export.arxiv.org/api/query"

# Fields to request from Semantic Scholar
S2_FIELDS = "title,authors,year,venue,externalIds,abstract,citationCount,url,publicationDate"

# Timeout for all HTTP requests
HTTP_TIMEOUT = 30.0
_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_PROVIDER_MAX_RETRIES = 1
_PROVIDER_RETRY_DELAY_S = 1.0
_PROVIDER_RETRY_DELAY_CAP_S = 5.0
_s2_lock = asyncio.Lock()
_openalex_lock = asyncio.Lock()

# arXiv asks API consumers to throttle to ~1 request every 3 seconds and
# returns 429 Too Many Requests when burst-fired (their gateway is shared
# infrastructure). Without this limiter, parallel academic_search calls
# from the agent caused intermittent 429s during shortlist stages.
# Module-level so multiple tool instances share the same window.
_ARXIV_MIN_INTERVAL_S = 3.0
_arxiv_lock = asyncio.Lock()
_arxiv_last_call_monotonic: float = 0.0
# arXiv recommends an exponential back-off when 429s do occur. We keep
# this small (single retry, 5s wait) to avoid stalling the whole tool
# call when the rate limit was triggered by a sibling caller.
_ARXIV_RETRY_AFTER_S = 5.0
_ARXIV_MAX_RETRIES = 1


class AcademicSearchTool(BaseTool):
    """Search academic databases for papers with structured metadata.

    Returns papers with title, authors, year, venue, DOI, arXiv ID, citation
    count, and abstract. Falls back through multiple APIs for robustness.
    """

    # pure HTTP read; safe to parallelize.
    is_read_only = True

    def __init__(
        self,
        s2_api_key: str = "",
        openalex_email: str = "",
    ):
        self._s2_api_key = s2_api_key
        self._openalex_email = openalex_email

    @property
    def name(self) -> str:
        return "academic_search"

    @property
    def description(self) -> str:
        return (
            "Search academic databases (Semantic Scholar, OpenAlex, arXiv) "
            "for papers. Returns schema-versioned JSON with complete structured "
            "metadata: title, all authors, year, venue, DOI, arXiv ID, citation "
            "count, abstract, URL, and source provider. "
            "Use this instead of web_search when you need paper metadata."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "query": create_string_property(
                    description="Search query (3-6 keywords recommended)",
                ),
                "max_results": create_integer_property(
                    description="Maximum number of results to return (default: 20, max: 50)",
                    minimum=1,
                    maximum=50,
                    default=20,
                ),
                "year_from": create_integer_property(
                    description="Filter: minimum publication year (optional)",
                ),
                "year_to": create_integer_property(
                    description="Filter: maximum publication year (optional)",
                ),
            },
            required=["query"],
            description="Search academic databases for papers",
        )

    async def execute(self, **kwargs) -> str:
        query = kwargs.get("query", "")
        max_results = min(kwargs.get("max_results", 20), 50)
        year_from = kwargs.get("year_from")
        year_to = kwargs.get("year_to")

        if not query.strip():
            return json.dumps(
                {
                    "schema_version": 1,
                    "query": query,
                    "count": 0,
                    "papers": [],
                    "error": "query cannot be empty",
                }
            )

        results: List[Dict[str, Any]] = []
        provider_errors: List[str] = []
        completed_providers = 0

        # Try Semantic Scholar first (best metadata)
        try:
            results = await self._search_semantic_scholar(query, max_results, year_from, year_to)
            completed_providers += 1
            if results:
                logger.info(
                    f"academic_search: S2 returned {len(results)} results for '{query[:50]}'"
                )
        except Exception as e:
            logger.warning(f"academic_search: Semantic Scholar failed: {e}")
            provider_errors.append(f"semantic_scholar: {type(e).__name__}")

        # Fallback to OpenAlex if S2 didn't return enough
        if len(results) < max_results:
            try:
                remaining = max_results - len(results)
                oa_results = await self._search_openalex(query, remaining, year_from, year_to)
                completed_providers += 1
                if oa_results:
                    # Deduplicate by title (case-insensitive)
                    existing_titles = {
                        r["title"].lower().strip() for r in results if r.get("title")
                    }
                    for paper in oa_results:
                        if paper.get("title", "").lower().strip() not in existing_titles:
                            results.append(paper)
                            existing_titles.add(paper["title"].lower().strip())
                    logger.info(f"academic_search: added {len(oa_results)} OpenAlex results")
            except Exception as e:
                logger.warning(f"academic_search: OpenAlex failed: {e}")
                provider_errors.append(f"openalex: {type(e).__name__}")

        # Fallback to arXiv if still not enough
        if len(results) < max_results:
            try:
                remaining = max_results - len(results)
                arxiv_results = await self._search_arxiv(query, remaining)
                completed_providers += 1
                if arxiv_results:
                    existing_titles = {
                        r["title"].lower().strip() for r in results if r.get("title")
                    }
                    for paper in arxiv_results:
                        if paper.get("title", "").lower().strip() not in existing_titles:
                            results.append(paper)
                            existing_titles.add(paper["title"].lower().strip())
                    logger.info(f"academic_search: added {len(arxiv_results)} arXiv results")
            except Exception as e:
                logger.warning(f"academic_search: arXiv failed: {e}")
                provider_errors.append(f"arxiv: {type(e).__name__}")

        results = results[:max_results]
        payload: Dict[str, Any] = {
            "schema_version": 1,
            "query": query,
            "count": len(results),
            "papers": results,
        }
        if provider_errors:
            payload["provider_warnings"] = provider_errors
        if completed_providers == 0:
            payload["error"] = "all academic providers unavailable"
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @staticmethod
    def _retry_delay(response: httpx.Response) -> float:
        value = response.headers.get("Retry-After", "")
        try:
            delay = float(value)
        except (TypeError, ValueError):
            delay = _PROVIDER_RETRY_DELAY_S
        return max(0.0, min(delay, _PROVIDER_RETRY_DELAY_CAP_S))

    async def _get_with_retry(
        self,
        provider: str,
        lock: asyncio.Lock,
        url: str,
        **kwargs: Any,
    ) -> httpx.Response:
        async with lock:
            for attempt in range(_PROVIDER_MAX_RETRIES + 1):
                try:
                    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
                        response = await client.get(url, **kwargs)
                except httpx.TransportError as exc:
                    if attempt >= _PROVIDER_MAX_RETRIES:
                        raise
                    logger.warning(
                        f"academic_search: {provider} transport error "
                        f"{type(exc).__name__}; retrying in "
                        f"{_PROVIDER_RETRY_DELAY_S:g}s"
                    )
                    await asyncio.sleep(_PROVIDER_RETRY_DELAY_S)
                    continue
                if (
                    response.status_code in _RETRYABLE_STATUS_CODES
                    and attempt < _PROVIDER_MAX_RETRIES
                ):
                    delay = self._retry_delay(response)
                    logger.warning(
                        f"academic_search: {provider} returned "
                        f"{response.status_code}; retrying in {delay:g}s"
                    )
                    await asyncio.sleep(delay)
                    continue
                response.raise_for_status()
                return response
        raise RuntimeError(f"{provider} request retry loop exhausted")

    async def _search_semantic_scholar(
        self,
        query: str,
        max_results: int,
        year_from: Optional[int],
        year_to: Optional[int],
    ) -> List[Dict[str, Any]]:
        """Search Semantic Scholar API."""
        params: Dict[str, Any] = {
            "query": query,
            "limit": max_results,
            "fields": S2_FIELDS,
        }

        # Year range filter
        if year_from or year_to:
            yr_from = year_from or ""
            yr_to = year_to or ""
            params["year"] = f"{yr_from}-{yr_to}"

        headers: Dict[str, str] = {}
        if self._s2_api_key:
            headers["x-api-key"] = self._s2_api_key

        resp = await self._get_with_retry(
            "Semantic Scholar",
            _s2_lock,
            f"{S2_API_URL}/paper/search",
            params=params,
            headers=headers,
        )
        data = resp.json()

        papers = []
        for item in data.get("data", []):
            papers.append(self._normalize_s2_paper(item))
        return papers

    async def _search_openalex(
        self,
        query: str,
        max_results: int,
        year_from: Optional[int],
        year_to: Optional[int],
    ) -> List[Dict[str, Any]]:
        """Search OpenAlex API."""
        params: Dict[str, Any] = {
            "search": query,
            "per_page": max_results,
            "select": "id,doi,title,authorships,publication_year,primary_location,cited_by_count,abstract_inverted_index",
        }

        # Year filter
        filters = []
        if year_from:
            filters.append(f"from_publication_date:{year_from}-01-01")
        if year_to:
            filters.append(f"to_publication_date:{year_to}-12-31")
        if filters:
            params["filter"] = ",".join(filters)

        if self._openalex_email:
            params["mailto"] = self._openalex_email

        resp = await self._get_with_retry(
            "OpenAlex",
            _openalex_lock,
            f"{OPENALEX_API_URL}/works",
            params=params,
        )
        data = resp.json()

        papers = []
        for item in data.get("results", []):
            papers.append(self._normalize_openalex_paper(item))
        return papers

    async def _search_arxiv(
        self,
        query: str,
        max_results: int,
    ) -> List[Dict[str, Any]]:
        """Search arXiv API (Atom feed).

        Throttled to ~1 request per ``_ARXIV_MIN_INTERVAL_S`` seconds via a
        module-level asyncio lock so concurrent academic_search calls don't
        burst-fire arXiv's shared gateway (which returns 429 under load).
        Retries once with a fixed back-off if a 429 sneaks through.
        """
        global _arxiv_last_call_monotonic

        params = {
            "search_query": f"all:{query}",
            "start": 0,
            "max_results": max_results,
            "sortBy": "relevance",
            "sortOrder": "descending",
        }

        attempt = 0
        while True:
            # Rate-limit gate: hold the lock only across the sleep + the
            # http call, then release for the next caller.
            async with _arxiv_lock:
                now = time.monotonic()
                wait = _ARXIV_MIN_INTERVAL_S - (now - _arxiv_last_call_monotonic)
                if wait > 0:
                    await asyncio.sleep(wait)
                try:
                    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
                        resp = await client.get(ARXIV_API_URL, params=params)
                finally:
                    _arxiv_last_call_monotonic = time.monotonic()

            if resp.status_code == 429 and attempt < _ARXIV_MAX_RETRIES:
                attempt += 1
                logger.warning(
                    f"academic_search: arXiv returned 429 (attempt {attempt}); "
                    f"backing off {_ARXIV_RETRY_AFTER_S}s and retrying"
                )
                await asyncio.sleep(_ARXIV_RETRY_AFTER_S)
                continue

            resp.raise_for_status()
            return self._parse_arxiv_atom(resp.text)

    # ── Normalization helpers ────────────────────────────────────────

    @staticmethod
    def _normalize_s2_paper(item: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize a Semantic Scholar paper to our standard format."""
        ext_ids = item.get("externalIds") or {}
        authors = [a.get("name", "") for a in (item.get("authors") or [])]
        return {
            "title": (item.get("title") or "").strip(),
            "authors": authors,
            "year": item.get("year"),
            "venue": (item.get("venue") or "").strip(),
            "doi": ext_ids.get("DOI", ""),
            "arxiv_id": ext_ids.get("ArXiv", ""),
            "citation_count": item.get("citationCount", 0),
            "abstract": item.get("abstract") or "",
            "url": item.get("url", ""),
            "source": "semantic_scholar",
        }

    @staticmethod
    def _normalize_openalex_paper(item: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize an OpenAlex paper to our standard format."""
        # Reconstruct abstract from inverted_index
        abstract = ""
        inv_idx = item.get("abstract_inverted_index")
        if inv_idx:
            try:
                # Inverted index: {word: [positions]}
                word_positions = []
                for word, positions in inv_idx.items():
                    for pos in positions:
                        word_positions.append((pos, word))
                word_positions.sort()
                abstract = " ".join(w for _, w in word_positions)
            except Exception:
                pass

        # Extract authors
        authors = []
        for authorship in item.get("authorships") or []:
            author_info = authorship.get("author", {})
            name = author_info.get("display_name", "")
            if name:
                authors.append(name)

        # Extract venue from primary_location
        venue = ""
        primary_loc = item.get("primary_location") or {}
        source = primary_loc.get("source") or {}
        venue = source.get("display_name", "")

        # Extract DOI
        doi_raw = item.get("doi", "") or ""
        doi = doi_raw.replace("https://doi.org/", "").strip()

        return {
            "title": (item.get("title") or "").strip(),
            "authors": authors,
            "year": item.get("publication_year"),
            "venue": venue,
            "doi": doi,
            "arxiv_id": "",  # OpenAlex doesn't directly provide arXiv ID in search
            "citation_count": item.get("cited_by_count", 0),
            "abstract": abstract,
            "url": item.get("id", ""),  # OpenAlex URL
            "source": "openalex",
        }

    @staticmethod
    def _parse_arxiv_atom(xml_text: str) -> List[Dict[str, Any]]:
        """Parse arXiv Atom feed into normalized papers."""
        import xml.etree.ElementTree as ET

        papers = []
        ns = {"atom": "http://www.w3.org/2005/Atom"}

        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return papers

        for entry in root.findall("atom:entry", ns):
            title_el = entry.find("atom:title", ns)
            title = (title_el.text or "").strip().replace("\n", " ") if title_el is not None else ""

            abstract_el = entry.find("atom:summary", ns)
            abstract = (
                (abstract_el.text or "").strip().replace("\n", " ")
                if abstract_el is not None
                else ""
            )

            authors = []
            for author_el in entry.findall("atom:author", ns):
                name_el = author_el.find("atom:name", ns)
                if name_el is not None and name_el.text:
                    authors.append(name_el.text.strip())

            published_el = entry.find("atom:published", ns)
            year = None
            if published_el is not None and published_el.text:
                year_match = re.match(r"(\d{4})", published_el.text)
                if year_match:
                    year = int(year_match.group(1))

            # Extract arXiv ID from the id element
            id_el = entry.find("atom:id", ns)
            arxiv_url = id_el.text.strip() if id_el is not None and id_el.text else ""
            arxiv_id = ""
            if "arxiv.org/abs/" in arxiv_url:
                arxiv_id = arxiv_url.split("arxiv.org/abs/")[-1]
                # Remove version suffix for cleaner ID
                arxiv_id = re.sub(r"v\d+$", "", arxiv_id)

            # Look for DOI link
            doi = ""
            for link in entry.findall("atom:link", ns):
                href = link.get("href", "")
                if "doi.org" in href:
                    doi = href.replace("https://doi.org/", "").replace("http://doi.org/", "")
                    break

            papers.append(
                {
                    "title": title,
                    "authors": authors,
                    "year": year,
                    "venue": "arXiv",
                    "doi": doi,
                    "arxiv_id": arxiv_id,
                    "citation_count": None,  # arXiv doesn't provide citation counts
                    "abstract": abstract,
                    "url": arxiv_url,
                    "source": "arxiv",
                }
            )

        return papers
