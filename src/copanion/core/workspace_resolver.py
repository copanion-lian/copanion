"""Per-task workspace resolution for the agent.

Copanion is a long-lived AI companion. Treating the launch ``cwd`` as the
implicit project root pollutes wherever the user happens to start the
process from (often the copanion install tree). This module resolves a
*task-scoped* workspace at the start of every ``Agent.run`` /
``Agent.run_stream`` call, distinct from process ``cwd``.

Resolution order (first match wins):

  1. **Explicit** — the prompt mentions ``workspace=<path>`` /
     ``workspace: <path>`` / ``cwd=<path>``, or the prompt itself is an
     existing absolute directory path.
  2. **Memory recall** — exact ``task_hash`` match in
     :class:`copanion.skills.workspace_registry.WorkspaceRegistry`.
  3. **LLM inference** — a single classifier call. The model sees the
     task text plus the most recent registry entries and returns either
     a fuzzy-recall pick, an explicit path embedded in the task, or a
     suggested slug for a new auto-provisioned workspace.
  4. **Auto-provision** under ``FILE_BASE_PATH/workspaces/<slug>``.
  5. **Refuse-install-dir guard** — never silently fall back to launch
     ``cwd`` when it looks like the copanion source checkout. Such cases
     auto-provision under ``~/.copanion/workspaces`` instead.
  6. **Launch cwd** — only when none of the above apply (no
     ``FILE_BASE_PATH``, not the install dir, no LLM inference).

The chosen path is recorded into the registry so subsequent runs of the
same task hit Layer 2 directly. The resolver never ``os.chdir``s — it
only computes a path; the caller threads it into
``ExecutionContext.cwd`` and the system prompt.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from copanion.skills.workspace_registry import (
    MAX_ENTRIES,
    WorkspaceEntry,
    WorkspaceRegistry,
    _slug_from_path,
)


# ── Public types ────────────────────────────────────────────────────────


WORKSPACE_SOURCES = (
    "explicit",
    "explicit_inferred",
    "memory_recall_exact",
    "memory_recall_fuzzy",
    "auto_provisioned",
    "auto_provisioned_fallback",
    "launch_cwd",
    "launch_cwd_forced",
    "external_already_set",
)


@dataclass
class WorkspaceResolution:
    """Result of one ``resolve_workspace`` call."""

    path: str
    source: str
    rationale: str
    created: bool = False
    task_hash: str = ""
    slug: str = ""

    def as_log_line(self) -> str:
        return (
            f"📁 Workspace: {self.path} "
            f"(source={self.source}"
            + (", created" if self.created else "")
            + f") — {self.rationale}"
        )


# ── Knobs ──────────────────────────────────────────────────────────────

# Cap on the number of recent registry entries shown to the LLM in the
# inference call. 12 is small enough to keep the call cheap and large
# enough to recall a typical week of work.
_LLM_RECALL_CANDIDATES = 12

# Cap on the prompt-bytes per candidate description fed to the LLM.
_LLM_RECALL_DESC_CHARS = 240

# Cap on the slug length (filesystem-friendly).
_SLUG_MAX_LEN = 60

# Substring markers used by the install-dir guard. Treat any cwd whose
# ``pyproject.toml`` declares one of these package names as the install
# directory and refuse to use it as a task workspace.
_INSTALL_DIR_PACKAGE_NAMES = ("copanion", "ai-agent")


# ── Public entry point ────────────────────────────────────────────────


async def resolve_workspace(
    *,
    task: str,
    settings: Any,
    llm_client: Optional[Any],
    launch_cwd: str,
    already_set: Optional[str] = None,
) -> WorkspaceResolution:
    """Resolve the task-scoped workspace.

    Args:
        task: Raw user task text.
        settings: ``copanion.utils.config.Settings`` instance. The
            resolver reads ``file_base_path`` and the optional
            ``workspace_resolution`` mode (``"auto"`` / ``"cwd"`` /
            ``"file_base_only"``).
        llm_client: Optional LLM client supporting an async
            ``call(system_prompt, messages, ...)`` API. When ``None``,
            Layer 3 is skipped.
        launch_cwd: The process working directory at the moment of
            resolution (typically ``os.getcwd()``).
        already_set: A pre-existing ``active_workspace`` value (e.g. a
            companion-mode session that wants to reuse the previous
            turn's workspace). When non-empty AND the path exists, it
            short-circuits to ``source="external_already_set"``.

    Returns:
        :class:`WorkspaceResolution` describing the chosen path. The
        resolver always returns; it never raises.
    """
    mode = _resolve_mode(settings)
    file_base = (getattr(settings, "file_base_path", "") or "").strip()
    workspaces_root = os.path.join(file_base, "workspaces") if file_base else ""
    task_hash = _task_hash(task)

    # ── Layer 0: respect an explicit external assignment ────────────
    if already_set:
        path = os.path.abspath(os.path.expanduser(already_set))
        if os.path.isdir(path):
            return WorkspaceResolution(
                path=path,
                source="external_already_set",
                rationale="Reusing workspace already set on context.environment_state",
                task_hash=task_hash,
                slug=_slug_from_path(path),
            )

    if mode == "cwd":
        return WorkspaceResolution(
            path=os.path.abspath(launch_cwd),
            source="launch_cwd_forced",
            rationale="WORKSPACE_RESOLUTION=cwd (forced)",
            task_hash=task_hash,
            slug=_slug_from_path(launch_cwd),
        )

    # ── Layer 1: explicit path in the prompt ────────────────────────
    explicit = _extract_explicit_workspace(task)
    if explicit:
        path = _ensure_dir(explicit)
        return _record_and_return(
            WorkspaceResolution(
                path=path,
                source="explicit",
                rationale=f"Explicit workspace from prompt: {path}",
                created=False,
                task_hash=task_hash,
                slug=_slug_from_path(path),
            ),
            task=task,
            file_base=file_base,
        )

    if mode == "file_base_only":
        path, slug = _auto_provision_path(
            workspaces_root or os.path.expanduser("~/.copanion/workspaces"),
            task,
            task_hash,
        )
        path = _ensure_dir(path)
        return _record_and_return(
            WorkspaceResolution(
                path=path,
                source="auto_provisioned",
                rationale="WORKSPACE_RESOLUTION=file_base_only",
                created=True,
                task_hash=task_hash,
                slug=slug,
            ),
            task=task,
            file_base=file_base,
        )

    # ── Layer 2: memory recall — exact task-hash match ──────────────
    registry = WorkspaceRegistry(file_base_path=file_base) if file_base else None
    if registry is not None and registry.is_enabled:
        exact = registry.get_by_task_hash(task_hash)
        if exact:
            return WorkspaceResolution(
                path=exact.path,
                source="memory_recall_exact",
                rationale=f"Exact task-hash match in workspace registry ({exact.slug or _slug_from_path(exact.path)})",
                task_hash=task_hash,
                slug=exact.slug or _slug_from_path(exact.path),
            )

    # ── Layer 3: LLM inference (fuzzy recall OR explicit path OR new slug) ─
    candidates: List[WorkspaceEntry] = []
    if registry is not None and registry.is_enabled:
        try:
            candidates = registry.load()[:_LLM_RECALL_CANDIDATES]
        except Exception as e:  # pragma: no cover — defensive
            logger.debug(f"workspace_resolver: registry.load failed: {e}")

    llm_pick = None
    if llm_client is not None:
        try:
            llm_pick = await _llm_pick_workspace(
                task=task,
                llm_client=llm_client,
                candidates=candidates,
                workspaces_root=workspaces_root,
                launch_cwd=launch_cwd,
            )
        except Exception as e:
            logger.warning(f"workspace_resolver: LLM inference failed: {e}")
            llm_pick = None

    if llm_pick is not None:
        action = llm_pick.get("action")
        if action == "reuse" and llm_pick.get("path"):
            path = os.path.abspath(os.path.expanduser(str(llm_pick["path"])))
            if os.path.isdir(path):
                matched_entry = _candidate_for_path(candidates, path)
                if not _fuzzy_reuse_allowed(llm_pick, matched_entry):
                    logger.info(
                        "workspace_resolver: rejected fuzzy workspace reuse "
                        f"for {path}; classifier did not mark the user "
                        "intent as continuing prior work"
                    )
                    # Treat unsafe fuzzy reuse as "new" rather than
                    # falling through to another stale recall path. Exact
                    # task-hash recall above still handles true reruns.
                    if workspaces_root:
                        slug = _safe_slug(_slug_from_task(task, task_hash))
                        new_path = _ensure_dir(_disambiguate_path(os.path.join(workspaces_root, slug)))
                        return _record_and_return(
                            WorkspaceResolution(
                                path=new_path,
                                source="auto_provisioned",
                                rationale="Rejected unsafe fuzzy workspace reuse; provisioned a fresh workspace",
                                created=True,
                                task_hash=task_hash,
                                slug=slug,
                            ),
                            task=task,
                            file_base=file_base,
                        )
                return _record_and_return(
                    WorkspaceResolution(
                        path=path,
                        source="memory_recall_fuzzy",
                        rationale=str(llm_pick.get("rationale") or "LLM matched task to a recent workspace"),
                        task_hash=task_hash,
                        slug=_slug_from_path(path),
                    ),
                    task=task,
                    file_base=file_base,
                )
        elif action == "explicit" and llm_pick.get("path"):
            path = _ensure_dir(str(llm_pick["path"]))
            return _record_and_return(
                WorkspaceResolution(
                    path=path,
                    source="explicit_inferred",
                    rationale=str(llm_pick.get("rationale") or "LLM extracted an explicit path from the task"),
                    task_hash=task_hash,
                    slug=_slug_from_path(path),
                ),
                task=task,
                file_base=file_base,
            )
        elif action == "new" and workspaces_root:
            slug = _safe_slug(str(llm_pick.get("slug") or _slug_from_task(task, task_hash)))
            path = _disambiguate_path(os.path.join(workspaces_root, slug))
            path = _ensure_dir(path)
            return _record_and_return(
                WorkspaceResolution(
                    path=path,
                    source="auto_provisioned",
                    rationale=str(llm_pick.get("rationale") or f"LLM proposed new workspace slug '{slug}'"),
                    created=True,
                    task_hash=task_hash,
                    slug=slug,
                ),
                task=task,
                file_base=file_base,
            )
        # action == "skip" or unrecognised → fall through

    # ── Layer 4: auto-provision under FILE_BASE_PATH/workspaces ─────
    if workspaces_root:
        path, slug = _auto_provision_path(workspaces_root, task, task_hash)
        path = _ensure_dir(path)
        return _record_and_return(
            WorkspaceResolution(
                path=path,
                source="auto_provisioned",
                rationale=f"No explicit/recall/LLM hint; provisioned at {path}",
                created=True,
                task_hash=task_hash,
                slug=slug,
            ),
            task=task,
            file_base=file_base,
        )

    # ── Layer 5: refuse-install-dir guard ───────────────────────────
    if _is_install_dir(launch_cwd):
        fallback_root = os.path.expanduser("~/.copanion/workspaces")
        path, slug = _auto_provision_path(fallback_root, task, task_hash)
        path = _ensure_dir(path)
        return WorkspaceResolution(
            path=path,
            source="auto_provisioned_fallback",
            rationale=(
                f"Launch cwd {launch_cwd!r} looks like the copanion install "
                f"directory; refusing to use it as a task workspace. "
                f"Provisioned at {path}."
            ),
            created=True,
            task_hash=task_hash,
            slug=slug,
        )

    # ── Layer 6: last-resort launch cwd (rare: no FILE_BASE_PATH and not install dir) ─
    return WorkspaceResolution(
        path=os.path.abspath(launch_cwd),
        source="launch_cwd",
        rationale=f"Using launch cwd ({launch_cwd}) as workspace; no FILE_BASE_PATH set",
        task_hash=task_hash,
        slug=_slug_from_path(launch_cwd),
    )


# ── Internals ──────────────────────────────────────────────────────────


def _resolve_mode(settings: Any) -> str:
    raw = getattr(settings, "workspace_resolution", "auto")
    mode = (raw or "auto").strip().lower()
    if mode not in ("auto", "cwd", "file_base_only"):
        logger.warning(f"workspace_resolver: unknown WORKSPACE_RESOLUTION={raw!r}, defaulting to 'auto'")
        return "auto"
    return mode


def _task_hash(task: str) -> str:
    """Stable 12-char hash mirroring the convention in
    ``Agent._get_task_hash`` so registry entries are interoperable."""
    text = (task or "").strip()
    if not text:
        return "__no_task__"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


# Patterns that explicitly bind the task to a directory.
# Examples matched:
#   workspace=/abs/path
#   workspace: /abs/path
#   cwd=/abs/path
#   [workspace=/abs/path]
#   "Working directory is /abs/path"
_EXPLICIT_PATTERNS = (
    re.compile(r"\bworkspace\s*[:=]\s*['\"]?(?P<p>[^\s'\"\]\)]+)['\"]?", re.IGNORECASE),
    re.compile(r"\bcwd\s*[:=]\s*['\"]?(?P<p>[^\s'\"\]\)]+)['\"]?", re.IGNORECASE),
    re.compile(r"\bworking\s+directory\s+(?:is|=|:)\s*['\"]?(?P<p>[^\s'\"\]\)]+)['\"]?", re.IGNORECASE),
)


def _extract_explicit_workspace(task: str) -> Optional[str]:
    """Find an explicit workspace declaration in the prompt.

    Returns the absolute candidate path, or ``None`` if no match. Does
    NOT touch the filesystem here — the caller is responsible for
    creating the directory if it doesn't exist.
    """
    if not task:
        return None
    for pat in _EXPLICIT_PATTERNS:
        m = pat.search(task)
        if not m:
            continue
        raw = m.group("p")
        if not raw:
            continue
        cleaned = raw.rstrip(".,;:")
        # Reject relative slugs like ``workspace=foo`` — only absolute
        # paths and ``~``-expansions count as an explicit binding.
        if not (cleaned.startswith("/") or cleaned.startswith("~")):
            continue
        path = os.path.abspath(os.path.expanduser(cleaned))
        if os.path.isabs(path) and _looks_like_path(path):
            return path
    return None


def _looks_like_path(p: str) -> bool:
    """Cheap sanity check: rejects strings that look more like prose."""
    if not p:
        return False
    if p.startswith(("http://", "https://", "ftp://")):
        return False
    # Reject very short paths like ``/x``
    if len(p) < 3:
        return False
    return True


def _is_install_dir(cwd: str) -> bool:
    """True iff ``cwd`` (or any ancestor up to 3 levels) contains a
    ``pyproject.toml`` declaring one of ``_INSTALL_DIR_PACKAGE_NAMES``.

    Walking ancestors handles the case where the user launches from a
    subdirectory like ``copanion/scripts/``.
    """
    try:
        here = Path(os.path.abspath(cwd))
    except Exception:
        return False
    for candidate in [here, *list(here.parents)[:3]]:
        pyproj = candidate / "pyproject.toml"
        if not pyproj.is_file():
            continue
        try:
            text = pyproj.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for name in _INSTALL_DIR_PACKAGE_NAMES:
            # Matches: name = "copanion"  /  name="copanion"
            if re.search(rf"^\s*name\s*=\s*['\"]{re.escape(name)}['\"]\s*$", text, re.MULTILINE):
                return True
    return False


def _slug_from_task(task: str, task_hash: str) -> str:
    """Derive a filesystem-friendly slug from the first words of the task.

    Falls back to a hash-only slug when the task has no usable words
    (e.g. all punctuation / non-Latin without a transliteration).
    """
    text = (task or "").strip()
    if not text:
        return f"task-{task_hash}"
    # Take first line only and the first ~6 words.
    first_line = text.splitlines()[0]
    words = re.findall(r"[A-Za-z0-9]+", first_line)[:6]
    base = "-".join(w.lower() for w in words)
    if not base:
        base = "task"
    return _safe_slug(f"{base}-{task_hash}")


def _safe_slug(slug: str) -> str:
    """Normalise to ASCII, strip unsafe chars, cap length."""
    if not slug:
        return "task"
    norm = unicodedata.normalize("NFKD", slug).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", norm).strip("-._").lower()
    if not cleaned:
        cleaned = "task"
    if len(cleaned) > _SLUG_MAX_LEN:
        cleaned = cleaned[:_SLUG_MAX_LEN].rstrip("-._")
    return cleaned or "task"


def _auto_provision_path(workspaces_root: str, task: str, task_hash: str) -> Tuple[str, str]:
    """Pick a fresh path under ``workspaces_root``.

    Includes the task hash in the slug so two unrelated tasks with the
    same first words still get distinct workspaces. Hash continuity
    means the same task picks the same path on a re-run, so Layer 2
    will hit on the next invocation.
    """
    slug = _slug_from_task(task, task_hash)
    path = _disambiguate_path(os.path.join(workspaces_root, slug))
    return path, slug


def _disambiguate_path(path: str) -> str:
    """If ``path`` exists and is non-empty AND owned by a *different*
    task, append ``-2``, ``-3``, … until free.

    For our use case the path is hash-suffixed, so this is rarely
    needed; kept as a safety net for slugs that collide.
    """
    if not os.path.exists(path):
        return path
    # Existing dir is fine if empty (or if we own it via prior run).
    if os.path.isdir(path) and not os.listdir(path):
        return path
    base = path
    i = 2
    while os.path.exists(f"{base}-{i}") and (
        not os.path.isdir(f"{base}-{i}") or os.listdir(f"{base}-{i}")
    ):
        i += 1
    return f"{base}-{i}"


def _ensure_dir(path: str) -> str:
    """Create ``path`` if missing and return its absolute form."""
    abs_path = os.path.abspath(os.path.expanduser(path))
    try:
        os.makedirs(abs_path, exist_ok=True)
    except OSError as e:
        logger.warning(f"workspace_resolver: failed to create {abs_path}: {e}")
    return abs_path


def _record_and_return(
    res: WorkspaceResolution,
    *,
    task: str,
    file_base: str,
) -> WorkspaceResolution:
    """Side-effect: persist the chosen workspace into the registry so
    Layer 2 hits on subsequent runs of the same task."""
    if not file_base or not res.task_hash or res.task_hash == "__no_task__":
        return res
    try:
        registry = WorkspaceRegistry(file_base_path=file_base)
        if registry.is_enabled:
            registry.record(
                task_hash=res.task_hash,
                path=res.path,
                slug=res.slug,
                task_description=task,
                metadata={"source": res.source},
            )
    except Exception as e:  # pragma: no cover — non-fatal
        logger.debug(f"workspace_resolver: registry.record failed: {e}")
    return res


def _candidate_for_path(candidates: List[WorkspaceEntry], path: str) -> Optional[WorkspaceEntry]:
    """Return the registry row matching ``path`` after realpath normalization."""
    wanted = os.path.realpath(os.path.abspath(os.path.expanduser(path)))
    for entry in candidates:
        try:
            if os.path.realpath(entry.path) == wanted:
                return entry
        except Exception:
            continue
    return None


def _llm_declares_continuation(pick: Dict[str, Any]) -> bool:
    """Read the classifier's explicit continuation-intent field.

    This intentionally avoids keyword or token-overlap prediction in
    framework code. The LLM classifier decides whether the user intends
    to continue prior work; the resolver only enforces that structured
    decision before allowing fuzzy workspace reuse.
    """
    for key in ("is_continuation", "continues_previous_task", "reuse_intent"):
        value = pick.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "yes", "continuation", "continue", "reuse"}:
                return True
            if normalized in {"false", "no", "new", "distinct"}:
                return False
    return False


def _fuzzy_reuse_allowed(pick: Dict[str, Any], entry: Optional[WorkspaceEntry]) -> bool:
    """Accept fuzzy reuse only when intent parsing says it is a continuation."""
    return entry is not None and _llm_declares_continuation(pick)


# ── LLM inference ──────────────────────────────────────────────────────


_LLM_INFERENCE_SYSTEM_PROMPT = """You are a workspace selector for a long-running AI companion called Copanion.

Given a user task, decide which directory the agent should treat as its working
directory ("workspace") for this task. The agent will write outputs there and
resolve relative paths against it.

You have three possible answers:

  1. "reuse" — the user intends to continue one of the recent workspaces shown
     to you. Return the absolute path of that workspace and set
     "is_continuation": true. Use this only when the user intent is to keep
     working on that prior task/project, not merely because entities overlap.
  2. "explicit" — the task itself names a clear absolute directory the user
     wants to use as the workspace (e.g. mentions a project root, an
     instructions folder's parent, etc.). Return the absolute path.
  3. "new" — neither of the above; the task should get a fresh workspace.
     Return a short, lower-case, hyphenated slug (≤ 60 chars) that names the
     project. Do NOT include a path — the caller will prepend the workspaces
     root.

If you cannot decide, prefer "new" with a generic slug.

Respond with a SINGLE JSON object on one line:

  {"action": "reuse",   "path": "<absolute path>", "is_continuation": true,  "rationale": "<one sentence>"}
  {"action": "explicit","path": "<absolute path>", "is_continuation": false, "rationale": "<one sentence>"}
  {"action": "new",     "slug": "<short slug>",    "is_continuation": false, "rationale": "<one sentence>"}

No prose outside the JSON. No backticks."""


async def _llm_pick_workspace(
    *,
    task: str,
    llm_client: Any,
    candidates: List[WorkspaceEntry],
    workspaces_root: str,
    launch_cwd: str,
) -> Optional[Dict[str, Any]]:
    """Run a single classifier call. Returns the parsed JSON dict or None."""
    candidate_blocks: List[str] = []
    for i, entry in enumerate(candidates, 1):
        desc = (entry.task_description or "").strip().replace("\n", " ")
        if len(desc) > _LLM_RECALL_DESC_CHARS:
            desc = desc[: _LLM_RECALL_DESC_CHARS - 1].rstrip() + "…"
        candidate_blocks.append(
            f"  {i}. path: {entry.path}\n     slug: {entry.slug or _slug_from_path(entry.path)}\n     description: {desc or '(none)'}"
        )
    candidates_text = "\n".join(candidate_blocks) if candidate_blocks else "  (none)"

    user_msg = (
        f"## Task\n{task.strip()}\n\n"
        f"## Recent workspaces (most recent first)\n{candidates_text}\n\n"
        f"## Environment\n"
        f"- workspaces_root: {workspaces_root or '(unset)'}\n"
        f"- launch_cwd: {launch_cwd}\n\n"
        f"Decide and respond with ONE JSON object."
    )

    response = await llm_client.call(
        system_prompt=_LLM_INFERENCE_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_msg}],
        tools=None,
        temperature=0.0,
        max_tokens=300,
    )
    content = (response or {}).get("content") or ""
    parsed = _parse_llm_pick(content)
    if parsed is None:
        logger.debug(f"workspace_resolver: LLM returned unparsable content: {content[:200]!r}")
        return None
    action = (parsed.get("action") or "").strip().lower()
    if action not in ("reuse", "explicit", "new", "skip"):
        return None
    parsed["action"] = action
    return parsed


def _parse_llm_pick(text: str) -> Optional[Dict[str, Any]]:
    """Tolerant JSON extraction. Strips backticks / leading prose if any."""
    if not text:
        return None
    s = text.strip()
    # Strip ```json fences if present
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\n?", "", s)
        s = re.sub(r"\n?```$", "", s)
        s = s.strip()
    # Find the first { ... } block
    start = s.find("{")
    end = s.rfind("}")
    if start < 0 or end <= start:
        return None
    blob = s[start : end + 1]
    try:
        obj = json.loads(blob)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    return None


__all__ = [
    "WORKSPACE_SOURCES",
    "WorkspaceResolution",
    "resolve_workspace",
]
