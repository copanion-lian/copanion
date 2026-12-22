"""File operation tools."""

import asyncio
import os
import re
from typing import Any, Callable, Dict, Optional
import base64

from loguru import logger

from copanion.tools.base import (
    BaseTool,
    create_integer_property,
    create_json_schema,
    create_string_property,
)
from copanion.core.exceptions import FileOperationError

# Manuscript working files, which need truncation and duplication guards
# regardless of which document they belong to.
DRAFT_BASENAMES = frozenset({"main.tex", "report.md"})


def _safe_active_workspace(get_active_workspace: Optional[Callable[[], Optional[str]]]) -> Optional[str]:
    """Resolve the live active workspace (if any), tolerating callable failures.

    Tools are constructed before the agent exists, so the caller passes a lazy
    thunk. We treat any exception or non-existent path as "no workspace bound",
    which makes the file tools fall back to the configured ``base_path``.
    """
    if get_active_workspace is None:
        return None
    try:
        ws = get_active_workspace()
    except Exception:
        return None
    if not ws or not isinstance(ws, str):
        return None
    try:
        if not os.path.isdir(ws):
            return None
    except Exception:
        return None
    return os.path.normpath(ws)


def _resolve_relative_path(path: str, base_path: str, active_workspace: Optional[str]) -> str:
    """Resolve a relative ``path`` against the most specific known root.

    Resolution order:
      1. If an active workspace is bound, use it as the base — this matches
         the agent's mental model (it is "inside" a workspace when a stage
         is active) and avoids stranding files at the project-root level.
      2. Otherwise fall back to the tool's configured ``base_path``.

    Also collapses one common form of duplicated path that surfaces when
    the agent passes a leading segment equal to the workspace's tail
    (e.g. workspace ends in ``/workspace`` and the agent passes
    ``workspace/foo.md``). We do not hard-code the literal segment name —
    the comparison is data-driven from ``os.path.basename`` of the live
    workspace root, so any workspace naming convention works.
    """
    target_root = active_workspace or base_path
    cleaned = path
    if active_workspace:
        first_seg = cleaned.split(os.sep, 1)[0]
        ws_tail = os.path.basename(active_workspace.rstrip(os.sep))
        if ws_tail and first_seg == ws_tail:
            remainder = cleaned[len(first_seg):].lstrip(os.sep)
            cleaned = remainder or "."
    return os.path.normpath(os.path.join(target_root, cleaned))


def _collapse_nested_workspace(abs_path: str, active_workspace: Optional[str]) -> str:
    """Collapse ``<active_ws>/<ws_tail>/...`` to ``<active_ws>/...``.

    When an agent (or a tool building paths on its behalf) accidentally
    nests the workspace inside itself — e.g. by joining the workspace
    path with another path that already contained the workspace's tail
    segment — this function rewrites the redundant prefix away. It is
    safe and idempotent for non-nested paths.
    """
    if not active_workspace:
        return abs_path
    try:
        ws = os.path.realpath(active_workspace).rstrip(os.sep)
        real = os.path.realpath(abs_path)
    except Exception:
        return abs_path
    ws_tail = os.path.basename(ws)
    if not ws_tail:
        return abs_path
    nested_prefix = ws + os.sep + ws_tail + os.sep
    if real == ws + os.sep + ws_tail:
        return ws
    if real.startswith(nested_prefix):
        return ws + os.sep + real[len(nested_prefix):]
    return abs_path


def _normalize_mutation_path(path: str, base_path: str, active_workspace: Optional[str]) -> str:
    """Canonical absolute form of a write/delete target.

    ``active_workspace`` must already be validated (see
    ``_safe_active_workspace``). Shared by the mutating tools and by
    observers that need to know which file a tool call touched.
    """
    if not os.path.isabs(path):
        return _resolve_relative_path(path, base_path, active_workspace)
    return _collapse_nested_workspace(os.path.normpath(path), active_workspace)


def resolve_mutation_path(path: str, base_path: str, active_workspace: Optional[str] = None) -> str:
    """Return the absolute path ``write_file`` / ``delete_file`` use for ``path``.

    For callers outside the tools (e.g. the WebUI's file-change
    notifications) that hold the tool input and the agent's active
    workspace. ``active_workspace`` is ignored unless it is an existing
    directory, exactly as the tools do.
    """
    return _normalize_mutation_path(
        path,
        base_path,
        _safe_active_workspace(lambda: active_workspace),
    )


class PermissionAwareBaseTool(BaseTool):
    """Base class for path-mutating tools (``write_file`` / ``delete_file``).

    Centralises three concerns that were duplicated across mutating
    tools before this base existed:

      1. ``__init__`` plumbing — every mutating tool needs a
         ``base_path`` (effectively the ``FILE_BASE_PATH`` root) and a
         lazy ``get_active_workspace`` thunk.
      2. ``_validate_path`` — lexical normalisation of the agent-supplied
         path (relative-to-workspace resolution + nested-workspace
         collapse). This used to be copy-pasted into every subclass with
         the only differences being a stale ``startswith(base_path)``
         check that we removed when the unified policy module landed.
      3. ``_enforce_write_policy`` — the WRITE_PERMISSION_LEVEL gate. By
         inheriting this method, subclasses guarantee they cannot
         silently skip the check.

    Read-only tools (``read_file``) intentionally do NOT inherit from
    this class — reads are governed by a different rule (you may read
    anywhere, but only write under sanctioned roots) and the read tool
    has its own ``allow_absolute`` semantics on ``_validate_path``.
    """

    def __init__(
        self,
        base_path: str = "/tmp",
        get_active_workspace: Optional[Callable[[], Optional[str]]] = None,
    ):
        """Initialise the shared ``base_path`` + workspace plumbing.

        Subclasses with extra knobs (e.g. ``WriteFileTool.max_size``)
        should override ``__init__`` and call ``super().__init__(...)``.
        """
        self.base_path = base_path
        self._get_active_workspace = get_active_workspace

    def _validate_path(self, path: str) -> str:
        """Normalise a write/delete target path.

        Path-policy enforcement (whitelist / restricted / full) lives
        in :func:`copanion.core.write_permission.is_path_writable` and
        is applied by :meth:`_enforce_write_policy`. This method only
        canonicalises so callers downstream can use a single,
        predictable absolute form.
        """
        active_ws = _safe_active_workspace(self._get_active_workspace)
        return _normalize_mutation_path(path, self.base_path, active_ws)

    def _enforce_write_policy(self, exec_ctx, normalized_path: str) -> None:
        """Apply the unified WRITE_PERMISSION_LEVEL policy to a single
        write target. Raises :class:`FileOperationError` when denied.

        ``exec_ctx`` may be ``None`` for legacy direct-``execute()``
        callers (tests, scripts) — the gate degrades to a no-op in
        that case rather than refusing every write.
        """
        if exec_ctx is None:
            return
        from copanion.core.write_permission import (
            DEFAULT_LEVEL,
            WritePolicy,
            is_path_writable,
            normalize_level,
        )
        try:
            from copanion.utils.config import get_settings
            level = normalize_level(
                getattr(get_settings(), "write_permission_level", None)
            )
        except Exception:
            level = DEFAULT_LEVEL
        workspace = getattr(exec_ctx, "cwd", None)
        extra: set = set()
        meta = getattr(exec_ctx, "metadata", None) or {}
        stored = meta.get("write_extra_whitelist") if isinstance(meta, dict) else None
        if isinstance(stored, set):
            extra = stored
        policy = WritePolicy(
            level=level,
            file_base_path=self.base_path,
            workspace=workspace,
            extra_whitelist=extra,
        )
        ok, reason = is_path_writable(policy, normalized_path)
        if not ok:
            raise FileOperationError(reason)


