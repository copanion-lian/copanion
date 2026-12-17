"""Concurrency / robustness tests for the auto-research pipeline.

Five concerns surfaced during a multi-task E2E run, each with its own
section below:

* Workspace isolation — ``.active_workspace`` is task-hash keyed so
  concurrent agents on different tasks never share state, but a
  re-run of the same task still finds the prior workspace.
  Validators receive ``_COPANION_VALIDATOR_WORKSPACE`` from the executor
  and prefer it over the mtime heuristic.
* HARD BLOCK wedge detector — repeated identical HARD BLOCK messages
  across stage activate/deactivate cycles trip a "wedge" bypass so
  the task can terminate gracefully instead of looping forever.
* Stage-4 BibTeX recovery idempotency — candidates.md is self-healed
  to drop duplicate ``@type{key,...}`` blocks before downstream
  extraction, and the LaTeX export extract step dedups by bibkey.
* Stage-9 experiment-run validation — the validator confirms durable
  result artifacts exist, while semantic experiment-quality checks live
  in ``completion_criteria.md`` for the LLM judge.
* LaTeX export — the validator builds and packages the PDF,
  while citation/log quality checks live in ``completion_criteria.md``
  for the LLM judge.

Tests exercise the implementation surface directly (no LLM calls).
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock

import pytest


REPO_ROOT = Path(__file__).resolve().parent.parent
VALIDATOR = REPO_ROOT / "skills" / "auto-research" / "scripts" / "validate_completion.py"


# ────────────────────────────────────────────────────────────────────
# Workspace isolation under concurrent runs
# ────────────────────────────────────────────────────────────────────


@pytest.fixture
def isolated_file_base(tmp_path, monkeypatch):
    """Set FILE_BASE_PATH to a fresh tmp dir for each test."""
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    return tmp_path


def test_persist_then_load_round_trip(isolated_file_base):
    """A workspace persisted for the current task is loaded back via
    the shared registry, and entries written for *different* tasks
    are not returned for our task hash."""
    from copanion.skills.executor import SkillExecutor
    from copanion.skills.workspace_registry import WorkspaceRegistry

    workspace = isolated_file_base / "research" / "topic-a" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "goal.md").write_text("dummy goal", encoding="utf-8")

    agent = MagicMock()
    agent.context.state.current_task = "Research topic A"
    registry_mock = MagicMock()
    registry_mock.list_skills.return_value = []
    ex = SkillExecutor(agent=agent, registry=registry_mock)
    ex._persist_active_workspace(str(workspace))

    own_hash = ex._get_task_hash()
    ws_registry = WorkspaceRegistry(str(isolated_file_base))
    own_entry = ws_registry.get_by_task_hash(own_hash)
    assert own_entry is not None
    assert own_entry.path == str(workspace)
    assert own_entry.task_description == "Research topic A"

    # Round-trip: load returns the same path.
    assert ex._load_persisted_workspace() == str(workspace)

    # A peer process running a DIFFERENT task records its own row in
    # the SHARED registry; our load still returns OUR workspace
    # because the registry is keyed by task hash.
    other_workspace = isolated_file_base / "research" / "topic-b" / "workspace"
    other_workspace.mkdir(parents=True)
    ws_registry.record(
        task_hash="foreign_hash",
        path=str(other_workspace),
        task_description="someone else's task",
    )
    assert ex._load_persisted_workspace() == str(workspace)
    assert {e.task_hash for e in ws_registry.load()} >= {own_hash, "foreign_hash"}


def test_validator_honours_validator_workspace_envvar(tmp_path, monkeypatch):
    """``resolve_workspace`` returns the env-supplied path even when more
    recently-modified workspaces exist.

    Also covers the B0 fix: when _COPANION_VALIDATOR_WORKSPACE is unset and
    multiple workspaces coexist, the validator must REFUSE to guess
    (return None) instead of picking by mtime. Picking by mtime under
    parallel load returned a sibling task's workspace and caused the
    cross-project deliverables contamination documented in
    ``/tmp/copanion-e2e/bug-report.md`` (B0).
    """
    # Inject the validator module.
    sys.path.insert(0, str(VALIDATOR.parent))
    try:
        import importlib

        spec = importlib.util.spec_from_file_location(
            "validate_completion_for_test", str(VALIDATOR)
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.path.pop(0)

    research = tmp_path / "research"
    own = research / "owned-topic" / "workspace"
    other = research / "noisy-topic" / "workspace"
    own.mkdir(parents=True)
    other.mkdir(parents=True)
    # Make ``other`` more recently modified — under the (deleted) mtime
    # heuristic this would have been picked even though it belongs to a
    # different concurrently-running task.
    (own / "goal.md").write_text("own", encoding="utf-8")
    (other / "goal.md").write_text("other", encoding="utf-8")
    os.utime(other, (0, 9_999_999_999))

    # No env var + ambiguous candidates → validator MUST refuse to guess.
    for key in (
        "SKILL_WORKSPACE",
        "ACTIVE_WORKSPACE",
        "_COPANION_VALIDATOR_WORKSPACE",
    ):
        monkeypatch.delenv(key, raising=False)
    refused = mod.resolve_workspace(str(tmp_path))
    assert refused is None, (
        "find_workspace must refuse to guess between sibling workspaces "
        "(B0 regression)"
    )

    # Env var supplied → validator returns OUR workspace regardless of mtime.
    monkeypatch.setenv("_COPANION_VALIDATOR_WORKSPACE", str(own))
    chosen = mod.resolve_workspace(str(tmp_path))
    assert chosen == str(own)

    # Single workspace → still resolves cleanly without the env var.
    monkeypatch.delenv("_COPANION_VALIDATOR_WORKSPACE", raising=False)
    import shutil
    shutil.rmtree(other)
    only = mod.resolve_workspace(str(tmp_path))
    assert only == str(own)


# ────────────────────────────────────────────────────────────────────
# HARD BLOCK wedge detector (logic-only, no full agent run)
# ────────────────────────────────────────────────────────────────────


def test_wedge_key_normalization():
    """The normalization used by the wedge detector collapses volatile
    tokens (counts, paths) so repeated identical HARD BLOCKs hash to
    the same key even when the message text wobbles slightly."""
    msg1 = (
        "HARD BLOCK: Stage 9 (09-experiment-run) experiment results check FAILED: "
        "Experiment matrix is only 22% complete: 13/60 model×dataset×mode "
        "combinations have full-scale results (n≥100). Missing: gru64×ds1×m1, "
        "gru64×ds2×m2, gru64×ds3×m3"
    )
    msg2 = (
        "HARD BLOCK: Stage 9 (09-experiment-run) experiment results check FAILED: "
        "Experiment matrix is only 23% complete: 14/60 model×dataset×mode "
        "combinations have full-scale results (n≥100). Missing: gru64×ds1×m1, "
        "gru64×ds2×m2, gru64×ds3×m3"
    )
    norm1 = re.sub(r"\d+", "#", msg1[:600])
    norm1 = re.sub(r"\s+", " ", norm1).strip()
    norm2 = re.sub(r"\d+", "#", msg2[:600])
    norm2 = re.sub(r"\s+", " ", norm2).strip()
    assert norm1 == norm2, "normalization must ignore minor count drift"


def test_recent_hard_block_keys_count_repeats():
    """Manual simulation of the wedge counter: same (stage, hash) key
    appended 5 times should reach the wedge cap, while different keys
    do not trigger."""
    keys = []
    for _ in range(5):
        keys.append(("09", "abc123"))
    assert keys.count(("09", "abc123")) == 5  # would trigger _WEDGE_CAP=5

    # Mixed history → no single key reaches 5.
    keys = [("09", "abc"), ("08", "def"), ("09", "abc"), ("08", "def"),
            ("09", "abc"), ("08", "def"), ("09", "ghi")]
    assert keys.count(("09", "abc")) == 3  # below cap
    assert max(keys.count(k) for k in keys) == 3


# ────────────────────────────────────────────────────────────────────
# Stage-4 BibTeX recovery idempotency
# ────────────────────────────────────────────────────────────────────


def _run_validator(workspace: Path, stage: str, file_base: Path,
                   extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    env["FILE_BASE_PATH"] = str(file_base)
    env["_COPANION_VALIDATOR_WORKSPACE"] = str(workspace)
    return subprocess.run(
        [sys.executable, str(VALIDATOR), str(file_base), stage],
        env=env, capture_output=True, text=True, timeout=60,
    )


def _make_min_workspace(tmp_path: Path, slug: str = "topic-a") -> tuple[Path, Path]:
    file_base = tmp_path
    workspace = file_base / "research" / slug / "workspace"
    (workspace / "literature").mkdir(parents=True)
    (workspace / "experiment").mkdir(parents=True)
    (workspace / "paper").mkdir(parents=True)
    (workspace / "deliverables").mkdir(parents=True)
    (workspace / "goal.md").write_text("Target venue: NeurIPS 2026\n",
                                        encoding="utf-8")
    return file_base, workspace


def _fingerprint_file(path: Path) -> dict:
    stat = path.stat()
    return {
        "path": str(path.resolve()),
        "mtime_ns": int(stat.st_mtime_ns),
        "size": int(stat.st_size),
        "sha1": hashlib.sha1(path.read_bytes()).hexdigest(),
    }


def _write_experiment_run_receipt(workspace: Path) -> None:
    exp = workspace / "experiment"
    script = exp / "experiment.py"
    marker = exp / ".copanion_validation_state.json"
    state = {
        "tool": "validate_experiment_code",
        "status": "passed",
        "validated_at": 1.0,
        "root": str(exp.resolve()),
        "files": [_fingerprint_file(script)],
        "error_count": 0,
        "warning_count": 0,
        "errors": [],
    }
    marker.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    state_sha = hashlib.sha1(
        json.dumps(
            state,
            sort_keys=True,
            ensure_ascii=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    receipt = {
        "kind": "copanion_experiment_run_receipt",
        "version": 1,
        "command": "python experiment/experiment.py",
        "cwd": str(workspace.resolve()),
        "script": str(script.resolve()),
        "validation_root": str(exp.resolve()),
        "validation_marker": str(marker.resolve()),
        "validation_state_sha1": state_sha,
        "validation_status": "passed",
        "exit_code": 0,
        "executed_at": "2026-06-08T00:00:00Z",
        "log_path": "",
    }
    (exp / ".copanion_experiment_run_receipt.json").write_text(
        json.dumps(receipt, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def test_candidates_md_duplicate_keys_fail_closed_without_rewrite(tmp_path):
    """Stage 4 reports duplicate keys without silently rewriting evidence."""
    file_base, workspace = _make_min_workspace(tmp_path)

    # Build a candidates.md with 12 unique entries plus 5 duplicates.
    parts = []
    for i in range(12):
        key = f"author{i}2024"
        parts.append(textwrap.dedent(f"""
            ### Paper {i} (Author{i} et al., 2024)
            - **Authors**: A. Author{i}
            - **Year**: 2024 | **Venue**: Test
            - Key contribution: example
            - **BibTeX**:
            ```bibtex
            @inproceedings{{{key},
              title={{Paper {i}}},
              author={{Author{i}, A.}},
              year={{2024}},
            }}
            ```
        """).strip())
    # Append 5 duplicates of the first 5 keys.
    for i in range(5):
        key = f"author{i}2024"
        parts.append(textwrap.dedent(f"""
            ### Duplicate Paper {i} (Author{i} et al., 2024)
            - **Authors**: A. Author{i}
            - **Year**: 2024 | **Venue**: Test
            ```bibtex
            @inproceedings{{{key},
              title={{Paper {i} duplicate}},
              year={{2024}},
            }}
            ```
        """).strip())
    cand_path = workspace / "literature" / "candidates.md"
    cand_path.write_text("\n\n".join(parts), encoding="utf-8")

    # Stage 4 also requires synthesis.md and hypotheses.md to exist;
    # paper-count gate would block earlier so we make them present.
    (workspace / "synthesis.md").write_text("syn", encoding="utf-8")
    (workspace / "hypotheses.md").write_text("hyp", encoding="utf-8")

    result = _run_validator(workspace, "04-literature-screen", file_base)
    assert result.returncode != 0
    after = cand_path.read_text()
    bib_blocks = re.findall(r'```bibtex\s*\n(.*?)```', after, re.DOTALL)
    bibkeys: list[str] = []
    for b in bib_blocks:
        m = re.search(r'@\w+\s*\{\s*([^,\s]+)\s*,', b)
        if m:
            bibkeys.append(m.group(1))
    assert len(bibkeys) == 17
    assert len(set(bibkeys)) == 12
    assert "duplicate" in (result.stdout + result.stderr).lower()


def test_dedup_logic_unit():
    """The dedup-on-extract logic itself: parse a buffer with duplicate
    keys and verify only the first occurrence survives."""
    raw = textwrap.dedent("""
        @article{alpha2024,
          title={Alpha},
        }

        @article{beta2024,
          title={Beta},
        }

        @article{alpha2024,
          title={Alpha second copy},
        }
    """)
    seen = set()
    deduped = []
    for ent in re.split(r'(?=^@\w+\s*\{)', raw, flags=re.MULTILINE):
        ent = ent.strip()
        if not ent or "@" not in ent:
            continue
        m = re.search(r'@\w+\s*\{\s*([^,\s]+)\s*,', ent)
        if not m:
            continue
        k = m.group(1).strip()
        if k in seen:
            continue
        seen.add(k)
        deduped.append(ent)
    assert seen == {"alpha2024", "beta2024"}
    # Surviving alpha entry is the FIRST one.
    assert "Alpha second copy" not in "\n".join(deduped)
    assert any("title={Alpha}" in d for d in deduped)


# ────────────────────────────────────────────────────────────────────
# Stage-9 experiment-matrix validator (agent-declared shape)
# ────────────────────────────────────────────────────────────────────


def test_matrix_json_overrides_cartesian(tmp_path):
    """When experiment/matrix.json is present, Stage-9 coverage uses
    the declared cells instead of the Cartesian product. A 9-pair
    design that would Cartesian-expand to 81 cells should instead pass
    when 9 cells are filled."""
    file_base, workspace = _make_min_workspace(tmp_path)
    exp = workspace / "experiment"

    # 9 (model, method) pairs — the validator should treat this as
    # exactly 9 cells, not 9×9 Cartesian.
    cells = [
        {"model": f"M{i}", "dataset": "ds", "method": f"m{i}"}
        for i in range(9)
    ]
    (exp / "matrix.json").write_text(
        json.dumps({"cells": cells}), encoding="utf-8",
    )

    # Write 9 results.jsonl rows matching exactly those cells.
    rows = []
    for c in cells:
        rows.append(json.dumps({**c, "num_examples": 200, "accuracy": 0.5}))
    (exp / "results.jsonl").write_text("\n".join(rows), encoding="utf-8")
    (exp / "experiment.py").write_text("# placeholder\n", encoding="utf-8")
    (exp / "results.md").write_text(
        "# Results\nM0 ds m0 0.50\n", encoding="utf-8",
    )
    _write_experiment_run_receipt(workspace)

    # Make sure Stage-9 prerequisites are present so the matrix-coverage
    # check is the one that decides pass/fail.
    (workspace / "literature").mkdir(exist_ok=True)
    (workspace / "literature" / "candidates.md").write_text("dummy")

    res = _run_validator(workspace, "09-experiment-run", file_base)
    # The matrix-coverage gate, given the declared 9 cells with 9
    # filled, should NOT emit "Experiment matrix is only" anywhere.
    combined = res.stdout + res.stderr
    assert "Experiment matrix is only" not in combined, (
        f"Cartesian fallback fired despite matrix.json override; "
        f"output:\n{combined[:800]}"
    )


def test_experiment_run_accepts_experiment_subdir_results(tmp_path):
    file_base, workspace = _make_min_workspace(tmp_path)
    exp = workspace / "experiment"
    (exp / "experiment.py").write_text("# placeholder\n", encoding="utf-8")
    rows = [
        {"model": "m0", "dataset": "d", "method": "a", "num_examples": 20, "accuracy": 0.5},
        {"model": "m1", "dataset": "d", "method": "b", "num_examples": 20, "accuracy": 0.6},
        {"model": "m2", "dataset": "d", "method": "c", "num_examples": 20, "accuracy": 0.7},
    ]
    (exp / "results.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows),
        encoding="utf-8",
    )
    _write_experiment_run_receipt(workspace)

    res = _run_validator(workspace, "09-experiment-run", file_base)

    assert res.returncode == 0, res.stdout + res.stderr


def test_experiment_kernel_leaves_incomplete_matrix_progress_to_judge(tmp_path):
    file_base, workspace = _make_min_workspace(tmp_path)
    exp = workspace / "experiment"
    (exp / "experiment.py").write_text("# placeholder\n", encoding="utf-8")
    rows = [
        json.dumps({"model": "m", "dataset": "d", "method": f"a{i}", "num_examples": 100, "accuracy": 0.5})
        for i in range(2)
    ]
    (exp / "results.jsonl").write_text("\n".join(rows), encoding="utf-8")
    (exp / "progress.json").write_text(
        json.dumps({"label": "matrix 2/3 seed 1/1", "done": 2, "total": 3}),
        encoding="utf-8",
    )
    _write_experiment_run_receipt(workspace)

    res = _run_validator(workspace, "09-experiment-run", file_base)
    combined = res.stdout + res.stderr

    assert res.returncode == 0, combined


def test_experiment_kernel_leaves_zero_example_rows_to_judge(tmp_path):
    file_base, workspace = _make_min_workspace(tmp_path)
    exp = workspace / "experiment"
    (exp / "experiment.py").write_text("# placeholder\n", encoding="utf-8")
    (exp / "results.jsonl").write_text(
        json.dumps({"model": "m", "dataset": "d", "method": "a", "num_examples": 0, "accuracy": 0.0}) + "\n",
        encoding="utf-8",
    )
    _write_experiment_run_receipt(workspace)

    res = _run_validator(workspace, "09-experiment-run", file_base)
    combined = res.stdout + res.stderr

    assert res.returncode == 0, combined


def test_latex_export_copies_bibliography_style_from_templates(tmp_path):
    stage_validator = (
        REPO_ROOT
        / "skills"
        / "research-latex-export"
        / "scripts"
        / "validate_completion.py"
    )
    sys.path.insert(0, str(stage_validator.parent))
    try:
        import importlib

        spec = importlib.util.spec_from_file_location(
            "validate_completion_copy_bst", str(stage_validator)
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        sys.path.pop(0)

    fake_templates = tmp_path / "shared-latex" / "templates" / "ACL"
    fake_templates.mkdir(parents=True)
    (fake_templates / "acl_natbib.bst").write_text("ENTRY{}{}{}\n", encoding="utf-8")
    mod._export._SHARED_LATEX_TEMPLATES = str(
        tmp_path / "shared-latex" / "templates"
    )

    deliverables = tmp_path / "deliverables"
    deliverables.mkdir()
    tex = deliverables / "paper.tex"
    tex.write_text("\\bibliographystyle{acl_natbib}\n", encoding="utf-8")

    copied = mod._ensure_bibliography_style_files(str(tex), str(deliverables))

    assert copied == ["acl_natbib.bst"]
    assert (deliverables / "acl_natbib.bst").read_text(encoding="utf-8") == "ENTRY{}{}{}\n"


@pytest.mark.skip(reason="Cartesian fallback was in legacy validator, now deleted; experiment checks handled by LLM judge")
def test_cartesian_fallback_still_works(tmp_path):
    """When matrix.json is absent, the legacy Cartesian product check
    still fires and reports the missing cells."""
    file_base, workspace = _make_min_workspace(tmp_path)
    exp = workspace / "experiment"

    # 2 models × 2 datasets × 2 methods = 8 expected; only 4 filled.
    rows = []
    for m in ("M0", "M1"):
        for d in ("d0",):  # only 1 dataset → 2 cells
            for me in ("a", "b"):
                rows.append(json.dumps({
                    "model": m, "dataset": d, "method": me,
                    "num_examples": 200,
                }))
    # Sneak in (M0, d1, a) so the validator sees 2 datasets but only
    # 1 of the 4 (M0/M1 × d0/d1 × a/b) cells is filled in d1 → low cov.
    rows.append(json.dumps({
        "model": "M0", "dataset": "d1", "method": "a", "num_examples": 200,
    }))
    (exp / "results.jsonl").write_text("\n".join(rows), encoding="utf-8")
    (exp / "experiment.py").write_text("# placeholder\n", encoding="utf-8")
    (exp / "results.md").write_text("# Results\n", encoding="utf-8")
    _write_experiment_run_receipt(workspace)

    res = _run_validator(workspace, "09-experiment-run", file_base)
    combined = res.stdout + res.stderr
    assert "Experiment matrix is only" in combined, (
        f"Cartesian fallback should fire when matrix.json is absent; "
        f"output:\n{combined[:800]}"
    )


def test_post_hoc_suspicious_set_logic():
    """The post-hoc bibkey gate identifies bibkeys that:
      * appear in references.bib (available),
      * are cited by paper.tex (cited),
      * but are NOT present in literature/candidates.md (cand_keys).

    Suspicious set = {available ∩ cited} − cand_keys.
    """
    available = {"real2024", "fabricated2099"}
    cited = {"real2024", "fabricated2099"}
    cand_keys = {"real2024"}
    suspicious = sorted(
        k for k in available if k in cited and k not in cand_keys
    )
    assert suspicious == ["fabricated2099"]

    # Multiple fabrications.
    available = {"a2024", "b2025", "phantom2099", "ghost2030"}
    cited = {"a2024", "phantom2099", "ghost2030"}
    cand_keys = {"a2024", "b2025"}
    suspicious = sorted(
        k for k in available if k in cited and k not in cand_keys
    )
    assert suspicious == ["ghost2030", "phantom2099"]

    # When all cited keys are in candidates.md → empty.
    available = {"a2024", "b2025"}
    cited = {"a2024", "b2025"}
    cand_keys = {"a2024", "b2025", "extra2026"}
    suspicious = sorted(
        k for k in available if k in cited and k not in cand_keys
    )
    assert suspicious == []
