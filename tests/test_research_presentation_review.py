from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PIL import Image

from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import Skill, SkillMetadata, SkillStep
from copanion.skills.registry import SkillRegistry
from copanion.tools.skill_tools import ActivateSkillTool

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/research-presentation-review/scripts"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _modules():
    return (
        _load(SCRIPTS / "prepare_review.py", "presentation_prepare"),
        _load(SCRIPTS / "validate_completion.py", "presentation_validate"),
        _load(SCRIPTS / "record_disposition.py", "presentation_disposition"),
    )


def test_auto_research_transition_prepares_review_with_pymupdf(tmp_path: Path):
    transition = _load(
        ROOT / "skills/auto-research/scripts/step_transition.py",
        "presentation_step_transition",
    )
    _make_pdf(tmp_path / "deliverables/paper.pdf", pages=3)

    message = transition._prepare_presentation_review(str(tmp_path))

    assert "3 rendered page(s)" in message
    assert "Review directory:" in message
    assert "Archived PDF:" in message
    assert "paper.pdf" in message
    assert "Rendered pages:" in message
    assert "page-001.jpg" in message
    latest = json.loads(
        (tmp_path / "LSM/pdf_review/latest.json").read_text(encoding="utf-8")
    )
    assert latest["pdf_sha256"]
    archive = (
        tmp_path
        / "LSM/pdf_review/reviews"
        / latest["pdf_sha256"]
        / "paper.pdf"
    )
    assert archive.read_bytes() == (tmp_path / "deliverables/paper.pdf").read_bytes()


def test_prepare_reuses_valid_archive_and_rejects_tampering(tmp_path: Path):
    prepare = _modules()[0]
    manifest = _prepare(tmp_path)
    archive = Path(manifest["archived_pdf_path"])
    original = archive.read_bytes()

    repeated = prepare.prepare(tmp_path, 120)
    assert repeated["pdf_sha256"] == manifest["pdf_sha256"]
    assert archive.read_bytes() == original

    archive.write_bytes(b"not the reviewed PDF")
    with pytest.raises(RuntimeError, match="archived presentation PDF digest mismatch"):
        prepare.prepare(tmp_path, 120)


