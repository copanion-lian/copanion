import importlib.util
import json
import subprocess
import types
from pathlib import Path

import pytest


def load(stage):
    path = Path(__file__).resolve().parents[1] / "skills" / stage / "scripts/validate_completion.py"
    spec = importlib.util.spec_from_file_location(stage.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def commit(repo):
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "version")
    return git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("code_repo", [True, False])
def test_implementation_uses_recorded_revision(tmp_path, code_repo):
    module = load("research-code-generation")
    code = tmp_path / "code"
    code.mkdir()
    repo = code if code_repo else tmp_path
    git(repo, "init", "-q")
    source = code / "old.py"
    source.write_text("old")
    revision = commit(repo)
    source.unlink()
    (code / "new.py").write_text("new")
    commit(repo)
    errors = []
    module._implementation_paths(tmp_path, ["code/old.py"], "record", errors, revision)
    assert not errors
    assert not source.exists()
    module._implementation_paths(tmp_path, ["code/new.py"], "record", errors, revision)
    assert any("does not exist in commit" in error for error in errors)
    artifact = code / "untracked.bin"
    artifact.write_bytes(b"data")
    errors = []
    module._implementation_paths(tmp_path, ["code/untracked.bin"], "record", errors, revision)
    assert not errors
    artifact.unlink()
    module._implementation_paths(tmp_path, ["code/untracked.bin"], "record", errors, revision)
    assert errors


@pytest.mark.parametrize("delete_result", [True, False])
def test_run_reads_historical_result_and_log(tmp_path, delete_result):
    module = load("research-experiment-run")
    (tmp_path / "code").mkdir()
    git(tmp_path, "init", "-q")
    result = tmp_path / "result.json"
    log = tmp_path / "run.log"
    result.write_text('{"value": 3}')
    log.write_text("completed")
    revision = commit(tmp_path)
    if delete_result:
        result.unlink()
    else:
        result.write_text('{"value": 99}')
    log.unlink()
    row = {"run_name": "historical", "dataset_id": "D", "dataset_name": "Data",
           "method_id": "M", "method_name": "Method", "run_index": 1,
           "status": "success", "git_commit": revision, "description": "Recorded run",
           "result_path": "result.json", "log_path": "run.log",
           "metrics": [{"metric_id": "score", "metric_name": "Score", "reported_value": 3}]}
    registry = types.ModuleType("metrics")
    registry.METRICS = {"score": lambda path: json.loads(Path(path).read_text())["value"]}
    errors = []
    module._validate_run(tmp_path, row, "record", registry, errors)
    assert not errors
    assert not log.exists()
    assert (not result.exists()) if delete_result else json.loads(result.read_text())["value"] == 99
    row["log_path"] = "untracked.log"
    (tmp_path / "untracked.log").write_text("external log")
    module._validate_run(tmp_path, row, "record", registry, errors)
    assert not errors
    (tmp_path / "untracked.log").unlink()
    module._validate_run(tmp_path, row, "record", registry, errors)
    assert any("does not exist as a file" in error for error in errors)
