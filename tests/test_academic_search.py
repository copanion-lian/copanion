"""Tests for academic_search tool."""

import json
import os

import httpx
import pytest
from unittest.mock import AsyncMock, patch, MagicMock

from copanion.tools.research.academic_search import AcademicSearchTool


# ── Sample API responses ─────────────────────────────────────────────

SAMPLE_S2_RESPONSE = {
    "total": 2,
    "data": [
        {
            "title": "Attention Is All You Need",
            "authors": [
                {"name": "Ashish Vaswani"},
                {"name": "Noam Shazeer"},
            ],
            "year": 2017,
            "venue": "NeurIPS",
            "externalIds": {"DOI": "10.5555/3295222.3295349", "ArXiv": "1706.03762"},
            "abstract": "The dominant sequence transduction models are based on complex recurrent or convolutional neural networks.",
            "citationCount": 120000,
            "url": "https://www.semanticscholar.org/paper/xxx",
            "publicationDate": "2017-06-12",
        },
        {
            "title": "BERT: Pre-training of Deep Bidirectional Transformers",
            "authors": [{"name": "Jacob Devlin"}],
            "year": 2019,
            "venue": "NAACL",
            "externalIds": {"DOI": "10.18653/v1/N19-1423"},
            "abstract": "We introduce a new language representation model called BERT.",
            "citationCount": 80000,
            "url": "https://www.semanticscholar.org/paper/yyy",
            "publicationDate": "2019-06-04",
        },
    ],
}

SAMPLE_OPENALEX_RESPONSE = {
    "results": [
        {
            "id": "https://openalex.org/W12345",
            "doi": "https://doi.org/10.1234/test",
            "title": "A Novel Method for Graph Neural Networks",
            "authorships": [
                {"author": {"display_name": "Alice Chen"}},
                {"author": {"display_name": "Bob Smith"}},
            ],
            "publication_year": 2023,
            "primary_location": {
                "source": {"display_name": "ICML"}
            },
            "cited_by_count": 42,
            "abstract_inverted_index": {
                "We": [0],
                "propose": [1],
                "a": [2],
                "new": [3],
                "method.": [4],
            },
        }
    ],
}

SAMPLE_ARXIV_RESPONSE = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/2401.12345v1</id>
    <title>Deep Learning for Scientific Discovery</title>
    <summary>This paper surveys deep learning methods applied to science.</summary>
    <author><name>Jane Doe</name></author>
    <author><name>John Doe</name></author>
    <published>2024-01-15T00:00:00Z</published>
  </entry>
