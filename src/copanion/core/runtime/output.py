"""Runtime output helpers shared by Agent and loop services."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional

from copanion.utils.config import get_settings
from copanion.utils.downloads import local_path_for_download_url, normalize_internal_urls


_MAX_ATTESTED_ARTIFACTS = 20
_MAX_ATTESTED_FILE_BYTES = 32 * 1024 * 1024
_MAX_ATTESTED_TOTAL_BYTES = 64 * 1024 * 1024


def sanitize_final_response(text: str) -> str:
    """Remove leaked control prefixes from user-visible final text.

    Completion/reflection prompts sometimes cause the model to begin a final
    answer with labels such as ``THINK:`` or ``PLAN:``. This helper is the
    shared cleanup point used by Agent and output services so every surface sees
    the same sanitized terminal text.
    """

    cleaned = text or ""
    marker_re = re.compile(
        r"^\s*(?:\*\*|__|\*)?\s*"
        r"(?:THINK|PLAN|REFLECT|SCRATCHPAD|INTERNAL(?:\s+NOTE)?|SYSTEM(?:\s+NOTE)?)"
        r"\s*(?:\*\*|__|\*)?\s*:\s*",
        re.IGNORECASE,
    )
    lines = cleaned.splitlines()
    while lines and marker_re.match(lines[0]):
        first = marker_re.sub("", lines[0]).strip()
        if re.search(
            r"\b(user explicitly|present answer|all steps|final answer|tool call|scratchpad)\b",
            first,
            re.IGNORECASE,
        ):
            lines.pop(0)
            continue
        if first and len(lines) == 1:
            lines[0] = first
            break
        lines.pop(0)
    cleaned = normalize_internal_urls("\n".join(lines).strip())
    return cleaned or (text or "")


def build_provider_failure_summary(
    *,
    context: Any,
    best_response: Optional[str],
    error_text: str,
    build_execution_summary: Optional[Callable[..., str]] = None,
) -> str:
    """Build a deterministic partial result when the model provider fails.

    This path intentionally avoids a second model call: if the provider is
    unavailable or timed out, asking it to summarize would likely fail too. The
    helper prefers the best previous response, otherwise it assembles a compact
    execution summary and workspace pointer so completed work is not lost.
    """

    note = (
        "Note: the task stopped early because the model provider became "
        f"unavailable ({error_text}). The result below is partial and based "
        "on the work completed before the interruption."
    )
    best = (best_response or "").strip()
    if best:
        return f"{best}\n\n---\n{note}"

    parts = [note]
    if build_execution_summary is not None:
        try:
            summary = build_execution_summary(max_entries=20)
        except Exception:
            summary = ""
        if summary and summary.strip():
            parts.append("\n" + summary.strip())
    try:
        workspace = context.get_environment_state("active_workspace")
    except Exception:
        workspace = None
    if workspace:
        parts.append(f"\nWork in progress is saved in the workspace: {workspace}")
    return "\n".join(parts).strip()


def extract_renderable_artifacts(context: Any, max_items: int = 3) -> List[str]:
    """Extract renderable markdown artifacts from current-task tool outputs.

    Only artifacts produced after the current task start are considered. This
    prevents a final response from advertising stale images/files from an older
    task while still allowing tools to expose downloadable/renderable markdown
    links through their normal output.
    """

    start_idx = getattr(context, "_task_action_start_index", 0)
    task_actions = context.action_history[start_idx:]
    if not task_actions:
        return []

    skip_tools = {"activate_skill", "deactivate_skill", "plan_task", "skip_stages"}
    md_link_pattern = re.compile(r"!\[[^\]]*\]\(([^)]+)\)|\[[^\]]+\]\(([^)]+)\)")
    seen_urls = set()
    artifacts: List[str] = []

    for tool_call in reversed(task_actions):
        if not tool_call.tool_output:
            continue
        if getattr(tool_call, "tool_name", None) in skip_tools:
            continue
        for match in md_link_pattern.finditer(tool_call.tool_output):
            url = (match.group(1) or match.group(2) or "").strip()
            if not url:
                continue
            if url.startswith("/agent-files/"):
                pass
            elif url.startswith("/download?"):
                pass
            elif os.path.isabs(url) and os.path.isfile(url):
                pass
            else:
                continue
            if url in seen_urls:
                continue
            seen_urls.add(url)
            if match.group(1):
                artifacts.append(f"![Generated output]({url})")
            else:
                artifacts.append(f"[Generated file]({url})")
            if len(artifacts) >= max_items:
                return list(reversed(artifacts))

    return list(reversed(artifacts))


def attach_renderable_artifacts_to_response(
    *,
    context: Any,
    response_text: str,
    max_items: int = 3,
    settings_getter: Callable[[], Any] = get_settings,
) -> str:
    """Append renderable artifacts to a final response when enabled.

    The helper is deliberately conservative: it respects the
    ``agent_auto_append_artifacts`` setting and skips artifacts already linked
    in the model's answer. Keeping this in runtime output avoids duplicating
    artifact-link heuristics across loops and surfaces.
    """

    text = (response_text or "").rstrip()
    try:
        settings = settings_getter()
        if not getattr(settings, "agent_auto_append_artifacts", True):
            return text
    except Exception:
        pass

    artifacts = extract_renderable_artifacts(context, max_items=max_items)
    if artifacts:
        existing_urls = set(re.findall(r"\(([^)]+)\)", text))
        missing = [
            artifact
            for artifact in artifacts
            if not any(url in artifact for url in existing_urls)
        ]
        if missing:
            text += "\n\nHere are the generated deliverables:\n\n" + "\n\n".join(missing)
    return text


def _advertised_local_paths(context: Any, response_text: str) -> list[Path]:
    """Resolve existing local files explicitly advertised by a response."""

    workspace = None
    try:
        workspace = context.get_environment_state("active_workspace")
    except Exception:
        pass
    root = Path(str(workspace)).resolve() if workspace else None
    candidates: list[str] = []
    candidates.extend(re.findall(r"`([^`\n]+)`", response_text or ""))
    candidates.extend(re.findall(r"\[[^]]*\]\(([^)]+)\)", response_text or ""))
    candidates.extend(re.findall(r"(?<![\w?=/.-])(/[\w.+@%_~/-]+)", response_text or ""))
    candidates.extend(re.findall(
        r"(?<![\w/])((?:deliverables|paper|results|output|outputs|reports|figures)/[\w .+@%_~/-]+)",
        response_text or "",
    ))

    trusted_roots = [root] if root is not None else []
    try:
        trusted_roots.append(
            Path(get_settings().file_base_path).expanduser().resolve()
        )
    except Exception:
        pass

    resolved: list[Path] = []
    seen: set[str] = set()
    for raw in candidates:
        value = raw.strip().rstrip(".,;:)]}")
        path = local_path_for_download_url(value)
        if path is None and value.startswith("/agent-files/"):
            try:
                base = Path(get_settings().file_base_path).expanduser().resolve()
                path = base / value.removeprefix("/agent-files/")
            except Exception:
                path = None
        if path is None:
            candidate = Path(value).expanduser()
            if candidate.is_absolute():
                path = candidate
            elif root is not None:
                path = root / candidate
        if path is None:
            continue
        try:
            path = path.resolve()
        except OSError:
            continue
        if not any(
            path == trusted_root or path.is_relative_to(trusted_root)
            for trusted_root in trusted_roots
        ):
            continue
        key = str(path)
        if key in seen or not path.is_file():
            continue
        seen.add(key)
        resolved.append(path)
    return resolved[:_MAX_ATTESTED_ARTIFACTS]


def _final_manifest_path(context: Any) -> Path | None:
    try:
        workspace = context.get_environment_state("active_workspace")
        if workspace:
            return Path(str(workspace)) / ".copanion" / "final-artifacts.json"
    except Exception:
        pass
    return None


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pdf_page_count(path: Path) -> int | None:
    if path.suffix.casefold() != ".pdf":
        return None
    try:
        import pymupdf

        with pymupdf.open(path) as document:
            return int(document.page_count)
    except Exception:
        try:
            import PyPDF2

            with path.open("rb") as handle:
                return len(PyPDF2.PdfReader(handle).pages)
        except Exception:
            return None


def attest_final_response_artifacts(
    *,
    context: Any,
    response_text: str,
) -> tuple[str, dict[str, Any] | None]:
    """Bind advertised local-file claims to a fresh terminal manifest.

    The manifest is the audit record and is never restated in the response:
    hashes and byte counts are verification material, not an answer. The
    markers below only strip blocks left in histories by older builds.
    """

    begin_marker = "<!-- COPANION_ARTIFACT_ATTESTATION_BEGIN -->"
    end_marker = "<!-- COPANION_ARTIFACT_ATTESTATION_END -->"
    response_text = re.sub(
        re.escape(begin_marker) + r".*?" + re.escape(end_marker),
        "",
        response_text or "",
        flags=re.S,
    ).rstrip()
    paths = _advertised_local_paths(context, response_text)
    if not paths:
        manifest_path = _final_manifest_path(context)
        if manifest_path is not None:
            try:
                manifest_path.unlink(missing_ok=True)
            except OSError:
                pass
        return response_text, None
    rows = []
    hashed_bytes = 0
    for path in paths:
        row: dict[str, Any] = {"path": str(path)}
        try:
            size = path.stat().st_size
            row["size_bytes"] = size
            if size > _MAX_ATTESTED_FILE_BYTES:
                row["status"] = "too_large"
            elif hashed_bytes + size > _MAX_ATTESTED_TOTAL_BYTES:
                row["status"] = "total_limit_exceeded"
            else:
                row["sha256"] = _hash_file(path)
                row["status"] = "current"
                hashed_bytes += size
                page_count = _pdf_page_count(path)
                if page_count is not None:
                    row["pdf_pages"] = page_count
        except FileNotFoundError:
            row["status"] = "missing"
        except OSError as exc:
            row["status"] = "unreadable"
            row["error"] = str(exc)[:200]
        rows.append(row)

    manifest: dict[str, Any] = {
        "schema_version": 1,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "artifacts": rows,
    }
    manifest_path = _final_manifest_path(context)
    try:
        if manifest_path is not None:
            manifest["manifest_path"] = str(manifest_path)
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = manifest_path.with_suffix(".json.tmp")
            temporary.write_text(
                json.dumps(manifest, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            os.replace(temporary, manifest_path)
    except OSError:
        manifest.pop("manifest_path", None)

    return response_text, manifest
