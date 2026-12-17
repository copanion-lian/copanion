"""Code Generation requires active implementations without rewriting history."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest


PATH = Path(__file__).resolve().parents[1] / "skills/research-code-generation/scripts/validate_completion.py"
SPEC = importlib.util.spec_from_file_location("code_generation_active_scope", PATH)
VALIDATOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VALIDATOR)
KINDS = {"datasets": "dataset", "methods": "method", "metrics": "metric", "experiments": "experiment"}


def write(root, relative, value):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def commit(root):
    git(root, "add", ".")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def study(tmp_path):
    code = tmp_path / "code"
    (code / "metrics").mkdir(parents=True)
    (code / "experiment.py").write_text("# experiment\n", encoding="utf-8")
    (code / "metrics/registry.py").write_text("METRICS = {}\n", encoding="utf-8")
    git(code, "init", "-q")
    revision = commit(code)
    design, implementation = {}, {}
    for kind, singular in KINDS.items():
        entries = [{f"{singular}_id": f"{singular}{i}", f"{singular}_name": f"{singular} {i}"}
                   for i in (1, 2)]
        design[kind] = entries
        implementation[kind] = [{**entries[0], "status": "success", "git_commit": revision,
                                 "description": "Validated implementation",
                                 "implementation_paths": ["code/metrics/registry.py" if kind == "metrics"
                                                          else "code/experiment.py"]}]
    for index, experiment in enumerate(design["experiments"]):
        experiment.update(plan_status="active" if index == 0 else "deferred",
                          **{kind: [design[kind][index].copy()] for kind in KINDS if kind != "experiments"})
    save(tmp_path, design, implementation)
    return tmp_path, design, implementation


def save(root, design, implementation):
    for layer, values in (("design", design), ("implementation", implementation)):
        for kind, entries in values.items():
            write(root, f"experiment/{layer}/{kind}.json", {"schema_version": 2, kind: entries})


@pytest.mark.parametrize("status", ["deferred", "completed", "retired"])
def test_only_active_experiments_and_their_references_require_implementation(study, status):
    root, design, implementation = study
    design["experiments"][1]["plan_status"] = status
    save(root, design, implementation)
    assert VALIDATOR._validate_workspace(root) == []


@pytest.mark.parametrize("kind", KINDS)
def test_missing_active_implementation_is_rejected(study, kind):
    root, design, implementation = study
    implementation[kind] = []
    save(root, design, implementation)
    assert any(f"missing {KINDS[kind]}_id={KINDS[kind]}1" in error
               for error in VALIDATOR._validate_workspace(root))


def test_shared_reference_is_still_required_by_active_experiment(study):
    root, design, implementation = study
    design["experiments"][0]["datasets"] = design["experiments"][1]["datasets"]
    implementation["datasets"][0].update(design["datasets"][1])
    save(root, design, implementation)
    assert VALIDATOR._validate_workspace(root) == []
    implementation["datasets"] = []
    save(root, design, implementation)
    assert any("missing dataset_id=dataset2" in error for error in VALIDATOR._validate_workspace(root))


@pytest.mark.parametrize("status", [None, "", "pending", [], {}])
def test_invalid_or_missing_plan_status_cannot_become_empty_scope(study, status):
    root, design, implementation = study
    design["experiments"][0]["plan_status"] = status
    if status is None:
        del design["experiments"][0]["plan_status"]
    save(root, design, implementation)
    assert any("plan_status" in error for error in VALIDATOR._validate_workspace(root))


@pytest.mark.parametrize("kind", ["datasets", "methods", "metrics"])
@pytest.mark.parametrize("status", ["active", "deferred"])
def test_invalid_design_references_are_rejected(study, kind, status):
    root, design, implementation = study
    experiment = design["experiments"][0]
    experiment["plan_status"] = status
    experiment[kind][0][f"{KINDS[kind]}_id"] = "unknown"
    save(root, design, implementation)
    assert any("unknown" in error and kind in error for error in VALIDATOR._validate_workspace(root))


@pytest.mark.parametrize("references", [None, [], [None], [{"dataset_id": "dataset1", "dataset_name": "wrong"}]])
def test_malformed_or_mismatched_references_are_rejected(study, references):
    root, design, implementation = study
    design["experiments"][0]["datasets"] = references
    save(root, design, implementation)
    assert any(error.startswith("design.experiments[1].datasets")
               for error in VALIDATOR._validate_workspace(root))


@pytest.mark.parametrize("missing", [False, True])
def test_all_deferred_needs_no_new_implementation_records(study, missing):
    root, design, implementation = study
    for experiment in design["experiments"]:
        experiment["plan_status"] = "deferred"
    implementation = {kind: [] for kind in KINDS}
    save(root, design, implementation)
    if missing:
        for kind in KINDS:
            (root / f"experiment/implementation/{kind}.json").unlink()
    assert VALIDATOR._validate_workspace(root) == []


def test_missing_design_cannot_become_empty_scope(study):
    root, _, _ = study
    (root / "experiment/design/experiments.json").unlink()
    assert any("missing required file: experiment/design/experiments.json" in error
               for error in VALIDATOR._validate_workspace(root))


def test_supplied_empty_implementation_still_validates_schema(study):
    root, design, implementation = study
    for experiment in design["experiments"]:
        experiment["plan_status"] = "deferred"
    save(root, design, {kind: [] for kind in KINDS})
    write(root, "experiment/implementation/experiments.json", {"schema_version": 1, "experiments": []})
    assert any("implementation/experiments.json requires schema_version 2" in error
               for error in VALIDATOR._validate_workspace(root))


def test_failed_implementation_without_files_or_commit_is_honest(study):
    root, design, implementation = study
    for records in implementation.values():
        records[0].update(status="fail", git_commit=None, implementation_paths=[],
                          description="Required dependency unavailable before implementation")
    (root / "code/experiment.py").unlink()
    save(root, design, implementation)
    assert VALIDATOR._validate_workspace(root) == []


@pytest.mark.parametrize("status", ["success", "fail"])
def test_supplied_bad_paths_are_rejected_even_for_failure(study, status):
    root, design, implementation = study
    implementation["experiments"][0].update(status=status, implementation_paths=["code/missing.py"])
    save(root, design, implementation)
    assert any("does not exist" in error for error in VALIDATOR._validate_workspace(root))


def test_success_cannot_use_empty_paths_or_null_commit(study):
    root, design, implementation = study
    implementation["experiments"][0].update(implementation_paths=[], git_commit=None)
    save(root, design, implementation)
    errors = VALIDATOR._validate_workspace(root)
    assert any("non-empty implementation_paths" in error for error in errors)
    assert any("git_commit" in error for error in errors)


@pytest.mark.parametrize("status", ["completed", "retired"])
def test_historical_success_uses_its_original_commit_without_rewriting_records(study, status):
    root, design, implementation = study
    design["experiments"][1]["plan_status"] = status
    implementation["experiments"].append({**implementation["experiments"][0],
                                          "experiment_id": "experiment2", "experiment_name": "experiment 2"})
    save(root, design, implementation)
    before = {path: path.read_bytes() for path in root.glob("experiment/implementation/*.json")}
    (root / "code/experiment.py").unlink()
    commit(root / "code")
    assert VALIDATOR._validate_workspace(root) == []
    assert all(path.read_bytes() == content for path, content in before.items())
    implementation["experiments"][1]["implementation_paths"] = ["code/missing.py"]
    save(root, design, implementation)
    assert any("does not exist" in error for error in VALIDATOR._validate_workspace(root))
