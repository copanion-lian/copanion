#!/usr/bin/env python3
"""Check figure and evidence registry fields against the skill templates."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any


SKILL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL_DIR.parent / "auto-research/scripts"))
from validation_common import paper_problem_roots, resolve_workspace
REGISTRIES = (
    ("figure.template.json", "paper/figures/figure.json", "figures"),
    ("evidence.template.json", "paper/evidence/evidence.json", "evidence"),
)


def load_object(path: Path, label: str, errors: list[str]) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        errors.append(f"{label}: cannot read JSON: {exc}")
        return None
    if not isinstance(value, dict):
        errors.append(f"{label}: expected a JSON object")
        return None
    return value


def validate_registry(
    workspace: Path,
    template_name: str,
    output_path: str,
    collection: str,
) -> list[str]:
    errors: list[str] = []
    template = load_object(
        SKILL_DIR / "templates" / template_name, f"template {template_name}", errors
    )
    if template is None:
        return errors
    examples = template.get(collection)
    if (
        not isinstance(examples, list)
        or len(examples) != 1
        or not isinstance(examples[0], dict)
        or not examples[0]
        or not all(isinstance(value, str) for value in examples[0].values())
    ):
        errors.append(f"template {template_name}: expected one string-field example")
        return errors

    required_fields = examples[0].keys()
    output = load_object(workspace / output_path, output_path, errors)
    if output is None:
        return errors
    if "template" in output:
        errors.append(f"{output_path}: remove the template field")
    records = output.get(collection)
    if not isinstance(records, list):
        errors.append(f"{output_path}.{collection}: expected an array")
        return errors

    for index, record in enumerate(records):
        label = f"{output_path}.{collection}[{index}]"
        if not isinstance(record, dict):
            errors.append(f"{label}: expected an object")
            continue
        for field in required_fields:
            field_label = f"{label}.{field}"
            if field not in record:
                errors.append(f"{field_label}: missing required field")
                continue
            value = record[field]
            if not isinstance(value, str):
                errors.append(f"{field_label}: expected a string")
                continue
            allow_empty = (
                collection == "figures"
                and field == "path"
                and record.get("generation_method") == "imagegen"
            )
            if not value.strip() and not allow_empty:
                errors.append(f"{field_label}: must not be empty")
    return errors


def validate_workspace(workspace: Path, problem_id: str | None = None) -> list[str]:
    errors: list[str] = []
    try:
        problems = paper_problem_roots(workspace, problem_id)
    except ValueError as exc:
        return [str(exc)]
    for problem in problems:
        for template_name, output_path, collection in REGISTRIES:
            relative = (problem / output_path).relative_to(workspace.resolve()).as_posix()
            errors.extend(validate_registry(workspace, template_name, relative, collection))
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "workspace",
        nargs="?",
        default=os.environ.get("WORKSPACE"),
        help="Research workspace root; defaults to WORKSPACE when set.",
    )
    parser.add_argument("--problem-id", help="Limit checks to one problem; otherwise check all problem-local papers.")
    parser.add_argument("stage", nargs="?", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.workspace:
        parser.error("supply the workspace root or set WORKSPACE")
    workspace = Path(resolve_workspace(args.workspace) or args.workspace).expanduser().resolve()
    if not workspace.is_dir():
        parser.error(f"workspace is not a directory: {workspace}")
    errors = validate_workspace(workspace, args.problem_id)
    if errors:
        print("Registry validation failed:")
        for error in errors:
            print(f"- {error}")
        return 1
    print("Figure and evidence registry fields validated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