class ReadFileTool(BaseTool):
    """Read file contents."""

    # Read-only, safe to parallelize. The 40k limit keeps large documents
    # (PDFs, spreadsheets, long source files) inline rather than
    # triggering disk persistence prematurely. When microcompact or
    # autocompact removes this content from context later, the model
    # can re-read the file via this same tool.
    is_read_only = True
    max_result_chars = 40_000
    # Paginate at the source; keep the bounded page verbatim in ToolRunner.
    conversation_inline_chars = 12_000
    page_content_chars = 10_000

    # Supported file extensions by category
    SUPPORTED_EXTENSIONS = {
        'text': ['.txt', '.md', '.json', '.xml', '.csv', '.yaml', '.yml', '.ini', '.cfg',
                 '.py', '.js', '.ts', '.html', '.css', '.sh', '.bash', '.sql', '.log'],
        'pdf': ['.pdf'],
        'excel': ['.xlsx', '.xls'],
        'word': ['.docx', '.doc'],
        'image': ['.png', '.jpg', '.jpeg', '.gif', '.bmp', '.webp', '.tiff', '.tif'],
    }

    def __init__(
        self,
        base_path: str = "/tmp",
        max_size: int = 10485760,
        get_active_workspace: Optional[Callable[[], Optional[str]]] = None,
    ):
        """Initialize read file tool.

        Args:
            base_path: Base path for file operations
            max_size: Maximum file size in bytes
            get_active_workspace: Optional lazy thunk that returns the
                currently bound workspace path, or None when no workspace
                is bound. When provided, relative paths resolve against
                the workspace instead of ``base_path``, and absolute paths
                that accidentally nest the workspace inside itself are
                collapsed.
        """
        self.base_path = base_path
        self.max_size = max_size
        self._get_active_workspace = get_active_workspace

    @property
    def name(self) -> str:
        """Tool name."""
        return "read_file"

    @property
    def description(self) -> str:
        """Tool description."""
        return (
            "Read contents of a file. Supports multiple file types:\n"
            "- Text files (.txt, .md, .json, .py, .js, etc.)\n"
            "- PDF documents (.pdf)\n"
            "- Excel spreadsheets (.xlsx, .xls)\n"
            "- Word documents (.docx, .doc)\n"
            "- Images (.png, .jpg, .jpeg, .gif, .bmp, .webp) - extracts text via OCR\n"
            "\n"
            "Pagination for large files (use to walk through content across multiple "
            "calls instead of getting truncated):\n"
            "- offset: character offset to start reading from (default 0)\n"
            "- limit: max characters to return in this call (default: no limit, "
            "subject to the tool-output cap)\n"
            "- start_line / end_line: 1-indexed inclusive text lines; cannot mix with offset/limit or PDF pages.\n"
            "- start_page / end_page: 1-indexed inclusive page range (PDF only)\n"
            "When the returned slice does not cover the whole file, a footer is "
            "appended showing the total size and the next offset to use."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        schema = create_json_schema(
            properties={
                "path": create_string_property(description="File path to read"),
                "offset": create_integer_property(
                    description=(
                        "Character offset to start reading from (0-indexed). "
                        "Use this with 'limit' to paginate through large files "
                        "or large persisted tool outputs."
                    ),
                    minimum=0,
                    default=0,
                ),
                "limit": create_integer_property(
                    description=(
                        "Maximum number of characters to return from this call. "
                        "Omit (or pass 0) to read the next bounded page from 'offset'."
                    ),
                    minimum=0,
                ),
                "start_line": create_integer_property(
                    description="First text line (1-indexed, inclusive). Cannot combine with offset/limit or PDF pages.",
                    minimum=1,
                ),
                "end_line": create_integer_property(
                    description="Last text line (inclusive); defaults to end of file. Oversized ranges return a bounded character page.",
                    minimum=1,
                ),
                "start_page": create_integer_property(
                    description=(
                        "PDF only: first page to extract (1-indexed, inclusive). "
                        "Use with 'end_page' to read a slice of a long PDF."
                    ),
                    minimum=1,
                ),
                "end_page": create_integer_property(
                    description=(
                        "PDF only: last page to extract (1-indexed, inclusive). "
                        "Defaults to the last page when 'start_page' is given."
                    ),
                    minimum=1,
                ),
            },
            required=["path"],
        )

        # Responses strict schemas may require every property to be supplied.
        # Null lets callers leave mutually exclusive pagination modes unused.
        for key, prop in schema["properties"].items():
            if key != "path":
                prop["type"] = ["integer", "null"]
                prop["description"] += " Pass null when unused; select only one pagination mode."
        return schema

    def _validate_path(self, path: str, allow_absolute: bool = True) -> str:
        """Validate and normalize file path.

        Args:
            path: File path
            allow_absolute: If True, allow absolute paths outside base_path for reading

        Returns:
            Normalized path

        Raises:
            FileOperationError: If path is invalid
        """
        active_ws = _safe_active_workspace(self._get_active_workspace)

        # If path is absolute and we allow it, use directly
        if os.path.isabs(path) and allow_absolute:
            return _collapse_nested_workspace(os.path.normpath(path), active_ws)

        # Resolve relative path against the active workspace (if any),
        # otherwise against base_path
        if not os.path.isabs(path):
            return _resolve_relative_path(path, self.base_path, active_ws)

        return os.path.normpath(path)

    async def execute_with_context(self, exec_ctx, **kwargs) -> str:
        """Execute read, annotating the output if the file changed externally.

        Flow:
            1. Resolve the path
            2. ``is_stale`` → returns True / False / None (never-tracked)
            3. Read via the base ``execute`` path
            4. ``record_read`` so future ``is_stale`` checks compare against
               the fingerprint we just observed
            5. If stale, prepend a ``[[AGENT_HINT: StaleFile]]`` notice so
               the model knows the content is fresher than what it saw
               last turn.
        """
        path = kwargs.get("path")
        output = await self.execute(**kwargs)

        file_state = getattr(exec_ctx, "file_state", None) if exec_ctx is not None else None
        if file_state is None or not path:
            return output

        try:
            normalized_path = self._validate_path(path)
            stale = await file_state.is_stale(normalized_path)
            await file_state.record_read(normalized_path)
        except Exception:
            logger.debug("file_state: skipping staleness tracking for this read")
            return output

        if stale is True:
            hint = (
                "[[AGENT_HINT: StaleFile]]\n"
                "note: the requested file was modified externally since the previous read.\n"
                "Returning fresh contents below.\n"
                "[[/AGENT_HINT]]\n\n"
            )
            return hint + output
        return output

    async def execute(self, **kwargs) -> str:
        """Execute read file tool.

        Args:
            **kwargs: Tool parameters (path, offset, limit, start_page, end_page)

        Returns:
            File contents (optionally a slice). When the returned content
            does not cover the whole file, a footer is appended documenting
            the slice and the next offset to use.
        """
        path = kwargs.get("path")
        if not path:
            raise FileOperationError("Path is required")

        # Slice parameters. Accept either keyword variant the LLM might pick.
        offset = self._coerce_non_negative_int(kwargs.get("offset"), default=0, name="offset")
        limit_raw = kwargs.get("limit")
        limit = self._coerce_non_negative_int(limit_raw, default=0, name="limit") if limit_raw is not None else 0
        start_page = kwargs.get("start_page")
        end_page = kwargs.get("end_page")
        if start_page is not None:
            start_page = self._coerce_non_negative_int(start_page, default=1, name="start_page")
            if start_page < 1:
                raise FileOperationError("start_page must be >= 1")
        if end_page is not None:
            end_page = self._coerce_non_negative_int(end_page, default=1, name="end_page")
            if end_page < 1:
                raise FileOperationError("end_page must be >= 1")
        if start_page and end_page and end_page < start_page:
            raise FileOperationError(
                f"end_page ({end_page}) must be >= start_page ({start_page})"
            )

        line_mode = kwargs.get("start_line") is not None or kwargs.get("end_line") is not None
        if line_mode and (offset or limit or start_page or end_page):
            raise FileOperationError("Line ranges cannot be combined with offset/limit or PDF pages. Set unused parameters to null.")
        start_line = self._coerce_non_negative_int(kwargs.get("start_line"), default=1, name="start_line")
        end_line = self._coerce_non_negative_int(kwargs.get("end_line"), default=0, name="end_line")
        if line_mode and (start_line < 1 or (kwargs.get("end_line") is not None and end_line < start_line)):
            raise FileOperationError("Require 1 <= start_line <= end_line")

        try:
            normalized_path = self._validate_path(path)

            if not os.path.exists(normalized_path):
                eviction_marker = normalized_path + ".evicted"
                is_result_path = (
                    os.path.basename(os.path.dirname(normalized_path))
                    == "tool_results"
                )
                if (
                    is_result_path
                    and os.path.isfile(eviction_marker)
                    and os.path.getsize(eviction_marker) <= 1024
                ):
                    with open(eviction_marker, "r", encoding="utf-8") as marker_file:
                        marker = marker_file.read()
                    if marker.startswith("[Evicted under session budget "):
                        return self._apply_slice(
                            marker,
                            offset=offset,
                            limit=limit,
                            page_slice_active=False,
                            start_page=None,
                            end_page=None,
                        )
                raise FileOperationError(f"File not found: {path}")

            if not os.path.isfile(normalized_path):
                raise FileOperationError(f"Not a file: {path}")

            file_size = os.path.getsize(normalized_path)

            # Determine file type
            ext = os.path.splitext(normalized_path)[1].lower()

            # For document types (PDF, Word, Excel), allow larger files since we extract text
            # These libraries stream/process files without loading entirely into memory
            document_extensions = (
                self.SUPPORTED_EXTENSIONS['pdf'] +
                self.SUPPORTED_EXTENSIONS['excel'] +
                self.SUPPORTED_EXTENSIONS['word']
            )
            max_document_size = 100 * 1024 * 1024 # 100 MB for documents

            if ext in document_extensions:
                if file_size > max_document_size:
                    raise FileOperationError(f"Document too large: {file_size} bytes (max {max_document_size} bytes)")
            else:
                # For text files and images, use the stricter limit
                if file_size > self.max_size:
                    raise FileOperationError(f"File too large: {file_size} bytes (max {self.max_size} bytes)")

            page_slice_active = bool(start_page or end_page)
            if ext in self.SUPPORTED_EXTENSIONS['pdf']:
                content = await asyncio.to_thread(
                    self._read_pdf,
                    normalized_path,
                    start_page=start_page,
                    end_page=end_page,
                )
            elif ext in self.SUPPORTED_EXTENSIONS['excel']:
                content = await asyncio.to_thread(self._read_excel, normalized_path)
            elif ext in self.SUPPORTED_EXTENSIONS['word']:
                content = await asyncio.to_thread(self._read_word, normalized_path)
            elif ext in self.SUPPORTED_EXTENSIONS['image']:
                content = await self._read_image(normalized_path)
            else:
                # Read as text file
                content = await asyncio.to_thread(
                    self._read_text, normalized_path
                )

            if line_mode:
                if ext in document_extensions or ext in self.SUPPORTED_EXTENSIONS['image']:
                    raise FileOperationError("Line ranges are supported for text files only")
                lines = content.splitlines(keepends=True)
                offset = sum(map(len, lines[:start_line - 1]))
                line_end = sum(map(len, lines[:end_line])) if end_line else len(content)
                limit = line_end - offset

            sliced = self._apply_slice(
                content,
                offset=offset,
                limit=limit,
                page_slice_active=page_slice_active,
                start_page=start_page,
                end_page=end_page,
            )

            logger.debug(f"Read file: {path} ({len(sliced)} chars returned of {len(content)} extracted)")
            return sliced

        except FileOperationError:
            raise
        except Exception as e:
            logger.error(f"Read file failed: {str(e)}")
            raise FileOperationError(f"Read file failed: {str(e)}")

    @staticmethod
    def _coerce_non_negative_int(value: Any, *, default: int, name: str) -> int:
        """Coerce an LLM-provided number to a non-negative int or raise."""
        if value is None or value == "":
            return default
        try:
            ivalue = int(value)
        except (TypeError, ValueError):
            raise FileOperationError(f"{name!s} must be an integer (got {value!r})")
        if ivalue < 0:
            raise FileOperationError(f"{name!s} must be >= 0 (got {ivalue})")
        return ivalue

    @classmethod
    def _apply_slice(
        cls,
        content: str,
        *,
        offset: int,
        limit: int,
        page_slice_active: bool,
        start_page: Optional[int],
        end_page: Optional[int],
    ) -> str:
        """Apply offset/limit char slicing and append a pagination footer if needed.

        The footer is only appended when the returned text does not cover
        the entire ``content``, so a plain ``read_file(path)`` on a small
        file still returns exact bytes (preserving existing test contracts).
        """
        total = len(content)

        # Clamp offset
        if offset >= total and total > 0:
            footer = (
                f"\n\n[read_file: offset {offset} is at or past end-of-file "
                f"(total {total} chars). Nothing to return.]"
            )
            return footer

        end = min(total, offset + min(limit or cls.page_content_chars, cls.page_content_chars))
        sliced = content[offset:end]

        is_full = (offset == 0 and end == total) and not page_slice_active
        if is_full:
            return sliced

        # Build footer
        parts = ["", ""]
        descr = f"chars {offset}-{end} of {total}"
        if page_slice_active:
            page_descr = ""
            if start_page and end_page:
                page_descr = f" pages {start_page}-{end_page}"
            elif start_page:
                page_descr = f" pages {start_page}-end"
            elif end_page:
                page_descr = f" pages 1-{end_page}"
            descr = f"{descr}{page_descr}"
        if end < total:
            descr += (
                f". To read more, call read_file again with offset={end} "
                "(omit start_line/end_line; keep the same PDF page range, if any)."
            )
        elif page_slice_active:
            descr += ". Adjust start_page/end_page for other PDF pages."
        else:
            descr += "."
        parts.append(f"[read_file slice: {descr}]")
        return sliced + "\n".join(parts)

    @staticmethod
    def _read_text(path: str) -> str:
        with open(path, "r", encoding="utf-8", errors="ignore") as file_handle:
            return file_handle.read()

    def _read_pdf(
        self,
        path: str,
        *,
        start_page: Optional[int] = None,
        end_page: Optional[int] = None,
    ) -> str:
        """Extract text content from a PDF file.

        Args:
            path: Path to the PDF file
            start_page: 1-indexed inclusive start page; defaults to 1.
            end_page: 1-indexed inclusive end page; defaults to the last page.

        Returns:
            Extracted text content (only the requested page range when
            either ``start_page`` or ``end_page`` is provided).
        """
        try:
            # Try pymupdf (fitz) first - it's faster and more reliable
            try:
                import pymupdf # fitz
                doc = pymupdf.open(path)
                total_pages = len(doc)
                first, last = self._resolve_page_range(start_page, end_page, total_pages)
                text_parts = []
                for page_num in range(first - 1, last):
                    page = doc[page_num]
                    text = page.get_text()
                    if text.strip():
                        text_parts.append(f"--- Page {page_num + 1} ---\n{text}")
                doc.close()

                if text_parts:
                    return "\n\n".join(text_parts)
                else:
                    return "[PDF contains no extractable text - may be image-based]"

            except ImportError:
                pass

            # Fall back to PyPDF2
            try:
                import PyPDF2
                text_parts = []
                with open(path, "rb") as f:
                    reader = PyPDF2.PdfReader(f)
                    total_pages = len(reader.pages)
                    first, last = self._resolve_page_range(start_page, end_page, total_pages)
                    for page_num in range(first - 1, last):
                        text = reader.pages[page_num].extract_text()
                        if text and text.strip():
                            text_parts.append(f"--- Page {page_num + 1} ---\n{text}")

                if text_parts:
                    return "\n\n".join(text_parts)
                else:
                    return "[PDF contains no extractable text - may be image-based]"

            except ImportError:
                pass

            # Fall back to pdfplumber
            try:
                import pdfplumber
                text_parts = []
                with pdfplumber.open(path) as pdf:
                    total_pages = len(pdf.pages)
                    first, last = self._resolve_page_range(start_page, end_page, total_pages)
                    for page_num in range(first - 1, last):
                        text = pdf.pages[page_num].extract_text()
                        if text and text.strip():
                            text_parts.append(f"--- Page {page_num + 1} ---\n{text}")

                if text_parts:
                    return "\n\n".join(text_parts)
                else:
                    return "[PDF contains no extractable text - may be image-based]"

            except ImportError:
                raise FileOperationError(
                    "No PDF library available. Install one of: pymupdf, PyPDF2, or pdfplumber. "
                    "Example: pip install pymupdf"
                )

        except FileOperationError:
            raise
        except Exception as e:
            raise FileOperationError(f"Failed to read PDF: {str(e)}")

    @staticmethod
    def _resolve_page_range(
        start_page: Optional[int],
        end_page: Optional[int],
        total_pages: int,
    ) -> tuple[int, int]:
        """Clamp a 1-indexed inclusive page range against ``total_pages``.

        Returns ``(first, last)`` both 1-indexed inclusive. Raises if the
        range is empty (start_page already past the last page).
        """
        first = start_page if start_page else 1
        last = end_page if end_page else total_pages
        if first > total_pages:
            raise FileOperationError(
                f"start_page {first} is past the last page ({total_pages})"
            )
        if last > total_pages:
            last = total_pages
        return first, last

    def _read_excel(self, path: str) -> str:
        """Extract content from an Excel file.

        Args:
            path: Path to the Excel file

        Returns:
            Extracted text content with sheet data
        """
        try:
            # Try openpyxl for .xlsx files
            try:
                import openpyxl

                wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
                result_parts = []

                for sheet_name in wb.sheetnames:
                    sheet = wb[sheet_name]
                    result_parts.append(f"=== Sheet: {sheet_name} ===")

                    rows = []
                    for row in sheet.iter_rows(values_only=True):
                        # Convert row values to strings, handling None
                        row_str = "\t".join(str(cell) if cell is not None else "" for cell in row)
                        if row_str.strip(): # Only add non-empty rows
                            rows.append(row_str)

                    if rows:
                        result_parts.append("\n".join(rows))
                    else:
                        result_parts.append("[Empty sheet]")

                wb.close()
                return "\n\n".join(result_parts)

            except ImportError:
                pass

            # Fall back to pandas
            try:
                import pandas as pd

                # Read all sheets
                xlsx = pd.ExcelFile(path)
                result_parts = []

                for sheet_name in xlsx.sheet_names:
                    df = pd.read_excel(xlsx, sheet_name=sheet_name)
                    result_parts.append(f"=== Sheet: {sheet_name} ===")

                    if df.empty:
                        result_parts.append("[Empty sheet]")
                    else:
                        # Convert to string with tab separation
                        result_parts.append(df.to_string(index=False))

                return "\n\n".join(result_parts)

            except ImportError:
                pass

            # Fall back to xlrd for .xls files
            if path.lower().endswith('.xls'):
                try:
                    import xlrd

                    wb = xlrd.open_workbook(path)
                    result_parts = []

                    for sheet_idx in range(wb.nsheets):
                        sheet = wb.sheet_by_index(sheet_idx)
                        result_parts.append(f"=== Sheet: {sheet.name} ===")

                        rows = []
                        for row_idx in range(sheet.nrows):
                            row = sheet.row_values(row_idx)
                            row_str = "\t".join(str(cell) for cell in row)
                            if row_str.strip():
                                rows.append(row_str)

                        if rows:
                            result_parts.append("\n".join(rows))
                        else:
                            result_parts.append("[Empty sheet]")

                    return "\n\n".join(result_parts)

                except ImportError:
                    pass

            raise FileOperationError(
                "No Excel library available. Install one of: openpyxl, pandas, or xlrd. "
                "Example: pip install openpyxl"
            )

        except FileOperationError:
            raise
        except Exception as e:
            raise FileOperationError(f"Failed to read Excel file: {str(e)}")

    def _read_word(self, path: str) -> str:
        """Extract text content from a Word document.

        Args:
            path: Path to the Word file

        Returns:
            Extracted text content
        """
        try:
            ext = os.path.splitext(path)[1].lower()

            # For .docx files
            if ext == '.docx':
                try:
                    import docx

                    doc = docx.Document(path)
                    text_parts = []

                    for para in doc.paragraphs:
                        if para.text.strip():
                            text_parts.append(para.text)

                    # Also extract text from tables
                    for table in doc.tables:
                        table_rows = []
                        for row in table.rows:
                            row_text = "\t".join(cell.text.strip() for cell in row.cells)
                            if row_text.strip():
                                table_rows.append(row_text)
                        if table_rows:
                            text_parts.append("\n--- Table ---\n" + "\n".join(table_rows))

                    if text_parts:
                        return "\n\n".join(text_parts)
                    else:
                        return "[Word document contains no extractable text]"

                except ImportError:
                    raise FileOperationError(
                        "python-docx library not available. Install it: pip install python-docx"
                    )

            # For .doc files (older format)
            elif ext == '.doc':
                # Try antiword first (command line tool)
                try:
                    import subprocess
                    result = subprocess.run(
                        ['antiword', path],
                        capture_output=True,
                        text=True,
                        timeout=30
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        return result.stdout
                except (FileNotFoundError, subprocess.TimeoutExpired):
                    pass

                # Try textract as fallback
                try:
                    import textract
                    text = textract.process(path).decode('utf-8')
                    if text.strip():
                        return text
                except ImportError:
                    pass

                raise FileOperationError(
                    "Cannot read .doc files. Install antiword (apt install antiword) "
                    "or textract (pip install textract). Consider converting to .docx."
                )

            else:
                raise FileOperationError(f"Unsupported Word format: {ext}")

        except FileOperationError:
            raise
        except Exception as e:
            raise FileOperationError(f"Failed to read Word document: {str(e)}")

    async def _read_image(self, path: str) -> str:
        """Extract text/description from an image.

        Order of preference:
          1. Multimodal VLM (``IMAGE2TEXT_ENABLED``) — preferred, gives a
             detailed description plus exact text transcription.
          2. Tesseract OCR via ``pytesseract`` — text-only fallback.
          3. PIL metadata — last resort when nothing else is available.

        The VLM is tried first because OCR loses spatial / structural
        information (chess positions, charts, diagrams, scenes) that the
        model needs. ``pytesseract`` raises ``TesseractNotFoundError`` at
        call time when the system binary is missing — that exception is
        caught here so we degrade rather than fail.
        """
        # ── 1. Multimodal VLM ─────────────────────────────────────────
        vlm_text = await self._describe_image_via_vlm(path)
        if vlm_text is not None:
            return vlm_text

        return await asyncio.to_thread(self._read_image_fallback, path)

    def _read_image_fallback(self, path: str) -> str:
        """Run local OCR and metadata extraction outside the event loop."""

        # ── 2. Tesseract OCR ──────────────────────────────────────────
        try:
            import pytesseract
            from PIL import Image

            img = Image.open(path)
            try:
                text = pytesseract.image_to_string(img)
            except Exception as ocr_err:
                # TesseractNotFoundError or any OCR-runtime failure —
                # don't kill the whole tool call; fall through to
                # metadata.
                logger.warning(f"OCR fallback failed for {path}: {ocr_err}")
                text = ""

            if text.strip():
                return f"[OCR extracted text from image]\n\n{text}"
            return (
                f"[Image contains no extractable text]\n"
                f"Image format: {img.format}\n"
                f"Image size: {img.size[0]}x{img.size[1]} pixels\n"
                f"Image mode: {img.mode}"
            )
        except ImportError:
            pass
        except Exception as e:
            logger.warning(f"PIL image read failed for {path}: {e}")

        # ── 3. PIL metadata only ──────────────────────────────────────
        try:
            from PIL import Image

            img = Image.open(path)
            return (
                f"[OCR not available — set IMAGE2TEXT_ENABLED=true to use a "
                f"vision model, or install Tesseract for OCR]\n"
                f"Image format: {img.format}\n"
                f"Image size: {img.size[0]}x{img.size[1]} pixels\n"
                f"Image mode: {img.mode}"
            )
        except ImportError:
            # PIL absent — return a tiny base64 head so the model still
            # has something to look at (last-resort).
            with open(path, "rb") as f:
                image_data = base64.b64encode(f.read()).decode("utf-8")
            ext = os.path.splitext(path)[1].lower()
            mime_types = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".gif": "image/gif",
                ".bmp": "image/bmp",
                ".webp": "image/webp",
            }
            mime_type = mime_types.get(ext, "image/png")
            return (
                f"[Image file — base64 head only]\n"
                f"MIME type: {mime_type}\n"
                f"File size: {os.path.getsize(path)} bytes\n"
                f"Base64 head (first 500 chars): {image_data[:500]}..."
            )
        except Exception as e:
            raise FileOperationError(f"Failed to read image: {str(e)}")

    async def _describe_image_via_vlm(self, path: str) -> Optional[str]:
        """Send the image to the configured VLM and return its text reply.

        Returns ``None`` when:
          - ``IMAGE2TEXT_ENABLED`` is False
          - the image extension is unsupported
          - the VLM call raises (caller will fall back to OCR)
        """
        try:
            from copanion.utils.config import get_settings

            settings = get_settings()
            if not getattr(settings, "image2text_enabled", True):
                return None

            ext = os.path.splitext(path)[1].lower()
            mime_map = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".gif": "image/gif",
                ".bmp": "image/bmp",
            }
            if ext not in mime_map:
                return None

            image_bytes = await asyncio.to_thread(self._read_bytes, path)
            img_b64 = base64.b64encode(image_bytes).decode("utf-8")
            data_url = f"data:{mime_map[ext]};base64,{img_b64}"

            # Resolve VLM credentials with the standard fallback chain
            # (matches ``ImageToTextTool``'s wiring).
            model = (
                getattr(settings, "image2text_model", "")
                or getattr(settings, "openai_model", "")
            )
            endpoint = (
                getattr(settings, "image2text_endpoint", "")
                or getattr(settings, "openai_base_url", "")
            )
            api_type = (
                getattr(settings, "image2text_api_type", "")
                or getattr(settings, "api_type", "APIKey")
            )
            api_key = (
                getattr(settings, "image2text_api_key", None)
                or getattr(settings, "openai_api_key", "")
                or ""
            )
            azure_api_version = (
                getattr(settings, "image2text_azure_api_version", "")
                or getattr(settings, "azure_api_version", "2024-12-01-preview")
            )

            from copanion.tools.vision.client_factory import (
                build_openai_client,
                call_with_retry,
            )

            client = build_openai_client(
                endpoint=endpoint,
                api_key=api_key,
                api_type=api_type,
                azure_api_version=azure_api_version,
                async_=True,
            )

            prompt = (
                "Describe the contents of this image precisely so a downstream "
                "agent can act on it without seeing the image itself. "
                "If the image contains text, transcribe it exactly, preserving "
                "line order and any obvious layout. "
                "If it shows a chess board, give the FEN string and whose move "
                "it is. If it shows a table, list every row and column. "
                "If it shows a chart or diagram, describe its axes, labels, "
                "and any specific values. "
                "Be exhaustive on details that would matter for answering a "
                "question about the image; otherwise, be concise."
            )
            messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        # ``detail: high`` tells OpenAI-style vision APIs to
                        # process the image at native (or tiled higher-res)
                        # rather than downsampling to ~768×768. Critical for
                        # precise reads of grid layouts (chess boards,
                        # tables, dense fractions, code screenshots).
                        # Costs ~3-5x more vision tokens; default ``auto``
                        # would silently lose information at our scale.
                        {
                            "type": "image_url",
                            "image_url": {"url": data_url, "detail": "high"},
                        },
                    ],
                }
            ]

            async def _call():
                return await client.chat.completions.create(
                    model=model, messages=messages,
                )

            response = await call_with_retry(_call, max_retries=2, label="read_file/image2text")
            reply = response.choices[0].message.content or ""
            if not reply.strip():
                return None
            return f"[Image description from vision model]\n\n{reply}"
        except Exception as e:
            logger.warning(f"VLM image description failed for {path}: {e}")
            return None

    @staticmethod
    def _read_bytes(path: str) -> bytes:
        with open(path, "rb") as file_handle:
            return file_handle.read()


