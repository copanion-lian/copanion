"""Deterministic publication-artifact resolution and layout preflight."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Mapping

from .evidence import EvidenceFinding


_OVERFULL = re.compile(
    r"Overfull \\(?:hbox|vbox) \(([0-9.]+)pt too (?:wide|high)\).*?(?:lines? ([0-9]+)(?:--([0-9]+))?)?",
    re.IGNORECASE,
)
_TEX_INPUT = re.compile(r"\\(?:input|include)\s*\{([^}]+)\}")
_BIBLIOGRAPHY = re.compile(r"\\bibliography\s*\{([^}]+)\}")
_BIB_RESOURCE = re.compile(r"\\addbibresource(?:\[[^]]*\])?\s*\{([^}]+)\}")
_GRAPHICS = re.compile(r"\\includegraphics(?:\[[^]]*\])?\s*\{([^}]+)\}")


@dataclass(frozen=True)
class PublicationInputs:
    """Caller-resolved artifacts and policies for deterministic layout checks."""

    workspace_root: Path
    canonical_pdf: Path
    mirrors: tuple[Path, ...] = ()
    source: Path | None = None
    latex_log: Path | None = None
    contract: Path | None = None
    layout: Mapping[str, Any] | None = None
    venue_mode: str | None = None
    metadata_policy: Mapping[str, Any] | None = None
    require_text: bool = False


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_latex_log(
    log_path: Path | None,
    *,
    threshold_pt: float,
    require_log: bool,
) -> list[EvidenceFinding]:
    """Inspect one caller-selected LaTeX log for deterministic failures."""
    if log_path is None or not log_path.is_file():
        findings = [EvidenceFinding("block", "latex_log_missing", "final-mode LaTeX log is missing")] if require_log else []
        return findings
    text = log_path.read_text(encoding="utf-8", errors="replace")
    findings: list[EvidenceFinding] = []
    deterministic_errors = (
        (r"undefined references?", "undefined_reference", "LaTeX log reports undefined references"),
        (r"undefined citations?", "undefined_citation", "LaTeX log reports undefined citations"),
        (r"Float too large", "float_too_large", "LaTeX log reports a float that is too large"),
        (r"Too many unprocessed floats", "unprocessed_floats", "LaTeX log reports unprocessed floats"),
    )
    for pattern, code, message in deterministic_errors:
        if re.search(pattern, text, re.IGNORECASE):
            findings.append(EvidenceFinding("block", code, message))
    for match in _OVERFULL.finditer(text):
        amount = float(match.group(1))
        if amount <= threshold_pt:
            continue
        start = match.group(2) or "?"
        end = match.group(3) or start
        findings.append(EvidenceFinding(
            "block", "overfull_box",
            f"LaTeX overfull box is {amount:.2f}pt beyond the limit at source lines {start}-{end}",
        ))
    return findings


def _intersection_area(first: tuple[float, float, float, float], second: tuple[float, float, float, float]) -> float:
    width = max(0.0, min(first[2], second[2]) - max(first[0], second[0]))
    height = max(0.0, min(first[3], second[3]) - max(first[1], second[1]))
    return width * height


def inspect_pdf_geometry(
    pdf: Path,
    layout: Mapping[str, Any],
    require_text: bool,
) -> list[EvidenceFinding]:
    """Inspect PDF text and graphics geometry against an explicit layout policy."""
    import pymupdf

    findings: list[EvidenceFinding] = []
    margin = float(layout.get("minimum_margin_pt") or 18.0)
    gutter = float(layout.get("gutter_width_pt") or 18.0)
    two_column = layout.get("two_column") is True
    blank_word_limit = int(layout.get("nearly_blank_word_limit") or 12)
    minimum_font = float(layout.get("minimum_font_size_pt") or 5.5)
    with pymupdf.open(pdf) as document:
        for page_index, page in enumerate(document):
            page_number = page_index + 1
            rect = page.rect
            words = page.get_text("words")
            blocks = [
                (
                    tuple(float(value) for value in block[:4]),
                    str(block[4]).strip(),
                )
                for block in page.get_text("blocks")
                if len(block) >= 7 and int(block[6]) == 0 and str(block[4]).strip()
            ]
            if require_text and len(document) > 1 and page_number not in {1, len(document)} and len(words) <= blank_word_limit:
                findings.append(EvidenceFinding(
                    "block", "nearly_blank_page",
                    f"page {page_number} has only {len(words)} words and may be an isolated float page",
                ))
            for block, text in blocks:
                word_count = len(text.split())
                page_furniture = (
                    word_count <= 10
                    and (block[3] < margin * 1.5 or block[1] > rect.height - margin * 1.5)
                )
                if page_furniture:
                    continue
                if (
                    block[0] < margin
                    or block[1] < margin
                    or block[2] > rect.width - margin
                    or block[3] > rect.height - margin
                ):
                    findings.append(EvidenceFinding(
                        "block", "margin_crossing",
                        f"page {page_number} has text outside the configured page margins",
                    ))
                    break
            if two_column:
                center = rect.width / 2.0
                usable_width = max(1.0, rect.width - 2 * margin)
                for block, _text in blocks:
                    block_width = block[2] - block[0]
                    block_center = (block[0] + block[2]) / 2.0
                    top_matter = page_number == 1 and block[1] < rect.height * 0.28
                    centered_full_width = (
                        block_width >= usable_width * 0.68
                        and abs(block_center - center) <= usable_width * 0.08
                    )
                    crosses = block[0] < center - gutter / 2 and block[2] > center + gutter / 2
                    offset_column_block = abs(block_center - center) > usable_width * 0.10
                    if crosses and offset_column_block and not top_matter and not centered_full_width:
                        findings.append(EvidenceFinding(
                            "block", "gutter_crossing",
                            f"page {page_number} has a text block crossing the two-column gutter",
                        ))
                        break
            coordinates = [block for block, _text in blocks]
            for first_index, first in enumerate(coordinates):
                first_area = max(1.0, (first[2] - first[0]) * (first[3] - first[1]))
                for second in coordinates[first_index + 1:]:
                    second_area = max(1.0, (second[2] - second[0]) * (second[3] - second[1]))
                    overlap = _intersection_area(first, second)
                    if overlap > 4.0 and overlap / min(first_area, second_area) > 0.10:
                        findings.append(EvidenceFinding(
                            "block", "text_overlap",
                            f"page {page_number} contains overlapping text blocks",
                        ))
                        break
                else:
                    continue
                break
            raw = page.get_text("dict")
            graphic_rects = [
                tuple(float(value) for value in block.get("bbox", (0, 0, 0, 0)))
                for block in raw.get("blocks", [])
                if int(block.get("type", 0)) == 1 and block.get("bbox")
            ]
            graphic_rects.extend(
                tuple(float(value) for value in drawing["rect"])
                for drawing in page.get_drawings()
                if drawing.get("rect") is not None
            )
            for graphic in graphic_rects if require_text else []:
                if (
                    (graphic[2] - graphic[0]) >= rect.width * 0.95
                    and (graphic[3] - graphic[1]) >= rect.height * 0.95
                ):
                    continue
                if (
                    graphic[0] < margin
                    or graphic[1] < margin
                    or graphic[2] > rect.width - margin
                    or graphic[3] > rect.height - margin
                ):
                    findings.append(EvidenceFinding(
                        "block", "graphic_margin_crossing",
                        f"page {page_number} has an image or drawing outside the configured margins",
                    ))
                    break
                if two_column:
                    center = rect.width / 2.0
                    usable_width = max(1.0, rect.width - 2 * margin)
                    width = graphic[2] - graphic[0]
                    graphic_center = (graphic[0] + graphic[2]) / 2.0
                    crosses = graphic[0] < center - gutter / 2 and graphic[2] > center + gutter / 2
                    centered_full_width = (
                        width >= usable_width * 0.68
                        and abs(graphic_center - center) <= usable_width * 0.08
                    )
                    if crosses and not centered_full_width:
                        findings.append(EvidenceFinding(
                            "block", "graphic_gutter_crossing",
                            f"page {page_number} has an image or drawing crossing the gutter from one column",
                        ))
                        break
            sizes = [
                float(span.get("size") or 0.0)
                for block in raw.get("blocks", [])
                for line in block.get("lines", [])
                for span in line.get("spans", [])
                if str(span.get("text") or "").strip()
            ]
            if sizes and min(sizes) < minimum_font:
                findings.append(EvidenceFinding(
                    "block", "font_too_small",
                    f"page {page_number} contains {min(sizes):.2f}pt text below the {minimum_font:.2f}pt minimum",
                ))
    return findings


def _relative_path(root: Path, path: Path | None) -> str | None:
    if path is None:
        return None
    return path.resolve().relative_to(root.resolve()).as_posix()


def _policy_hash(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _source_dependencies(root: Path, source: Path | None) -> tuple[Path, ...]:
    """Return workspace-local TeX/BibTeX inputs reachable from ``source``."""
    if source is None or not source.is_file():
        return ()
    root = root.resolve()
    pending = [source.resolve()]
    visited: set[Path] = set()
    dependencies: set[Path] = set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        text = current.read_text(encoding="utf-8", errors="replace")
        text = "\n".join(re.sub(r"(?<!\\)%.*$", "", line) for line in text.splitlines())
        referenced: list[Path] = []
        for value in _TEX_INPUT.findall(text):
            path = Path(value.strip())
            referenced.append(path if path.suffix else path.with_suffix(".tex"))
        for values in _BIBLIOGRAPHY.findall(text):
            for value in values.split(","):
                path = Path(value.strip())
                referenced.append(path if path.suffix else path.with_suffix(".bib"))
        for value in _BIB_RESOURCE.findall(text):
            referenced.append(Path(value.strip()))
        for value in _GRAPHICS.findall(text):
            path = Path(value.strip())
            candidates = (
                [path]
                if path.suffix
                else [path.with_suffix(suffix) for suffix in (".pdf", ".png", ".jpg", ".jpeg", ".eps")]
            )
            referenced.extend(
                candidate for candidate in candidates
                if (current.parent / candidate).is_file()
            )
        for relative in referenced:
            candidate = (current.parent / relative).resolve()
            try:
                candidate.relative_to(root)
            except ValueError as exc:
                raise ValueError(
                    f"publication source dependency is outside the workspace: {relative}"
                ) from exc
            if not candidate.is_file() or candidate == source.resolve():
                continue
            dependencies.add(candidate)
            if candidate.suffix.lower() == ".tex":
                pending.append(candidate)
    return tuple(sorted(dependencies))


def inspect_source_structure(
    root: Path,
    source: Path | None,
    metadata_policy: Mapping[str, Any],
) -> list[EvidenceFinding]:
    """Detect unambiguous paper-structure defects in canonical LaTeX."""
    if source is None or not source.is_file():
        return []
    source_files = (source, *_source_dependencies(root, source))
    text = "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in source_files
        if path.suffix.lower() == ".tex"
    )
    text = "\n".join(re.sub(r"(?<!\\)%.*$", "", line) for line in text.splitlines())
    findings: list[EvidenceFinding] = []
    if metadata_policy.get("author_required") is True:
        authors = re.findall(
            r"\\(?:author|icmlauthor)\s*\{([^}]*)\}", text, re.DOTALL
        )
        if not any(author.strip() for author in authors):
            findings.append(EvidenceFinding(
                "block",
                "publication_author_missing",
                "publication metadata policy requires a non-empty author block",
            ))
    manual_sections = re.findall(
        r"\\(?:sub)*section\*?\s*\{\s*\d+(?:\.\d+)*\.?\s+[^}]+\}",
        text,
    )
    if manual_sections:
        findings.append(EvidenceFinding(
            "block",
            "manual_section_numbering",
            "LaTeX section titles contain manual numeric prefixes and will be double-numbered",
        ))
    if (
        re.search(r"\\section\s*\{\s*abstract\s*\}", text, re.IGNORECASE)
        and not re.search(r"\\begin\s*\{abstract\}", text, re.IGNORECASE)
    ):
        findings.append(EvidenceFinding(
            "block",
            "abstract_as_numbered_section",
            "paper uses a numbered Abstract section instead of an abstract environment",
        ))
    title = re.search(r"\\title\s*\{([^}]+)\}", text, re.DOTALL)
    first_section = re.search(r"\\section\*?\s*\{([^}]+)\}", text, re.DOTALL)
    if title and first_section:
        def normalize(value: str) -> str:
            return re.sub(r"\W+", "", value).lower()

        if normalize(title.group(1)) == normalize(first_section.group(1)):
            findings.append(EvidenceFinding(
                "block",
                "duplicate_title_heading",
                "first paper section duplicates the document title",
            ))
    return findings


def _report_inputs(inputs: PublicationInputs) -> dict[str, Any]:
    root = inputs.workspace_root.resolve()
    layout = dict(inputs.layout or {})
    metadata_policy = dict(inputs.metadata_policy or {})
    dependencies = _source_dependencies(root, inputs.source)
    return {
        "mirror_sha256": {
            _relative_path(root, path): sha256_file(path)
            for path in inputs.mirrors
        },
        "publication_contract_sha256": (
            sha256_file(inputs.contract)
            if inputs.contract is not None and inputs.contract.is_file()
            else None
        ),
        "canonical_source": _relative_path(root, inputs.source),
        "canonical_source_sha256": (
            sha256_file(inputs.source)
            if inputs.source is not None and inputs.source.is_file()
            else None
        ),
        "source_dependencies_sha256": {
            _relative_path(root, path): sha256_file(path)
            for path in dependencies
        },
        "latex_log": _relative_path(root, inputs.latex_log),
        "latex_log_sha256": (
            sha256_file(inputs.latex_log)
            if inputs.latex_log is not None and inputs.latex_log.is_file()
            else None
        ),
        "layout_policy_sha256": _policy_hash(layout),
        "venue_mode": inputs.venue_mode,
        "metadata_policy_sha256": _policy_hash(metadata_policy),
    }


def inspect_pdf_layout(inputs: PublicationInputs) -> dict[str, Any]:
    """Inspect explicit publication artifacts and return a deterministic report."""
    root = inputs.workspace_root.resolve()
    pdf = inputs.canonical_pdf
    if not pdf.is_file():
        raise ValueError("canonical PDF is missing")
    canonical_hash = sha256_file(pdf)
    for mirror in inputs.mirrors:
        if not mirror.is_file() or sha256_file(mirror) != canonical_hash:
            raise ValueError(
                f"canonical PDF mirror differs or is missing: {_relative_path(root, mirror)}"
            )
    layout = dict(inputs.layout or {})
    findings = inspect_latex_log(
        inputs.latex_log,
        threshold_pt=float(layout.get("maximum_overfull_pt") or 2.0),
        require_log=inputs.require_text,
    )
    findings.extend(
        inspect_source_structure(root, inputs.source, inputs.metadata_policy or {})
    )
    if inputs.source is not None and inputs.source.is_file():
        source_inputs = (inputs.source, *_source_dependencies(root, inputs.source))
        latest_source_mtime = max(path.stat().st_mtime_ns for path in source_inputs)
        if pdf.stat().st_mtime_ns < latest_source_mtime:
            findings.append(EvidenceFinding(
                "block", "publication_build_stale",
                "canonical PDF is older than a canonical source dependency",
            ))
        if (
            inputs.latex_log is None
            or not inputs.latex_log.is_file()
            or inputs.latex_log.stat().st_mtime_ns < latest_source_mtime
        ):
            findings.append(EvidenceFinding(
                "block", "publication_log_stale",
                "canonical LaTeX log is missing or older than a source dependency",
            ))
    findings.extend(inspect_pdf_geometry(pdf, layout, inputs.require_text))
    return {
        "schema_version": 1,
        "pdf_sha256": canonical_hash,
        "canonical_pdf": _relative_path(root, pdf),
        **_report_inputs(inputs),
        "status": (
            "BLOCK"
            if any(item.severity == "block" for item in findings)
            else "PASS"
        ),
        "findings": [item.__dict__ for item in findings],
    }


def validate_pdf_layout_report(
    inputs: PublicationInputs,
    report: Mapping[str, Any],
) -> list[EvidenceFinding]:
    """Validate a supplied preflight report against current explicit inputs."""
    findings: list[EvidenceFinding] = []
    if report.get("pdf_sha256") != sha256_file(inputs.canonical_pdf):
        findings.append(EvidenceFinding(
            "block", "layout_preflight_stale",
            "layout preflight is stale for the canonical PDF",
        ))
    if report.get("status") != "PASS":
        findings.append(EvidenceFinding(
            "block", "layout_preflight_failed",
            "deterministic layout preflight has unresolved findings",
        ))
    expected = _report_inputs(inputs)
    stale_fields = [
        key for key, value in expected.items()
        if report.get(key) != value
    ]
    if stale_fields:
        findings.append(EvidenceFinding(
            "block", "layout_preflight_inputs_stale",
            "layout preflight inputs changed: " + ", ".join(stale_fields),
        ))
    return findings