"""Small completion-audit helpers used before semantic judging.

These helpers are deliberately advisory. They do not decide task completion;
they surface compact evidence so the LLM judge can apply the user's request
without bloating the agent loop with file-inspection heuristics.
"""

from __future__ import annotations

import os
import re
from pathlib import Path


def task_mentions_explicit_deliverable(task: str) -> bool:
    """Return True when the user asks for a concrete saved/output artifact."""
    text = task or ""
    return bool(
        re.search(
            r"\b(deliver(?:able|ables)?|artifact|save|write|create|produce|"
            r"generate|output|include)\b.*\b(file|report|markdown|md|pdf|"
            r"csv|json|html|notebook|script|dockerfile|compose|readme|"
            r"post|table)\b",
            text,
            re.IGNORECASE | re.DOTALL,
        )
    )


def task_mentions_explicit_output_constraints(task: str) -> bool:
    """Return True for prompts with structural or wording constraints."""
    text = task or ""
    patterns = (
        r"\bconstraints?\b",
        r"\bmust\b",
        r"\bmust\s+not\b",
        r"\bdo\s+not\b",
        r"\bdon't\b",
        r"\bexactly\s+\d+\b",
        r"\bat\s+least\s+\d+\b",
        r"\bno\s+more\s+than\s+\d+\b",
        r"\bend\s+with\b",
        r"\bbegin\s+with\b",
    )
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def completion_artifact_quality_notes(
    *,
    task: str,
    response: str,
    workspace: str | os.PathLike[str] | None,
) -> str:
    """Return compact, generic artifact/constraint notes for the judge."""
    lines: list[str] = []
    workspace_path = Path(workspace) if workspace else None
    if workspace_path and workspace_path.is_dir():
        weak_files = _weak_deliverable_files(workspace_path)
        if weak_files:
            lines.append(
                "Potential weak deliverable file(s): " + "; ".join(weak_files[:6])
            )

    task_lower = (task or "").lower()
    if "end with" in task_lower:
        lines.append(
            "The task contains an explicit 'end with' constraint; verify "
            "the final response and any saved deliverable end with the "
            "requested section/content, with no trailing section after it."
        )
    if re.search(r"\bmust\s+not\b|\bdo\s+not\b|\bdon't\b", task_lower):
        lines.append(
            "The task contains explicit negative wording constraints; "
            "verify the final response and saved artifacts obey them."
        )

    if response and "end with" in task_lower:
        checklist_match = re.search(
            r"(?is)(^|\n)#{1,6}\s*checklist\b.*?(?=\n#{1,6}\s+|\Z)",
            response,
        )
        if checklist_match and checklist_match.end() < len(response.strip()):
            lines.append(
                "The final response appears to contain content after a "
                "Checklist section; inspect terminal placement."
            )
    return "\n".join(lines)


def _weak_deliverable_files(root: Path) -> list[str]:
    deliverables_dir = root / "deliverables"
    if not deliverables_dir.is_dir():
        return []

    weak: list[str] = []
    text_suffixes = {".md", ".txt", ".html", ".json", ".csv", ".tsv"}
    for path in sorted(deliverables_dir.rglob("*"))[:80]:
        if not path.is_file() or path.suffix.lower() not in text_suffixes:
            continue
        try:
            size = path.stat().st_size
            sample = path.read_text(encoding="utf-8", errors="replace")[:500]
        except OSError:
            continue
        placeholder = re.search(
            r"\b(generated in chat|see chat|placeholder|todo|tbd|"
            r"to be filled|not implemented)\b",
            sample,
            re.IGNORECASE,
        )
        if size < 200 or placeholder:
            rel = path.relative_to(root).as_posix()
            reason = "placeholder text" if placeholder else "very small"
            weak.append(f"{rel} ({size} bytes, {reason})")
    return weak