def test_validation_rejects_missing_archived_pdf(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    Path(manifest["archived_pdf_path"]).unlink()

    assert "archived presentation PDF is missing" in _issue(tmp_path)


def test_auto_research_transition_bounds_renderer_timeout(
    tmp_path: Path, monkeypatch
):
    transition = _load(
        ROOT / "skills/auto-research/scripts/step_transition.py",
        "presentation_step_transition_timeout",
    )

    def timeout(*args, **kwargs):
        raise transition.subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(transition.subprocess, "run", timeout)
    monkeypatch.setenv("COPANION_REVIEW_PREPARE_TIMEOUT", "7")

    message = transition._prepare_presentation_review(str(tmp_path))

    assert "timed out after 7s" in message


def test_stage14_prepares_review_without_lsm_state(tmp_path: Path, capsys):
    transition = _load(
        ROOT / "skills/auto-research/scripts/step_transition.py",
        "presentation_step_transition_no_lsm",
    )
    _make_pdf(tmp_path / "deliverables/paper.pdf", pages=2)
    original = transition.sys.argv
    transition.sys.argv = [
        "step_transition.py",
        str(tmp_path),
        "activate",
        "research-presentation-review",
    ]
    try:
        assert transition.main() == 0
    finally:
        transition.sys.argv = original

    output = capsys.readouterr().out
    assert "2 rendered page(s)" in output
    assert (tmp_path / "LSM/pdf_review/latest.json").is_file()


def _make_pdf(path: Path, pages: int = 2, variant: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    images = [
        Image.new(
            "RGB",
            (120 + index + variant, 160),
            color=(240, 245 - index, 250 - variant),
        )
        for index in range(pages)
    ]
    images[0].save(
        path,
        "PDF",
        save_all=True,
        append_images=images[1:],
        resolution=72.0,
    )


def _pixel_hash(path: Path) -> str:
    with Image.open(path) as image:
        rgb = image.convert("RGB")
        payload = f"{rgb.width}x{rgb.height}:".encode("ascii") + rgb.tobytes()
    return hashlib.sha256(payload).hexdigest()


def _prior_reviews(workspace: Path, count: int) -> None:
    for iteration in range(1, count + 1):
        digest = hashlib.sha256(f"prior-{iteration}".encode()).hexdigest()
        directory = workspace / "LSM/pdf_review/reviews" / digest
        directory.mkdir(parents=True)
        _make_pdf(directory / "paper.pdf", 1, variant=iteration)
        pages = directory / "pages"
        pages.mkdir()
        Image.new("RGB", (120, 160), color=(240, 240, 240)).save(
            pages / "page-001.jpg"
        )
        render_set = hashlib.sha256(f"render-{iteration}".encode()).hexdigest()
        preflight = directory / "layout_preflight.json"
        preflight.write_text(
            json.dumps({"schema_version": 1, "status": "PASS", "pdf_sha256": digest}),
            encoding="utf-8",
        )
        (directory / "manifest.json").write_text(
            json.dumps({
                "schema_version": 2,
                "pdf_sha256": digest,
                "archived_pdf": "paper.pdf",
                "page_count": 1,
                "render_dpi": 150,
                "render_set_sha256": render_set,
                "iteration": iteration,
                "archived_layout_preflight": "layout_preflight.json",
                "layout_preflight_sha256": hashlib.sha256(preflight.read_bytes()).hexdigest(),
            }),
            encoding="utf-8",
        )
        manifest = json.loads(
            (directory / "manifest.json").read_text(encoding="utf-8")
        )
        _write_report(
            workspace,
            manifest,
            _answer(
                manifest,
                status="EXHAUSTED" if iteration == 10 else "REVISE",
                pages=[1],
                findings=[_finding()],
            ),
            report_name=f"prior-{iteration}.md",
        )
        _commit_review(workspace, manifest, report_name=f"prior-{iteration}.md")


def _prepare(workspace: Path, *, pages: int = 2, dpi: int = 120, prior: int = 0):
    prepare, _validator, _disposition = _modules()
    _make_pdf(workspace / "deliverables/paper.pdf", pages)
    _prior_reviews(workspace, prior)
    return prepare.prepare(workspace, dpi)


def _set_figure_inventory(manifest: dict, inventory: list[str]) -> None:
    manifest["figure_inventory"] = inventory
    path = Path(manifest["review_dir"]) / "manifest.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["figure_inventory"] = inventory
    path.write_text(json.dumps(payload), encoding="utf-8")


def _answer(manifest: dict, *, status: str = "PASS", pages=None, findings=None):
    figure_inventory = manifest.get("figure_inventory", [])
    return {
        "schema_version": 2,
        "pdf_sha256": manifest["pdf_sha256"],
        "render_set_sha256": manifest["render_set_sha256"],
        "routing_status": status,
        "vision_reviewed": True,
        "pages_reviewed": pages or list(range(1, manifest["page_count"] + 1)),
        "figures_reviewed": figure_inventory,
        "cross_figure_consistency": (
            "consistent" if len(figure_inventory) > 1 else "not_applicable"
        ),
        "findings": findings or [],
        "limitations": [],
    }


def _finding(
    route: str = "research-latex-export",
    severity: str = "high",
):
    return {
        "pages": [1],
        "observation": "A central label is unreadable at final size.",
        "repair": "Regenerate it at the intended final dimensions.",
        "route_to": route,
        "severity": severity,
    }


def _write_report(
    workspace: Path,
    manifest: dict,
    answer: dict,
    *,
    absolute=False,
    report_name="123_presentation.md",
):
    report = workspace / "subagent_reports" / report_name
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        "# Subagent Report\n\n"
        "- Description: presentation review\n"
        "- Mode: read-only\n"
        "- Child workspace: child\n"
        "- Full log: log.json\n\n"
        "## Final Answer\n\n"
        + json.dumps(answer)
        + "\n",
        encoding="utf-8",
    )
    directory = workspace / "LSM/pdf_review/reviews" / manifest["pdf_sha256"]
    sessions_root = next(
        (parent for parent in workspace.resolve().parents if parent.name == "sessions"),
        None,
    )
    log_root = (
        sessions_root.parent / "agent-logs"
        if sessions_root is not None
        else workspace / "agent-logs"
    )
    log = log_root / "2026-01-01" / f"task_{report.stem}.json"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        json.dumps({
            "outcome": json.dumps(answer),
            "action_history": [
                {
                    "tool_name": "read_file",
                    "tool_input": {
                        "path": str(directory / f"pages/page-{index:03d}.jpg")
                    },
                    "tool_output": "[Image description from vision model]\nPage reviewed.",
                    "success": True,
                }
                for index in range(1, manifest["page_count"] + 1)
            ]
        }),
        encoding="utf-8",
    )
    receipt = {
        "kind": "copanion_subagent_report_receipt",
        "version": 2,
        "report_path": str(report.resolve()),
        "report_sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
        "mode": "read-only",
        "full_log_path": str(log),
        "full_log_sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
    }
    report.with_suffix(".md.receipt.json").write_text(
        json.dumps(receipt), encoding="utf-8"
    )
    pointer = {
        "schema_version": 2,
        "pdf_sha256": manifest["pdf_sha256"],
        "render_set_sha256": manifest["render_set_sha256"],
        "reviewer_report_path": (
            str(report.resolve())
            if absolute
            else str(report.relative_to(workspace))
        ),
    }
    (directory / "review.json").write_text(json.dumps(pointer), encoding="utf-8")
    return report


