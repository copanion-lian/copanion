#!/usr/bin/env python3
"""Validate review registry fields and registered Markdown file existence."""
import argparse
import json
import os
import sys
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL_DIR.parent / "auto-research/scripts"))
from validation_common import paper_problem_roots, resolve_workspace
REGISTRY = 'paper/reviews/paper_review.json'


def validate_workspace(workspace: Path, problem_id: str | None = None) -> list[str]:
    workspace = workspace.resolve()
    try:
        problems = paper_problem_roots(workspace, problem_id)
    except ValueError as exc:
        return [str(exc)]
    return [f"{problem.relative_to(workspace)}: {issue}"
            for problem in problems for issue in validate_problem(workspace, problem)]


def validate_problem(workspace: Path, problem: Path) -> list[str]:
    errors = []
    try:
        template = json.loads((SKILL_DIR / 'templates/paper-review-registry.template.json').read_text())
        required = template['reviews'][0].keys()
        data = json.loads((problem / REGISTRY).read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError, KeyError, IndexError, TypeError) as exc:
        return [f'Cannot load registry or template: {exc}']
    if not isinstance(data, dict):
        return [f'{REGISTRY}: expected an object']
    if 'template' in data:
        errors.append('Remove the top-level template field')
    reviews = data.get('reviews')
    if not isinstance(reviews, list) or not reviews:
        return errors + ['reviews: expected a non-empty array']
    seen = set()
    workspace = workspace.resolve()
    for index, record in enumerate(reviews):
        label = f'reviews[{index}]'
        if not isinstance(record, dict):
            errors.append(f'{label}: expected an object')
            continue
        for field in required:
            if field not in record:
                errors.append(f'{label}.{field}: missing required field')
            elif not isinstance(record[field], str) or not record[field].strip():
                errors.append(f'{label}.{field}: expected a non-empty string')
        if record.get('status') not in ('active', 'closed'):
            errors.append(f'{label}.status: expected active or closed')
        review_id = record.get('review_id')
        if isinstance(review_id, str) and review_id.strip():
            if review_id in seen:
                errors.append(f'{label}.review_id: duplicate ID {review_id}')
            seen.add(review_id)
        value = record.get('review_path')
        if not isinstance(value, str) or not value.strip():
            continue
        path = Path(value)
        if path.is_absolute() or '<workspace>' in value or '..' in path.parts:
            errors.append(f'{label}.review_path: use a workspace-relative path without parent traversal')
            continue
        target = (workspace / path).resolve()
        if not target.is_relative_to((problem / 'paper/reviews/paper').resolve()) or path.suffix != '.md':
            errors.append(f"{label}.review_path: expected a .md file under the current problem's paper/reviews/paper/")
        elif not target.is_file():
            errors.append(f'{label}.review_path: report file does not exist: {value}')
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('workspace', nargs='?', default=os.environ.get('WORKSPACE'))
    parser.add_argument('--problem-id', help='Limit checks to one problem; otherwise check all problem-local papers.')
    parser.add_argument('stage', nargs='?', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.workspace:
        parser.error('supply the workspace root or set WORKSPACE')
    workspace = Path(resolve_workspace(args.workspace) or args.workspace).expanduser().resolve()
    if not workspace.is_dir():
        parser.error(f'workspace is not a directory: {workspace}')
    errors = validate_workspace(workspace, args.problem_id)
    if errors:
        print('Review registry validation failed:')
        for error in errors:
            print(f'- {error}')
        return 1
    print('Review registry fields and report-file existence validated.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
