from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "skills/research-literature-screen/scripts/extract_bibtex.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("extract_bibtex", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _candidate(title: str, key: str, *, body: str | None = None) -> str:
    entry = body or (
        f"@article{{{key},\n"
        f"  title={{{title}}},\n"
        "  author={Doe, Jane},\n"
        "  year={2025}\n"
        "}"
    )
    return (
        f"### {title}\n"
        "- **Authors**: Jane Doe\n"
        "- **Year**: 2025 | **Venue**: Test\n"
        "- **BibTeX**:\n"
        f"```bibtex\n{entry}\n```\n"
    )


def _doi_entry(
    key: str = "doe2025",
    *,
    title: str = "Submitted Title",
    author: str = "Wrong, Alice",
    year: str = "2024",
    doi: str = "10.1234/example",
) -> str:
    return (
        f"@article{{{key},\n"
        f"  title={{{title}}},\n"
        f"  author={{{author}}},\n"
        f"  year={{{year}}},\n"
        f"  doi={{{doi}}}\n"
        "}"
    )


def _canonical_entry(
    key: str = "provider-key",
    *,
    title: str = "Canonical Title",
    author: str = "Doe, Jane and Right, Alice",
    year: str = "2025",
    doi: str = "10.1234/example",
) -> str:
    return (
        f"@article{{{key},\n"
        f"  title={{{title}}},\n"
        f"  author={{{author}}},\n"
        f"  year={{{year}}},\n"
        f"  doi={{{doi}}}\n"
        "}"
    )


def test_extracts_balanced_entries_and_writes_atomically(tmp_path: Path) -> None:
    module = _load_module()
    text = "# Candidates\n\n" + _candidate("A {Nested} Title", "doe2025a") + _candidate(
        "Second", "doe2025b"
    )
    (tmp_path / "candidates.md").write_text(text, encoding="utf-8")
    args = module.build_parser().parse_args(["--workspace", str(tmp_path)])

    result = module.run(args)

    output = (tmp_path / "paper/references.bib").read_text(encoding="utf-8")
    assert result["coverage"] == 1.0
    assert result["entry_count"] == 2
    assert output.count("@article") == 2
    assert "A {Nested} Title" in output


@pytest.mark.parametrize("second_title", ["First", "Different"])
def test_rejects_duplicate_keys(tmp_path: Path, second_title: str) -> None:
    module = _load_module()
    text = _candidate("First", "same2025") + _candidate(second_title, "same2025")
    (tmp_path / "candidates.md").write_text(text, encoding="utf-8")
    args = module.build_parser().parse_args(["--workspace", str(tmp_path)])

    with pytest.raises(module.BibTeXError, match="Duplicate BibTeX key"):
        module.run(args)


def test_rejects_insufficient_coverage_without_overwriting_output(tmp_path: Path) -> None:
    module = _load_module()
    complete = _candidate("Complete", "complete2025")
    missing = (
        "### Missing\n- **Authors**: Jane Doe\n"
        "- **Year**: 2025 | **Venue**: Test\n"
    )
    (tmp_path / "candidates.md").write_text(complete + missing, encoding="utf-8")
    output = tmp_path / "paper/references.bib"
    output.parent.mkdir()
    output.write_text("ORIGINAL\n", encoding="utf-8")
    args = module.build_parser().parse_args([
        "--workspace", str(tmp_path),
        "--minimum-coverage", "0.95",
    ])

    with pytest.raises(module.BibTeXError, match="exactly one"):
        module.run(args)

    assert output.read_text(encoding="utf-8") == "ORIGINAL\n"


def test_multiple_declarations_cannot_mask_a_missing_candidate(tmp_path: Path) -> None:
    module = _load_module()
    first = _candidate(
        "First",
        "first2025",
        body=(
            "@article{first2025, title={First}, author={Doe, Jane}, year={2025}}\n"
            "@article{extra2025, title={Extra}, author={Doe, Jane}, year={2025}}"
        ),
    )
    missing = (
        "### Missing\n- **Authors**: Jane Doe\n"
        "- **Year**: 2025 | **Venue**: Test\n"
    )
    (tmp_path / "candidates.md").write_text(first + missing, encoding="utf-8")
    args = module.build_parser().parse_args(["--workspace", str(tmp_path)])

    with pytest.raises(module.BibTeXError, match="exactly one"):
        module.run(args)