class WriteFileTool(PermissionAwareBaseTool):
    """Write contents to a file."""

    # mutating — defaults (is_read_only=False, is_concurrency_safe=False)
    # are correct. Concurrent writes to different paths are independent, but
    # concurrent writes to the *same* path race, and the safe default is
    # serialization. Left unsafe for simplicity.
    is_destructive = False

    def __init__(
        self,
        base_path: str = "/tmp",
        max_size: int = 10485760,
        get_active_workspace: Optional[Callable[[], Optional[str]]] = None,
    ):
        """Initialize write file tool.

        Args:
            base_path: Base path for file operations
            max_size: Maximum file size in bytes
            get_active_workspace: See ``PermissionAwareBaseTool.__init__``.
        """
        super().__init__(base_path=base_path, get_active_workspace=get_active_workspace)
        self.max_size = max_size

    @property
    def name(self) -> str:
        """Tool name."""
        return "write_file"

    @property
    def description(self) -> str:
        """Tool description."""
        return (
            "Write contents to a file. Set append=true to append to an existing file "
            "instead of overwriting it. For final delivery, keep the workflow copy "
            "(default: <workspace>/deliverables/) and copy the finished file to "
            "any distinct output path requested by the user."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "path": create_string_property(description="File path to write"),
                "content": create_string_property(description="Content to write"),
                "append": {
                    "type": "boolean",
                    "description": "If true, append content to the end of the file instead of overwriting. Useful for incrementally building files like candidates.md.",
                    "default": False,
                },
            },
            required=["path", "content"],
        )

    async def execute_with_context(self, exec_ctx, **kwargs) -> str:
        """Write the file, then invalidate the FileStateCache entry.

        Whether a subsequent read sees a stale notice depends on whether
        the parent cache had an entry — we simply drop it so future
        ``is_stale`` calls return ``None`` (never-tracked) instead of
        incorrectly returning ``False``.
        """
        # Unified write-permission gate — enforced HERE (the canonical
        # tool entry point) so the same policy applies to both file and
        # shell writes. See ``core/write_permission.py``.
        path = kwargs.get("path")
        if path:
            self._enforce_write_policy(exec_ctx, self._validate_path(path))
        output = await self.execute(**kwargs)
        file_state = getattr(exec_ctx, "file_state", None) if exec_ctx is not None else None
        if file_state is not None and path:
            try:
                await file_state.invalidate(self._validate_path(path))
            except Exception:
                logger.debug("file_state: invalidate failed after write (non-fatal)")
        return output

    async def execute(self, **kwargs) -> str:
        """Run synchronous filesystem writes outside the caller's event loop."""
        return await asyncio.to_thread(self._execute_sync, **kwargs)

    def _execute_sync(self, **kwargs) -> str:
        """Execute write file tool.

        Args:
            **kwargs: Tool parameters (path, content)

        Returns:
            Success message
        """
        path = kwargs.get("path")
        content = kwargs.get("content")
        append_mode = kwargs.get("append", False)

        if not path or content is None:
            raise FileOperationError("Path and content are required")

        try:
            normalized_path = self._validate_path(path)

            # In append mode, skip regression guards since we're adding content
            if append_mode and os.path.exists(normalized_path):
                # Check content size (existing + new)
                existing_size = os.path.getsize(normalized_path)
                if existing_size + len(content) > self.max_size:
                    raise FileOperationError(
                        f"Appended content too large: {existing_size + len(content)} bytes"
                    )

                # Create directory if needed
                parent = os.path.dirname(normalized_path)
                if parent:
                    os.makedirs(parent, exist_ok=True)

                with open(normalized_path, "a", encoding="utf-8") as f:
                    # Add separator newline if file doesn't end with one
                    f.write("\n" + content if not content.startswith("\n") else content)

                total_size = os.path.getsize(normalized_path)
                logger.debug(f"Appended to file: {path} (+{len(content)} bytes, total {total_size})")
                return f"Successfully appended {len(content)} bytes to {path} (total size: {total_size} bytes)"

            # Guard against draft regression: if overwriting a draft file
            # with significantly shorter content, warn and block
            _draft_name = os.path.basename(normalized_path)
            if os.path.exists(normalized_path) and _draft_name in DRAFT_BASENAMES:
                # SIZE EXPLOSION GUARD: block writes that would create
                # catastrophically large drafts (e.g. from degenerate LLM
                # repetition loops producing millions of repeated tokens).
                max_draft_bytes = 512_000 # 500KB — typical paper is 30-100KB
                if len(content.encode('utf-8', errors='replace')) > max_draft_bytes:
                    return (
                        f"BLOCKED: write_file content is {len(content.encode('utf-8', errors='replace')):,} bytes "
                        f"— far too large for a paper draft (limit: {max_draft_bytes:,} bytes / "
                        f"~{max_draft_bytes // 1000}KB). A typical 8-page paper is 30-60KB. "
                        f"Your output is likely degenerate (repetitive tokens). "
                        f"ACTION: Generate a CONCISE draft with only the paper content "
                        f"(no repeated sections, no raw data dumps). If the draft "
                        f"already exists, read it first and expand specific sections."
                    )
                try:
                    with open(normalized_path, "r", encoding="utf-8") as f:
                        old_content = f.read()
                    # CJK-aware word count: each CJK char counts as 1 word
                    import re as _re_wc
                    _old_cjk = len(_re_wc.findall(r'[\u4e00-\u9fff\u3400-\u4dbf]', old_content))
                    _old_latin = len(_re_wc.sub(r'[\u4e00-\u9fff\u3400-\u4dbf]', '', old_content).split())
                    old_words = _old_cjk + _old_latin
                    _new_cjk = len(_re_wc.findall(r'[\u4e00-\u9fff\u3400-\u4dbf]', content))
                    _new_latin = len(_re_wc.sub(r'[\u4e00-\u9fff\u3400-\u4dbf]', '', content).split())
                    new_words = _new_cjk + _new_latin
                    if old_words > 500 and new_words < old_words * 0.8:
                        return (
                            f"BLOCKED: write_file would SHRINK {_draft_name} from {old_words} "
                            f"to {new_words} words ({new_words - old_words:+d} words). "
                            f"This usually happens when the LLM output is truncated "
                            f"before finishing the full paper. To expand specific "
                            f"sections, read the current draft with read_file, then "
                            f"call write_file with the COMPLETE content (all existing "
                            f"text preserved plus your additions)."
                        )
                except Exception:
                    pass # If we can't read the old file, proceed normally

            # Guard against duplicate content in the draft: detect repeated paragraphs
            # that indicate LLM output retry duplication
            if _draft_name in DRAFT_BASENAMES and len(content) > 1000:
                import re as _re_dup
                # DEGENERATE REPETITION GUARD: detect short patterns repeated
                # thousands of times (e.g. "Figure 3F Figure 3i Figure 3g...")
                _lines = content[:50000].split('\n') # sample first 50K chars
                if len(_lines) > 10:
                    _line_set = set()
                    _dup_lines = 0
                    for _l in _lines[:200]:
                        _stripped = _l.strip()
                        if len(_stripped) > 20:
                            if _stripped in _line_set:
                                _dup_lines += 1
                            _line_set.add(_stripped)
                    if _dup_lines > 50:
                        return (
                            f"BLOCKED: write_file detected degenerate repetitive content "
                            f"in {_draft_name} — {_dup_lines} duplicate lines in the first 200 lines. "
                            f"This is a sign of LLM output degeneration (infinite token loop). "
                            f"ACTION: Discard this output. Read the current draft with read_file, "
                            f"then write ONLY the specific section you want to add or modify."
                        )
                _paragraphs = _re_dup.split(r'\n\s*\n', content)
                _paragraphs = [p.strip() for p in _paragraphs if len(p.strip()) > 100]
                if len(_paragraphs) >= 4:
                    _seen: dict[str, int] = {}
                    for p in _paragraphs:
                        _norm = _re_dup.sub(r'\s+', ' ', p).strip()
                        _seen[_norm] = _seen.get(_norm, 0) + 1
                    _dup_chars = sum(len(k) * (v - 1) for k, v in _seen.items() if v > 1)
                    _total_chars = sum(len(p) for p in _paragraphs)
                    if _total_chars > 0 and _dup_chars / _total_chars > 0.25:
                        _dup_examples = [k[:60] for k, v in _seen.items() if v > 1][:2]
                        return (
                            f"BLOCKED: write_file detected {_dup_chars / _total_chars:.0%} "
                            f"duplicated content in {_draft_name} — the same paragraphs are "
                            f"repeated multiple times. This happens when the LLM retries "
                            f"and re-generates existing content. Duplicated: "
                            f"{_dup_examples}. ACTION: Read the current draft with "
                            f"read_file, remove duplicate paragraphs, and write NEW "
                            f"content to expand each section."
                        )

            # Guard against candidates.md regression: the literature search
            # pipeline builds up papers incrementally. Overwriting with fewer
            # papers loses data. Count ### headings as a proxy for paper count.
            if os.path.exists(normalized_path) and os.path.basename(normalized_path) == "candidates.md":
                try:
                    with open(normalized_path, "r", encoding="utf-8") as f:
                        old_content = f.read()
                    old_count = old_content.count("\n### ") + (1 if old_content.startswith("### ") else 0)
                    new_count = content.count("\n### ") + (1 if content.startswith("### ") else 0)
                    if old_count > 5 and new_count < old_count:
                        return (
                            f"BLOCKED: write_file would SHRINK candidates.md from "
                            f"{old_count} to {new_count} papers. You MUST include ALL "
                            f"existing papers when rewriting this file. Read the current "
                            f"candidates.md first with read_file, then call write_file "
                            f"with the COMPLETE file containing ALL old papers PLUS "
                            f"new ones."
                        )
                except Exception:
                    pass

            # Check content size
            if len(content) > self.max_size:
                raise FileOperationError(f"Content too large: {len(content)} bytes")

            # Create directory if needed.
            # Self-heal: if a path component that needs to be a directory is
            # actually a regular file (e.g. agent wrote to "workspace" as a file
            # and now needs "workspace/goal.md"), remove the blocking file.
            parent = os.path.dirname(normalized_path)
            if parent:
                parts = parent.split(os.sep)
                for i in range(1, len(parts) + 1):
                    partial = os.sep.join(parts[:i])
                    if partial and os.path.isfile(partial):
                        renamed = partial + ".bak"
                        logger.warning(
                            f"Path component '{partial}' is a file but needs "
                            f"to be a directory — renaming to '{renamed}' to self-heal"
                        )
                        os.rename(partial, renamed)
                        break
            os.makedirs(parent, exist_ok=True)

            with open(normalized_path, "w", encoding="utf-8") as f:
                f.write(content)

            logger.debug(f"Wrote file: {path} ({len(content)} bytes)")
            msg = f"Successfully wrote {len(content)} bytes to {path}"

            # Append a download link for deliverable files so the agent can
            # share it with the user.
            if re.search(
                r'[/\\](?:deliverables|paper)[/\\].*\.(?:pdf|tex|md|docx|bib)$',
                normalized_path,
                re.IGNORECASE,
            ):
                from copanion.utils.downloads import download_url_for_path
                dl_url = download_url_for_path(normalized_path)
                fname = os.path.basename(normalized_path)
                msg += f"\nDownload link: [📥 {fname}]({dl_url})"

            return msg

        except FileOperationError:
            raise
        except Exception as e:
            logger.error(f"Write file failed: {str(e)}")
            raise FileOperationError(f"Write file failed: {str(e)}")