def _commit_review(
    workspace: Path,
    manifest: dict,
    *,
    report_name: str = "123_presentation.md",
) -> None:
    directory = workspace / "LSM/pdf_review/reviews" / manifest["pdf_sha256"]
    report = workspace / "subagent_reports" / report_name
    pointer = directory / "review.json"
    receipt = report.with_suffix(report.suffix + ".receipt.json")
    receipt_data = json.loads(receipt.read_text(encoding="utf-8"))
    log = Path(receipt_data["full_log_path"])
    answer = json.loads(report.read_text(encoding="utf-8").rsplit("\n## Final Answer\n", 1)[1])
    validated = {
        "schema_version": 2,
        "pdf_sha256": manifest["pdf_sha256"],
        "render_set_sha256": manifest["render_set_sha256"],
        "routing_status": answer["routing_status"],
        "manifest_sha256": hashlib.sha256((directory / "manifest.json").read_bytes()).hexdigest(),
        "layout_preflight_sha256": hashlib.sha256((directory / "layout_preflight.json").read_bytes()).hexdigest(),
        "review_pointer_sha256": hashlib.sha256(pointer.read_bytes()).hexdigest(),
        "report_sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
        "reviewer_receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
        "inspection_log_sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
        "archived_pdf_sha256": hashlib.sha256(
            (directory / str(manifest.get("archived_pdf") or "paper.pdf")).read_bytes()
        ).hexdigest(),
        "rendered_page_sha256": {
            path.name: _pixel_hash(path)
            for path in sorted((directory / "pages").glob("page-*.jpg"))
        },
    }
    (directory / "validated.json").write_text(
        json.dumps(validated, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    commits = workspace / "LSM/pdf_review/commits"
    commits.mkdir(parents=True, exist_ok=True)
    (commits / f"{manifest['pdf_sha256']}.json").write_text(
        json.dumps(validated, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def _write_user_turn(workspace: Path, message: str) -> str:
    (workspace / "turns.jsonl").write_text(
        json.dumps({"display_request": message, "request": message}) + "\n",
        encoding="utf-8",
    )
    return hashlib.sha256(message.encode("utf-8")).hexdigest()


def _issue(workspace: Path):
    try:
        _finalize(workspace)
    except Exception:
        pass
    return _modules()[1].presentation_review_issue(str(workspace))


def _finalize(workspace: Path):
    return _load(
        SCRIPTS / "finalize_review.py",
        "presentation_finalize",
    ).finalize(workspace)


@pytest.mark.parametrize("absolute", [False, True])
def test_current_complete_review_passes(tmp_path: Path, absolute: bool):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest), absolute=absolute)
    validator = _modules()[1]
    assert validator.validate_current_review(tmp_path).answer.routing_status == "PASS"
    review_dir = Path(manifest["review_dir"])
    assert not (review_dir / "validated.json").exists()
    assert not (
        tmp_path / "LSM/pdf_review/commits"
        / f"{manifest['pdf_sha256']}.json"
    ).exists()
    assert "not finalized" in validator.presentation_review_issue(str(tmp_path))
    _finalize(tmp_path)
    assert validator.presentation_review_issue(str(tmp_path)) is None


def test_pass_requires_complete_figure_inventory(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _set_figure_inventory(
        manifest,
        ["figures/framework.png", "figures/results.pdf"],
    )
    assert manifest["figure_inventory"] == [
        "figures/framework.png",
        "figures/results.pdf",
    ]
    answer = _answer(manifest)
    answer["figures_reviewed"] = ["figures/framework.png"]
    _write_report(tmp_path, manifest, answer)

    with pytest.raises(ValueError, match="every placed figure exactly once"):
        _modules()[1].validate_current_review(tmp_path)


def test_multi_figure_pass_requires_consistent_visual_language(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _set_figure_inventory(
        manifest,
        ["figures/framework.png", "figures/results.png"],
    )
    answer = _answer(manifest)
    answer["cross_figure_consistency"] = "inconsistent"
    _write_report(tmp_path, manifest, answer)

    with pytest.raises(ValueError, match="consistent multi-figure visual language"):
        _modules()[1].validate_current_review(tmp_path)


def test_current_review_rejects_overwritten_generated_figure(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    figures = tmp_path / "paper/figures"
    figures.mkdir(parents=True)
    image = figures / "main_figure.png"
    image.write_bytes(b"reviewed image")
    (figures / "main_figure_manifest.json").write_text(
        json.dumps({
            "schema_version": 2,
            "model": "configured-image-model",
            "prompt": "framework",
            "output_file": "paper/figures/main_figure.png",
            "output_sha256": hashlib.sha256(image.read_bytes()).hexdigest(),
            "pdf_file": "",
            "pdf_sha256": "",
        }),
        encoding="utf-8",
    )
    image.write_bytes(b"unreviewed replacement")

    with pytest.raises(ValueError, match="generated figure integrity failed"):
        _modules()[1].validate_current_review(tmp_path)


def test_manuscript_figure_inventory_extracts_static_graphics(tmp_path: Path):
    prepare = _modules()[0]
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        "\\includegraphics{figures/framework.png}\n"
        "\\includegraphics[width=\\linewidth]{figures/results.pdf}\n",
        encoding="utf-8",
    )

    assert prepare.manuscript_figure_inventory(tmp_path) == [
        "figures/framework.png",
        "figures/results.pdf",
    ]


def test_manuscript_figure_inventory_follows_inputs_and_ignores_comments(
    tmp_path: Path,
):
    prepare = _modules()[0]
    paper = tmp_path / "paper"
    sections = paper / "sections"
    sections.mkdir(parents=True)
    (paper / "main.tex").write_text(
        "% \\includegraphics{figures/unused.png}\n"
        "\\input{sections/results}\n",
        encoding="utf-8",
    )
    (sections / "results.tex").write_text(
        "Escaped percent \\% remains.\n"
        "\\includegraphics[width=.8\\linewidth]{figures/results.pdf}\n",
        encoding="utf-8",
    )

    assert prepare.manuscript_figure_inventory(tmp_path) == [
        "figures/results.pdf"
    ]


def test_manuscript_figure_inventory_uses_canonical_paper_source(tmp_path: Path):
    prepare = _modules()[0]
    _make_pdf(tmp_path / "deliverables/paper.pdf")
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text(
        "\\includegraphics{figures/draft.png}\n",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\includegraphics{figures/final.pdf}\n",
        encoding="utf-8",
    )

    assert prepare.manuscript_figure_inventory(tmp_path) == ["figures/final.pdf"]


def test_canonical_source_can_include_workspace_local_tex(tmp_path: Path):
    prepare = _modules()[0]
    _make_pdf(tmp_path / "deliverables/paper.pdf")
    deliverables = tmp_path / "deliverables"
    paper = tmp_path / "paper"
    paper.mkdir()
    (deliverables / "paper.tex").write_text(
        "\\input{../paper/results}\n",
        encoding="utf-8",
    )
    (paper / "results.tex").write_text(
        "\\includegraphics{figures/results.pdf}\n",
        encoding="utf-8",
    )

    assert prepare.manuscript_figure_inventory(tmp_path) == [
        "figures/results.pdf"
    ]


def test_completion_requires_both_review_commit_files(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    _finalize(tmp_path)
    commit = (
        tmp_path / "LSM/pdf_review/commits"
        / f"{manifest['pdf_sha256']}.json"
    )
    commit.unlink()

    issue = _modules()[1].presentation_review_issue(str(tmp_path))
    assert "commit index" in issue or "not finalized" in issue


def test_finalized_review_replays_with_fresh_render_binding(
    tmp_path: Path, monkeypatch
):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    _finalize(tmp_path)
    validator = _modules()[1]
    original_render = validator.render_pdf
    calls = 0

    def counted_render(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original_render(*args, **kwargs)

    monkeypatch.setattr(validator, "render_pdf", counted_render)

    assert validator.presentation_review_issue(str(tmp_path)) is None
    assert calls == 1


def test_finalizer_rejects_symlinked_review_parent(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    review_root = tmp_path / "LSM/pdf_review"
    external = tmp_path / "external-review"
    review_root.rename(external)
    review_root.symlink_to(external, target_is_directory=True)

    with pytest.raises(ValueError, match="path contains a symlink"):
        _finalize(tmp_path)


def test_last_final_answer_marker_contains_authoritative_json(tmp_path: Path):
    manifest = _prepare(tmp_path)
    report = _write_report(tmp_path, manifest, _answer(manifest))
    text = report.read_text(encoding="utf-8")
    report.write_text(
        text.replace(
            "## Final Answer\n\n",
            "## Final Answer\n\n# Visual Review Summary\n\n"
            "All pages were inspected.\n\n## Final Answer\n\n",
            1,
        ),
        encoding="utf-8",
    )
    receipt = report.with_suffix(".md.receipt.json")
    data = json.loads(receipt.read_text(encoding="utf-8"))
    data["report_sha256"] = hashlib.sha256(report.read_bytes()).hexdigest()
    receipt.write_text(json.dumps(data), encoding="utf-8")

    assert _issue(tmp_path) is None


def test_review_is_bound_to_current_pdf_and_rendered_pixels(tmp_path: Path):
    manifest = _prepare(tmp_path, pages=1)
    _write_report(tmp_path, manifest, _answer(manifest))
    page = Path(manifest["review_dir"]) / "pages/page-001.jpg"
    Image.new("RGB", (120, 160), color="red").save(page, "JPEG")
    assert "not rendered from the current PDF" in _issue(tmp_path)

    # A same-PDF re-render changes the render-set contract and invalidates the
    # old review pointer even when the PDF digest is unchanged.
    _modules()[0].prepare(tmp_path, 180)
    assert "missing" in _issue(tmp_path)


def test_complete_page_coverage_and_read_only_receipt_are_required(tmp_path: Path):
    manifest = _prepare(tmp_path)
    report = _write_report(
        tmp_path, manifest, _answer(manifest, pages=[1])
    )
    assert "every page exactly once" in _issue(tmp_path)

    _write_report(tmp_path, manifest, _answer(manifest))
    receipt = report.with_suffix(".md.receipt.json")
    data = json.loads(receipt.read_text(encoding="utf-8"))
    data["mode"] = "full-access"
    receipt.write_text(json.dumps(data), encoding="utf-8")
    assert "receipt is invalid" in _issue(tmp_path)


def test_durable_reviewer_log_must_inspect_every_rendered_page(tmp_path: Path):
    manifest = _prepare(tmp_path, pages=2)
    answer = _answer(manifest)
    report = _write_report(tmp_path, manifest, answer)
    log = tmp_path / "agent-logs/2026-01-01/task_missing_page.json"
    log.parent.mkdir(parents=True, exist_ok=True)
    page_one = Path(manifest["review_dir"]) / "pages/page-001.jpg"
    log.write_text(
        json.dumps({
            "outcome": json.dumps(answer),
            "action_history": [{
                "tool_name": "read_file",
                "tool_input": {"path": str(page_one)},
                "tool_output": "[Image description from vision model]\nPage reviewed.",
                "success": True,
            }]
        }),
        encoding="utf-8",
    )
    receipt = report.with_suffix(".md.receipt.json")
    data = json.loads(receipt.read_text(encoding="utf-8"))
    data["full_log_path"] = str(log)
    data["full_log_sha256"] = hashlib.sha256(log.read_bytes()).hexdigest()
    receipt.write_text(json.dumps(data), encoding="utf-8")

    assert "did not inspect rendered page(s): 2" in _issue(tmp_path)


def test_ocr_fallback_does_not_count_as_vision_review(tmp_path: Path):
    manifest = _prepare(tmp_path, pages=1)
    report = _write_report(tmp_path, manifest, _answer(manifest))
    receipt = json.loads(
        report.with_suffix(".md.receipt.json").read_text(encoding="utf-8")
    )
    log = Path(receipt["full_log_path"])
    data = json.loads(log.read_text(encoding="utf-8"))
    data["action_history"][0]["tool_output"] = "[OCR extracted text from image]\nText"
    log.write_text(json.dumps(data), encoding="utf-8")
    receipt_path = report.with_suffix(".md.receipt.json")
    receipt["full_log_sha256"] = hashlib.sha256(log.read_bytes()).hexdigest()
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    assert "did not inspect rendered page(s): 1" in _issue(tmp_path)


def test_reviewer_log_must_be_in_canonical_run_paths(tmp_path: Path):
    manifest = _prepare(tmp_path, pages=1)
    report = _write_report(tmp_path, manifest, _answer(manifest))
    receipt_path = report.with_suffix(".md.receipt.json")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    original = Path(receipt["full_log_path"])
    external = tmp_path.parent / f"{tmp_path.name}-external-review.json"
    external.write_bytes(original.read_bytes())
    receipt["full_log_path"] = str(external)
    receipt["full_log_sha256"] = hashlib.sha256(external.read_bytes()).hexdigest()
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    assert "outside canonical run paths" in _issue(tmp_path)


def test_status_state_machine_and_route_validation(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="REVISE", findings=[_finding()]),
    )
    issue = _issue(tmp_path)
    assert "needs presentation revision" in issue
    assert "research-latex-export" in issue
    _finalize(tmp_path)

    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="PASS", findings=[_finding()]),
    )
    assert "immutable" in _issue(tmp_path)

    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="REVISE", findings=[_finding("not-a-stage")]),
    )
    assert "immutable" in _issue(tmp_path)


def test_pass_allows_only_low_severity_feedback(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(
        tmp_path,
        manifest,
        _answer(
            manifest,
            status="PASS",
            findings=[_finding(severity="low")],
        ),
    )
    assert _issue(tmp_path) is None
    _finalize(tmp_path)

    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="PASS", findings=[_finding()]),
    )
    assert "immutable" in _issue(tmp_path)


def test_revise_requires_high_severity_finding(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(
        tmp_path,
        manifest,
        _answer(
            manifest,
            status="REVISE",
            findings=[_finding(severity="low")],
        ),
    )

    assert "REVISE requires a high-severity finding" in _issue(tmp_path)


def test_review_accepts_at_most_eight_findings(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(
        tmp_path,
        manifest,
        _answer(
            manifest,
            status="REVISE",
            findings=[_finding() for _ in range(9)],
        ),
    )

    assert "at most 8 items" in _issue(tmp_path)

    _write_report(
        tmp_path,
        manifest,
        _answer(
            manifest,
            status="REVISE",
            findings=[_finding("research-topic-init")],
        ),
    )
    assert "unknown presentation repair route" in _issue(tmp_path)


def test_finding_text_must_be_actionable(tmp_path: Path):
    manifest = _prepare(tmp_path)
    finding = _finding()
    finding["observation"] = "   "
    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="REVISE", findings=[finding]),
    )

    assert "at least 3 characters" in _issue(tmp_path)


def test_revise_chooses_earliest_route_across_findings(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(
        tmp_path,
        manifest,
        _answer(
            manifest,
            status="REVISE",
            findings=[
                _finding("research-latex-export"),
                _finding("research-result-analysis"),
            ],
        ),
    )
    issue = _issue(tmp_path)
    assert "research-result-analysis" in issue
    assert "[1]" in issue and "[2]" in issue


def test_tenth_failure_requires_exhausted_and_exact_user_disposition(tmp_path: Path):
    manifest = _prepare(tmp_path, prior=9)
    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="REVISE", findings=[_finding()]),
    )
    assert "failed review 10 must use EXHAUSTED" in _issue(tmp_path)

    report = _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="EXHAUSTED", findings=[_finding()]),
    )
    assert "exhausted 10 iterations" in _issue(tmp_path)
    reason = "ACCEPT PRESENTATION LIMITATIONS: User accepts the remaining limitation."
    user_turn = _write_user_turn(tmp_path, reason)
    _modules()[2].record(tmp_path, reason, user_turn)
    assert _issue(tmp_path) is None

    report.write_text(report.read_text(encoding="utf-8") + "changed\n", encoding="utf-8")
    assert "receipt is invalid" in _issue(tmp_path)


