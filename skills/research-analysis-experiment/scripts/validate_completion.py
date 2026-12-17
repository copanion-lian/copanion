#!/usr/bin/env python3
"""Validate supporting-study registrations; review judges evidence sufficiency."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_SKILL.parent / "auto-research" / "scripts"))
from validation_common import hard_block, resolve_workspace
from lifecycle_validation import active_experiments


def load_validator(directory):
    file = _SKILL.parent / directory / "scripts/validate_completion.py"
    spec = importlib.util.spec_from_file_location(directory.replace("-", "_"), file)
    module = importlib.util.module_from_spec(spec)
    # File-based loading does not expose the loaded script's sibling imports.
    previous_path = sys.path[:]
    sys.path.insert(0, str(file.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = previous_path
    return module


def validate_workspace(workspace):
    root = Path(workspace).resolve()
    errors = []
    studies = []

    setup = load_validator("research-evaluation-setup")
    active, issues = active_experiments(root, experiment_types={"ablation", "analysis"})
    errors.extend(issues)
    for index in sorted({index for index, _ in active}):
        for source, entry in active:
            if source != index:
                continue
            if entry.get("experiment_type") not in {"ablation", "analysis"}:
                continue
            eid = entry.get("experiment_id")
            if not isinstance(eid, str) or not eid.strip() or Path(eid).name != eid or eid in {".", ".."}:
                errors.append(f"{index}: invalid supporting experiment_id")
                continue
            directory = index.parent / eid
            if not directory.resolve().is_relative_to(index.parent.resolve()):
                errors.append(f"{directory}: experiment must remain inside its problem")
                continue
            errors.extend(setup.validate_workspace(root, index.parents[1].name, eid,
                contract_template=_SKILL / "templates/experiment_contract.json"))
            studies.append(directory)
    if not studies:
        errors.append("No active supporting experiment artifacts found")

    return list(dict.fromkeys(errors))


def main():
    # Trailing arguments are framework metadata, not experiment IDs.
    argument = sys.argv[1] if len(sys.argv) > 1 else ""
    workspace = resolve_workspace(argument)
    if not workspace and argument and (Path(argument) / "problems").is_dir():
        workspace = argument
    if not workspace:
        return hard_block("Analysis Experiments workspace could not be resolved")
    errors = validate_workspace(workspace)
    if errors:
        return hard_block("Analysis Experiments registration validation FAILED:\n" +
                          "\n".join(f"- {error}" for error in errors))
    print("Analysis Experiments registration validation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
