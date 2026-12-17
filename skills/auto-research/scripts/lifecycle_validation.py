"""Select validation targets from lifecycle registries without reading history artifacts."""
from __future__ import annotations

import json
from pathlib import Path

LIFECYCLE_STATUSES = {"pending", "active", "revise", "completed", "discarded"}


def active_records(root, relative, key, id_field):
    """Check registry identity/status structure; return only active indexed rows."""
    root = Path(root).resolve()
    file = root / relative
    try:
        if not file.resolve().is_relative_to(root):
            return [], [f"{relative}: registry must remain inside the workspace"]
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError, RuntimeError) as exc:
        return [], [f"{relative}: cannot read registry ({exc})"]
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        return [], [f"{relative}: must contain a {key} array"]
    errors, selected, seen = [], [], set()
    if "template" in data:
        errors.append(f"{relative}: remove the template marker")
    for index, row in enumerate(data[key]):
        label = f"{relative}.{key}[{index}]"
        if not isinstance(row, dict):
            errors.append(f"{label}: must be an object")
            continue
        identity, status = row.get(id_field), row.get("status")
        if not isinstance(identity, str) or not identity.strip() or Path(identity).name != identity or identity in {".", ".."}:
            errors.append(f"{label}: {id_field} must be a nonempty directory name")
        elif identity in seen:
            errors.append(f"{label}: duplicate {id_field}: {identity}")
        else:
            seen.add(identity)
        if not isinstance(status, str) or status not in LIFECYCLE_STATUSES:
            errors.append(f"{label}: status must be one of {', '.join(sorted(LIFECYCLE_STATUSES))}")
        if status == "active" and isinstance(identity, str) and identity.strip() and Path(identity).name == identity and identity not in {".", ".."}:
            selected.append((index, row))
    return selected, errors


def active_experiments(root, problem_id=None, experiment_id=None, experiment_types=None):
    """Read experiment indexes; return active experiments in the requested scope."""
    root = Path(root).resolve()
    selected, errors = [], []
    indexes = sorted((root / "problems").glob("*/experiments/experiments.json"))
    if problem_id is not None:
        indexes = [p for p in indexes if p.parents[1].name == problem_id]
    for index in indexes:
        rows, issues = active_records(root, index.relative_to(root), "experiments", "experiment_id")
        errors.extend(issues)
        for _, row in rows:
            if experiment_id is not None and row.get("experiment_id") != experiment_id:
                continue
            if experiment_types is not None:
                kind = row.get("experiment_type")
                if not isinstance(kind, str):
                    errors.append(f"{index}: active experiment {row['experiment_id']} needs an experiment_type string")
                    continue
                if kind not in experiment_types:
                    continue
            selected.append((index, row))
    if not selected:
        errors.append("No active experiment found in the requested validation scope")
    return selected, errors
