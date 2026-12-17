"""Tests for LaTeX-native paper authoring."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "auto-research" / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(SCRIPTS))
    # dataclasses resolves field types via sys.modules during class creation.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(SCRIPTS))
    return module


syntax = _load("manuscript_syntax")
converter = _load("build_paper_tex")
documents = _load("x_research_documents")


class TestDocumentFormats:
    def test_paper_is_authored_in_latex(self):
        assert documents.PAPER.is_latex_source
        assert documents.PAPER.working == "paper/main.tex"

    def test_reproducibility_stays_markdown(self):
        assert not documents.REPRODUCIBILITY.is_latex_source
        assert documents.REPRODUCIBILITY.working.endswith(".md")

    def test_working_basenames_cover_both_documents(self):
        assert documents.WORKING_BASENAMES == {"main.tex", "report.md"}

    def test_build_products_live_beside_the_source(self):
        assert documents.PAPER.tex.startswith("paper/")
        assert documents.PAPER.pdf.startswith("paper/")

    def test_only_finished_artifacts_are_delivered(self):
        assert documents.PAPER.delivered == "deliverables/paper.pdf"
        assert documents.REPRODUCIBILITY.delivered.startswith("deliverables/")


class TestWorkspaceLayout:
    def test_code_and_experiment_are_separate_directories(self):
        assert documents.CODE_DIR != documents.EXPERIMENT_DIR

    def test_stage8_accepts_the_code_repo_entry_point(self, tmp_path):
        validator = _load("validate_completion")
        (tmp_path / "experiment_plan.md").write_text("plan", encoding="utf-8")
        (tmp_path / "code").mkdir()
        (tmp_path / "code" / "experiment.py").write_text("print(1)", encoding="utf-8")
        assert validator._check_required(str(tmp_path), 8) == []

    def test_stage8_blocks_when_no_entry_point_exists(self, tmp_path):
        validator = _load("validate_completion")
        (tmp_path / "experiment_plan.md").write_text("plan", encoding="utf-8")
        assert validator._check_required(str(tmp_path), 8)

class TestAuditArtifactLocation:
    def test_audit_reports_are_canonically_written_to_review(self):
        for name in documents.AUDIT_ARTIFACTS:
            assert documents.audit_path(name) == f"review/{name}"

    def test_paper_directory_holds_no_audit_reports(self):
        """paper/ must stay a LaTeX repository a publisher could take as-is."""
        for name in documents.AUDIT_ARTIFACTS:
            assert not documents.audit_path(name).startswith("paper/")

    def test_missing_artifact_resolves_to_the_canonical_path(self, tmp_path):
        assert documents.resolve_audit_path(str(tmp_path), "review.md") == "review/review.md"

    def test_legacy_paper_location_is_still_found(self, tmp_path):
        (tmp_path / "paper").mkdir()
        (tmp_path / "paper" / "review.md").write_text("old", encoding="utf-8")
        assert documents.resolve_audit_path(str(tmp_path), "review.md") == "paper/review.md"

    def test_canonical_location_wins_over_legacy(self, tmp_path):
        for directory in ("paper", "review"):
            (tmp_path / directory).mkdir()
            (tmp_path / directory / "review.md").write_text(directory, encoding="utf-8")
        assert documents.resolve_audit_path(str(tmp_path), "review.md") == "review/review.md"


class TestManuscriptSyntax:
    @pytest.mark.parametrize(
        "path,expected",
        [
            ("paper/draft.tex", syntax.LATEX),
            ("paper/revised.TEX", syntax.LATEX),
            ("reproducibility/draft.md", syntax.MARKDOWN),
            ("notes", syntax.MARKDOWN),
        ],
    )
    def test_format_for_path(self, path, expected):
        assert syntax.format_for_path(path) == expected

    def test_latex_structure_probes(self):
        text = (
            "\\begin{tabular}{ll}a & b \\\\\\end{tabular}\n"
            "\\begin{lstlisting}\ncode\n\\end{lstlisting}\n"
            "\\includegraphics{f.png}\n"
        )
        assert syntax.has_table(text, syntax.LATEX)
        assert syntax.has_code_block(text, syntax.LATEX)
        assert syntax.has_figure(text, syntax.LATEX)

    def test_markdown_probes_do_not_fire_on_latex(self):
        text = "\\begin{tabular}{ll}a & b\\end{tabular}"
        assert not syntax.has_table(text, syntax.MARKDOWN)

    def test_latex_citations_split_multiple_keys(self):
        keys = syntax.citations("\\citep{a2024,b2023} \\citet{c2022}", syntax.LATEX)
        assert keys == ["a2024,b2023", "c2022"]

    def test_markdown_citation_tags(self):
        keys = syntax.citations("[citation](a2024)[/citation]", syntax.MARKDOWN)
        assert keys == ["a2024"]

    def test_appendix_command_form(self):
        found = syntax.find_appendix(
            "\\section{Results}\nBody.\n\\appendix\n\\section{Extra}\nPayload.",
            syntax.LATEX,
        )
        assert found["heading"] == "\\appendix"
        assert "Payload." in found["payload"]
        assert "Body." in found["main_body"]

    def test_appendix_titled_form_stops_at_peer_section(self):
        found = syntax.find_appendix(
            "\\section{Results}\nBody.\n"
            "\\section{Appendix A. Extras}\nPayload.\n"
            "\\section{Acknowledgments}\nThanks.",
            syntax.LATEX,
        )
        assert found["heading"] == "Appendix A. Extras"
        assert "Payload." in found["payload"]
        assert "Thanks." not in found["payload"]

    def test_appendix_honours_configured_heading_hint(self):
        found = syntax.find_appendix(
            "\\section{Results}\nBody.\n\\section{Extended Details}\nPayload.",
            syntax.LATEX,
            "Extended Details",
        )
        assert found["heading"] == "Extended Details"

    def test_no_appendix_returns_none(self):
        assert syntax.find_appendix("\\section{Results}\nBody.", syntax.LATEX) is None

    def test_strip_path_bearing_markup_removes_graphics_arguments(self):
        cleaned = syntax.strip_path_bearing_markup(
            "\\includegraphics[width=\\linewidth]{figures/a.png}\nProse.",
            syntax.LATEX,
        )
        assert "figures/a.png" not in cleaned
        assert "Prose." in cleaned

    def test_strip_path_bearing_markup_keeps_prose_paths(self):
        cleaned = syntax.strip_path_bearing_markup(
            "We read /home/user/sessions/session_1/out.json.", syntax.LATEX
        )
        assert "/home/user/sessions/session_1/out.json" in cleaned

    def test_strip_path_bearing_markup_handles_markdown_images(self):
        cleaned = syntax.strip_path_bearing_markup(
            "![cap](figures/a.png)\nProse.", syntax.MARKDOWN
        )
        assert "figures/a.png" not in cleaned


class TestLatexSourceHelpers:
    def test_detects_full_document(self):
        assert converter.is_full_latex_document(
            "\\documentclass{article}\n"
            "\\begin{document}\nBody\n\\end{document}\n"
        )
        assert not converter.is_full_latex_document("\\documentclass{article}\n")
        assert not converter.is_full_latex_document(
            "\\documentclass{article}\n\\begin{document}\n"
        )
        assert not converter.is_full_latex_document(
            "\\documentclass{article}\n\\end{document}\n"
        )
        assert not converter.is_full_latex_document("\\section{Only a body}")

    def test_extracts_figure_references(self):
        refs = converter.latex_figure_references(
            "\\includegraphics[width=\\linewidth]{figures/a.png}\n"
            "\\includegraphics{figures/b.pdf}\n"
            "\\includegraphics{figures/a.png}\n"
        )
        assert refs == ["figures/a.png", "figures/b.pdf"]

    def test_undefined_citation_keys(self):
        missing = converter.undefined_citation_keys(
            "\\citep{known2024,missing2025} \\citet{known2024}", ["known2024"]
        )
        assert missing == ["missing2025"]


class TestLatexNativeBuild:
    #: main.tex owns its preamble, so bodies under test are wrapped minimally.
    _PREAMBLE = "\\documentclass{article}\n\\usepackage{graphicx}\n\\begin{document}\n"
    _POSTAMBLE = "\n\\end{document}\n"

    def _build(self, tmp_path, source):
        paper = tmp_path / "paper"
        deliverables = tmp_path / "deliverables"
        paper.mkdir()
        deliverables.mkdir()
        if "\\documentclass" not in source:
            source = self._PREAMBLE + source + self._POSTAMBLE
        (paper / "main.tex").write_text(source, encoding="utf-8")
        (deliverables / "references.bib").write_text(
            "@article{known2024, title={T}, author={A}, year={2024}}\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "build_paper_tex.py"),
                "--input", str(paper / "main.tex"),
                "--output", str(deliverables / "paper.tex"),
                "--bib", str(deliverables / "references.bib"),
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return (deliverables / "paper.tex").read_text(encoding="utf-8"), result.stdout

    def test_authored_preamble_reaches_the_build_output(self, tmp_path):
        tex, _ = self._build(
            tmp_path,
            "\\documentclass[10pt,twocolumn]{article}\n\\begin{document}\n"
            "\\section{Intro}\nText \\citep{known2024}.\n\\end{document}\n",
        )
        assert "\\documentclass[10pt,twocolumn]{article}" in tex
        assert "\\section{Intro}" in tex

    def test_fragment_without_preamble_is_rejected(self, tmp_path):
        paper = tmp_path / "paper"
        paper.mkdir()
        (paper / "main.tex").write_text("\\section{Body only}\n", encoding="utf-8")
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "build_paper_tex.py"),
                "--input", str(paper / "main.tex"),
                "--output", str(paper / "paper.tex"),
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "documentclass" in result.stderr
        # The message must tell the agent how to recover, not just what broke.
        assert "template" in result.stderr.lower()

    def test_latex_body_is_not_escaped(self, tmp_path):
        tex, _ = self._build(
            tmp_path, "\\section{Intro}\nLiteral 50\\% and \\citep{known2024}.\n"
        )
        # The author's own escaping must survive untouched.
        assert "50\\%" in tex
        assert "\\citep{known2024}" in tex

    def test_two_column_float_survives(self, tmp_path):
        tex, _ = self._build(
            tmp_path,
            "\\section{Intro}\n\\begin{figure*}[t]\n\\caption{Wide}\n\\end{figure*}\n",
        )
        assert "\\begin{figure*}" in tex

    def test_full_document_preamble_is_preserved(self, tmp_path):
        tex, _ = self._build(
            tmp_path,
            "\\documentclass[10pt,twocolumn]{article}\n\\begin{document}\n"
            "\\section{Intro}\nText.\n\\end{document}\n",
        )
        assert "\\documentclass[10pt,twocolumn]{article}" in tex

    def test_missing_citation_key_is_reported(self, tmp_path):
        _, out = self._build(
            tmp_path, "\\section{Intro}\nText \\citep{ghost2030}.\n"
        )
        assert "ghost2030" in out

    def test_missing_figure_is_replaced_not_fatal(self, tmp_path):
        tex, _ = self._build(
            tmp_path,
            "\\section{Intro}\n\\includegraphics{figures/absent.png}\n",
        )
        assert "Figure missing" in tex
        assert "figures/absent.png" not in tex

    def test_unicode_maths_is_converted_for_pdflatex(self, tmp_path):
        tex, _ = self._build(
            tmp_path,
            "\\section{Intro}\nAccuracy \u2265 0.9, speedup 3\u00d7, x \u2192 y.\n",
        )
        assert "\u2265" not in tex and "\u00d7" not in tex and "\u2192" not in tex
        assert "$\\geq$" in tex

    def test_unicode_inside_math_span_is_not_nested(self, tmp_path):
        tex, _ = self._build(tmp_path, "\\section{Intro}\nLet $z \u2208 R$ hold.\n")
        assert "$z \\in R$" in tex

    def test_unicode_inside_display_environment_is_not_nested(self, tmp_path):
        tex, _ = self._build(
            tmp_path,
            "\\section{Intro}\n\\begin{equation}\n\\alpha \u2264 \\beta\n\\end{equation}\n",
        )
        assert "\\alpha \\leq \\beta" in tex
        assert "$\\leq$" not in tex
