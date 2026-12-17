"""CLI helpers for making WebUI download links usable in terminals."""

from __future__ import annotations

from copanion.utils.deliverables import rewrite_download_links_to_local_paths


def append_local_download_paths(content: str) -> str:
    """Replace `/download` markdown links with local paths in CLI output.

    The WebUI owns the HTTP ``/download`` route. Interactive CLI output is a
    terminal transcript, not a browser, so rendering the same markdown link can
    produce a clickable-looking target that cannot download anything. Convert
    those links to visible filesystem paths for CLI users. JSON/event streams
    skip this helper and keep the raw payload for API consumers.
    """
    return rewrite_download_links_to_local_paths(content)
