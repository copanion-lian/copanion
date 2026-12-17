"""Scoring dependencies must come from the requested Attempt, not prior imports."""
import importlib.util
import sys
import types
from pathlib import Path

import pytest


@pytest.fixture
def validator():
    path = Path(__file__).resolve().parents[1] / "skills/research-experiment-run/scripts/validate_completion.py"
    spec = importlib.util.spec_from_file_location("run_metric_isolation_validator", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_attempt(root, value, relative=False, lazy=False):
    metrics = root / "code/metrics"
    metrics.mkdir(parents=True)
    (root / "code/search_truth.py").write_text(f"VALUE = {value}\n")
    dependency = "..search_truth" if relative else "search_truth"
    source = f"from {dependency} import VALUE\n"
    if lazy:
        source = "def score(path):\n    " + source + "    return VALUE\n"
    else:
        source += "def score(path):\n    return VALUE\n"
    (metrics / "native_metrics.py").write_text(source)
    (metrics / "registry.py").write_text(
        "from .native_metrics import score\nprint('scorer loaded')\nMETRICS = {'score': score}\n"
    )
    return root


@pytest.mark.parametrize("relative,lazy", [(False, False), (True, False), (False, True), (True, True)])
def test_imports_are_isolated(validator, tmp_path, monkeypatch, relative, lazy):
    stale = types.ModuleType("search_truth")
    stale.VALUE = 999
    monkeypatch.setitem(sys.modules, "search_truth", stale)
    roots = [make_attempt(tmp_path / str(v), v, relative, lazy) for v in (11, 22)]
    monkeypatch.setenv("PYTHONPATH", str(roots[0] / "code"))
    registries = []
    for root in roots:
        errors = []
        registries.append(validator._load_metric_registry(root, errors))
        assert not errors
    for registry, expected in zip(registries, (11, 22)):
        assert validator._metric_function(registry, "score")(str(tmp_path / "result.json")) == expected
    assert sys.modules["search_truth"] is stale
    assert not list(tmp_path.rglob("*.pyc"))


def test_missing_dependency_is_reported(validator, tmp_path):
    root = make_attempt(tmp_path / "attempt", 1)
    (root / "code/search_truth.py").unlink()
    errors = []
    assert validator._load_metric_registry(root, errors) is None
    assert "No module named 'search_truth'" in errors[0]


def test_metric_validation_still_rejects_wrong_values(validator, tmp_path):
    root = make_attempt(tmp_path / "attempt", 11)
    result = tmp_path / "result.json"
    result.write_text("{}")
    errors = []
    registry = validator._load_metric_registry(root, errors)
    metric = {"metric_id": "score", "metric_name": "Score", "reported_value": 11}
    validator._validate_metric(metric, "metric", result, registry, errors)
    assert not errors
    metric["reported_value"] = 12
    validator._validate_metric(metric, "metric", result, registry, errors)
    assert any("reported_value mismatch" in error for error in errors)
