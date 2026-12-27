"""Helpers behind the WebUI file preview panel.

Three concerns live here, all free of FastAPI app state so they can be unit
tested on their own:

* serving one workspace file *inline* with a media type the browser can
  render (``/workspace/raw/...``), without letting agent-written pages act
  as the application's origin;
* working out which workspace files an agent tool call changed, so the
  panel can refresh a file that is open while the agent rewrites it;
* keeping previewed pages away from the API;
* listing a workspace folder.
"""

from __future__ import annotations

import mimetypes
import os
import re
import stat as stat_module
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePath
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote

from fastapi.responses import FileResponse, PlainTextResponse, Response

from copanion.tools.file.tools import resolve_mutation_path

RAW_ROUTE = "/workspace/raw"

# Applied to every document type that can run script. Without
# ``allow-same-origin`` the page gets an opaque origin, so it cannot read the
# app's storage, even when it is opened in a tab of its own rather than inside
# the panel's iframe. RefuseSandboxedPages keeps it from calling the API.
# ``connect-src`` keeps its scripts from sending what they read to other sites;
# a page can still fetch a data file that lies beside it.
PREVIEW_SANDBOX_CSP = (
    "sandbox allow-scripts allow-popups allow-forms allow-modals allow-downloads; "
    "connect-src 'self' data: blob:"
)

# Added to an HTML page shown in the panel. A frame's events stay inside it, so
# without this a pinch over the page would zoom the whole app; the panel zooms
# the page instead (frontend/zoom.js). A page that handles the pinch itself, a
# map for one, keeps it. The lines only send out numbers, key names
# and whether the pointer is in the page.
PREVIEW_ZOOM_SCRIPT = b"""
<script>(function () {
    var send = function (data) { data.type = "copanion-preview-zoom"; parent.postMessage(data, "*"); };
    window.addEventListener("wheel", function (event) {
        if (!event.ctrlKey || event.defaultPrevented) return;
        event.preventDefault();
        send({deltaY: event.deltaY, deltaMode: event.deltaMode});
    }, {passive: false});
    window.addEventListener("keydown", function (event) {
        if (!(event.ctrlKey || event.metaKey) || event.altKey || event.defaultPrevented) return;
        var key = {"+": "+", "=": "+", "-": "-", "_": "-", "0": "0"}[event.key];
        if (!key) return;
        event.preventDefault();
        send({key: key});
    });
    document.addEventListener("mouseenter", function () { send({over: true}); });
    document.addEventListener("mouseleave", function () { send({over: false}); });
})();</script>
"""

_PLAIN_TEXT = "text/plain; charset=utf-8"
_BINARY = "application/octet-stream"

# Documents the browser executes. Always served with PREVIEW_SANDBOX_CSP.
_ACTIVE_DOCUMENT_TYPES = {
    ".html": "text/html",
    ".htm": "text/html",
    ".xhtml": "application/xhtml+xml",
    ".xht": "application/xhtml+xml",
    ".svg": "image/svg+xml",
}

# Text files a previewed page may pull in as sub-resources. ``nosniff`` makes
# browsers refuse a stylesheet or script that is not labelled as one, so these
# two keep their real type; navigating to them directly only shows the source.
_SUBRESOURCE_TEXT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
}

# Explicit table for the common cases so the result does not depend on the
# host's mime.types database; ``mimetypes`` is only the fallback.
_MEDIA_TYPES = {
    ".png": "image/png",
    ".apng": "image/apng",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".ogv": "video/ogg",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
}