def test_disposition_requires_semantically_valid_review(tmp_path: Path):
    manifest = _prepare(tmp_path, prior=9)
    answer = _answer(manifest, status="EXHAUSTED", findings=[_finding()])
    answer["vision_reviewed"] = False
    _write_report(tmp_path, manifest, answer)

    with pytest.raises(ValueError, match="rendered pages were not inspected"):
        _modules()[2].record(tmp_path, "Accept remaining limitations.", "0" * 64)


def test_disposition_reason_must_match_persisted_user_turn(tmp_path: Path):
    manifest = _prepare(tmp_path, prior=9)
    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="EXHAUSTED", findings=[_finding()]),
    )
    user_turn = _write_user_turn(tmp_path, "Continue repairing; do not accept.")

    with pytest.raises(ValueError, match="must equal the persisted user request"):
        _modules()[2].record(
            tmp_path,
            "User accepts the remaining limitations.",
            user_turn,
        )


def test_disposition_rejects_explicit_non_acceptance(tmp_path: Path):
    manifest = _prepare(tmp_path, prior=9)
    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="EXHAUSTED", findings=[_finding()]),
    )
    reason = "Continue repairing; do not accept."
    user_turn = _write_user_turn(tmp_path, reason)

    with pytest.raises(ValueError, match="must start with"):
        _modules()[2].record(tmp_path, reason, user_turn)