def test_rejects_unbalanced_entry(tmp_path: Path) -> None:
    module = _load_module()
    malformed = "@article{bad2025,\n title={Missing close}\n"
    (tmp_path / "candidates.md").write_text(
        _candidate("Bad", "bad2025", body=malformed),
        encoding="utf-8",
    )
    args = module.build_parser().parse_args(["--workspace", str(tmp_path)])

    with pytest.raises(module.BibTeXError, match="Unbalanced"):
        module.run(args)


def test_parses_parenthesized_entry_with_braced_parentheses(tmp_path: Path) -> None:
    module = _load_module()
    entry = (
        "@article(test2025,\n"
        "  title={Evaluation of f(x) under change},\n"
        "  author={Doe, Jane},\n"
        "  year={2025}\n"
        ")"
    )
    (tmp_path / "candidates.md").write_text(
        _candidate("Parenthesized", "test2025", body=entry),
        encoding="utf-8",
    )
    args = module.build_parser().parse_args(["--workspace", str(tmp_path)])

    result = module.run(args)

    assert result["keys"] == ["test2025"]
    assert "f(x)" in (tmp_path / "paper/references.bib").read_text(encoding="utf-8")


def test_doi_resolution_replaces_all_submitted_metadata(tmp_path: Path, monkeypatch) -> None:
    module = _load_module()
    source = _candidate("Submitted Title", "doe2025", body=_doi_entry())
    (tmp_path / "candidates.md").write_text(source, encoding="utf-8")
    monkeypatch.setattr(module, "_fetch_doi_bibtex", lambda _doi: _canonical_entry())
    args = module.build_parser().parse_args([
        "--workspace", str(tmp_path), "--verify-doi-metadata",
    ])

    result = module.run(args)

    output = (tmp_path / "paper/references.bib").read_text(encoding="utf-8")
    assert result["doi_verified_count"] == 1
    assert "@article{doe2025," in output
    assert "Canonical Title" in output
    assert "Doe, Jane and Right, Alice" in output
    assert "year={2025}" in output
    assert "Submitted Title" not in output
    assert "Wrong, Alice" not in output


@pytest.mark.parametrize("prefix", [
    "https://doi.org/",
    "http://doi.org/",
    "HTTPS://DOI.ORG/",
    "https://dx.doi.org/",
])
def test_doi_url_form_is_normalized_before_resolution(
    tmp_path: Path,
    monkeypatch,
    prefix: str,
) -> None:
    module = _load_module()
    source = _candidate(
        "Submitted Title",
        "doe2025",
        body=_doi_entry(doi=prefix + "10.1234/example"),
    )
    (tmp_path / "candidates.md").write_text(source, encoding="utf-8")
    observed: list[str] = []

    def resolve(doi: str) -> str:
        observed.append(doi)
        return _canonical_entry()

    monkeypatch.setattr(module, "_fetch_doi_bibtex", resolve)
    args = module.build_parser().parse_args([
        "--workspace", str(tmp_path), "--verify-doi-metadata",
    ])

    assert module.run(args)["doi_verified_count"] == 1
    assert observed == ["10.1234/example"]


