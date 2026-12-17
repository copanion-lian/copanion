from __future__ import annotations

import importlib.util
import json
from pathlib import Path


def _load_validator():
    path = (
        Path(__file__).resolve().parents[1]
        / "skills"
        / "research-literature-search"
        / "scripts"
        / "validate_completion.py"
    )
    spec = importlib.util.spec_from_file_location(
        "research_literature_search_validate_completion", path
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_valid_workspace(root: Path) -> None:
    literature = root / "idea" / "literature"
    results = literature / "search_results"
    reviews = root / "idea" / "literature_reviews"
    results.mkdir(parents=True)
    reviews.mkdir(parents=True)

    (literature / "searches.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "searches": [
                    {
                        "id": "S1",
                        "query": "vector quantization",
                        "search_tool": "academic_search",
                        "time_range": "all years",
                        "inclusion_criteria": "Relevant research papers.",
                        "exclusion_criteria": "Unrelated results.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (literature / "papers.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "papers": [
                    {
                        "id": "P1",
                        "title": "Vector Quantization",
                        "authors": ["A. Researcher"],
                        "year": 2026,
                        "venue": "Test",
                        "abstract": "Abstract",
                        "url": "https://example.com/paper",
                        "bibtex": None,
                        "full_text_path": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (results / "S1.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "search_id": "S1",
                "search_tool": "academic_search",
                "query": "vector quantization",
                "parameters": {
                    "max_results": 20,
                    "year_from": None,
                    "year_to": None,
                },
                "executed_at": "2026-09-21T00:00:00Z",
                "status": "completed",
                "error": None,
                "provider_warnings": [],
                "candidates": [
                    {
                        "rank": 1,
                        "raw_result": {
                            "title": "Vector Quantization",
                            "authors": ["A. Researcher"],
                            "year": 2026,
                            "venue": "Test",
                            "abstract": "Abstract",
                            "url": "https://example.com/paper",
                            "doi": None,
                            "arxiv_id": None,
                            "citation_count": None,
                            "source": "semantic_scholar",
                        },
                        "screening": {
                            "decision": "included",
                            "reason": "Directly relevant.",
                            "paper_id": "P1",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (reviews / "background.md").write_text("# Background\n", encoding="utf-8")


def test_validator_accepts_traceable_search_results(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_valid_workspace(tmp_path)

    assert validator.validate_workspace(tmp_path) == []


def test_validator_rejects_pending_screening(tmp_path: Path) -> None:
    validator = _load_validator()
    _write_valid_workspace(tmp_path)
    result_path = tmp_path / "idea" / "literature" / "search_results" / "S1.json"
    result = json.loads(result_path.read_text(encoding="utf-8"))
    result["candidates"][0]["screening"]["decision"] = "pending"
    result_path.write_text(json.dumps(result), encoding="utf-8")

    errors = validator.validate_workspace(tmp_path)

    assert any("must be included or excluded" in error for error in errors)