def test_disposition_rejects_symlinked_review_directory(tmp_path: Path):
    manifest = _prepare(tmp_path, prior=9)
    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="EXHAUSTED", findings=[_finding()]),
    )
    directory = Path(manifest["review_dir"])
    outside = tmp_path / "outside-review"
    directory.rename(outside)
    directory.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="symlink"):
        _modules()[2].record(tmp_path, "Accept remaining limitations.", "0" * 64)
    assert not (outside / "disposition.json").exists()


def test_disposition_rejects_unpersisted_user_acceptance(tmp_path: Path):
    manifest = _prepare(tmp_path, prior=9)
    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="EXHAUSTED", findings=[_finding()]),
    )

    with pytest.raises(ValueError, match="does not match a persisted user request"):
        _modules()[2].record(
            tmp_path,
            "Agent invented acceptance.",
            hashlib.sha256(b"Agent invented acceptance.").hexdigest(),
        )

def test_exhausted_is_rejected_before_tenth_review(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="EXHAUSTED", findings=[_finding()]),
    )
    assert "only on review 10" in _issue(tmp_path)

def test_incomplete_preparation_does_not_consume_iteration_and_eleventh_is_blocked(
    tmp_path: Path,
):
    incomplete = tmp_path / "LSM/pdf_review/reviews" / ("a" * 64)
    incomplete.mkdir(parents=True)
    (incomplete / "manifest.json").write_text("{}", encoding="utf-8")
    manifest = _prepare(tmp_path)
    assert manifest["iteration"] == 1

    other = tmp_path / "other"
    _make_pdf(other / "deliverables/paper.pdf", 1)
    _prior_reviews(other, 10)
    with pytest.raises(RuntimeError, match="limit exhausted"):
        _modules()[0].prepare(other, 120)


