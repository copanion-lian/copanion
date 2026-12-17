"""Channel-neutral helpers for final-response deliverables."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from copanion.utils.config import get_settings
from copanion.utils.downloads import local_path_for_download_url

_MARKDOWN_LINK_RE = re.compile(r"(!?)\[([^\]]*)\]\(([^)\s]+)\)")
_ABS_PATH_RE = re.compile(r"(?<![\w./-])(/[^\s`<>()]+)")


@dataclass(frozen=True)
class DeliverableRef:
    """A file deliverable referenced in user-facing text."""

    label: str
    path: Path
    source: str


def extract_deliverables_from_text(text: str) -> list[DeliverableRef]:
    """Extract local deliverable file refs from markdown/download/path text.

    The primitive is deliberately channel-neutral. Channels can decide whether
    to render these refs as browser links, local terminal paths, or uploaded
    attachments.
    """
    refs: list[DeliverableRef] = []
    seen: set[Path] = set()

    def add(label: str, path: Path, source: str) -> None:
        resolved = _safe_existing_path(path)
        if resolved is None or resolved in seen:
            return
        seen.add(resolved)
        refs.append(
            DeliverableRef(
                label=(label or resolved.name).strip() or resolved.name,
                path=resolved,
                source=source,
            )
        )

    for match in _MARKDOWN_LINK_RE.finditer(text or ""):
        is_image, label, url = match.groups()
        if is_image:
            continue
        path = local_path_for_download_url(url)
        if path is not None:
            add(label, path, url)

    for candidate in _candidate_absolute_paths(text or ""):
        add(Path(candidate).name, Path(candidate), candidate)

    return refs


def rewrite_download_links_to_local_paths(text: str) -> str:
    """Replace WebUI `/download` markdown links with local paths."""
    content = text or ""
    visible_paths = {
        Path(match).expanduser()
        for match in re.findall(r"`([^`]+)`", content)
        if match.startswith("/")
    }

    def replace(match: re.Match[str]) -> str:
        is_image, label, url = match.groups()
        if is_image:
            return match.group(0)
        path = local_path_for_download_url(url)
        if path is None:
            return match.group(0)
        label_text = (label or path.name).strip() or path.name
        if path in visible_paths or str(path) in content:
            return label_text
        return f"{label_text}: `{path}`"

    return _MARKDOWN_LINK_RE.sub(replace, content)


def rewrite_download_links_for_attachments(text: str) -> str:
    """Remove browser-only `/download` URLs from attachment-capable channels."""

    def replace(match: re.Match[str]) -> str:
        is_image, label, url = match.groups()
        if is_image:
            return match.group(0)
        path = local_path_for_download_url(url)
        if path is None:
            return match.group(0)
        return (label or path.name).strip() or path.name

    cleaned = _MARKDOWN_LINK_RE.sub(replace, text or "")
    cleaned = re.sub(
        r"(?im)^(\s*)Download link:\s*(\S.*)$",
        r"\1Attached: \2",
        cleaned,
    )
    return cleaned.strip()


def _candidate_absolute_paths(text: str) -> Iterable[str]:
    for match in _ABS_PATH_RE.finditer(text):
        yield match.group(1).rstrip(".,;:]}")


def _safe_existing_path(path: Path) -> Path | None:
    try:
        resolved = path.expanduser().resolve()
        if not resolved.is_file():
            return None
        base = Path(get_settings().file_base_path).expanduser().resolve()
        resolved.relative_to(base)
        return resolved
    except Exception:
        return None
