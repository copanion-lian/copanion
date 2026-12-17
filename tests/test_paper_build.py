import importlib.util
import hashlib
import re
import sys
from pathlib import Path

import pytest


def _load_build_paper_tex():
    root = Path(__file__).resolve().parents[1]
    path = root / "skills" / "auto-research" / "scripts" / "build_paper_tex.py"
    spec = importlib.util.spec_from_file_location("build_paper_tex", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sanitize_text_preserves_unicode_symbols_inside_existing_math():
    build_paper_tex = _load_build_paper_tex()

    text = "$r_value(x,y) ∈ R^k$ and $w(x) ∈ Δ^(k-1)$ in prose."
    sanitized = build_paper_tex.sanitize_text(text)

    assert "$r_value(x,y) \\in R^k$" in sanitized
    assert "$w(x) \\in \\Delta^(k-1)$" in sanitized
    assert "$\\in$" not in sanitized
    assert "$\\Delta$" not in sanitized


def test_sanitize_text_wraps_unicode_symbols_in_running_text():
    build_paper_tex = _load_build_paper_tex()

    sanitized = build_paper_tex.sanitize_text("Use x ∈ S and Δ changes.")

    assert "x $\\in$ S" in sanitized
    assert "$\\Delta$ changes" in sanitized


def test_prepare_bibliography_does_not_mutate_canonical_bytes(tmp_path):
    build_paper_tex = _load_build_paper_tex()
    bibliography = tmp_path / "references.bib"
    original = (
        "@article{known2024, title={Canonical}, author={Doe, Jane}, "
        "year={2024}, month = September}\n"
    )
    bibliography.write_text(original, encoding="utf-8")

    keys = build_paper_tex._prepare_bibliography(str(bibliography))

    assert keys == ["known2024"]
    assert bibliography.read_text(encoding="utf-8") == original


def test_prepare_bibliography_reads_parenthesized_multiline_entry(tmp_path):
    build_paper_tex = _load_build_paper_tex()
    bibliography = tmp_path / "references.bib"
    original = (
        "@article(\n"
        "  known2024,\n"
        "  title={Canonical},\n"
        "  author={Doe, Jane},\n"
        "  year={2024}\n"
        ")\n"
    )
    bibliography.write_text(original, encoding="utf-8")

    assert build_paper_tex._prepare_bibliography(str(bibliography)) == ["known2024"]
    assert bibliography.read_text(encoding="utf-8") == original


































def test_stage_markdown_figures_refreshes_workspace_relative_source(tmp_path):
    build_paper_tex = _load_build_paper_tex()
    paper = tmp_path / "paper"
    experiment = tmp_path / "experiment" / "figures"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    experiment.mkdir(parents=True)
    (deliverables / "figures").mkdir(parents=True)
    source = experiment / "result.png"
    source.write_bytes(b"new figure")
    target = deliverables / "figures" / "result.png"
    target.write_bytes(b"old figure")
    markdown = paper / "revised.md"
    text = "![Result](experiment/figures/result.png)"
    markdown.write_text(text, encoding="utf-8")

    dependencies = build_paper_tex.stage_figures(
        text, str(markdown), str(deliverables)
    )

    assert dependencies == [str(source)]
    assert target.read_bytes() == b"new figure"


def test_figure_paths_are_detected_in_latex_sources(tmp_path):
    """Without this the export staleness check never sees a changed figure."""
    build_paper_tex = _load_build_paper_tex()
    paper = tmp_path / "paper"
    experiment = tmp_path / "experiment" / "figures"
    deliverables = tmp_path / "deliverables"
    paper.mkdir()
    experiment.mkdir(parents=True)
    deliverables.mkdir()
    source = experiment / "result.png"
    source.write_bytes(b"figure bytes")
    main = paper / "main.tex"
    text = (
        "\\documentclass{article}\n\\begin{document}\n"
        "\\includegraphics{experiment/figures/result.png}\n\\end{document}\n"
    )
    main.write_text(text, encoding="utf-8")

    # references omitted, exactly as the export validator calls it
    resolved = build_paper_tex.resolve_figure_paths(
        text, str(main), str(deliverables)
    )

    assert resolved == [str(source)]


def test_stage_markdown_figures_rejects_workspace_escape(tmp_path):
    build_paper_tex = _load_build_paper_tex()
    paper = tmp_path / "workspace" / "paper"
    deliverables = tmp_path / "workspace" / "deliverables"
    paper.mkdir(parents=True)
    deliverables.mkdir()
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"secret")
    markdown = paper / "revised.md"
    text = f"![Result]({outside})"

    assert build_paper_tex.stage_figures(
        text, str(markdown), str(deliverables)
    ) == []
    assert not (deliverables / "figures" / "secret.png").exists()


def test_stage_markdown_figures_rejects_basename_collision(tmp_path):
    build_paper_tex = _load_build_paper_tex()
    workspace = tmp_path / "workspace"
    paper = workspace / "paper"
    deliverables = workspace / "deliverables"
    first = workspace / "experiment" / "figures" / "same.png"
    second = workspace / "results" / "figures" / "same.png"
    paper.mkdir(parents=True)
    deliverables.mkdir()
    first.parent.mkdir(parents=True)
    second.parent.mkdir(parents=True)
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    markdown = paper / "revised.md"
    text = (
        "![First](experiment/figures/same.png)\n"
        "![Second](results/figures/same.png)"
    )

    with pytest.raises(ValueError, match="basename collision"):
        build_paper_tex.stage_figures(
            text, str(markdown), str(deliverables)
        )




