def test_abandoned_preparations_do_not_consume_review_budget(
    tmp_path: Path,
):
    prepare = _modules()[0]
    for variant in range(10):
        _make_pdf(tmp_path / "deliverables/paper.pdf", 1, variant)
        payload = prepare.prepare(tmp_path, 120)
        assert payload["iteration"] == 1
        assert payload["prepared_review_iterations"] == variant + 1
        assert payload["completed_review_iterations"] == 0
        assert payload["max_review_iterations"] == 10
        assert payload["remaining_review_iterations"] == 9
        assert "iteration 1 of 10" in payload["budget_notice"]

    same_digest = prepare.prepare(tmp_path, 120)
    assert same_digest["iteration"] == 1
    assert same_digest["remaining_review_iterations"] == 9

    _make_pdf(tmp_path / "deliverables/paper.pdf", 1, 10)
    assert prepare.prepare(tmp_path, 120)["iteration"] == 1


def test_unpointed_preparation_does_not_block_later_valid_review(tmp_path: Path):
    prepare = _modules()[0]
    _make_pdf(tmp_path / "deliverables/paper.pdf", 1, 1)
    first = prepare.prepare(tmp_path, 120)
    assert first["iteration"] == 1

    _make_pdf(tmp_path / "deliverables/paper.pdf", 1, 2)
    second = prepare.prepare(tmp_path, 120)
    assert second["iteration"] == 1
    _write_report(tmp_path, second, _answer(second))

    assert _issue(tmp_path) is None


