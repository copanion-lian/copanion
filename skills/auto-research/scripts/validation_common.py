#!/usr/bin/env python3
"""Shared helpers for auto-research completion validators.

Keep this module mechanical. Skill-specific validators should use it for
workspace resolution and file predicates, while semantic quality judgment stays
in each skill's completion_criteria.md and the reflection judge.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional, Sequence


AUTO_RESEARCH_STAGES = (
    "research-topic-init",
    "research-problem-formulation",
    "research-solution-survey",
    "research-readiness-check",
    "research-evaluation-setup",
    "research-method-optimization",
    "research-analysis-experiment",
    "research-experimental-review",
    "research-paper-plan",
    "research-paper-draft",
    "research-paper-review",
    "research-paper-export",
)


def git_path_reference(path: Path, repository: Path, commit: object):
    """Return (repository root, object name, type), or None for an untracked path.

    A currently tracked path missing from the requested revision is an error,
    not permission to substitute its working-tree copy.
    """
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", commit):
        return None  # The caller's existing commit validation reports this.
    def git(*args):
        return subprocess.run(["git", "-C", str(repository), *args],
                              capture_output=True, text=True, timeout=10)
    result = git("rev-parse", "--show-toplevel")
    if result.returncode:
        raise ValueError("cannot locate Git repository: " + result.stderr.strip())
    repo = Path(result.stdout.strip()).resolve()
    repository = repo
    try:
        relative = path.relative_to(repo).as_posix()
    except ValueError:
        return None
    object_name = f"{commit}:{relative}"
    result = git("cat-file", "-t", object_name)
    if not result.returncode:
        return repo, object_name, result.stdout.strip()
    tracked = git("ls-files", "--", ":(literal)" + relative)
    if tracked.returncode:
        raise ValueError("cannot inspect Git paths: " + tracked.stderr.strip())
    if tracked.stdout:
        raise ValueError(f"path does not exist in commit {commit}: {relative}")
    return None


def empirical_evidence_applicable(workspace: str) -> bool:
    """Return whether canonical empirical evidence is required."""
    root = Path(workspace)
    if (any((root / "problems").glob("*/experiments/*/design/experiment_contract.json"))
            or (root / "experiment/experiment_contract.json").is_file()):
        return True
    empirical_types = {
        "empirical",
        "experimental",
        "quantitative",
        "research",
    }
    for relative in (".paper_type", "paper_type.txt", "experiment/paper_type.txt"):
        try:
            paper_type = (root / relative).read_text(
                encoding="utf-8",
                errors="replace",
            ).strip().lower()
        except OSError:
            continue
        return paper_type in empirical_types
    try:
        state = json.loads(
            (root / "LSM/state.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(state, dict):
        return False
    if str(state.get("paper_type") or "").strip().lower() in empirical_types:
        return True
    return any(
        isinstance(attempt, dict)
        and str(attempt.get("attempt_type") or "empirical").lower()
        == "empirical"
        for attempt in (state.get("attempts") or [])
    )


def evidence_eligibility_issue(
    workspace: str,
    *,
    required_field: str,
) -> Optional[str]:
    """Return a blocker when applicable empirical evidence is not eligible."""
    evidence_scripts = (
        Path(__file__).parents[2] / "research-experiment-run" / "scripts"
    )
    added_path = False
    if str(evidence_scripts) not in sys.path:
        sys.path.insert(0, str(evidence_scripts))
        added_path = True
    try:
        import evidence_eligibility as _evidence_validation  # type: ignore
        inspect_workspace_evidence_eligibility = getattr(
            _evidence_validation,
            "inspect_workspace_evidence_eligibility",
        )
    except ImportError:
        return (
            "evidence eligibility validator is unavailable"
            if empirical_evidence_applicable(workspace)
            else None
        )
    finally:
        if added_path and str(evidence_scripts) in sys.path:
            sys.path.remove(str(evidence_scripts))
    try:
        blockers = [
            finding.message
            for finding in inspect_workspace_evidence_eligibility(
                workspace,
                required_field=required_field,
            )
            if finding.severity == "block"
        ]
    except Exception as exc:
        return f"evidence eligibility validation failed: {exc}"
    return (
        "[NON_OVERRIDABLE] " + " | ".join(blockers)
        if blockers
        else None
    )


#: Read-only fallbacks for workspaces written before a path convention changed.
#: The first entry of each list is the canonical path skills must write today.
DEFAULT_ALTERNATE_REQUIRED_PATHS: dict[str, list[str]] = {
    "candidates.md": ["candidates.md", "literature/candidates.md"],
    "selected.md": ["selected.md", "literature/selected.md"],
    "method.md": ["method.md", "method/design.md"],
}


def _looks_like_task_workspace(path: str) -> bool:
    """Return True when a directory is an actual task workspace, not a run root."""
    if not path or not os.path.isdir(path):
        return False
    markers = ("task.json", "turns.jsonl")
    if any(os.path.exists(os.path.join(path, marker)) for marker in markers):
        return True
    return any(
        os.path.isdir(os.path.join(path, name))
        for name in ("user", "problems", "env", "idea", "attempts", "paper", "deliverables")
    )


def resolve_workspace(log_dir: str) -> Optional[str]:
    """Resolve the active task workspace without guessing between tasks."""
    explicit = (
        os.environ.get("COPANION_WORKSPACE_ROOT", "").strip()
        or os.environ.get("SKILL_WORKSPACE", "").strip()
        or os.environ.get("ACTIVE_WORKSPACE", "").strip()
        or os.environ.get("_COPANION_VALIDATOR_WORKSPACE", "").strip()
    )
    if explicit and os.path.isdir(explicit):
        return explicit

    if not log_dir:
        return None

    if _looks_like_task_workspace(log_dir):
        return log_dir

    sessions_dir = os.path.join(log_dir, "sessions")
    if os.path.isdir(sessions_dir):
        candidates: list[str] = []
        for session_id in os.listdir(sessions_dir):
            workspaces = os.path.join(sessions_dir, session_id, "workspaces")
            if not os.path.isdir(workspaces):
                continue
            for entry in os.listdir(workspaces):
                candidate = os.path.join(workspaces, entry)
                if os.path.isdir(candidate):
                    candidates.append(candidate)
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            sys.stderr.write(
                "ERROR: multiple task workspaces found; validator cannot "
                "infer the active task safely. Bind the active workspace.\n"
            )
            return None

    research_dir = os.path.join(log_dir, "research")
    if not os.path.isdir(research_dir):
        return None
    candidates = []
    for entry in os.listdir(research_dir):
        candidate = os.path.join(research_dir, entry, "workspace")
        if os.path.isdir(candidate):
            candidates.append(candidate)
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        sys.stderr.write(
            "ERROR: multiple research workspaces found; validator cannot "
            "infer the active task safely. Bind the active workspace.\n"
        )
    return None


def find_workspace(log_dir: str) -> Optional[str]:
    """Backward-compatible public resolver name used by older tests."""
    return resolve_workspace(log_dir)


def read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def read_workspace_text(workspace: str, relpaths: Sequence[str]) -> tuple[str, str]:
    for relpath in relpaths:
        text = read_text(os.path.join(workspace, relpath))
        if text:
            return relpath, text
    return "", ""


def parse_analysis_decision(text: str) -> str:
    """Extract the newest explicit PROCEED/REFINE/PIVOT decision."""
    if not text.strip():
        return ""
    normalized_lines: list[str] = []
    for line in text.splitlines():
        line = re.sub(r"^\s*[-*+]\s+", "", line)
        line = re.sub(r"^\s*#+\s*", "", line)
        line = re.sub(r"[*_`]+", "", line)
        line = re.sub(r"\s+", " ", line).strip().strip(" .;")
        normalized_lines.append(line)
    normalized = "\n".join(normalized_lines)
    patterns = (
        r"(?im)^\s*Decision\s*[:\-]\s*(PROCEED|REFINE|PIVOT)\b",
        r"(?im)^\s*Decision\s*$\s*(?:\r?\n)+\s*(PROCEED|REFINE|PIVOT)\b",
        r"(?im)^\s*(?:final\s+)?decision\s+is\s+(PROCEED|REFINE|PIVOT)\b",
    )
    matches = [
        match
        for pattern in patterns
        for match in re.finditer(pattern, normalized)
    ]
    if not matches:
        return ""
    return max(matches, key=lambda match: match.start()).group(1).upper()


def file_exists(workspace: str, relpath: str) -> bool:
    return os.path.isfile(os.path.join(workspace, relpath))


def required_satisfied(
    workspace: str,
    relpath: str,
    alternates: dict[str, list[str]] | None = None,
) -> bool:
    paths = (alternates or DEFAULT_ALTERNATE_REQUIRED_PATHS).get(relpath, [relpath])
    return any(file_exists(workspace, candidate) for candidate in paths)


def check_required(
    workspace: str,
    stage_num: int,
    per_stage_required: dict[int, list[str]],
    per_stage_any_of: dict[int, list[list[str]]] | None = None,
    alternates: dict[str, list[str]] | None = None,
) -> list[str]:
    """Return missing file predicates for a stage."""
    missing: list[str] = []
    for relpath in per_stage_required.get(stage_num, []):
        if not required_satisfied(workspace, relpath, alternates):
            missing.append(relpath)

    for group in (per_stage_any_of or {}).get(stage_num, []):
        if all(required_satisfied(workspace, relpath, alternates) for relpath in group):
            break
    else:
        groups = (per_stage_any_of or {}).get(stage_num)
        if groups:
            missing.append(" OR ".join("/".join(group) for group in groups))
    return missing


def effective_word_count(text: str) -> int:
    """CJK-aware effective word count for mechanical quality-report checks."""
    text = re.sub(r"\[source:[^\]]*\]", "", text)
    cjk = len(re.findall(r"[\u4e00-\u9fff\u3400-\u4dbf]", text))
    non_cjk = re.sub(r"[\u4e00-\u9fff\u3400-\u4dbf]", " ", text)
    return cjk + len(non_cjk.split())


def hard_block(message: str) -> int:
    print("HARD BLOCK: " + message)
    return 1


def hard_blocks(messages: list[str]) -> int:
    """Emit independent blockers so one false positive cannot clear the rest."""
    for message in messages:
        print("HARD BLOCK: " + message)
    return 1


def resolve_or_skip_early(log_dir: str, stage_num: int) -> tuple[Optional[str], Optional[int]]:
    """Resolve workspace, allowing early setup stages to pass unbound."""
    workspace = resolve_workspace(log_dir)
    if workspace:
        return workspace, None
    if 1 <= stage_num <= 2 or stage_num == -1:
        return None, 0
    return None, hard_block(
        "No research workspace found. Ensure the active workspace is bound "
        "before deactivating."
    )


def resolve_experiment(problem):
    """Resolve one active experiment under a current problem directory."""
    problem = Path(problem).resolve()
    value = json.loads((problem / "experiments/experiments.json").read_text())
    rows = value.get("experiments") if isinstance(value, dict) else None
    if not isinstance(rows, list) or not rows or value.get("template") is True:
        raise ValueError("experiments/experiments.json requires a completed experiments array")
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each experiment plan entry must be an object")
        identifier = row.get("experiment_id")
        if not isinstance(identifier, str) or not re.fullmatch(r"E[0-9]+", identifier) or identifier in seen:
            raise ValueError("Experiment plan requires unique experiment IDs such as E1")
        seen.add(identifier)
        if row.get("status") not in ("pending", "active", "revise", "completed", "discarded"):
            raise ValueError("Experiment status must be pending, active, revise, completed, or discarded")
    active = [row for row in rows if row["status"] == "active"]
    if len(active) != 1:
        raise ValueError("experiments/experiments.json requires exactly one active experiment")
    eid = active[0]["experiment_id"]
    if not isinstance(eid, str) or not re.fullmatch(r"E[0-9]+", eid):
        raise ValueError("experiments/experiments.json requires experiment_id such as E1")
    root = (problem / "experiments" / eid).resolve()
    if root.parent != (problem / "experiments").resolve() or not root.is_dir():
        raise ValueError("Current experiment directory is missing or escapes experiments/")
    return root


def paper_problem_roots(workspace: Path, problem_id: str | None = None) -> list[Path]:
    """Locate problem-local papers; an explicit ID limits checks to that problem."""
    workspace = Path(workspace).resolve()
    if problem_id is not None:
        if not problem_id or Path(problem_id).name != problem_id or problem_id in {".", ".."}:
            raise ValueError("problem_id must be a single directory name")
        roots = [workspace / "problems" / problem_id]
    else:
        roots = sorted(p.parent for p in (workspace / "problems").glob("*/paper") if p.is_dir())
    if not roots:
        raise ValueError("No problem-local paper found under problems/<problem_id>/paper/")
    for root in roots:
        if (not root.resolve().is_relative_to(workspace / "problems")
                or not (root / "paper").resolve().is_relative_to(root.resolve())
                or not (root / "paper").is_dir()):
            raise ValueError(f"Invalid or missing problem-local paper directory: {root}")
    return roots