def test_doi_receipt_makes_check_offline_and_detects_staleness(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_module()
    source = tmp_path / "candidates.md"
    source.write_text(
        _candidate("Submitted Title", "doe2025", body=_doi_entry()),
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "_fetch_doi_bibtex", lambda _doi: _canonical_entry())
    write_args = module.build_parser().parse_args([
        "--workspace", str(tmp_path), "--verify-doi-metadata",
    ])
    module.run(write_args)

    monkeypatch.setattr(
        module,
        "_fetch_doi_bibtex",
        lambda _doi: pytest.fail("check mode must not use the network"),
    )
    check_args = module.build_parser().parse_args([
        "--workspace", str(tmp_path), "--verify-doi-metadata", "--check",
    ])
    assert module.run(check_args)["doi_verified_count"] == 1

    source.write_text(source.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    with pytest.raises(module.BibTeXError, match="stale"):
        module.run(check_args)


def test_rejects_malformed_or_mismatched_canonical_response(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_module()
    (tmp_path / "candidates.md").write_text(
        _candidate("Submitted Title", "doe2025", body=_doi_entry()),
        encoding="utf-8",
    )
    args = module.build_parser().parse_args([
        "--workspace", str(tmp_path), "--verify-doi-metadata",
    ])

    monkeypatch.setattr(module, "_fetch_doi_bibtex", lambda _doi: "not bibtex")
    with pytest.raises(module.BibTeXError, match="header is malformed"):
        module.run(args)

    module = _load_module()

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return _canonical_entry(doi="10.9999/different").encode("utf-8")

    monkeypatch.setattr(module.urllib.request, "urlopen", lambda *args, **kwargs: _Response())
    with pytest.raises(module.BibTeXError, match="different DOI"):
        module._fetch_doi_bibtex("10.1234/example")


def test_rejects_unsupported_local_bibtex_without_network_mode(tmp_path: Path) -> None:
    module = _load_module()
    entry = (
        "@article{doe2025,\n"
        "  title={Verified} # {Title},\n"
        "  author={Doe, Jane},\n"
        "  year={2025}\n"
        "}"
    )
    (tmp_path / "candidates.md").write_text(
        _candidate("Verified Title", "doe2025", body=entry),
        encoding="utf-8",
    )
    args = module.build_parser().parse_args(["--workspace", str(tmp_path)])

    with pytest.raises(module.BibTeXError, match="Unsupported BibTeX value syntax"):
        module.run(args)


def test_non_doi_entry_requires_core_bibliographic_fields(tmp_path: Path) -> None:
    module = _load_module()
    entry = "@misc{incomplete2025, note={A note only}}"
    (tmp_path / "candidates.md").write_text(
        _candidate("Incomplete", "incomplete2025", body=entry),
        encoding="utf-8",
    )
    args = module.build_parser().parse_args(["--workspace", str(tmp_path)])

    with pytest.raises(module.BibTeXError, match="missing: title, author, year"):
        module.run(args)


def test_missing_candidate_declaration_is_rejected(tmp_path: Path) -> None:
    module = _load_module()
    (tmp_path / "candidates.md").write_text(
        "### Missing\n- **Authors**: Jane Doe\n- **Year**: 2025 | **Venue**: Test\n",
        encoding="utf-8",
    )
    args = module.build_parser().parse_args(["--workspace", str(tmp_path)])

    with pytest.raises(module.BibTeXError, match="exactly one"):
        module.run(args)


@pytest.mark.parametrize(
    "metadata",
    [
        "- **Authors**: Jane Doe\n",
        "- **Year**: 2025 | **Venue**: Test\n",
    ],
)
def test_partial_candidate_metadata_is_rejected(
    tmp_path: Path,
    metadata: str,
) -> None:
    module = _load_module()
    (tmp_path / "candidates.md").write_text(
        "### Malformed\n" + metadata +
        "```bibtex\n@article{bad2025, title={Bad}, author={Doe, Jane}, year={2025}}\n```\n",
        encoding="utf-8",
    )
    args = module.build_parser().parse_args(["--workspace", str(tmp_path)])

    with pytest.raises(module.BibTeXError, match="Authors and Year"):
        module.run(args)


def test_invalid_utf8_is_reported_cleanly(tmp_path: Path) -> None:
    module = _load_module()
    (tmp_path / "candidates.md").write_bytes(b"\xff\xfe")
    args = module.build_parser().parse_args(["--workspace", str(tmp_path)])

    with pytest.raises(module.BibTeXError, match="not valid UTF-8"):
        module.run(args)


def test_receipt_must_match_each_canonical_entry(tmp_path: Path, monkeypatch) -> None:
    module = _load_module()
    (tmp_path / "candidates.md").write_text(
        _candidate("Submitted Title", "doe2025", body=_doi_entry()),
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "_fetch_doi_bibtex", lambda _doi: _canonical_entry())
    write_args = module.build_parser().parse_args([
        "--workspace", str(tmp_path), "--verify-doi-metadata",
    ])
    module.run(write_args)
    receipt_path = tmp_path / "paper/references.metadata.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["entries"] = []
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    check_args = module.build_parser().parse_args([
        "--workspace", str(tmp_path), "--verify-doi-metadata", "--check",
    ])

    with pytest.raises(module.BibTeXError, match="does not match"):
        module.run(check_args)


def test_receipt_root_must_be_an_object(tmp_path: Path, monkeypatch) -> None:
    module = _load_module()
    (tmp_path / "candidates.md").write_text(
        _candidate("Submitted Title", "doe2025", body=_doi_entry()),
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "_fetch_doi_bibtex", lambda _doi: _canonical_entry())
    write_args = module.build_parser().parse_args([
        "--workspace", str(tmp_path), "--verify-doi-metadata",
    ])
    module.run(write_args)
    receipt_path = tmp_path / "paper/references.metadata.json"
    receipt_path.write_text("[]", encoding="utf-8")
    check_args = module.build_parser().parse_args([
        "--workspace", str(tmp_path), "--verify-doi-metadata", "--check",
    ])

    with pytest.raises(module.BibTeXError, match="JSON object"):
        module.run(check_args)