def test_prepared_slot_gaps_do_not_affect_review_iteration(tmp_path: Path):
    prepare = _modules()[0]
    reviews = tmp_path / "LSM/pdf_review/reviews"
    for iteration in (1, 3):
        digest = hashlib.sha256(f"prepared-{iteration}".encode()).hexdigest()
        directory = reviews / digest
        directory.mkdir(parents=True)
        (directory / "manifest.json").write_text(
            json.dumps({
                "schema_version": 2,
                "pdf_sha256": digest,
                "page_count": 1,
                "render_dpi": 120,
                "render_set_sha256": hashlib.sha256(digest.encode()).hexdigest(),
                "iteration": iteration,
            }),
            encoding="utf-8",
        )
    _make_pdf(tmp_path / "deliverables/paper.pdf", 1, 4)

    payload = prepare.prepare(tmp_path, 120)

    assert payload["iteration"] == 1
    assert payload["prepared_review_iterations"] == 3
    assert payload["remaining_review_iterations"] == 9


def test_legacy_manifest_consumes_budget_without_blocking_new_review(tmp_path: Path):
    digest = hashlib.sha256(b"legacy-review").hexdigest()
    directory = tmp_path / "LSM/pdf_review/reviews" / digest
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(
        json.dumps({
            "schema_version": 1,
            "pdf_sha256": digest,
            "iteration": 1,
        }),
        encoding="utf-8",
    )
    (directory / "review.json").write_text("{}", encoding="utf-8")
    _make_pdf(tmp_path / "deliverables/paper.pdf", 1, 5)

    payload = _modules()[0].prepare(tmp_path, 120)

    assert payload["iteration"] == 1
    assert payload["prepared_review_iterations"] == 2


