#!/usr/bin/env python3
"""Run the registered completion validator for every planned research stage."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from validation_common import AUTO_RESEARCH_STAGES, hard_block, resolve_workspace


def planned_stages(workspace: Path) -> list[str]:
    path = workspace / "workflow_plan.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError("workflow_plan.json is missing") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("workflow_plan.json is unreadable or invalid JSON") from exc
    planned = data.get("planned_stages") if isinstance(data, dict) else None
    if not isinstance(planned, list) or not planned:
        raise ValueError("workflow_plan.json has no non-empty planned_stages list")
    if not all(isinstance(stage, str) for stage in planned):
        raise ValueError("workflow_plan.json planned_stages must contain only strings")
    unknown = [stage for stage in planned if stage not in AUTO_RESEARCH_STAGES]
    if unknown:
        raise ValueError("workflow_plan.json contains unknown stage(s): " + ", ".join(unknown))
    if len(set(planned)) != len(planned):
        raise ValueError("workflow_plan.json contains duplicate stages")
    return planned


def registered_validator(stage: str) -> tuple[Path | None, str | None]:
    skill_root = Path(__file__).resolve().parents[2]
    skill_dir = skill_root / stage
    skill_file = skill_dir / "SKILL.md"
    try:
        lines = skill_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None, f"{stage}: SKILL.md is missing or unreadable"
    if not lines or lines[0].strip() != "---":
        return None, f"{stage}: SKILL.md has no YAML frontmatter"

    on_complete: str | None = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        key, separator, value = line.partition(":")
        if separator and key.strip() == "on_complete":
            on_complete = value.split("#", 1)[0].strip().strip("'\"")
            break
    if not on_complete:
        return None, None

    validator = skill_dir / "scripts" / on_complete
    if not validator.is_file():
        return None, f"{stage}: registered validator is missing: scripts/{on_complete}"
    return validator, None


def validate_stage(workspace: Path, stage: str) -> list[str]:
    validator, issue = registered_validator(stage)
    if issue:
        return [issue]
    if validator is None:
        return []
    env = os.environ.copy()
    env["_COPANION_VALIDATOR_WORKSPACE"] = str(workspace)
    result = subprocess.run(
        [sys.executable, str(validator), str(workspace)],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )
    if result.returncode == 0:
        return []
    detail = (result.stderr or result.stdout).strip()
    return [f"{stage}: child validator failed: {detail or 'no diagnostic output'}"]


def main() -> int:
    argument = sys.argv[1] if len(sys.argv) > 1 else ""
    workspace_arg = resolve_workspace(argument)
    if not workspace_arg:
        return hard_block("unable to resolve the active research workspace")
    workspace = Path(workspace_arg).expanduser().resolve()
    try:
        stages = planned_stages(workspace)
    except ValueError as exc:
        return hard_block(str(exc))
    errors = [
        error
        for stage in stages
        for error in validate_stage(workspace, stage)
    ]
    if errors:
        for error in errors:
            print("HARD BLOCK: " + error)
        return 1
    print("PASS: all planned stage completion validators passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
