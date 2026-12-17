#!/usr/bin/env python3
"""Check registry fields and workspace-relative paths for the single active problem."""
from __future__ import annotations

import sys
from pathlib import Path

_COMMON = Path(__file__).resolve().parents[2] / "auto-research" / "scripts"
sys.path.insert(0, str(_COMMON))
from validation_common import hard_block, resolve_workspace
from m1_validation import validate_problem_index


def validate(root):
    # The framework supplies a stage name as argv[2], not a problem ID.
    root = Path(root).resolve()
    active, errors = validate_problem_index(root)
    return errors


def main():
    argument = sys.argv[1] if len(sys.argv) > 1 else ""
    workspace = resolve_workspace(argument)
    if not workspace and argument and (Path(argument) / "problems.json").is_file():
        workspace = argument
    if not workspace:
        return hard_block("readiness review workspace could not be resolved")
    errors = validate(workspace)
    if errors:
        print("readiness review validation FAILED:")
        for error in errors:
            print(f"- {error}")
        return 1
    print("readiness review validation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
