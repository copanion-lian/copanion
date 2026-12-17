#!/usr/bin/env python3
"""Reuse contract-only field/path validation; scientific review is separate."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SKILL = Path(__file__).resolve().parents[1]
_SETUP = _SKILL.parent / "research-evaluation-setup/scripts/validate_completion.py"
_spec = importlib.util.spec_from_file_location("optimization_contract_check", _SETUP)
_setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_setup)


def validate_workspace(workspace, experiment_paths=None):
    """Keep the existing caller interface, but inspect only selected contracts."""
    root = Path(workspace).resolve()
    if experiment_paths is None:
        return _setup.validate_workspace(root)
    errors = []
    if not experiment_paths:
        return ["No experiment contract selected for validation"]
    for directory in sorted({Path(p).resolve() for p in experiment_paths}):
        try:
            parts = directory.relative_to(root).parts
        except ValueError:
            errors.append(f"{directory}: experiment path is outside workspace")
            continue
        if len(parts) != 4 or parts[0] != "problems" or parts[2] != "experiments":
            errors.append(f"{directory}: expected problems/<pid>/experiments/<eid>")
            continue
        errors.extend(_setup.validate_workspace(root, parts[1], parts[3]))
    return errors


def main():
    # Trailing arguments are framework metadata, not experiment IDs.
    argument = sys.argv[1] if len(sys.argv) > 1 else ""
    workspace = _setup.resolve_workspace(argument)
    if not workspace and argument and (Path(argument) / "problems").is_dir():
        workspace = argument
    if not workspace:
        return _setup.hard_block("Method Optimization workspace could not be resolved")
    errors = validate_workspace(workspace)
    if errors:
        return _setup.hard_block("Method Optimization contract field/path validation FAILED:\n" +
                                "\n".join(f"- {e}" for e in errors))
    print("Method Optimization contract field/path validation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
