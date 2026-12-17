#!/usr/bin/env python3
"""Validate the required outputs of Research Topic Initialization."""

from __future__ import annotations

import json
import sys
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_AUTO_RESEARCH = Path(__file__).resolve().parents[2] / "auto-research" / "scripts"
if str(_AUTO_RESEARCH) not in sys.path:
    sys.path.insert(0, str(_AUTO_RESEARCH))

from validation_common import (  # noqa: E402
    AUTO_RESEARCH_STAGES,
    hard_block,
    resolve_workspace,
)

REQUIRED_FILES = (
    Path("user/initial_instruction.md"),
    Path("env/hardware.md"),
    Path("workflow_plan.json"),
)
PLAN_FIELDS = {"planned_stages", "rationale"}


def validate_workspace(workspace: Path) -> list[str]:
    errors = [
        f"missing required file: {relative_path}"
        for relative_path in REQUIRED_FILES
        if not (workspace / relative_path).is_file()
    ]
    plan_path = workspace / "workflow_plan.json"
    if not plan_path.is_file():
        return errors
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return errors + ["workflow_plan.json is unreadable or invalid JSON"]

    if not isinstance(plan, dict):
        return errors + ["workflow_plan.json must contain a JSON object"]
    unexpected = sorted(set(plan) - PLAN_FIELDS)
    missing = sorted(PLAN_FIELDS - set(plan))
    if missing:
        errors.append("workflow_plan.json missing field(s): " + ", ".join(missing))
    if unexpected:
        errors.append("workflow_plan.json unexpected field(s): " + ", ".join(unexpected))
    if missing:
        return errors

    rationale = plan.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        errors.append("workflow_plan.json rationale must be a non-empty string")

    planned = plan.get("planned_stages")
    if not isinstance(planned, list) or not planned:
        errors.append("workflow_plan.json planned_stages must be a non-empty list")
        return errors
    if not all(isinstance(stage, str) and stage.strip() for stage in planned):
        errors.append("workflow_plan.json planned_stages must contain only stage names")
        return errors
    if len(planned) != len(set(planned)):
        errors.append("workflow_plan.json planned_stages must not contain duplicates")

    allowed = set(AUTO_RESEARCH_STAGES)
    unknown = [stage for stage in planned if stage not in allowed]
    if unknown:
        errors.append(
            "workflow_plan.json contains unknown stage(s): " + ", ".join(unknown)
        )
        return errors
    if planned[0] != "research-topic-init":
        errors.append("workflow_plan.json must start with research-topic-init")
    order = [AUTO_RESEARCH_STAGES.index(stage) for stage in planned]
    if order != sorted(order):
        errors.append("workflow_plan.json planned_stages must preserve canonical order")
    return errors


def main() -> int:
    workspace_arg = resolve_workspace(sys.argv[1] if len(sys.argv) > 1 else "")
    if not workspace_arg:
        return hard_block("topic initialization workspace could not be resolved")
    workspace = Path(workspace_arg).expanduser().resolve()

    errors = validate_workspace(workspace)
    if errors:
        print("topic initialization validation FAILED:")
        for error in errors:
            print(f"- {error}")
        return 1

    print("topic initialization validation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
