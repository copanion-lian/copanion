#!/usr/bin/env python3
"""Validate the required output of Research LaTeX Export."""

from __future__ import annotations

import sys
import argparse
import os
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_AUTO_RESEARCH = (_SCRIPT_DIR / ".." / ".." / "auto-research" / "scripts").resolve()
if str(_AUTO_RESEARCH) not in sys.path:
    sys.path.insert(0, str(_AUTO_RESEARCH))

from validation_common import hard_block, resolve_workspace, paper_problem_roots


REQUIRED_FILE = Path("deliverables/paper.pdf")


def validate_workspace(workspace: Path, problem_id: str | None = None) -> list[str]:
    workspace = workspace.resolve()
    try:
        problems = paper_problem_roots(workspace, problem_id)
    except ValueError as exc:
        return [str(exc)]
    return [f"missing required file: {(problem / REQUIRED_FILE).relative_to(workspace)}"
            for problem in problems if not (problem / REQUIRED_FILE).is_file()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workspace", nargs="?", default=os.environ.get("WORKSPACE", ""))
    parser.add_argument("stage", nargs="?", help=argparse.SUPPRESS)
    # The executor also supplies visited-stage metadata to completion hooks.
    parser.add_argument("visited_stages", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("--problem-id", help="Limit checks to one problem; otherwise check all problem-local papers.")
    args = parser.parse_args()
    workspace_arg = resolve_workspace(args.workspace)
    if not workspace_arg:
        return hard_block("LaTeX export workspace could not be resolved")

    workspace = Path(workspace_arg).expanduser().resolve()

    errors = validate_workspace(workspace, args.problem_id)
    if errors:
        print("LaTeX export validation FAILED:")
        for error in errors:
            print(f"- {error}")
        return 1

    print("LaTeX export validation passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