</feed>
"""


class TestAcademicSearchToolMetadata:
    """Test tool metadata and schema."""

    def test_name(self):
        tool = AcademicSearchTool()
        assert tool.name == "academic_search"

    def test_schema_has_required_query(self):
        tool = AcademicSearchTool()
        schema = tool.input_schema
        assert "query" in schema["properties"]
        assert "query" in schema["required"]

    def test_schema_has_optional_params(self):
        tool = AcademicSearchTool()
        schema = tool.input_schema
        assert "max_results" in schema["properties"]
        assert schema["properties"]["max_results"]["default"] == 20
        assert schema["properties"]["max_results"]["maximum"] == 50
        assert "year_from" in schema["properties"]
        assert "year_to" in schema["properties"]

    def test_to_dict(self):
        tool = AcademicSearchTool()
        d = tool.to_dict()
        assert d["type"] == "function"
        assert d["function"]["name"] == "academic_search"


class TestS2Normalization:
    """Test Semantic Scholar response normalization."""

    def test_normalize_s2_paper(self):
        paper = SAMPLE_S2_RESPONSE["data"][0]
        normalized = AcademicSearchTool._normalize_s2_paper(paper)
        assert normalized["title"] == "Attention Is All You Need"
        assert "Ashish Vaswani" in normalized["authors"]
        assert normalized["year"] == 2017
        assert normalized["venue"] == "NeurIPS"
        assert normalized["doi"] == "10.5555/3295222.3295349"
        assert normalized["arxiv_id"] == "1706.03762"
        assert normalized["citation_count"] == 120000
        assert normalized["source"] == "semantic_scholar"

    def test_normalize_s2_paper_missing_fields(self):
        paper = {"title": "Minimal", "authors": None, "externalIds": None}
        normalized = AcademicSearchTool._normalize_s2_paper(paper)
        assert normalized["title"] == "Minimal"
        assert normalized["authors"] == []
        assert normalized["doi"] == ""
        assert normalized["arxiv_id"] == ""


class TestOpenAlexNormalization:
    """Test OpenAlex response normalization."""

    def test_normalize_openalex_paper(self):
        paper = SAMPLE_OPENALEX_RESPONSE["results"][0]
        normalized = AcademicSearchTool._normalize_openalex_paper(paper)
        assert normalized["title"] == "A Novel Method for Graph Neural Networks"
        assert "Alice Chen" in normalized["authors"]
        assert "Bob Smith" in normalized["authors"]
        assert normalized["year"] == 2023
        assert normalized["venue"] == "ICML"
        assert normalized["doi"] == "10.1234/test"
        assert normalized["citation_count"] == 42
        assert "propose" in normalized["abstract"]
        assert normalized["source"] == "openalex"

    def test_inverted_index_reconstruction(self):
        paper = SAMPLE_OPENALEX_RESPONSE["results"][0]
        normalized = AcademicSearchTool._normalize_openalex_paper(paper)
        assert normalized["abstract"] == "We propose a new method."


class TestArxivParsing:
    """Test arXiv Atom feed parsing."""

    def test_parse_arxiv_atom(self):
        papers = AcademicSearchTool._parse_arxiv_atom(SAMPLE_ARXIV_RESPONSE)
        assert len(papers) == 1
        paper = papers[0]
        assert paper["title"] == "Deep Learning for Scientific Discovery"
        assert "Jane Doe" in paper["authors"]
        assert "John Doe" in paper["authors"]
        assert paper["year"] == 2024
        assert paper["arxiv_id"] == "2401.12345"
        assert paper["venue"] == "arXiv"
        assert paper["source"] == "arxiv"

    def test_parse_empty_feed(self):
        empty = '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'
        papers = AcademicSearchTool._parse_arxiv_atom(empty)
        assert papers == []

    def test_parse_invalid_xml(self):
        papers = AcademicSearchTool._parse_arxiv_atom("not xml at all")
        assert papers == []


class TestSearchExecution:
    """Test the execute method with mocked HTTP calls."""

    async def test_empty_query_returns_error(self):
        tool = AcademicSearchTool()
        result = await tool.execute(query="  ")
        payload = json.loads(result)
        assert payload["count"] == 0
        assert payload["papers"] == []
        assert payload["error"] == "query cannot be empty"

    async def test_default_max_results_is_20(self, monkeypatch):
        observed = []

        async def mock_s2(self, query, max_results, year_from, year_to):
            observed.append(max_results)
            return [
                {
                    "title": f"Paper {index}",
                    "authors": [],
                    "year": 2026,
                    "venue": "Test",
                    "doi": "",
                    "arxiv_id": "",
                    "citation_count": 0,
                    "abstract": "",
                    "url": "",
                    "source": "semantic_scholar",
                }
                for index in range(max_results)
            ]

        monkeypatch.setattr(AcademicSearchTool, "_search_semantic_scholar", mock_s2)

        payload = json.loads(await AcademicSearchTool().execute(query="test"))

        assert observed == [20]
        assert payload["count"] == 20

    async def test_s2_success(self):
        tool = AcademicSearchTool(s2_api_key="test-key")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = SAMPLE_S2_RESPONSE
        mock_resp.raise_for_status = MagicMock()

        with patch("httpx.AsyncClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.get.return_value = mock_resp
            client_instance.__aenter__ = AsyncMock(return_value=client_instance)
            client_instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = client_instance

            result = await tool.execute(query="attention mechanism", max_results=5)

        payload = json.loads(result)
        assert payload["schema_version"] == 1
        assert payload["count"] == 2
        assert payload["papers"][0]["title"] == "Attention Is All You Need"
        assert payload["papers"][1]["title"].startswith("BERT")

    async def test_success_preserves_every_author(self, monkeypatch):
        authors = [f"Author {index}" for index in range(75)]
        abstract = "A" * 1200

        async def mock_s2(self, query, max_results, year_from, year_to):
            return [{
                "title": "Large Collaboration",
                "authors": authors,
                "year": 2024,
                "venue": "Test",
                "doi": "10.1234/example",
                "arxiv_id": "",
                "citation_count": 1,
                "abstract": abstract,
                "url": "https://example.com",
                "source": "semantic_scholar",
            }]

        monkeypatch.setattr(AcademicSearchTool, "_search_semantic_scholar", mock_s2)
        result = await AcademicSearchTool().execute(query="collaboration", max_results=1)

        payload = json.loads(result)
        assert payload["papers"][0]["authors"] == authors
        assert payload["papers"][0]["abstract"] == abstract

    async def test_s2_failure_falls_back_to_openalex(self):
        tool = AcademicSearchTool(openalex_email="test@example.com")

        mock_s2_resp = MagicMock()
        mock_s2_resp.raise_for_status.side_effect = Exception("S2 rate limited")

        mock_oa_resp = MagicMock()
        mock_oa_resp.status_code = 200
        mock_oa_resp.json.return_value = SAMPLE_OPENALEX_RESPONSE
        mock_oa_resp.raise_for_status = MagicMock()

        call_count = 0

        async def mock_get(url, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            if "semanticscholar" in url:
                return mock_s2_resp
            return mock_oa_resp

        with patch("httpx.AsyncClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.get = mock_get
            client_instance.__aenter__ = AsyncMock(return_value=client_instance)
            client_instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = client_instance

            result = await tool.execute(query="graph neural networks")

        assert "Graph Neural Networks" in result

    async def test_all_apis_fail_returns_no_results(self):
        tool = AcademicSearchTool()

        with patch("httpx.AsyncClient") as MockClient:
            client_instance = AsyncMock()
            mock_resp = MagicMock()
            mock_resp.raise_for_status.side_effect = Exception("API down")
            client_instance.get.return_value = mock_resp
            client_instance.__aenter__ = AsyncMock(return_value=client_instance)
            client_instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = client_instance

            result = await tool.execute(query="test query")

        payload = json.loads(result)
        assert payload["count"] == 0
        assert payload["papers"] == []
        assert payload["error"] == "all academic providers unavailable"
        assert len(payload["provider_warnings"]) == 3

    async def test_s2_504_retries_once_then_succeeds(self):
        tool = AcademicSearchTool()
        unavailable = MagicMock(status_code=504, headers={})
        success = MagicMock(status_code=200, headers={})
        success.json.return_value = SAMPLE_S2_RESPONSE
        success.raise_for_status = MagicMock()

        with (
            patch("httpx.AsyncClient") as MockClient,
            patch("asyncio.sleep", new=AsyncMock()) as mock_sleep,
        ):
            client_instance = AsyncMock()
            client_instance.get = AsyncMock(side_effect=[unavailable, success])
            client_instance.__aenter__ = AsyncMock(return_value=client_instance)
            client_instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = client_instance

            payload = json.loads(
                await tool.execute(query="attention", max_results=2)
            )

        assert payload["count"] == 2
        mock_sleep.assert_awaited_once_with(1.0)

    async def test_s2_transport_error_retries_once_then_succeeds(self):
        tool = AcademicSearchTool()
        success = MagicMock(status_code=200, headers={})
        success.json.return_value = SAMPLE_S2_RESPONSE
        success.raise_for_status = MagicMock()

        with (
            patch("httpx.AsyncClient") as MockClient,
            patch("asyncio.sleep", new=AsyncMock()) as mock_sleep,
        ):
            client_instance = AsyncMock()
            client_instance.get = AsyncMock(side_effect=[
                httpx.ReadTimeout("temporary timeout"),
                success,
            ])
            client_instance.__aenter__ = AsyncMock(return_value=client_instance)
            client_instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = client_instance

            payload = json.loads(
                await tool.execute(query="attention", max_results=2)
            )

        assert payload["count"] == 2
        mock_sleep.assert_awaited_once_with(1.0)

    async def test_max_results_capped_at_50(self):
        """Verify that max_results is capped at 50 even if user passes higher."""
        tool = AcademicSearchTool()

        captured_params = {}
        mock_resp = MagicMock()
        mock_resp.json.return_value = SAMPLE_S2_RESPONSE
        mock_resp.raise_for_status = MagicMock()

        async def capture_get(url, *args, **kwargs):
            if "semanticscholar" in url:
                captured_params.update(kwargs.get("params", {}))
            return mock_resp

        with patch("httpx.AsyncClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.get = capture_get
            client_instance.__aenter__ = AsyncMock(return_value=client_instance)
            client_instance.__aexit__ = AsyncMock(return_value=False)
            MockClient.return_value = client_instance

            await tool.execute(query="test", max_results=100)

        assert captured_params.get("limit") == 50


class TestLiveIntegration:
    """Live integration tests — only run when S2_API_KEY is available.

    Run with: pytest tests/test_academic_search.py -v -k live --s2-api-key=YOUR_KEY
    """

    @pytest.mark.skipif(
        not os.environ.get("S2_API_KEY"),
        reason="Live test requires S2_API_KEY",
    )
    async def test_live_s2_search(self):
        """Integration test against real Semantic Scholar API."""
        tool = AcademicSearchTool(
            s2_api_key=os.environ.get("S2_API_KEY", ""),
        )
        result = await tool.execute(query="attention mechanism transformer", max_results=3)
        payload = json.loads(result)
        assert payload["schema_version"] == 1
        assert payload["status"] == "ok"
        assert any("attention" in paper["title"].casefold() for paper in payload["papers"])