class DeleteFileTool(PermissionAwareBaseTool):
    """Delete a file."""

    # destructive, must serialize with any concurrent read/write.
    is_destructive = True

    @property
    def name(self) -> str:
        """Tool name."""
        return "delete_file"

    @property
    def description(self) -> str:
        """Tool description."""
        return "Delete a file"

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "path": create_string_property(description="File path to delete"),
            },
            required=["path"],
        )

    async def execute_with_context(self, exec_ctx, **kwargs) -> str:
        """Delete the file, then drop the FileStateCache entry."""
        path = kwargs.get("path")
        if path:
            self._enforce_write_policy(exec_ctx, self._validate_path(path))
        output = await self.execute(**kwargs)
        file_state = getattr(exec_ctx, "file_state", None) if exec_ctx is not None else None
        if file_state is not None and path:
            try:
                await file_state.invalidate(self._validate_path(path))
            except Exception:
                logger.debug("file_state: invalidate failed after delete (non-fatal)")
        return output

    async def execute(self, **kwargs) -> str:
        """Run synchronous deletion outside the caller's event loop."""
        return await asyncio.to_thread(self._execute_sync, **kwargs)

    def _execute_sync(self, **kwargs) -> str:
        """Execute delete file tool.

        Args:
            **kwargs: Tool parameters (path)

        Returns:
            Success message
        """
        path = kwargs.get("path")
        if not path:
            raise FileOperationError("Path is required")

        try:
            normalized_path = self._validate_path(path)

            if not os.path.exists(normalized_path):
                raise FileOperationError(f"File not found: {path}")

            if not os.path.isfile(normalized_path):
                raise FileOperationError(f"Not a file: {path}")

            os.remove(normalized_path)

            logger.debug(f"Deleted file: {path}")
            return f"Successfully deleted {path}"

        except FileOperationError:
            raise
        except Exception as e:
            logger.error(f"Delete file failed: {str(e)}")
            raise FileOperationError(f"Delete file failed: {str(e)}")
