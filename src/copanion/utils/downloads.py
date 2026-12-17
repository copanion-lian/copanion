"""Helpers for building WebUI download URLs."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from copanion.utils.config import get_settings


_INTERNAL_URL_RE = re.compile(
    r"^/{2,}(?=download\?path=)",
    re.IGNORECASE,
)
_MARKDOWN_INTERNAL_URL_RE = re.compile(
    r"(?P<prefix>\]\()/{2,}(?=download\?path=)",
    re.IGNORECASE,
)
_MARKDOWN_CODE_RE = re.compile(r"(```[\s\S]*?```|`[^`\n]*`)")


def normalize_internal_url(url: str) -> str:
    """Canonicalize one Copanion-owned route without altering external URLs."""
    return _INTERNAL_URL_RE.sub("/", url or "")


def normalize_internal_urls(text: str) -> str:
    """Canonicalize Copanion-owned targets in Markdown links and images."""
    parts = _MARKDOWN_CODE_RE.split(text or "")
    for index in range(0, len(parts), 2):
        parts[index] = _MARKDOWN_INTERNAL_URL_RE.sub(r"\g<prefix>/", parts[index])
    return "".join(parts)


def download_url_for_path(path: str | Path, *, inline: bool = False) -> str:
    """Return a `/download` URL for a local file path.

    Prefer a FILE_BASE_PATH-relative query value so links remain readable,
    avoid leaking host-specific absolute paths, and keep working under the
    same backend security root. Absolute paths are kept as a fallback for
    callers that genuinely point at another allowed root.
    """
    raw_path = Path(path).expanduser()

    if raw_path.is_absolute():
        try:
            resolved = raw_path.resolve()
        except Exception:
            resolved = raw_path

        query_path = str(resolved)
        try:
            base = Path(get_settings().file_base_path).expanduser().resolve()
            rel = resolved.relative_to(base)
            query_path = rel.as_posix()
        except Exception:
            pass
    else:
        query_path = raw_path.as_posix()

    url = "/download?path=" + quote(query_path, safe="/")
    if inline:
        url += "&inline=1"
    return url


def local_path_for_download_url(url: str) -> Path | None:
    """Resolve a `/download?path=...` URL back to a local file path.

    Returns ``None`` for non-download URLs, malformed URLs, or paths outside
    FILE_BASE_PATH. This mirrors the API route's path resolution without
    requiring the CLI to run an HTTP server.
    """
    try:
        parsed = urlparse(normalize_internal_url(url))
        if parsed.scheme or parsed.netloc or parsed.path != "/download":
            return None

        values = parse_qs(parsed.query).get("path")
        if not values or not values[0]:
            return None

        base = Path(get_settings().file_base_path).expanduser().resolve()
        path_obj = Path(values[0])
        if path_obj.is_absolute():
            file_path = path_obj.resolve()
        else:
            file_path = (base / path_obj).resolve()

        file_path.relative_to(base)
        return file_path
    except Exception:
        return None
