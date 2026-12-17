"""Safety validation shared by generated progress widgets."""

from __future__ import annotations

import re
from typing import Any, Dict, Optional


_REMOTE_URL_RE = re.compile(r"https?://", re.IGNORECASE)
_INLINE_HANDLER_RE = re.compile(r"\son[a-z]+\s*=", re.IGNORECASE)
_MAX_GENERATED_FIELD_CHARS = 100_000


def validate_generated_widget_request(
    request: Dict[str, Any],
    *,
    callback_names: tuple[str, ...],
) -> Optional[str]:
    """Validate generated markup independently of its transport."""
    if request.get("render_mode", "generated") != "generated":
        return "render_mode must be 'generated'."
    html = str(request.get("html") or "")
    css = str(request.get("css") or "")
    javascript = str(request.get("js") or "")
    if not html.strip():
        return "html must not be empty."
    for field, value in (("html", html), ("css", css), ("js", javascript)):
        if len(value) > _MAX_GENERATED_FIELD_CHARS:
            return f"{field} exceeds the generated-widget size limit."
    if callback_names and not any(callback_name in javascript for callback_name in callback_names):
        return "js must call " + " or ".join(callback_names) + "."
    if re.search(r"<\s*(script|style)\b", html, re.IGNORECASE):
        return "Put generated CSS and JavaScript in the css and js fields, not in html."
    if _INLINE_HANDLER_RE.search(html):
        return "Inline HTML event handlers are not allowed; bind events in js."
    if any(_REMOTE_URL_RE.search(value) for value in (html, css, javascript)):
        return "Remote URLs are not supported in generated widgets."
    return None
