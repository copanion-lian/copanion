from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "skills/research-paper-draft/scripts/validate_completion.py"
)
SPEC = importlib.util.spec_from_file_location("paper_draft_validator", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
validator = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = validator
SPEC.loader.exec_module(validator)
FIGURES = next(spec for spec in validator.REGISTRIES if spec.collection == "figures")


def _write_registry(workspace: Path, record: dict[str, str]) -> None:
    path = workspace / "paper/figures/figure.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"schema_version": 2, "figures": [record]}),
        encoding="utf-8",
    )


def test_conceptual_figure_must_use_imagegen(tmp_path: Path) -> None:
    _write_registry(
        tmp_path,
        {
            "id": "F1",
            "description": "Architecture and information flow",
            "figure_type": "conceptual",
            "generation_method": "python",
            "path": "paper/plot/F1.py",
        },
    )
    script = tmp_path / "paper/plot/F1.py"
    script.parent.mkdir(parents=True)
    script.write_text("print('placeholder')\n", encoding="utf-8")
    errors: list[str] = []

    validator._validate_output_registry(tmp_path, FIGURES, errors)

    assert any("conceptual and must use imagegen" in error for error in errors)


def test_python_figure_rejects_comment_only_script(tmp_path: Path) -> None:
    _write_registry(
        tmp_path,
        {
            "id": "F2",
            "description": "Measured comparison across methods",
            "figure_type": "evidence",
            "generation_method": "python",
            "path": "paper/plot/F2.py",
        },
    )
    script = tmp_path / "paper/plot/F2.py"
    script.parent.mkdir(parents=True)
    script.write_text("# Figure was generated elsewhere.\n", encoding="utf-8")
    errors: list[str] = []

    validator._validate_output_registry(tmp_path, FIGURES, errors)

    assert any("comment or placeholder" in error for error in errors)


def test_proposed_method_requires_conceptual_figure(tmp_path: Path) -> None:
    attempts = tmp_path / "attempts"
    attempts.mkdir()
    (attempts / "attempts.json").write_text(
        json.dumps({"active_attempt_id": "A1"}), encoding="utf-8"
    )
    design = attempts / "A1/experiment/E1/design"
    design.mkdir(parents=True)
    (attempts / "A1/experiment/experiment_plan.json").write_text(json.dumps({
        "experiments": [{"experiment_id": "E1", "status": "completed"}]}))
    (design / "methods.json").write_text(
        json.dumps({"methods": [{"role": "proposed"}]}), encoding="utf-8"
    )
    _write_registry(
        tmp_path,
        {
            "id": "F2",
            "description": "Measured comparison across methods",
            "figure_type": "evidence",
            "generation_method": "python",
            "path": "paper/plot/F2.py",
        },
    )
    script = tmp_path / "paper/plot/F2.py"
    script.parent.mkdir(parents=True)
    script.write_text("print('render figure')\n", encoding="utf-8")
    errors: list[str] = []

    validator._validate_output_registry(tmp_path, FIGURES, errors)

    assert any("conceptual method figure" in error for error in errors)


def _learning_collection(workspace: Path, collection: str, count: int = 3) -> list[Path]:
    import fitz

    folder = workspace / 'paper/learning' / collection
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    for index in range(count):
        path = folder / f'paper-{index}.pdf'
        with fitz.open() as document:
            document.new_page().insert_text((72, 72), f'{collection} paper {index}')
            document.save(path)
        paths.append(path)
    notes = workspace / 'paper/learning/notes.md'
    with notes.open('a') as stream:
        for path in paths:
            stream.write(f'{path.relative_to(workspace).as_posix()}: specific lessons\n')
    return paths


def test_learning_requires_three_in_each_collection(tmp_path: Path) -> None:
    _learning_collection(tmp_path, 'venue', 4)
    _learning_collection(tmp_path, 'field', 2)
    errors: list[str] = []
    validator._validate_learning(tmp_path, errors)
    assert len(errors) == 1
    assert 'field/ must contain at least 3' in errors[0]


def test_learning_accepts_separate_readable_collections(tmp_path: Path) -> None:
    _learning_collection(tmp_path, 'venue')
    _learning_collection(tmp_path, 'field')
    errors: list[str] = []
    validator._validate_learning(tmp_path, errors)
    assert errors == []


def test_learning_rejects_duplicate_and_fake_pdfs(tmp_path: Path) -> None:
    paths = _learning_collection(tmp_path, 'venue')
    _learning_collection(tmp_path, 'field')
    paths[1].write_bytes(paths[0].read_bytes())
    paths[2].write_text('<html>download failed</html>')
    errors: list[str] = []
    validator._validate_learning(tmp_path, errors)
    assert any('duplicate reference' in e for e in errors)
    assert any('unreadable reference' in e for e in errors)
    assert any('found 1' in e for e in errors)


def test_learning_requires_notes_and_recorded_paths(tmp_path: Path) -> None:
    _learning_collection(tmp_path, 'venue')
    _learning_collection(tmp_path, 'field')
    notes = tmp_path / 'paper/learning/notes.md'
    notes.write_text('Reading plan only')
    errors: list[str] = []
    validator._validate_learning(tmp_path, errors)
    assert sum('path missing' in e for e in errors) == 6
    notes.unlink()
    errors = []
    validator._validate_learning(tmp_path, errors)
    assert any('non-empty learning notes' in e for e in errors)


def test_learning_root_pdfs_do_not_satisfy_collections(tmp_path: Path) -> None:
    paths = _learning_collection(tmp_path, 'venue')
    _learning_collection(tmp_path, 'field')
    for path in paths:
        path.rename(path.parent.parent / path.name)
    errors: list[str] = []
    validator._validate_learning(tmp_path, errors)
    assert any('venue/ must contain at least 3' in e for e in errors)


def test_source_runs_resolve_completed_experiments_and_method_ids(tmp_path):
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))
    write(tmp_path / 'attempts/attempts.json', {'active_attempt_id': 'A1'})
    base = tmp_path / 'attempts/A1/experiment'
    write(base / 'experiment_plan.json', {'experiments': [
        {'experiment_id': 'E1', 'status': 'completed'},
        {'experiment_id': 'E2', 'status': 'completed'}]})
    for eid, mid in [('E1', 'M1'), ('E1', 'M2'), ('E2', 'M1')]:
        write(base / eid / 'run' / f'{mid}.json', {'runs': [
            {'run_id': 'R001', 'version_id': f'{mid}-V1', 'evaluation_type': 'full'}]})
    errors = []
    assert validator._load_source_runs(tmp_path, errors) == {
        ('E1:M1:R001', 'R001'), ('E1:M2:R001', 'R001'), ('E2:M1:R001', 'R001')}
    assert not errors


def test_source_runs_reject_wrong_method_version(tmp_path):
    base = tmp_path / 'attempts/A1/experiment'
    (base / 'E1/run').mkdir(parents=True)
    (tmp_path / 'attempts/attempts.json').write_text(json.dumps({'active_attempt_id': 'A1'}))
    (base / 'experiment_plan.json').write_text(json.dumps({'experiments': [{'experiment_id': 'E1'}]}))
    (base / 'E1/run/M1.json').write_text(json.dumps({'runs': [
        {'run_id': 'R001', 'version_id': 'M2-V1'}]}))
    errors = []
    assert validator._load_source_runs(tmp_path, errors) == set()
    assert errors