def test_latest_iteration_must_match_manifest(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    latest = tmp_path / "LSM/pdf_review/latest.json"
    data = json.loads(latest.read_text(encoding="utf-8"))
    data["iteration"] = 2
    latest.write_text(json.dumps(data), encoding="utf-8")

    assert "latest iteration is inconsistent" in _issue(tmp_path)


def test_exhausted_requires_full_prepared_budget(tmp_path: Path):
    manifest = _prepare(tmp_path)
    manifest["iteration"] = 10
    directory = Path(manifest["review_dir"])
    stored = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    stored["iteration"] = 10
    (directory / "manifest.json").write_text(json.dumps(stored), encoding="utf-8")
    latest = tmp_path / "LSM/pdf_review/latest.json"
    latest_data = json.loads(latest.read_text(encoding="utf-8"))
    latest_data["iteration"] = 10
    latest.write_text(json.dumps(latest_data), encoding="utf-8")
    _write_report(
        tmp_path,
        manifest,
        _answer(manifest, status="EXHAUSTED", findings=[_finding()]),
    )

    assert "requires 10 completed failed reviews" in _issue(tmp_path)


def test_repreparing_completed_digest_preserves_review(tmp_path: Path):
    prepare = _modules()[0]
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    assert _issue(tmp_path) is None
    _finalize(tmp_path)

    payload = prepare.prepare(tmp_path, 120)

    assert payload["iteration"] == 1
    assert payload["prepared_review_iterations"] == 1
    assert payload["completed_review_iterations"] == 1
    assert (Path(payload["review_dir"]) / "review.json").is_file()
    assert _issue(tmp_path) is None


def test_deleting_validated_commit_does_not_reclaim_iteration(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    assert _issue(tmp_path) is None
    _finalize(tmp_path)
    directory = Path(manifest["review_dir"])
    (directory / "validated.json").unlink()

    with pytest.raises(ValueError, match="commit is missing"):
        _modules()[0].prepare(tmp_path, 120)


def test_partial_historical_review_does_not_count_as_completed(tmp_path: Path):
    _make_pdf(tmp_path / "deliverables/paper.pdf", 1)
    _prior_reviews(tmp_path, 1)
    report = tmp_path / "subagent_reports/prior-1.md"
    text = report.read_text(encoding="utf-8")
    payload = json.loads(text.split("\n## Final Answer\n", 1)[1])
    payload["pages_reviewed"] = []
    report.write_text(
        text.split("\n## Final Answer\n", 1)[0]
        + "\n## Final Answer\n\n"
        + json.dumps(payload),
        encoding="utf-8",
    )
    receipt = report.with_suffix(".md.receipt.json")
    data = json.loads(receipt.read_text(encoding="utf-8"))
    data["report_sha256"] = hashlib.sha256(report.read_bytes()).hexdigest()
    receipt.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(ValueError, match="mutated"):
        _modules()[0].prepare(tmp_path, 120)


def test_unsafe_paths_and_divergent_pdfs_fail_closed(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    latest = tmp_path / "LSM/pdf_review/latest.json"
    outside = tmp_path / "outside.json"
    outside.write_bytes(latest.read_bytes())
    latest.unlink()
    latest.symlink_to(outside)
    assert "symlink" in _issue(tmp_path)

    workspace = tmp_path / "divergent"
    _make_pdf(workspace / "deliverables/paper.pdf", 1)
    _make_pdf(workspace / "paper/paper.pdf", 2)
    with pytest.raises(ValueError, match="differ"):
        _modules()[0].prepare(workspace, 120)

    symlinked = tmp_path / "symlinked"
    outside = tmp_path / "outside-deliverables"
    outside.mkdir()
    _make_pdf(outside / "paper.pdf", 1)
    symlinked.mkdir()
    (symlinked / "deliverables").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        _modules()[0].prepare(symlinked, 120)


def test_master_validator_delegates_stage14_review(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    _finalize(tmp_path)
    master = _load(
        ROOT / "skills/auto-research/scripts/validate_completion.py",
        "auto_research_validator_with_presentation",
    )
    assert master._stage_num_for("research-presentation-review") == 14
    assert master._owned_validator_issues(
        "research-presentation-review",
        str(tmp_path),
    ) == []


@pytest.mark.asyncio
async def test_backward_repair_resets_downstream_workflow_statuses(tmp_path: Path):
    names = [
        "research-result-analysis",
        "research-paper-draft",
        "research-latex-export",
        "research-presentation-review",
    ]
    master = Skill(
        path=tmp_path / "auto-research",
        metadata=SkillMetadata(
            name="auto-research",
            description="orchestrator",
            kind="orchestrator",
            max_stage_revisits=12,
            max_backward_jumps_per_stage=10,
            max_backward_jumps=20,
            steps=[SkillStep(skill=name) for name in names],
        ),
        instructions="# auto-research",
    )
    registry = SkillRegistry()
    registry.register(master)
    stages = {}
    for name in names:
        stage = Skill(
            path=tmp_path / name,
            metadata=SkillMetadata(
                name=name, description=name, parent_skill="auto-research"
            ),
            instructions=f"# {name}",
        )
        registry.register(stage)
        stages[name] = stage
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._active_skill = master
    executor._start_orchestrator_workflow(master)
    executor._activated_stages.update(names)
    for step in executor._workflow_state["steps"]:
        step.update(status="done", result="old")
    executor._active_skill = stages["research-presentation-review"]

    result = await ActivateSkillTool(executor).execute("research-result-analysis")
    assert "activated" in result
    by_name = {step["skill"]: step for step in executor._workflow_state["steps"]}
    assert by_name[names[0]]["status"] == "doing"
    assert all(by_name[name]["status"] == "todo" for name in names[1:])


def test_hook_presence_alone_does_not_widen_retry_limits(tmp_path: Path):
    master = Skill(
        path=tmp_path / "workflow",
        metadata=SkillMetadata(
            name="workflow",
            description="workflow",
            kind="orchestrator",
            on_step_transition="hook.py",
        ),
        instructions="# workflow",
    )
    registry = SkillRegistry()
    registry.register(master)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._workflow_state["orchestrator"] = "workflow"
    assert ActivateSkillTool(executor)._workflow_retry_limits() == (2, 2, 5)


# --- forbidden markers in the rendered PDF ---------------------------------
# Routing used to follow the reviewer's own severity rating, so a defect the
# rubric forbids could be self-rated "low" and mechanically produce PASS. These
# markers are observable in the extracted text, so the verdict is checked
# against the artifact instead of the label.


def _review_dir(workspace: Path, manifest) -> Path:
    return workspace / "LSM/pdf_review/reviews" / manifest["pdf_sha256"]


@pytest.mark.parametrize(
    "leaked, expected",
    [
        ("Best is <u>underlined</u> per column.", "leaked inline HTML tags"),
        ("<!-- reviewer note: tighten this -->", "HTML comments"),
        ("[executed] We introduce a task-level metric.", "workflow status markers"),
    ],
)
def test_pass_is_rejected_when_the_pdf_still_leaks_source(
    tmp_path: Path, leaked: str, expected: str
):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    extracted = _review_dir(tmp_path, manifest) / "extracted-layout.txt"
    extracted.write_text(f"Section 1\n{leaked}\n", encoding="utf-8")

    issue = _issue(tmp_path)
    assert issue is not None, "a PASS over leaked source must not clear the stage"
    assert expected in issue
    assert "research-latex-export" in issue


def test_pass_still_clears_a_clean_pdf(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    extracted = _review_dir(tmp_path, manifest) / "extracted-layout.txt"
    extracted.write_text(
        "Section 1\nWe report a 3.2 point gain (p < 0.05).\n", encoding="utf-8"
    )
    assert _issue(tmp_path) is None


def test_pass_clears_when_no_extracted_text_was_captured(tmp_path: Path):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    assert _issue(tmp_path) is None


@pytest.mark.parametrize(
    "legitimate",
    [
        # A paper may quote markup or code without being unfinished; the check
        # must not punish subject matter.
        "The agent emits <div class=\"row\"></div> for each result.",
        "We strip \\cite{key} macros before tokenizing.",
        "Unresolved TODO comments correlate with defect density.",
        "Latency is under 5 ms for n < 10 items.",
    ],
)
def test_quoted_markup_and_code_do_not_block_a_pass(tmp_path: Path, legitimate: str):
    manifest = _prepare(tmp_path)
    _write_report(tmp_path, manifest, _answer(manifest))
    extracted = _review_dir(tmp_path, manifest) / "extracted-layout.txt"
    extracted.write_text(f"Section 3\n{legitimate}\n", encoding="utf-8")
    assert _issue(tmp_path) is None
