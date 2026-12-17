"""Shared field and path checks for the M1 research registries."""
from __future__ import annotations

import json
from pathlib import Path
from lifecycle_validation import active_records

PROBLEM_FIELDS = {"id", "description", "problem_path", "survey_path", "review_path", "status"}
PAPER_FIELDS = {"id", "title", "authors", "year", "venue", "abstract", "url", "bibtex", "full_text_path"}


def load_registry(root, relative, key, fields, active_only=False):
    root = Path(root).resolve()
    if active_only:
        indexed, errors = active_records(root, relative, key, "id")
        records = [record for _, record in indexed]
    else:
        try:
            file = root / relative
            if not file.resolve().is_relative_to(root):
                return [], [f"{relative}: registry must remain inside the workspace"]
            document = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError, RuntimeError) as exc:
            return [], [f"{relative}: {exc}"]
        if not isinstance(document, dict) or not isinstance(document.get(key), list):
            return [], [f"{relative} must contain a {key} array"]
        records = document[key]
        indexed, errors = list(enumerate(records)), []
    for index, record in indexed:
        label = f"{relative}.{key}[{index}]"
        if not isinstance(record, dict):
            errors.append(f"{label} must be an object")
            continue
        missing = fields - record.keys()
        if missing:
            errors.append(f"{label} is missing fields: {', '.join(sorted(missing))}")
        for field, value in record.items():
            if field != "path" and not field.endswith("_path"):
                continue
            if value is None or value == "":
                continue
            if not isinstance(value, str):
                errors.append(f"{label}.{field} must be a path string or null")
                continue
            try:
                relative_path = Path(value)
                path = (root / relative_path).resolve()
                if relative_path.is_absolute() or value.startswith("~") or not path.is_relative_to(root):
                    errors.append(f"{label}.{field} must be workspace-relative and remain within the workspace")
                elif not path.exists():
                    errors.append(f"{label}.{field} references a missing path: {value}")
            except (OSError, ValueError, RuntimeError) as exc:
                errors.append(f"{label}.{field}: {exc}")
    return records, errors


def validate_problem_index(root):
    records, errors = load_registry(root, "problems.json", "problems", PROBLEM_FIELDS, active_only=True)
    if len(records) != 1:
        errors.append("problems.json must identify exactly one active problem for M1 validation")
    return records, errors


def validate_paper_registries(root, problem_ids=None):
    """Check the active problem's library, not historical problem directories."""
    root = Path(root).resolve()
    errors = []
    if problem_ids is None:
        active, errors = validate_problem_index(root)
        problem_ids = [row["id"] for row in active if isinstance(row.get("id"), str)]
    for problem_id in problem_ids:
        if Path(problem_id).name != problem_id or problem_id in {".", ".."}:
            errors.append(f"invalid active problem ID: {problem_id}")
            continue
        relative = Path("problems") / problem_id / "idea/literature/paper.json"
        if not (root / relative).resolve().is_relative_to(root):
            errors.append(f"{relative}: registry must remain inside the workspace")
            continue
        _, issues = load_registry(root, relative, "papers", PAPER_FIELDS)
        errors.extend(issues)
    return errors