_HTML_CHARSET_RE = re.compile(rb"<meta[^>]{0,512}charset\s*=", re.IGNORECASE)
_BOMS = (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")


@dataclass(frozen=True)
class RawFileKind:
    """How one workspace file is presented by the raw endpoint."""

    content_type: str
    disposition: str = "inline"  # "inline" | "attachment"
    sandbox: bool = False


def workspace_raw_url(relative_path: "str | os.PathLike[str]") -> str:
    """Return the inline-view URL for a FILE_BASE_PATH-relative path.

    Path-style (not ``?path=``) so that relative links inside a previewed
    HTML file resolve to its sibling files.
    """
    return RAW_ROUTE + "/" + quote(PurePath(relative_path).as_posix(), safe="/")


def _html_content_type(file_path: Path) -> str:
    """``text/html``, with ``charset=utf-8`` unless the page names its own.

    A charset in the header overrides the document's ``<meta charset>``, so
    it is only added for pages that do not declare one (where browsers would
    otherwise fall back to a legacy encoding and garble UTF-8 text).
    """
    try:
        with open(file_path, "rb") as handle:
            head = handle.read(4096)
    except OSError:
        head = b""
    if head.startswith(_BOMS) or _HTML_CHARSET_RE.search(head):
        return "text/html"
    return "text/html; charset=utf-8"


def classify_raw_file(
    file_path: Path,
    is_text: Callable[..., bool],
) -> RawFileKind:
    """Decide the media type, disposition and sandboxing for ``file_path``.

    ``is_text`` is the server's text-file check (``is_text_file``); it is
    called with ``probe=False`` for the name-only test and without it for the
    content probe.
    """
    ext = file_path.suffix.lower()

    active_type = _ACTIVE_DOCUMENT_TYPES.get(ext)
    if active_type is not None:
        if active_type == "text/html":
            active_type = _html_content_type(file_path)
        return RawFileKind(active_type, sandbox=True)

    if ext == ".pdf":
        # No sandbox: Chrome does not render PDFs in sandboxed documents.
        return RawFileKind("application/pdf")

    subresource_type = _SUBRESOURCE_TEXT_TYPES.get(ext)
    if subresource_type is not None:
        return RawFileKind(subresource_type)

    # Known text names win over the media tables (``.ts`` is TypeScript here,
    # not an MPEG transport stream).
    if is_text(file_path, probe=False):
        return RawFileKind(_PLAIN_TEXT)

    media_type = _MEDIA_TYPES.get(ext)
    if media_type is None:
        guessed, encoding = mimetypes.guess_type(file_path.name)
        if (
            guessed
            and encoding is None
            and guessed.split("/", 1)[0] in ("image", "audio", "video")
            and guessed != "image/svg+xml"
        ):
            media_type = guessed
    if media_type is not None:
        return RawFileKind(media_type)

    if is_text(file_path):
        return RawFileKind(_PLAIN_TEXT)

    return RawFileKind(_BINARY, disposition="attachment")


def _strip_weak(tag: str) -> str:
    tag = tag.strip()
    return tag[2:] if tag.startswith("W/") else tag


def is_not_modified(
    request_headers: Mapping[str, str],
    response_headers: Mapping[str, str],
) -> bool:
    """Evaluate ``If-None-Match`` / ``If-Modified-Since`` (RFC 9110 §13.1)."""
    if_none_match = request_headers.get("if-none-match")
    if if_none_match is not None:
        etag = response_headers.get("etag")
        if not etag:
            return False
        candidates = [_strip_weak(tag) for tag in if_none_match.split(",")]
        return "*" in candidates or _strip_weak(etag) in candidates

    if_modified_since = request_headers.get("if-modified-since")
    last_modified = response_headers.get("last-modified")
    if if_modified_since and last_modified:
        try:
            return parsedate_to_datetime(last_modified) <= parsedate_to_datetime(
                if_modified_since
            )
        except (TypeError, ValueError):
            return False
    return False


def build_raw_file_response(
    file_path: Path,
    stat_result: os.stat_result,
    kind: RawFileKind,
    request_headers: Mapping[str, str],
) -> Response:
    """Build the inline response for one workspace file.

    Range requests are left to ``FileResponse``; conditional requests are
    answered here so an open preview can be revalidated cheaply.
    """
    headers = {
        # Passed explicitly so Starlette does not append a charset to
        # text/html pages that declare their own.
        "content-type": kind.content_type,
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-cache",
    }
    if kind.sandbox:
        headers["Content-Security-Policy"] = PREVIEW_SANDBOX_CSP

    response = FileResponse(
        str(file_path),
        headers=headers,
        filename=file_path.name,
        stat_result=stat_result,
        content_disposition_type=kind.disposition,
    )
    if is_not_modified(request_headers, response.headers):
        kept = ("etag", "last-modified", "cache-control", "x-content-type-options")
        return Response(
            status_code=304,
            headers={
                name: response.headers[name]
                for name in kept
                if name in response.headers
            },
        )
    return response


def shown_in_panel(query: Mapping[str, str], request_headers: Mapping[str, str]) -> bool:
    """Whether an HTML page is being loaded into the panel's frame.

    The panel says so in the address. A link followed inside the page does
    not, but there the browser names the frame (on localhost and over HTTPS).
    """
    return query.get("panel") == "1" or request_headers.get("sec-fetch-dest") == "iframe"


def build_panel_page_response(file_path: Path, kind: RawFileKind) -> Optional[Response]:
    """An HTML page with the lines that pass zooming on to the panel.

    None for what cannot take them: XHTML, whose parser would reject anything
    after the root element, and UTF-16 text.
    """
    if not kind.content_type.startswith("text/html"):
        return None
    content = file_path.read_bytes()
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return None
    return Response(
        content + PREVIEW_ZOOM_SCRIPT,
        headers={
            "content-type": kind.content_type,
            "X-Content-Type-Options": "nosniff",
            # Not the file itself, so never to be reused for it.
            "Cache-Control": "no-store",
            "Content-Security-Policy": PREVIEW_SANDBOX_CSP,
        },
    )


# ── Keeping previewed pages away from the API ───────────────────────────

# What a sandboxed page may still read: the files of a task's workspace and the
# app's static files. The rest of FILE_BASE_PATH is private to the app: a
# session's folder holds the conversation itself (context.json), beside the
# folder of its workspaces.
_SANDBOX_READABLE = re.compile(
    r"/chat-static/|/workspace/raw/(?:sessions/[^/]+/)?workspaces/[^/]+/"
)


def _sandbox_may_read(path: str) -> bool:
    # A browser has resolved ``..`` already, unless it was sent encoded.
    if ".." in path.replace("\\", "/").split("/"):
        return False
    return _SANDBOX_READABLE.match(path) is not None


class RefuseSandboxedPages:
    """ASGI middleware: a previewed page cannot use this server's API.

    PREVIEW_SANDBOX_CSP gives a previewed HTML file an origin of its own, so
    the browser sends ``Origin: null`` with what its scripts request. Without
    this check the open CORS policy would let such a page, which the agent may
    have copied from the web, read conversations and start tasks.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket") and self._refused(scope):
            if scope["type"] == "websocket":
                await receive()  # the connect message, before it can be closed
                await send({"type": "websocket.close", "code": 1008})
            else:
                await PlainTextResponse(
                    "Not available to previewed pages", status_code=403
                )(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _refused(scope: Any) -> bool:
        if (b"origin", b"null") not in [(k.lower(), v.strip()) for k, v in scope["headers"]]:
            return False
        return not (
            scope["type"] == "http"
            and scope["method"] in ("GET", "HEAD")
            and _sandbox_may_read(scope["path"])
        )


# ── Listing a workspace folder ──────────────────────────────────────────

# A listing goes this many levels below the folder asked for. Below that a
# folder is listed only when it is all its parent holds: a chain of single
# folders is followed down to LISTING_CHAIN_DEPTH. Any other folder comes
# without its children, marked ``truncated``.
LISTING_DEPTH = 4
LISTING_CHAIN_DEPTH = 32


def list_workspace_folder(base: Path, target: Path) -> List[Dict[str, Any]]:
    """The tree under ``target``, for the page's lists of files.

    Every entry has its ``name``, its ``path`` relative to ``base`` and its
    ``type``; a folder also ``children``, a file ``size`` and when it last
    changed: ``modified`` in this machine's local time, as the page shows
    it, and ``mtime`` in seconds since the epoch, which the page sets against
    the time a task began to tell the files the task may have made.

    The whole tree of a big workspace would be slow to read and to draw, so
    folders are listed ``LISTING_DEPTH`` levels down. A folder that is not
    listed says so with ``truncated``.
    """
    def scan(folder: Path, relative: str, depth: int) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        try:
            # scandir knows what kind each entry is without asking again:
            # one stat per file, none per folder.
            with os.scandir(folder) as found:
                entries = sorted(found, key=lambda entry: os.path.normcase(entry.name))
        except OSError:
            # No permission, or gone since its parent was read.
            return items
        # Nothing is gained by stopping at a folder that only leads to one
        # more folder.
        alone = len(entries) == 1 and depth < LISTING_CHAIN_DEPTH
        for entry in entries:
            try:
                is_dir = entry.is_dir()
                is_file = not is_dir and entry.is_file()
            except OSError:
                is_dir = is_file = False
            info: Dict[str, Any] = {
                "name": entry.name,
                "path": os.path.join(relative, entry.name),
                "type": "dir" if is_dir else "file",
            }
            if is_file:
                try:
                    stat = entry.stat()
                    info["size"] = stat.st_size
                    info["modified"] = datetime.fromtimestamp(stat.st_mtime).isoformat()
                    info["mtime"] = stat.st_mtime
                except OSError:
                    info["size"] = 0
                    info["modified"] = ""
                    info["mtime"] = 0.0
            elif is_dir:
                if depth < LISTING_DEPTH or alone:
                    info["children"] = scan(Path(entry.path), info["path"], depth + 1)
                else:
                    info["children"] = []
                    info["truncated"] = True
            items.append(info)
        return items

    relative = str(target.relative_to(base))
    return scan(target, "" if relative == "." else relative, 0)


# ── Agent file-change tracking ──────────────────────────────────────────

# Tools whose input names the workspace file they change: tool name ->
# (input keys holding a path, whether success means the file is gone).
AGENT_FILE_TOOLS: Dict[str, Tuple[Tuple[str, ...], bool]] = {
    "write_file": (("path",), False),
    "delete_file": (("path",), True),
}


@dataclass
class _PendingCall:
    tool_name: str
    paths: Tuple[str, ...]


class AgentFileChangeTracker:
    """Pair ``tool_start`` inputs with their results to find changed files.

    ``tool_result`` events do not repeat the tool input, so the input is
    remembered when the call starts and looked up again when it finishes:
    by ``tool_call_id`` when the model supplied one, otherwise by the oldest
    unmatched start with the same tool name (the runner emits results in
    call order). One tracker serves one run; the backlog is bounded.
    """

    def __init__(self, *, max_pending: int = 256) -> None:
        self._max_pending = max(1, int(max_pending))
        self._pending: "OrderedDict[Any, _PendingCall]" = OrderedDict()
        self._anonymous_seq = 0

    def __len__(self) -> int:
        return len(self._pending)

    def note_start(self, event: Mapping[str, Any]) -> None:
        """Remember the path arguments of a tracked ``tool_start`` event."""
        if event.get("type") != "tool_start":
            return
        tool_name = event.get("tool_name")
        spec = AGENT_FILE_TOOLS.get(tool_name) if isinstance(tool_name, str) else None
        if spec is None:
            return
        tool_input = event.get("tool_input")
        if not isinstance(tool_input, Mapping):
            return
        # Only the path strings are kept (verbatim, as the tool receives
        # them); file contents never are.
        paths = tuple(
            value
            for value in (tool_input.get(key) for key in spec[0])
            if isinstance(value, str) and value
        )
        if not paths:
            return

        call_id = event.get("tool_call_id")
        if call_id:
            key: Any = ("id", str(call_id))
        else:
            self._anonymous_seq += 1
            key = ("anonymous", self._anonymous_seq)
        self._pending.pop(key, None)
        self._pending[key] = _PendingCall(tool_name=tool_name, paths=paths)
        while len(self._pending) > self._max_pending:
            self._pending.popitem(last=False)

    def _take(self, event: Mapping[str, Any]) -> Optional[_PendingCall]:
        call_id = event.get("tool_call_id")
        if call_id:
            return self._pending.pop(("id", str(call_id)), None)
        tool_name = event.get("tool_name")
        for key, pending in self._pending.items():
            if key[0] == "anonymous" and pending.tool_name == tool_name:
                return self._pending.pop(key)
        return None

    def changes_for_result(
        self,
        event: Mapping[str, Any],
        *,
        base_path: "str | os.PathLike[str] | None",
        active_workspace: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return ``file_changed`` messages for a finished tool call.

        Touches the filesystem (stat), so call it off the event loop. Paths
        are resolved exactly as the file tools resolve them and reported
        relative to ``base_path``; anything outside it is ignored.
        """
        if event.get("type") not in ("tool_result", "tool_error"):
            return []
        pending = self._take(event)
        if pending is None or event.get("type") != "tool_result":
            return []
        if not event.get("success") or not base_path:
            return []

        base = Path(base_path).resolve()
        removes = AGENT_FILE_TOOLS[pending.tool_name][1]
        changes: List[Dict[str, Any]] = []
        seen: set = set()
        for raw_path in pending.paths:
            try:
                target = Path(
                    resolve_mutation_path(raw_path, str(base_path), active_workspace)
                ).resolve()
                relative = str(target.relative_to(base))
            except (ValueError, OSError):
                continue
            if relative in seen:
                continue
            seen.add(relative)
            try:
                file_stat = target.stat()
            except FileNotFoundError:
                if removes:
                    changes.append({
                        "type": "file_changed",
                        "path": relative,
                        "mtime": 0,
                        "size": 0,
                        "by": "agent",
                        "deleted": True,
                    })
                continue
            except OSError:
                continue
            if removes or not stat_module.S_ISREG(file_stat.st_mode):
                continue
            changes.append({
                "type": "file_changed",
                "path": relative,
                "mtime": file_stat.st_mtime,
                "size": file_stat.st_size,
                "by": "agent",
            })
        return changes
