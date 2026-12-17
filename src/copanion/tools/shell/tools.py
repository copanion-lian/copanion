"""Shell tools for command execution."""

import asyncio
import contextvars
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
from typing import Any, Callable, Dict, Optional, TYPE_CHECKING

from loguru import logger

from copanion.tools.base import BaseTool, create_json_schema, create_string_property, create_integer_property
from copanion.core.exceptions import ShellError
from copanion.core.gpu_resources import (
    GpuPolicy,
    GpuReservation,
    acquire_gpu_reservation,
    command_may_use_gpu,
    parse_command_cuda_visible_devices,
    release_dead_gpu_reservations,
    visible_devices_for_policy,
)
from copanion.core.jobs import JobManager, progress_completion_state, read_log_tail
from copanion.core.job_health import assess_job_health, normalize_health_policy

# Shell-tool internals relocated into sibling modules (single source of truth);
# re-exported here so existing imports (``from ...shell.tools import X``) and the
# tool classes' bare-name references keep resolving unchanged.
from copanion.tools.shell._context import (
    _workspace_cwd_var,
    _on_tool_event_var,
    _cmd_log_path_var,
    _job_context_var,
    _gpu_policy_var,
    _gpu_visible_devices_var,
    _subprocess_env_var,
    _gpu_visible_cache,
    _VALIDATION_STATE_FILE,
    _EXPERIMENT_RUN_RECEIPT_FILE,
)
from copanion.tools.shell.process import (
    _pid_alive,
    _process_descendants,
    _terminate_process_tree,
)
from copanion.tools.shell.output_filter import (
    _PROGRESS_BAR_RE,
    _BLOCK_CHARS_RE,
    _MODEL_LOAD_PREFIX_RE,
    _looks_like_progress_line,
    _collapse_cr_redraws,
    _squash_progress_runs,
    _squash_progress_noise,
)
from copanion.tools.shell.gpu import (
    _gpu_policy_from_context,
    _gpu_owner_label,
    _reserve_gpus_for_command,
    _soft_gpu_visible_devices_for_command,
    _healthy_cuda_visible_devices,
)
from copanion.tools.shell.progress import (
    _PROGRESS_FILENAME,
    _read_progress_records,
    _emit_progress_heartbeat,
    _emit_progress_records,
    _emit_progress_cleanup,
    _emit_progress_file_snapshot,
    _progress_terminal_status,
    _BG_PROGRESS_MAX_LIFETIME_S,
    _spawn_bg_progress_heartbeat,
)


if TYPE_CHECKING:
    from copanion.core.execution_context import ExecutionContext


# Per-call workspace cwd. Set inside ``execute_with_context`` and read by
# the underlying ``execute`` body so we thread the resolved task
# workspace into every ``create_subprocess_shell`` without changing the
# tool's public signature. Using a ContextVar (vs. an instance attr)
# keeps the value scoped to the current async task — important because
# tool instances are shared across concurrent calls when the agent
# parallelises read-only tools.




def _job_manager_from_context(default_log_dir: str = "/tmp") -> JobManager:
    ctx = _job_context_var.get() or {}
    try:
        from copanion.utils.config import get_settings
        file_base = ctx.get("file_base_path") or getattr(get_settings(), "file_base_path", None)
    except Exception:
        file_base = None
    return JobManager(
        file_base_path=file_base or default_log_dir or "/tmp",
        session_id=ctx.get("session_id") or "default",
    )


def _job_manager_for_id(
    job_id: str,
    default_log_dir: str = "/tmp",
) -> JobManager:
    """Find a job in this agent data root, including an earlier session.

    Persistent jobs commonly outlive the task or scheduled agent that started
    them.  New job ids are globally unique within the data root, so a bounded
    scan of session indices lets later tasks reattach without copying mutable
    process state into a new session.
    """

    manager = _job_manager_from_context(default_log_dir)
    if not job_id or manager.get(job_id) is not None:
        return manager
    for candidate in _other_job_managers(manager):
        record = candidate.get(job_id)
        sessions_related = (
            candidate.session_id.startswith(manager.session_id + ".sub")
            or manager.session_id.startswith(candidate.session_id + ".sub")
        )
        if record is not None and (
            record.retention == "persistent" or sessions_related
        ):
            return candidate
    return manager


def _other_job_managers(manager: JobManager) -> list[JobManager]:
    """Load other session indices from the same agent data root."""

    root = manager.file_base_path / "agent-jobs"
    try:
        session_dirs = list(root.iterdir()) if root.is_dir() else []
    except OSError:
        return []
    managers: list[JobManager] = []
    for session_dir in session_dirs:
        if not session_dir.is_dir() or session_dir.name == manager.session_id:
            continue
        try:
            managers.append(JobManager(manager.file_base_path, session_dir.name))
        except (OSError, ValueError):
            logger.debug(
                "Failed to load background-job session {}",
                session_dir.name,
                exc_info=True,
            )
    return managers


def _find_live_job_conflicts(
    manager: JobManager,
    *,
    working_dir: str,
    log_file: str,
    progress_file: str | None,
    metrics_file: str | None,
    command: str,
) -> list[Any]:
    """Find live output owners across every session in one data root."""

    conflicts = manager.find_conflicts(
        working_dir=working_dir,
        log_file=log_file,
        progress_file=progress_file,
        metrics_file=metrics_file,
        command=command,
    )
    for other in _other_job_managers(manager):
        conflicts.extend(
            other.find_conflicts(
                working_dir=working_dir,
                log_file=log_file,
                progress_file=progress_file,
                metrics_file=metrics_file,
                command=command,
            )
        )
    return conflicts


def _unknown_job_message(manager: JobManager, requested: str) -> str:
    """Build a recovery-oriented error for stale/mistyped job ids."""
    recent = manager.recent_jobs(limit=5)
    if not recent:
        return f"Unknown background job_id: {requested}. No durable jobs are registered for this session."
    hints = ", ".join(
        f"{r.job_id}({r.status}, pid={r.pid}, cwd={r.working_dir})"
        for r in recent
    )
    return (
        f"Unknown background job_id: {requested}. Recent registered jobs: {hints}. "
        "Use one of these job_id values with reattach_background_job or "
        "list_background_jobs before starting a replacement job."
    )


def _resolve_job_observation_path(
    value: object,
    working_dir: str | None,
) -> str | None:
    """Resolve a log/progress/metrics path against the job working directory."""

    if value is None or not str(value).strip():
        return None
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = Path(working_dir or os.getcwd()) / path
    return str(path.resolve(strict=False))


def _resolved_cwd(explicit: Optional[str] = None) -> Optional[str]:
    """Return the cwd that subprocesses launched from this module
    should use. Precedence:

      1. an explicit per-call value (e.g. ``working_dir`` parameter);
      2. the workspace cwd set by ``execute_with_context``;
      3. ``None`` — let the subprocess inherit the parent's cwd.
    """
    if explicit:
        return explicit
    val = _workspace_cwd_var.get()
    if val and os.path.isdir(val):
        return val
    return None


def _enforce_command_write_policy(
    exec_ctx: "Optional[ExecutionContext]",
    command: str,
    *,
    explicit_working_dir: Optional[str] = None,
) -> None:
    """Apply the unified ``WRITE_PERMISSION_LEVEL`` policy to a shell
    command. Raises :class:`ShellError` when the command's detected
    write targets aren't all permitted.

    Skipped when ``exec_ctx`` is ``None`` (legacy direct ``execute()``
    callers retain pre-policy behaviour).
    """
    if exec_ctx is None or not command:
        return
    from copanion.core.write_permission import (
        WritePolicy,
        evaluate_command,
        normalize_level,
    )
    try:
        from copanion.utils.config import get_settings
        level = normalize_level(
            getattr(get_settings(), "write_permission_level", None)
        )
    except Exception:
        from copanion.core.write_permission import DEFAULT_LEVEL
        level = DEFAULT_LEVEL
    workspace = explicit_working_dir or (
        exec_ctx.cwd if exec_ctx is not None else None
    )
    extra = set()
    if exec_ctx is not None:
        meta = getattr(exec_ctx, "metadata", {}) or {}
        stored = meta.get("write_extra_whitelist")
        if isinstance(stored, set):
            extra = stored
    # ``file_base_path`` is loaded from settings here (the shell tools
    # don't carry a ``base_path`` attribute the way file tools do).
    try:
        from copanion.utils.config import get_settings
        file_base = getattr(get_settings(), "file_base_path", None)
    except Exception:
        file_base = None
    policy = WritePolicy(
        level=level,
        file_base_path=file_base,
        workspace=workspace,
        extra_whitelist=extra,
    )
    allowed, denied = evaluate_command(policy, command)
    if not allowed:
        roots = ", ".join(policy.writable_roots()) or "(none)"
        raise ShellError(
            f"shell write denied by WRITE_PERMISSION_LEVEL={policy.level!r}: "
            f"command would write to disallowed path(s): {denied}. "
            f"Writable roots: {roots}. "
            f"If the user explicitly sanctioned a path, call "
            f"`grant_write_access(paths=[...], rationale=...)` first."
        )


# Maximum timeout a caller can request (5 hours) for inline/foreground commands
MAX_TIMEOUT_OVERRIDE = 18000

# Foreground document compilers can block inside nested converters or
# interactive error prompts even when the top-level command looks
# non-interactive. Keep the safety cap generic to shell execution: callers
# that genuinely need longer builds can still pass the tool's timeout
# parameter explicitly.
DOCUMENT_BUILD_TIMEOUT_CAP = 300
DOCUMENT_BUILD_COMMANDS = {
    "latex",
    "lualatex",
    "pdflatex",
    "xelatex",
    "tectonic",
}

# Force ``asyncio.create_subprocess_shell`` to use bash so brace expansion
# (``mkdir -p .../{a,b,c}``), ``[[ ]]`` tests, ``$()`` substitution,
# arrays, and other bashisms behave the way the LLM expects. The asyncio
# default is ``/bin/sh -c``, which on Debian/Ubuntu is dash and silently
# treats ``{a,b,c}`` as a literal directory name. We resolve at import
# time and fall back to ``/bin/sh`` only if bash is genuinely missing
# (rare on modern Linux; impossible on macOS) so the tool still works
# in minimal containers.
#
# CRITICAL Windows note: on Windows hosts we MUST NOT use bash, even
# when ``shutil.which("bash")`` resolves to ``C:\\…\\WindowsApps\\bash.EXE``
# (the WSL launcher). Routing Windows-native commands like
# ``python -c "…"`` or ``D:\\…\\python.exe`` through WSL bash sends
# them to a Linux subsystem that knows nothing about the Windows
# venv path, and every command fails — wasting agent steps and
# sometimes flipping correct answers to wrong ones because the
# agent retries with degraded heuristics. On Windows we therefore
# leave ``executable=None`` so ``asyncio`` defaults to
# ``cmd.exe /c <cmd>`` (or ``COMSPEC``), which natively understands
# Windows paths, the active venv, and PowerShell-style ``set /a``.
_BASH_EXECUTABLE: Optional[str]
if os.name == "nt":
    _BASH_EXECUTABLE = None
else:
    _BASH_EXECUTABLE = (
        shutil.which("bash")
        or ("/bin/bash" if os.path.exists("/bin/bash") else None)
    )


def _build_subprocess_env() -> Dict[str, str]:
    """Return an environment dict with the *current* Python interpreter's
    ``Scripts`` (Windows) / ``bin`` (Unix) directory prepended to ``PATH``.

    Why this matters: when the agent runs as ``D:\\repo\\.venv\\Scripts\\python.exe``,
    its subprocess shell (cmd.exe / bash) inherits the parent process's
    environment but the venv's ``activate`` script was never sourced for
    the child shell. Bare ``python`` in the child resolves via ``PATH``,
    which on developer machines often points at the system-wide
    ``C:\\Users\\<u>\\AppData\\Local\\Programs\\Python\\Python312\\python.exe``
    — a different Python that doesn't have the project's installed deps
    (``loguru``, ``openai``, etc.) and immediately ``ModuleNotFoundError``s
    when skill helper scripts (``format_verifier.py``, ``chess_solve.py``,
    ``audio_transcribe.py``) are invoked. We fix it here, once, for every
    shell invocation: prepend the directory that contains the running
    ``python.exe`` so bare ``python`` in commands resolves to the same
    interpreter the agent is running under.
    """
    env = os.environ.copy()
    env.update(_subprocess_env_var.get())
    py_dir = os.path.dirname(sys.executable)
    if py_dir:
        cur_path = env.get("PATH", "")
        sep = os.pathsep
        # Avoid duplicating an entry that's already at the front.
        if not cur_path.startswith(py_dir + sep) and cur_path != py_dir:
            env["PATH"] = py_dir + sep + cur_path
    # Keep HuggingFace connectivity probes from monopolizing long-running
    # agent slots on flaky networks. Experiment scripts can still request a
    # longer timeout explicitly via their own code/environment when needed.
    env.setdefault("HF_HUB_ETAG_TIMEOUT", "5")
    env.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "30")
    env.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    scoped_visible = _gpu_visible_devices_var.get()
    if scoped_visible is not None:
        env["CUDA_VISIBLE_DEVICES"] = scoped_visible
    elif not env.get("CUDA_VISIBLE_DEVICES"):
        healthy = _healthy_cuda_visible_devices()
        if healthy:
            env["CUDA_VISIBLE_DEVICES"] = healthy
    return env



# Monotonic counter to ensure unique job IDs even within the same second
_job_counter = count(1)


def _make_cmd_log_path(session_id: Optional[str]) -> Optional[Path]:
    """Allocate a fresh on-disk path for the current execute_command's
    raw stdout+stderr stream.

    Layout:
    ``<FILE_BASE_PATH>/sessions/<session_id>/cmd_output/cmd_<ts>_<n>.log``.
    The full raw output (pre-squash, pre-truncation) is appended here
    as it streams from the child process, so the agent has an explicit
    on-demand inspection target via ``read_file`` when the summary it
    received isn't enough.

    Returns ``None`` when ``file_base_path`` isn't configured or the
    directory can't be created — callers fall back to the historical
    "in-memory only" behavior in that case.
    """
    try:
        from copanion.utils.config import get_settings
        base = getattr(get_settings(), "file_base_path", None)
    except Exception:
        base = None
    if not base:
        return None
    sid = session_id or "default"
    from copanion.core.session_runtime import cmd_output_dir
    log_dir = cmd_output_dir(base, sid)
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    fname = f"cmd_{int(time.time())}_{next(_job_counter)}.log"
    return log_dir / fname


def _ensure_cmd_log_file(log_path: Optional[Path]) -> Optional[Path]:
    """Create the per-command raw-output log file if one was allocated.

    Timeout recovery hints may point the agent at this path before any
    stdout/stderr has been captured. Touching it up front keeps those
    hints actionable even for subprocess paths that cannot stream
    partial output.
    """
    if log_path is None:
        return None
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.touch(exist_ok=True)
    except OSError:
        return None
    return log_path


def _is_path_under(child: str, parent: str) -> bool:
    try:
        c = os.path.abspath(os.path.expanduser(child))
        p = os.path.abspath(os.path.expanduser(parent))
    except Exception:
        return False
    if c == p:
        return True
    return c.startswith(p.rstrip(os.sep) + os.sep)


def _rewrite_workspace_scratch_targets(
    exec_ctx: "Optional[ExecutionContext]",
    command: str,
) -> tuple[str, dict[str, str]]:
    """Move accidental absolute scratch writes into the active workspace.

    The write policy still denies arbitrary external paths.  This only
    rewrites literal write targets under the OS temp directory, because
    those are almost always ephemeral logs or probe files that should
    live with the task.  Relative scratch paths are already resolved by
    running the shell in the workspace.
    """
    workspace = (
        getattr(exec_ctx, "workspace_root", None)
        or getattr(exec_ctx, "cwd", None)
        if exec_ctx is not None
        else None
    )
    if not workspace or not command:
        return command, {}
    try:
        from copanion.core.write_permission import extract_write_targets
    except Exception:
        return command, {}

    tmp_roots = {os.path.realpath("/tmp")}
    env_tmp = os.environ.get("TMPDIR")
    if env_tmp:
        tmp_roots.add(os.path.realpath(os.path.expanduser(env_tmp)))

    workspace_abs = os.path.abspath(os.path.expanduser(workspace))
    scratch_root = os.path.join(workspace_abs, "tmp")
    protected_roots = {os.path.realpath(workspace_abs), os.path.realpath(scratch_root)}
    if exec_ctx is not None:
        for attr in ("session_root", "workspace_root", "cwd"):
            value = getattr(exec_ctx, attr, None)
            if value:
                protected_roots.add(os.path.realpath(os.path.abspath(os.path.expanduser(value))))
    try:
        from copanion.utils.config import get_settings
        file_base = getattr(get_settings(), "file_base_path", None)
        if file_base:
            protected_roots.add(
                os.path.realpath(os.path.abspath(os.path.expanduser(file_base)))
            )
    except Exception:
        pass

    replacements: dict[str, str] = {}
    for raw_target in extract_write_targets(command):
        if not raw_target or not os.path.isabs(os.path.expanduser(raw_target)):
            continue
        expanded = os.path.abspath(os.path.expanduser(raw_target))
        expanded_real = os.path.realpath(expanded)
        if any(
            expanded_real == root or expanded_real.startswith(root.rstrip(os.sep) + os.sep)
            for root in protected_roots
        ):
            continue
        matched_root = next(
            (
                root for root in tmp_roots
                if expanded == root or expanded.startswith(root.rstrip(os.sep) + os.sep)
            ),
            None,
        )
        if matched_root is None:
            continue
        rel = os.path.relpath(expanded, matched_root)
        if rel in ("", ".") or rel.startswith(".." + os.sep) or rel == "..":
            continue
        safe_parts = [part for part in Path(rel).parts if part not in ("", ".", "..")]
        if not safe_parts:
            continue
        rewritten = os.path.join(scratch_root, *safe_parts)
        replacements[raw_target] = rewritten

    if not replacements:
        return command, {}

    rewritten_command = command
    placeholders: dict[str, str] = {}
    for idx, (raw, rewritten) in enumerate(
        sorted(replacements.items(), key=lambda item: len(item[0]), reverse=True)
    ):
        marker = f"__COPANION_SCRATCH_TARGET_{idx}__"
        placeholders[marker] = rewritten
        rewritten_command = rewritten_command.replace(raw, marker)
    for marker, rewritten in placeholders.items():
        rewritten_command = rewritten_command.replace(marker, rewritten)
    try:
        os.makedirs(scratch_root, exist_ok=True)
    except OSError:
        pass
    return rewritten_command, replacements


def _enforce_workspace_cwd(exec_ctx: "Optional[ExecutionContext]", working_dir: Optional[str]) -> None:
    if exec_ctx is None or not working_dir:
        return
    root = getattr(exec_ctx, "workspace_root", None) or getattr(exec_ctx, "cwd", None)
    if not root:
        return
    if not _is_path_under(working_dir, root):
        raise ShellError(
            "working_dir escapes the active task workspace. "
            f"working_dir={os.path.abspath(os.path.expanduser(working_dir))}; "
            f"workspace_root={os.path.abspath(os.path.expanduser(root))}"
        )


# ── stdout / stderr noise squashing ───────────────────────────────────
# Progress bars (tqdm, model-shard loaders, `\r`-redrawn percent counters)
# carry near-zero semantic value per byte but add tens of kilobytes to the
# LLM context every time a script re-runs. In real failure cascades a single
# broken script can accumulate > 120 KB of ``Loading weights:`` tqdm output
# across retries, which then trips the provider's content moderator with an
# ``invalid_prompt`` rejection. These helpers collapse such blocks BEFORE
# the output reaches the agent.
#
# Strategy:
#   1. ``_collapse_cr_redraws`` keeps only the *last* segment between
#      consecutive ``\r`` carriage returns within a line — tqdm-on-tty
#      writes `0% → 1% → ... → 100%` to one line via CRs; we keep just
#      `100%`.
#   2. ``_squash_progress_runs`` detects runs of progress-bar-shaped lines
#      (Unicode block characters, percent-of-total counters, model-shard
#      loaders) and replaces each run with a single summary line.
#
# The functions are intentionally conservative: they only collapse lines
# that match strong heuristic patterns, so normal logs / Python tracebacks
# / dataset summaries pass through unchanged.

# Matches lines that look like a tqdm progress bar in any of its common
# rendered forms:
#   "Loading weights:  37%|███▋      | 124/339 [00:01<00:01, 111.34it/s]"
#   "  5%|▍         | 16/339 [00:00<00:07, 42.53it/s]"
#   "Steps: 100%|██████████| 1000/1000 [01:23<00:00, 12.0it/s]"
# Either Unicode block characters OR a `N/M [...]` rate suffix is enough.


# ── progress.json heartbeat ────────────────────────────────────────────
# A long-running orchestrator script (e.g. "evaluate 180 resumes")
# can drop a ``progress.json`` file in its workspace cwd and copanion
# will surface its contents to the WebUI as ``map_progress`` events
# while the script is still alive — no SDK or socket required.
#
# Accepted shapes (both rooted at the file's top level):
#   * single bar:  ``{"label": "resumes", "done": 42, "total": 180}``
#                  (optional ``eta_s`` field is forwarded as-is)
#   * multi bar:   ``[{"label": "resumes", "done": 42, "total": 180},
#                     {"label": "scoring", "done": 5,  "total": 180}]``
#
# Any other shape is ignored silently — the heartbeat is best-effort
# and must never break the underlying command.


class ExecuteCommandTool(BaseTool):
    """Execute a shell command."""

    # mutates shell state / filesystem; must serialize.
    is_destructive = False

    def __init__(self, timeout: int = 30, safe_mode: bool = True):
        """Initialize execute command tool.

        Args:
            timeout: Command timeout in seconds
            safe_mode: Enable safe mode (restrict dangerous commands)
        """
        self.timeout = timeout
        self.safe_mode = safe_mode
        self.dangerous_commands = [
            "rm",
            "rmdir",
            "mkfs",
            "dd",
            "format",
            "fdisk",
            "shutdown",
            "reboot",
            "halt",
            "poweroff",
        ]
        # Same-script repeat-failure detector. Tracks the last few
        # failed (signature, returncode) tuples so that when the SAME
        # script fails 3+ times consecutively (e.g. ``python
        # experiment.py --dataset X`` then ``--dataset Y`` then
        # ``--dataset Z`` — different args, same broken script), we can
        # inject an advisory telling the agent to stop iterating on
        # flags and read the stderr instead.
        self._recent_failures: list[tuple[str, int]] = []
        self._max_failure_window: int = 10
        # Hard cooldown threshold: once a signature has failed this many
        # times consecutively, the NEXT call with the same signature is
        # rejected outright (raises ShellError) rather than executed.
        # Pure-text advisories (``_stop_iterating_advisory``) tend to be
        # ignored once the agent is in a tight loop; the cooldown is the
        # enforcement layer that finally breaks the loop. After the
        # Three failures is enough evidence that another blind retry is
        # wasting turns; reject the fourth unless the agent has taken an
        # intervening diagnostic/fix action.
        self._cooldown_threshold: int = 3
        self._cooled_down_signatures: set[str] = set()
        self._cooldown_signature_versions: Dict[str, tuple[str, int, int] | None] = {}
        # Remember the most recent (command, output, error) for each
        # signature that failed, so the cooldown rejection can surface
        # the same ``[recovery hint]`` (e.g. extracted missing-package
        # name + install command) that the per-failure formatter
        # produced. Without this the cooldown message is generic and the
        # agent never sees the targeted remediation, leading to repeat
        # cooldown cycles on the same root cause (missing dependency,
        # ABI mismatch, etc.).
        self._last_failure_for_signature: Dict[str, tuple[str, str, str]] = {}

    @property
    def name(self) -> str:
        """Tool name."""
        return "execute_command"

    @property
    def description(self) -> str:
        """Tool description."""
        return (
            "Execute a shell command and return the output. "
            f"Default timeout is {self.timeout}s. Use the 'timeout' parameter "
            "for long-running operations like data preprocessing or package installation."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "command": create_string_property(description="Shell command to execute"),
                "timeout": create_integer_property(
                    description=(
                        f"Override the default timeout ({self.timeout}s) for this command. "
                        f"Max {MAX_TIMEOUT_OVERRIDE}s (5 hours). Use for known long-running "
                        "operations like data preprocessing, package installation, or model evaluation."
                    ),
                    minimum=1,
                    maximum=MAX_TIMEOUT_OVERRIDE,
                ),
                "closure_purpose": {
                    "type": "string",
                    "enum": [
                        "inspect_existing",
                        "repair_required",
                        "validate_required",
                        "export_required",
                        "finalize_required",
                    ],
                    "description": (
                        "Required only during soft time closure. Classifies "
                        "this command as bounded work needed to finish the "
                        "existing task; new discovery and experiments are not "
                        "valid purposes."
                    ),
                },
            },
            required=["command"],
        )

    def soft_time_closure_block_reason(
        self,
        tool_input: Dict[str, Any],
    ) -> Optional[str]:
        """Admit only declared, bounded shell work during soft closure."""

        allowed_purposes = {
            "inspect_existing",
            "repair_required",
            "validate_required",
            "export_required",
            "finalize_required",
        }
        purpose = str(tool_input.get("closure_purpose") or "").strip()
        if purpose not in allowed_purposes:
            return (
                "execute_command requires a valid closure_purpose for bounded "
                "inspection, required repair, validation, export, or finalization"
            )
        timeout = tool_input.get("timeout", self.timeout)
        try:
            timeout_seconds = int(timeout)
        except (TypeError, ValueError):
            return "execute_command has an invalid closure timeout"
        if timeout_seconds > 300:
            return "execute_command closure work is limited to 300 seconds"
        command = str(tool_input.get("command") or "").strip()
        if not command:
            return "execute_command requires a non-empty closure command"
        if re.search(r"(?:^|[\s;])&(?:\s|$)", command) or re.search(
            r"\b(?:nohup|setsid|disown)\b",
            command,
            flags=re.IGNORECASE,
        ):
            return "background or detached shell work is disabled during closure"
        if "$(" in command or "`" in command:
            return "shell command substitution is disabled during closure"
        if re.search(
            r"(?:https?|ftp)://|\b(?:requests\.(?:get|post)|urlopen)\s*\(",
            command,
            flags=re.IGNORECASE,
        ):
            return "network access is disabled during closure"

        segments = re.split(r"(?:&&|\|\||[;|\n])", command)
        for segment in segments:
            try:
                tokens = shlex.split(segment, posix=os.name != "nt")
            except ValueError:
                return "execute_command has invalid shell syntax"
            while tokens and (
                "=" in tokens[0]
                and not tokens[0].startswith(("=", "-"))
            ):
                tokens.pop(0)
            if not tokens:
                continue
            executable = Path(tokens[0]).name.casefold()
            if executable in {
                "bash", "builtin", "cmd", "command", "dash", "env", "eval",
                "exec", "fish", "nice", "powershell", "pwsh", "sh", "sudo",
                "time", "timeout", "xargs", "zsh",
            }:
                return "shell and eval wrappers are disabled during closure"
            if (
                executable.startswith("python")
                and len(tokens) >= 2
                and tokens[1] in {"-c", "-m"}
                and tokens[1:3] != ["-m", "pytest"]
            ):
                return "dynamic interpreter commands are disabled during closure"
            if (
                executable in {"node", "perl", "ruby"}
                and len(tokens) >= 2
                and tokens[1] in {"-e", "-E"}
            ):
                return "dynamic interpreter commands are disabled during closure"
            if executable in {
                "aria2c", "curl", "ftp", "nc", "ncat", "scp", "sftp",
                "ssh", "telnet", "wget",
            }:
                return "network commands are disabled during closure"
            if executable in {
                "apt", "apt-get", "brew", "conda", "dnf", "mamba", "npm",
                "pacman", "pip", "pip3", "pnpm", "yarn", "yum",
            }:
                return "package installation is disabled during closure"
            if executable == "uv" and tokens[1:2] == ["pip"]:
                return "package installation is disabled during closure"
            if (
                executable.startswith("python")
                and len(tokens) >= 3
                and tokens[1:3] == ["-m", "pip"]
            ):
                return "package installation is disabled during closure"
            if (
                executable == "git"
                and len(tokens) >= 2
                and tokens[1].casefold() in {
                    "clone", "fetch", "pull", "push", "remote", "submodule",
                }
            ):
                return "remote Git operations are disabled during closure"
        return None

    def _format_timeout_result(
        self,
        effective_timeout: int,
        command: str,
        run_cwd: Optional[str],
        log_path: Optional[Path],
    ) -> str:
        """Return a recovery-oriented timeout error for foreground commands."""
        locations: list[str] = []
        if run_cwd:
            locations.extend([
                os.path.join(run_cwd, "progress.json"),
                os.path.join(run_cwd, "results.jsonl"),
                os.path.join(run_cwd, "experiment", "progress.json"),
                os.path.join(run_cwd, "experiment", "results.jsonl"),
                os.path.join(run_cwd, "experiment", "run_log.txt"),
            ])
        if log_path is not None:
            locations.append(str(log_path))
        inspect_hint = (
            ", ".join(locations)
            if locations
            else "progress/results/log files in the command working directory"
        )
        return (
            f"Command timeout ({effective_timeout}s): {command}\n\n"
            "The foreground process tree was terminated after the timeout. "
            "Treat any partial outputs as incomplete until reconciled.\n\n"
            "[recovery hint]\n"
            f"- Inspect {inspect_hint} before deciding the stage is complete.\n"
            "- If progress.json reports done < total, or result rows are fewer than the planned "
            "matrix/jobs, resume only the missing cells instead of restarting completed work.\n"
            "- For long experiment matrices, dataset processing, or model evaluations, prefer "
            "`start_background_command` plus `wait_for_background_command` with a resumable script "
            "that atomically writes progress.json and appends durable results.\n"
            "- Do not proceed to result analysis until the experiment manifest/progress, logs, and "
            "results agree that the planned run finished."
        )

    @staticmethod
    def _command_signature(command: str) -> str:
        """Return a stable signature for ``command`` so that the same
        script invoked with different CLI args gets the same key.

        Strategy:
          1. Strip a leading ``cd <path> && `` prefix (very common idiom).
          2. Find the first token that looks like a script (``*.py``,
             ``*.sh``, ``*.tex``, ``*.js``, ``*.ts``, ``*.rb``).
          3. Return ``<first_verb> <script>`` if a script is found, else
             the first 2 non-flag tokens.
        """
        # Drop a leading directory hop, including Windows ``cd /d "C:\..."``.
        s = re.sub(
            r'^\s*cd\s+(?:/d\s+)?(?:"[^"]+"|\S+)\s*(?:&&|;)\s*',
            "",
            command,
            flags=re.IGNORECASE,
        ).strip()
        if not s:
            return command[:40]
        inline_py = re.match(
            r'''^\s*(?P<verb>"[^"]*python(?:\.exe)?"|\S*python(?:\.exe)?)(?:\s+-[\w]+)*\s+-c\s+(?P<quote>["'])(?P<code>.*)(?P=quote)\s*$''',
            s,
            flags=re.DOTALL,
        )
        if inline_py:
            code = inline_py.group("code")
            digest = hashlib.sha1(code.encode("utf-8", errors="ignore")).hexdigest()[:10]
            return f"{inline_py.group('verb')} -c {digest}"
        tokens = s.split()
        verb = tokens[0]
        script_idx = None
        script = None
        # Use the last script-like token in a compound shell command so
        # loop diagnostics point at the stage that actually failed. For
        # example, ``python - <<'PY' ... PY && xelatex paper.tex`` should
        # be signed as ``xelatex paper.tex``, not ``python paper.tex``.
        for i, tok in enumerate(tokens):
            clean = tok.strip("'\"")
            if re.search(r"\.(py|sh|tex|js|ts|rb|pl|R)$", clean):
                script_idx = i
                script = clean
        if script_idx is not None and script is not None:
            separator_idx = -1
            for i in range(script_idx - 1, -1, -1):
                if tokens[i] in {"&&", "||", ";", "|"}:
                    separator_idx = i
                    break
            verb = (
                tokens[separator_idx + 1]
                if separator_idx + 1 < len(tokens)
                else tokens[0]
            ).strip("'\"")
            return f"{verb} {script}"
        non_flag = [t for t in tokens if not t.startswith("-")]
        return " ".join(non_flag[:2]) if non_flag else verb

    @staticmethod
    def _document_build_timeout_cap(command: str) -> Optional[int]:
        """Return a conservative cap for foreground document compiles.

        This is intentionally a shell primitive, not a research-skill rule:
        TeX engines and similar document compilers are common general tools
        and can hang inside child converters. The agent can override the cap
        explicitly with the tool-level ``timeout`` argument when a longer
        foreground build is truly intended.
        """
        try:
            tokens = shlex.split(command, posix=True)
        except ValueError:
            tokens = command.split()
        for tok in tokens:
            name = Path(tok).name
            if name in DOCUMENT_BUILD_COMMANDS:
                return DOCUMENT_BUILD_TIMEOUT_CAP
        return None

    @staticmethod
    def _rewrite_windows_python_heredoc(command: str) -> str:
        """Rewrite ``python - <<'PY'`` snippets to temp scripts on Windows."""
        if os.name != "nt" or "<<" not in command:
            return command
        pattern = re.compile(
            r"(?P<pycmd>\"[^\"]*python(?:\.exe)?\"|\bpython(?:\.exe)?)"
            r"(?:\s+-[\w]+)*\s+-\s+<<\s*['\"]?"
            r"(?P<tag>[A-Za-z_][A-Za-z0-9_]*)['\"]?\s*\r?\n"
            r"(?P<body>.*?)\r?\n(?P=tag)\s*$",
            re.DOTALL,
        )
        match = pattern.search(command)
        if not match:
            return command
        tmp = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".py",
            prefix="copanion_heredoc_",
            delete=False,
        )
        with tmp:
            tmp.write(match.group("body"))
            tmp.write("\n")
        rewritten = (
            command[: match.start()]
            + f'{match.group("pycmd").strip()} "{tmp.name}"'
        )
        logger.info(f"Rewrote Windows Python heredoc to temp script: {tmp.name}")
        return rewritten

    @staticmethod
    def _rewrite_windows_python_multiline_c(command: str) -> str:
        """Rewrite ``python -c "..."`` snippets to temp scripts on Windows.

        Windows ``cmd.exe`` quote handling is fragile for quoted
        interpreter paths plus nested Python string literals. A command
        such as ``"C:\\...\\python.exe" -c "print('x')"`` can be parsed
        differently than the agent expects. Running a temp script keeps
        stdout/stderr and exit codes faithful without asking the model
        to learn Windows quoting rules.
        """
        if os.name != "nt" or " -c " not in command:
            return command
        start = re.search(
            r'(?P<launcher>(?P<pycmd>"[^"]*python(?:\.exe)?"|\bpython(?:\.exe)?)'
            r'(?:\s+-[\w]+)*)\s+-c\s+(?P<quote>["\'])',
            command,
            flags=re.IGNORECASE,
        )
        if not start:
            return command
        quote = start.group("quote")
        code_start = start.end()
        code_end = ExecuteCommandTool._matching_quote(command, code_start, quote)
        if code_end <= code_start:
            return command
        code = command[code_start:code_end]
        tmp = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".py",
            prefix="copanion_inline_",
            delete=False,
        )
        with tmp:
            tmp.write(code)
            tmp.write("\n")
        rewritten = (
            command[: start.start()]
            + f'{start.group("launcher").strip()} "{tmp.name}"'
            + command[code_end + 1 :]
        )
        logger.info(f"Rewrote Windows Python -c to temp script: {tmp.name}")
        return rewritten

    @staticmethod
    def _matching_quote(text: str, start: int, quote: str) -> int:
        escaped = False
        for idx in range(start, len(text)):
            ch = text[idx]
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == quote:
                return idx
        return -1

    @staticmethod
    def _windows_python_exec_args(command: str) -> Optional[list[str]]:
        """Return argv for simple Windows Python script commands.

        After rewriting ``python -c`` to a temp script, route the simple
        ``python script.py [args...]`` shape through
        ``create_subprocess_exec`` to avoid another round of ``cmd.exe``
        quoting.
        """
        if os.name != "nt":
            return None
        match = re.match(
            r'^\s*(?P<pycmd>"[^"]*python(?:\.exe)?"|\S*python(?:\.exe)?)'
            r'\s+(?P<script>"[^"]+\.py"|[^\s"]+\.py)(?P<rest>.*)$',
            command,
            flags=re.IGNORECASE,
        )
        if not match:
            return None
        pycmd = match.group("pycmd").strip().strip('"')
        script = match.group("script").strip().strip('"')
        rest = (match.group("rest") or "").strip()
        if rest and ExecuteCommandTool._contains_shell_operator(rest):
            return None
        args = [pycmd, script]
        if rest:
            try:
                args.extend(shlex.split(rest, posix=False))
            except ValueError:
                return None
        return args

    @staticmethod
    def _contains_shell_operator(text: str) -> bool:
        try:
            lexer = shlex.shlex(text, posix=False, punctuation_chars=";&|<>")
            lexer.whitespace_split = True
            tokens = list(lexer)
        except (TypeError, ValueError):
            tokens = re.findall(r"&&|\|\||[;&|<>]", text)
        return any(tok in {"&&", "||", ";", "&", "|", "<", ">"} for tok in tokens)

    def _record_failure(
        self,
        signature: str,
        returncode: int,
        *,
        command: Optional[str] = None,
        output: Optional[str] = None,
        error: Optional[str] = None,
    ) -> int:
        """Append a failure to the rolling window and return the count
        of CONSECUTIVE failures (from the tail) for this signature.

        When the consecutive count reaches ``_cooldown_threshold``, the
        signature is also added to ``_cooled_down_signatures`` so the
        next same-signature call is rejected by ``_check_cooldown``.

        ``command`` / ``output`` / ``error`` are stashed so that a
        later cooldown rejection can re-derive the ``[recovery hint]``
        for the same signature without needing to re-run the script.
        """
        self._recent_failures.append((signature, returncode))
        if len(self._recent_failures) > self._max_failure_window:
            self._recent_failures = self._recent_failures[-self._max_failure_window:]
        if command is not None:
            # Cap each blob to keep memory bounded even if the agent
            # invokes thousands of failing commands in one session.
            self._last_failure_for_signature[signature] = (
                command,
                (output or "")[-4000:],
                (error or "")[-4000:],
            )
        # Count consecutive same-signature failures from the tail.
        n = 0
        for sig, _ in reversed(self._recent_failures):
            if sig == signature:
                n += 1
            else:
                break
        if n >= self._cooldown_threshold:
            self._cooled_down_signatures.add(signature)
            if command is not None:
                self._cooldown_signature_versions[signature] = (
                    self._script_version_for_command(command)
                )
        return n

    def _record_success(self, signature: str) -> None:
        """A successful run of ``signature`` resets its failure streak —
        we keep other signatures intact in the window. Any successful
        shell command also counts as an intervening diagnostic/fix action
        after a cooldown rejection, so cooldowns are cleared globally."""
        self._recent_failures = [
            (s, c) for (s, c) in self._recent_failures if s != signature
        ]
        self._cooled_down_signatures.clear()
        self._cooldown_signature_versions.clear()
        self._last_failure_for_signature.pop(signature, None)

    @staticmethod
    def _script_version_for_command(command: str) -> tuple[str, int, int] | None:
        """Best-effort identity for the script a shell command runs.

        The cooldown guard should allow a same-signature retry after the
        script has actually changed, even if no successful shell command
        happened in between (for example, after a write_file edit).
        """
        cwd: Optional[str] = None
        match = re.match(
            r'^\s*cd\s+(?:/d\s+)?(?P<path>"[^"]+"|\'[^\']+\'|\S+)\s*(?:&&|;)\s*(?P<rest>.*)$',
            command,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if match:
            cwd = match.group("path").strip("'\"")
            command = match.group("rest")
        try:
            tokens = shlex.split(command, posix=True)
        except ValueError:
            tokens = command.split()
        script: Optional[str] = None
        for tok in tokens:
            clean = tok.strip("'\"")
            if re.search(r"\.(py|sh|tex|js|ts|rb|pl|R)$", clean):
                script = clean
        if not script:
            return None
        path = Path(script)
        if not path.is_absolute() and cwd:
            path = Path(cwd) / path
        try:
            stat = path.stat()
        except OSError:
            return None
        return (str(path.resolve()), int(stat.st_mtime_ns), int(stat.st_size))

    @staticmethod
    def _strip_leading_cd(command: str) -> tuple[Optional[str], str]:
        match = re.match(
            r'^\s*cd\s+(?:/d\s+)?(?P<path>"[^"]+"|\'[^\']+\'|\S+)\s*'
            r'(?:&&|;|\r?\n)\s*(?P<rest>.*)$',
            command,
            flags=re.IGNORECASE | re.DOTALL,
        )
        if not match:
            return None, command
        return match.group("path").strip("'\""), match.group("rest")

    @staticmethod
    def _heredoc_marker(line: str) -> Optional[tuple[str, bool]]:
        try:
            lexer = shlex.shlex(line, posix=True, punctuation_chars="<")
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            return None
        for index, token in enumerate(tokens):
            if token != "<<" or index + 1 >= len(tokens):
                continue
            delimiter = tokens[index + 1]
            strip_tabs = False
            if delimiter == "-" and index + 2 < len(tokens):
                delimiter = tokens[index + 2]
                strip_tabs = True
            elif delimiter.startswith("-"):
                delimiter = delimiter[1:]
                strip_tabs = True
            return (delimiter, strip_tabs) if delimiter else None
        return None

    @staticmethod
    def _without_heredoc_bodies(command: str) -> str:
        """Remove heredoc payloads while preserving later shell commands."""
        output: list[str] = []
        delimiter: Optional[str] = None
        strip_tabs = False
        for line in command.splitlines(keepends=True):
            if delimiter is not None:
                candidate = line.rstrip("\r\n")
                if strip_tabs:
                    candidate = candidate.lstrip("\t")
                if candidate == delimiter:
                    delimiter = None
                output.append("\n" if line.endswith(("\n", "\r")) else "")
                continue

            output.append(line)
            marker = ExecuteCommandTool._heredoc_marker(line)
            if marker:
                delimiter, strip_tabs = marker
        return "".join(output)

    @staticmethod
    def _command_segments(command: str) -> list[list[str]]:
        command = ExecuteCommandTool._without_heredoc_bodies(command)
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>\n")
            lexer.whitespace = " \t\r"
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            tokens = command.split()
        command_separators = {"&&", "||", ";", "|", "&", "\n"}
        segment: list[str] = []
        segments: list[list[str]] = []
        for token in tokens:
            if token in command_separators or token.strip("\n") == "":
                if segment:
                    segments.append(segment)
                segment = []
            else:
                segment.append(token)
        if segment:
            segments.append(segment)
        return segments

    @classmethod
    def _segments_with_cwd(
        cls,
        command: str,
        run_cwd: Optional[str],
    ) -> list[tuple[list[str], Path]]:
        base = Path(run_cwd or os.getcwd()).expanduser()
        cd_cwd, rest = cls._strip_leading_cd(command)
        cwd = cls._resolve_command_path(cd_cwd, base) if cd_cwd else base
        contexts: list[tuple[list[str], Path]] = []
        for segment in cls._command_segments(rest):
            clean = [token.strip("'\"") for token in segment]
            if clean and clean[0].lower() == "cd":
                path_index = 2 if len(clean) > 2 and clean[1].lower() in {"--", "/d"} else 1
                if path_index < len(clean):
                    cwd = cls._resolve_command_path(clean[path_index], cwd)
                continue
            contexts.append((segment, cwd))
        return contexts

    @staticmethod
    def _resolve_command_path(value: str, cwd: Path) -> Path:
        path = Path(value).expanduser()
        return path if path.is_absolute() else cwd / path

    @staticmethod
    def _append_unique_path(paths: list[Path], path: Path) -> None:
        if path not in paths:
            paths.append(path)

    @staticmethod
    def _module_launcher_candidates(module_name: str, roots: list[Path]) -> list[Path]:
        """Return likely file paths for ``python -m module`` launches."""
        module_name = module_name.strip().strip("'\"")
        if not module_name or module_name.startswith("-"):
            return []
        parts = [part for part in module_name.split(".") if part]
        if not parts:
            return []
        candidates: list[Path] = []
        for root in roots:
            module_path = root.joinpath(*parts)
            candidates.extend((module_path.with_suffix(".py"), module_path / "__main__.py"))
        return candidates

    @staticmethod
    def _python_module_roots(segment: list[str], python_index: int, cwd: Path) -> list[Path]:
        roots = [cwd]
        for token in segment[:python_index]:
            clean = token.strip("'\"")
            if not clean.startswith("PYTHONPATH="):
                continue
            for value in clean.partition("=")[2].split(os.pathsep):
                if not value or "$" in value:
                    continue
                path = Path(value).expanduser()
                root = path if path.is_absolute() else cwd / path
                if root not in roots:
                    roots.append(root)
        return roots

    @staticmethod
    def _shell_c_payloads(segment: list[str]) -> list[str]:
        """Return command strings passed to shell ``-c`` style options."""
        if not segment:
            return []
        shell_names = {"bash", "sh", "zsh", "dash"}
        payloads: list[str] = []
        for idx, token in enumerate(segment):
            name = Path(token.strip("'\"")).name.lower()
            if name not in shell_names:
                continue
            opt_idx = idx + 1
            while opt_idx < len(segment):
                opt = segment[opt_idx].strip("'\"")
                if not opt.startswith("-"):
                    break
                if opt in {"-c", "--command"} or (
                    not opt.startswith("--") and "c" in opt[1:]
                ):
                    if opt_idx + 1 < len(segment):
                        payloads.append(segment[opt_idx + 1])
                    break
                if opt in {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"} and opt_idx + 1 < len(segment):
                    opt_idx += 2
                    continue
                opt_idx += 1
        return payloads

    @classmethod
    def _python_scripts_for_command(
        cls,
        command: str,
        run_cwd: Optional[str],
        *,
        _depth: int = 0,
    ) -> list[Path]:
        """Return Python script paths that a shell command directly runs.

        This intentionally stays conservative: it only identifies explicit
        ``*.py`` script arguments in Python invocations, including wrappers
        such as ``conda run -n env python script.py``. Inline ``python -c``
        snippets, package/module execution, and non-Python commands are left
        alone.
        """
        scripts: list[Path] = []

        for segment, cwd in cls._segments_with_cwd(command, run_cwd):
            if _depth < 3:
                for payload in cls._shell_c_payloads(segment):
                    for script in cls._python_scripts_for_command(
                        payload,
                        str(cwd),
                        _depth=_depth + 1,
                    ):
                        cls._append_unique_path(scripts, script)
            saw_python = False
            skip_next = False
            for idx, token in enumerate(segment):
                name = Path(token.strip("'\"")).name.lower()
                if re.fullmatch(r"python(?:\d+(?:\.\d+)?)?(?:\.exe)?", name):
                    saw_python = True
                    continue
                if not saw_python:
                    continue
                clean = token.strip("'\"")
                if skip_next:
                    skip_next = False
                    continue
                if clean in {">", ">>", "2>", "2>>"}:
                    skip_next = True
                    continue
                if clean in {"<<", "<<-"}:
                    break
                if clean == "-" or re.match(r"^-[bBdEhiIOqRsSuvV]*c", clean):
                    break
                if clean == "-m" and idx + 1 < len(segment):
                    roots = cls._python_module_roots(segment, idx, cwd)
                    for path in cls._module_launcher_candidates(segment[idx + 1], roots):
                        cls._append_unique_path(scripts, path)
                    break
                if clean in {"-W", "-X", "--check-hash-based-pycs"}:
                    skip_next = True
                    continue
                if clean.startswith("-") and clean != "<":
                    continue
                if clean.endswith(".py"):
                    path = Path(clean).expanduser()
                    if not path.is_absolute():
                        path = cwd / path
                    cls._append_unique_path(scripts, path)
                    break
        return scripts

    @classmethod
    def _direct_scripts_for_command(
        cls,
        command: str,
        run_cwd: Optional[str],
        *,
        _depth: int = 0,
    ) -> list[Path]:
        """Return direct Python or shell launcher scripts in a command."""
        scripts = cls._python_scripts_for_command(command, run_cwd, _depth=_depth)

        shell_names = {"bash", "sh", "zsh", "dash"}
        for segment, cwd in cls._segments_with_cwd(command, run_cwd):
            if _depth < 3:
                for payload in cls._shell_c_payloads(segment):
                    for script in cls._direct_scripts_for_command(
                        payload,
                        str(cwd),
                        _depth=_depth + 1,
                    ):
                        cls._append_unique_path(scripts, script)
            for idx, token in enumerate(segment):
                clean = token.strip("'\"")
                name = Path(clean).name.lower()
                candidate: Optional[str] = None
                if clean.endswith((".sh", ".bash")):
                    candidate = clean
                elif name in shell_names and idx + 1 < len(segment):
                    next_clean = segment[idx + 1].strip("'\"")
                    if next_clean.endswith((".sh", ".bash")):
                        candidate = next_clean
                if not candidate:
                    continue
                path = Path(candidate).expanduser()
                if not path.is_absolute():
                    path = cwd / path
                cls._append_unique_path(scripts, path)
                break
        return scripts

    @staticmethod
    def _file_matches_validation_fingerprint(entry: Dict[str, Any]) -> bool:
        try:
            path = Path(str(entry.get("path", "")))
            stat = path.stat()
            if int(entry.get("mtime_ns", -1)) != int(stat.st_mtime_ns):
                return False
            if int(entry.get("size", -1)) != int(stat.st_size):
                return False
            expected_sha = entry.get("sha1")
            if expected_sha:
                actual_sha = hashlib.sha1(path.read_bytes()).hexdigest()
                if actual_sha != expected_sha:
                    return False
            return True
        except Exception:
            return False

    @classmethod
    def _validation_state_for_script(cls, script: Path) -> Optional[Dict[str, Any]]:
        """Find the nearest validation marker covering ``script``."""
        try:
            script = script.resolve()
        except OSError:
            return None
        for parent in [script.parent, *script.parents]:
            marker = parent / _VALIDATION_STATE_FILE
            if not marker.exists():
                continue
            try:
                state = json.loads(marker.read_text(encoding="utf-8"))
            except Exception:
                continue
            root = Path(str(state.get("root") or parent)).expanduser()
            try:
                script.relative_to(root.resolve())
            except Exception:
                continue
            state = dict(state)
            state["_marker_path"] = str(marker)
            return state
        return None

    @classmethod
    def _validation_state_matches_current_files(cls, state: Dict[str, Any]) -> bool:
        files = state.get("files") or []
        if not files:
            return False
        return all(
            isinstance(entry, dict)
            and cls._file_matches_validation_fingerprint(entry)
            for entry in files
        )

    @staticmethod
    def _script_requires_experiment_validation(script: Path) -> bool:
        """Return True for launchers that are clearly experiment execution.

        The shell tool is general-purpose, so commands like ``python demo.py``
        should not need an experiment validator marker. Auto-research
        experiment launchers, however, usually live under an ``experiment`` /
        ``experiments`` directory or use conventional names such as
        ``experiment.py`` and ``run_matrix.sh``. Those launchers must be
        validated before execution even when no marker exists yet.
        """
        try:
            resolved = script.expanduser().resolve()
        except OSError:
            resolved = script.expanduser()
        parts = {part.lower() for part in resolved.parts}
        if parts & {"experiment", "experiments"}:
            return True
        name = resolved.name.lower()
        return bool(
            re.fullmatch(
                r"(?:experiment|run_matrix|run_experiment|run_sweep|"
                r"sweep|benchmark|evaluate|eval|ablation|launcher)"
                r"(?:[_-].*)?\.(?:py|sh|bash)",
                name,
            )
        )

    def _check_validation_gate(
        self,
        command: str,
        run_cwd: Optional[str],
    ) -> list[dict[str, Any]]:
        """Require current validation and return validated experiment launches."""
        validated_launches: list[dict[str, Any]] = []
        for script in self._direct_scripts_for_command(command, run_cwd):
            state = self._validation_state_for_script(script)
            if not state:
                if self._script_requires_experiment_validation(script):
                    raise ShellError(
                        "VALIDATION GATE: this command would execute an "
                        "experiment launcher that has not been validated.\n\n"
                        f"Blocked command: {command}\n"
                        f"Script: {script}\n\n"
                        "Run validate_experiment_code on the full experiment "
                        "directory before executing this launcher."
                    )
                continue
            matches = self._validation_state_matches_current_files(state)
            if state.get("status") == "passed" and matches:
                if self._script_requires_experiment_validation(script):
                    validated_launches.append({
                        "script": str(script),
                        "state": state,
                    })
                continue
            errors = state.get("errors") or []
            error_preview = "\n".join(f"  - {err}" for err in errors[:5])
            if not error_preview:
                error_preview = "  - validation is stale or did not record summarized errors"
            status = state.get("status") or "unknown"
            freshness = "current" if matches else "stale"
            raise ShellError(
                "VALIDATION GATE: this command would execute experiment code "
                "without a current passing validate_experiment_code marker.\n\n"
                f"Blocked command: {command}\n"
                f"Validated root: {state.get('root')}\n"
                f"Script: {script}\n\n"
                f"Latest validation status: {status} ({freshness} fingerprints).\n"
                "Fix any errors, then run validate_experiment_code on the full "
                "experiment directory again before executing this launcher. "
                "Recent validation details:\n"
                f"{error_preview}"
            )
        return validated_launches

    @staticmethod
    def _stable_validation_state_sha1(state: Dict[str, Any]) -> str:
        payload = {
            key: value
            for key, value in state.items()
            if key not in {"_marker_path"}
        }
        encoded = json.dumps(
            payload,
            sort_keys=True,
            ensure_ascii=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8", errors="replace")
        return hashlib.sha1(encoded).hexdigest()

    def _write_experiment_run_receipts(
        self,
        *,
        command: str,
        run_cwd: Optional[str],
        launches: list[dict[str, Any]],
        exit_code: int,
        log_path: Optional["Path"],
    ) -> None:
        """Persist a fresh receipt for validated experiment launcher runs.

        Completion validators use this as provenance evidence that the
        stage's executable path actually ran after validation, rather than
        accepting hand-written result files alone.
        """
        if exit_code != 0 or not launches:
            return
        executed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for launch in launches:
            script = Path(str(launch.get("script") or "")).expanduser()
            state = launch.get("state") if isinstance(launch.get("state"), dict) else {}
            root_value = state.get("root") or script.parent
            root = Path(str(root_value)).expanduser()
            try:
                root.mkdir(parents=True, exist_ok=True)
            except OSError:
                continue
            receipt = {
                "kind": "copanion_experiment_run_receipt",
                "version": 1,
                "command": command,
                "cwd": run_cwd or os.getcwd(),
                "script": str(script),
                "validation_root": str(root),
                "validation_marker": str(state.get("_marker_path") or root / _VALIDATION_STATE_FILE),
                "validation_state_sha1": self._stable_validation_state_sha1(state),
                "validation_status": state.get("status"),
                "exit_code": exit_code,
                "executed_at": executed_at,
                "log_path": str(log_path) if log_path is not None else "",
            }
            try:
                path = root / _EXPERIMENT_RUN_RECEIPT_FILE
                path.write_text(
                    json.dumps(receipt, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
            except OSError:
                logger.debug(f"Failed to write experiment run receipt in {root}")

    def _check_cooldown(self, command: str) -> None:
        """If ``command``'s signature is in cooldown, raise ShellError
        WITHOUT executing the command. The cooldown is cleared only after
        an intervening successful shell command or after the script behind
        the command changes on disk.

        This keeps the guard general: it does not know how to fix a
        dataset, package, path, compiler, or test failure, but it can stop
        repeated execution of an unchanged failing artifact.
        """
        signature = self._command_signature(command)
        if signature not in self._cooled_down_signatures:
            return
        current_version = self._script_version_for_command(command)
        previous_version = self._cooldown_signature_versions.get(signature)
        if previous_version is not None and current_version != previous_version:
            self._cooled_down_signatures.discard(signature)
            self._cooldown_signature_versions.pop(signature, None)
            self._recent_failures = [
                (s, c) for (s, c) in self._recent_failures if s != signature
            ]
            return
        # If the most recent failure carried an extractable recovery
        # hint (e.g. ``ModuleNotFoundError`` → ``pip install <pkg>``),
        # surface it at the TOP of the cooldown rejection so the agent
        # sees the targeted fix immediately. The generic loop-breaker
        # advice below is still useful as a fallback, but the recovery
        # hint is what unlocks progress when the root cause is a
        # missing dependency or ABI mismatch.
        recovery_prefix = ""
        last_failure = self._last_failure_for_signature.pop(signature, None)
        if last_failure is not None:
            last_cmd, last_out, last_err = last_failure
            try:
                hint = self._missing_import_recovery_hint(
                    last_cmd, last_out, last_err
                )
            except Exception:
                hint = ""
            if hint:
                recovery_prefix = f"{hint}\n\n"
        raise ShellError(
            f"{recovery_prefix}"
            f"COMMAND IN COOLDOWN: signature `{signature}` failed "
            f"{self._cooldown_threshold}+ consecutive times. This call is "
            f"REJECTED without execution.\n\n"
            f"You are in a loop. Iterating on CLI flags / args is the "
            f"wrong strategy when the root cause is somewhere else. Before "
            f"retrying this same command, do AT LEAST ONE of:\n"
            f"  1. ``read_file`` the script and trace the failure path "
            f"manually.\n"
            f"  2. ``read_file`` the most recent stderr output above and "
            f"identify what the failure ACTUALLY says (often it's a "
            f"missing data file, a wrong path, or an environment "
            f"problem — not a CLI-flag problem).\n"
            f"  3. Run a DIFFERENT command first to gather diagnostic "
            f"info (``ls``, ``cat``, ``which python``, ``env | grep …``).\n"
            f"  4. Use ``plan_task`` to revise your approach if the "
            f"current path is genuinely blocked.\n\n"
            f"The next attempt to run signature `{signature}` IS allowed "
            f"after you run a different successful diagnostic/fix command "
            f"or modify the script behind this command. If it fails again, "
            f"the same cooldown rule applies."
        )

    @staticmethod
    def _stop_iterating_advisory(signature: str, n_failures: int) -> str:
        """Strong, agent-facing message that the LLM has to read."""
        return (
            f"\n\n⚠️  STOP-AND-READ-STDERR (this command's signature `{signature}` "
            f"has now FAILED {n_failures} consecutive times in this session).\n\n"
            f"You are looping. Iterating on CLI flags / args is the wrong "
            f"strategy when the script itself is broken. Before retrying, "
            f"do EXACTLY ONE of these:\n"
            f"  1. READ the stderr above carefully and identify the root "
            f"cause (missing import? syntax error? missing data file? wrong "
            f"path? wrong env? Python version mismatch?).\n"
            f"  2. Use ``read_file`` to inspect the script and verify it "
            f"matches the failure mode in the stderr.\n"
            f"  3. FIX the script (or the environment) and re-run ONCE.\n\n"
            f"If you cannot determine the root cause from the stderr alone, "
            f"add ``2>&1 | tail -60`` to the command on the next attempt to "
            f"capture more output, OR run the script with ``-v`` / debug "
            f"flags. Do NOT retry with a different ``--dataset`` / "
            f"``--model`` / ``--max_examples`` until you understand WHY it "
            f"failed."
        )

    @staticmethod
    def _verbatim_cap_bytes() -> int:
        """Return the size threshold (in bytes) below which a successful
        command's stdout+stderr is returned verbatim to the agent.

        Above this threshold the agent gets a structured summary plus a
        path to the full output on disk. Configurable via the setting
        ``execute_command_verbatim_cap_bytes`` (default 8192). Resolved
        lazily so tests overriding ``get_settings`` take effect.
        """
        try:
            from copanion.utils.config import get_settings
            return int(
                getattr(get_settings(), "execute_command_verbatim_cap_bytes", 8192)
            )
        except Exception:
            return 8192

    def _format_success_result(
        self,
        output: str,
        error: str,
        log_path: "Optional[Path]",
    ) -> str:
        """Build the agent-facing result for a successful (exit code 0)
        command.

        Small total output (≤ ``_verbatim_cap_bytes``) passes through
        verbatim — this is the common case for lightweight commands
        like ``cat``, ``ls``, ``grep``, ``jq``, ``which``, ``--version``
        checks, where the bytes themselves ARE the answer.

        Larger total output collapses to a structured summary with byte
        / line counts, a link to the on-disk full log, and the last 20
        lines of stdout (where the success signal usually lives). The
        agent can ``read_file(log_path)`` if it needs more.
        """
        total = len(output) + len(error)
        if total <= self._verbatim_cap_bytes():
            # Lightweight command — return verbatim. ``cat foo.py``,
            # ``ls -la``, ``grep -n TODO``, etc. all land here.
            return output.strip() if output else "Command executed successfully"

        # Heavy command — structured summary.
        out_lines = output.splitlines()
        tail_n = 20
        tail = out_lines[-tail_n:] if out_lines else []
        tail_text = "\n".join(tail)

        parts: list[str] = ["exit_code: 0"]
        parts.append(f"stdout: {len(output):,} bytes, {len(out_lines):,} lines")
        if error:
            err_lines = error.splitlines()
            parts.append(f"stderr: {len(error):,} bytes, {len(err_lines):,} lines")
        if log_path is not None:
            parts.append(
                f"full raw output saved at: {log_path} "
                f"(use read_file if you need to inspect more)"
            )
        if tail:
            parts.append("")
            parts.append(f"last {len(tail)} line(s) of stdout:")
            parts.append(tail_text)
        return "\n".join(parts)

    def _format_failure_result(
        self,
        output: str,
        error: str,
        returncode: int,
        advisory: str,
        log_path: "Optional[Path]",
        command: str = "",
    ) -> str:
        """Build the agent-facing result for a non-zero exit. Always
        preserves the most actionable failure signal (the last Python
        traceback when one is present), since the agent's next action
        depends on understanding what broke.

        Compared to the success path, this NEVER squashes to a tiny
        summary — failure information IS the value here. We do still
        cap raw stderr at ``_verbatim_cap_bytes`` for the no-traceback
        fallback to prevent runaway noise (a script that prints 200 KB
        of warnings then exits 1).
        """
        if error:
            # Prioritize the last Python traceback if there is one —
            # it carries the actionable failure signal.
            lines = error.rstrip().split("\n")
            last_tb_start = -1
            for i in range(len(lines) - 1, -1, -1):
                if "Traceback (most recent call last):" in lines[i]:
                    last_tb_start = i
                    break
            if last_tb_start >= 0:
                traceback_section = "\n".join(lines[last_tb_start:])
                if last_tb_start > 20:
                    earlier_count = min(last_tb_start, 20)
                    body = (
                        f"Error (key traceback shown first):\n{traceback_section}"
                        f"\n\n--- Earlier stderr (first {earlier_count} of "
                        f"{last_tb_start} lines) ---\n"
                        + "\n".join(lines[:earlier_count])
                    )
                else:
                    body = (
                        f"Error (traceback highlighted):\n{traceback_section}"
                        f"\n\n--- Full stderr ---\n"
                        + "\n".join(lines[:last_tb_start])
                    )
            else:
                # No traceback found. Cap raw stderr so a noisy non-
                # Python failure doesn't blow up the context. Prefer the
                # TAIL of stderr — that's where the failure usually
                # lives, while the head is typically warm-up warnings.
                cap = self._verbatim_cap_bytes()
                if len(error) > cap:
                    body = (
                        f"Error (stderr tail, last {cap:,} of "
                        f"{len(error):,} chars):\n{error[-cap:]}"
                    )
                else:
                    body = f"Error: {error}"
        else:
            body = f"Command failed with code {returncode}"
            if output:
                cap = self._verbatim_cap_bytes()
                shown = output[-cap:] if len(output) > cap else output
                label = (
                    f"stdout tail, last {cap:,} of {len(output):,} chars"
                    if len(output) > cap
                    else "stdout"
                )
                body += f"\n\n--- {label} ---\n{shown}"

        if not body.startswith(f"Command failed with code {returncode}"):
            body = f"Command failed with code {returncode}\n\n{body}"

        if log_path is not None:
            body += (
                f"\n\n[full raw output saved at: {log_path} "
                f"— use read_file for more context if the tail above "
                f"isn't enough]"
            )
        recovery = self._missing_import_recovery_hint(command, output, error)
        if recovery:
            body = f"{recovery}\n\n{body}"
        return body + advisory

    @staticmethod
    def _missing_import_recovery_hint(
        command: str, output: str, error: str
    ) -> str:
        """Detect ``ModuleNotFoundError`` / ``ImportError`` in failed
        command output and return a strong, actionable recovery hint
        \u2014 or an empty string when no such error is present.

        Re-running the same Python / ``conda run`` invocation after a
        ``ModuleNotFoundError`` cannot possibly succeed: the missing
        package is missing in the target environment, not in the
        command's arguments. Agents that don't notice this end up in
        a many-attempt retry loop with slightly different ``--flags``,
        never installing the package. This helper prepends a single
        line at the top of the failure body so the recovery action is
        unambiguous, generic, and visible above any traceback.
        """
        import re as _re

        combined = f"{error or ''}\n{output or ''}"
        if "ModuleNotFoundError" not in combined and "ImportError" not in combined:
            return ""

        pkgs: list[str] = []
        seen: set[str] = set()
        symbol_imports: list[tuple[str, str]] = []
        # ``ModuleNotFoundError: No module named 'X'`` is the canonical form.
        for m in _re.finditer(
            r"ModuleNotFoundError:\s*No module named ['\"]([\w\.\-]+)['\"]",
            combined,
        ):
            name = m.group(1).split(".")[0]
            if name and name not in seen:
                seen.add(name)
                pkgs.append(name)
        # ``ImportError: cannot import name 'X' from 'pkg'`` means the
        # module imported successfully but did not expose the requested
        # symbol. Treating it as a missing package sends the agent into
        # pointless reinstall loops; the next action should inspect the
        # installed module API/version or fix the import path.
        for m in _re.finditer(
            r"ImportError:\s*cannot import name ['\"]([\w\.\-]+)['\"] from ['\"]([\w\.\-]+)['\"]",
            combined,
        ):
            symbol_imports.append((m.group(1), m.group(2)))

        if not pkgs:
            if symbol_imports:
                details = ", ".join(
                    f"{symbol} from {module}"
                    for symbol, module in symbol_imports[:3]
                )
                return (
                    "[recovery hint] Python raised an ImportError for an "
                    f"installed module API mismatch: cannot import {details}. "
                    "Re-running or reinstalling the same package may not fix "
                    "this. Inspect the installed module in the TARGET "
                    "environment (for example with ``python -c 'import "
                    "<module>; print(dir(<module>))'``), check its version "
                    "or documentation, and update the import path/API usage "
                    "before retrying."
                )
            # ImportError without an extractable name (e.g. ``undefined
            # symbol`` ABI mismatch) \u2014 hint at force-reinstall instead
            # of arg-iteration.
            if "ImportError" in combined:
                return (
                    "[recovery hint] An ImportError was raised. Re-running "
                    "the same command will fail the same way. Inspect the "
                    "stderr below and either ``pip install --force-reinstall`` "
                    "the broken package in the TARGET environment or fix the "
                    "import path \u2014 do NOT retry the same invocation."
                )
            return ""

        # Try to surface the target environment from the failing command
        # so the install suggestion is concrete (right ``conda run -n/-p …``
        # / right python). Best-effort \u2014 fall back to a generic phrasing
        # when the prefix isn't recognizable.
        install_prefix: str | None = None
        try:
            command_parts = shlex.split(command or "", posix=os.name != "nt")
        except ValueError:
            command_parts = []
        def quote_command_part(part: str) -> str:
            if os.name == "nt":
                if '"' in part:
                    return subprocess.list2cmdline([part])
                return f'"{part.replace("%", "%%")}"'
            return shlex.quote(part)

        conda_index = next(
            (
                index for index, part in enumerate(command_parts)
                if os.path.basename(part.strip('"\'')) in {"conda", "conda.exe"}
            ),
            None,
        )
        if conda_index is not None and "run" in command_parts[conda_index + 1:]:
            conda_command = quote_command_part(
                command_parts[conda_index].strip('"\'')
            )
            run_index = command_parts.index("run", conda_index + 1)
            python_index = next(
                (
                    index for index in range(run_index + 1, len(command_parts))
                    if os.path.basename(command_parts[index].strip('"\''))
                    in {"python", "python.exe", "python3"}
                ),
                len(command_parts),
            )
            resolved_python = (
                command_parts[python_index].strip('"\'')
                if python_index < len(command_parts)
                else ""
            )
            conda_run_parts = command_parts[run_index + 1:python_index]
            for flag in ("-p", "--prefix", "-n", "--name"):
                if flag not in conda_run_parts:
                    continue
                relative_index = conda_run_parts.index(flag)
                if relative_index + 1 >= len(conda_run_parts):
                    continue
                index = run_index + 1 + relative_index
                target = quote_command_part(
                    command_parts[index + 1].strip('"\'')
                )
                uv = shutil.which("uv")
                if uv and os.path.isabs(resolved_python):
                    install_prefix = (
                        f"{quote_command_part(uv)} pip install --python "
                        f"{quote_command_part(resolved_python)}"
                    )
                elif flag in {"-n", "--name"}:
                    install_prefix = (
                        f"{conda_command} run {flag} {target} pip install"
                    )
                else:
                    install_prefix = (
                        f"{conda_command} run {flag} {target} "
                        "--no-capture-output "
                        "python -m pip install"
                    )
                break
        if install_prefix is None:
            py_match = _re.search(
                r"((?:[\"']?[/\\][\w\.\-/\\ ]+?[\"']?|python[\w.]*))\s+(?:-u\s+)?(?:-m\s+\S+|\S+\.py)",
                command or "",
            )
            if py_match:
                py = py_match.group(1).strip().strip("\"'")
                uv = shutil.which("uv")
                if uv and os.path.isabs(py):
                    install_prefix = (
                        f"{quote_command_part(uv)} pip install --python "
                        f"{quote_command_part(py)}"
                    )
                else:
                    install_prefix = f"{quote_command_part(py)} -m pip install"

        pkg_list = " ".join(pkgs)
        if install_prefix:
            install_cmd = f"{install_prefix} {pkg_list}"
        else:
            install_cmd = (
                f"<PYTHON_CMD> -m pip install {pkg_list}  "
                f"# substitute the same interpreter / env the failing command used"
            )
        return (
            f"[recovery hint] Missing Python package(s): {', '.join(pkgs)}. "
            f"Retrying the same command will fail identically \u2014 the package "
            f"is absent from the TARGET environment, not a CLI-flag problem. "
            f"Install first, then retry. Suggested command:\n"
            f"    {install_cmd}"
        )

    def _is_safe_command(self, command: str) -> bool:
        """Check if command is safe to execute.

        Args:
            command: Command to check

        Returns:
            True if command is safe
        """
        if not self.safe_mode:
            return True

        cmd_name = command.split()[0].strip()
        return cmd_name not in self.dangerous_commands

    async def execute_with_context(
        self,
        exec_ctx: "Optional[ExecutionContext]",
        **kwargs: Any,
    ) -> str:
        """Thread the resolved task workspace into ``execute`` via a
        ContextVar so the subprocess shell launches inside the
        workspace directory, not the agent process's launch ``cwd``.

        Falls back to the inherited cwd when ``exec_ctx`` is ``None``
        or its cwd is missing — preserving the pre-resolver behavior.
        """
        if "command" in kwargs:
            rewritten, replacements = _rewrite_workspace_scratch_targets(
                exec_ctx,
                kwargs.get("command") or "",
            )
            if replacements:
                logger.info(
                    "Rewrote shell scratch target(s) into active workspace: "
                    + ", ".join(f"{src} -> {dst}" for src, dst in replacements.items())
                )
                kwargs["command"] = rewritten
        # Apply the unified write-permission policy BEFORE running
        # the command. Same gate the file tools use — the agent
        # cannot launder writes through ``cat <<EOF > /path``.
        _enforce_command_write_policy(exec_ctx, kwargs.get("command") or "")
        deadline = getattr(exec_ctx, "deadline", None) if exec_ctx is not None else None
        if deadline is not None:
            requested = kwargs.get("timeout", self.timeout)
            try:
                requested_seconds = float(requested)
            except (TypeError, ValueError):
                requested_seconds = float(self.timeout)
            snapshot = deadline.snapshot()
            source = str(
                getattr(exec_ctx, "metadata", {}).get(
                    "_execution_deadline_source", ""
                )
            )
            allowed = max(
                0,
                int(min(
                    requested_seconds,
                    requested_seconds
                    if source == "typed_time"
                    else snapshot.foreground_remaining_seconds,
                )),
            )
            if allowed < 1:
                return (
                    "Status: BUDGET_LIMIT\n"
                    "Command started: no\n"
                    f"New-work window: {snapshot.work_remaining_seconds:.0f}s\n"
                    f"Validation window: "
                    f"{snapshot.validation_remaining_seconds:.0f}s\n"
                    f"Final-response floor: "
                    f"{snapshot.finalization_floor_seconds:.0f}s\n"
                    "Recommended action: stop using tools and finalize."
                )
            if allowed < requested_seconds:
                logger.info(
                    "Clamped foreground command to operational deadline: "
                    f"{requested_seconds:.0f}s -> {allowed}s"
                )
                kwargs["timeout"] = allowed
        cwd = exec_ctx.cwd if (exec_ctx and exec_ctx.cwd) else None
        emit = exec_ctx.on_tool_event if exec_ctx is not None else None
        session_id = exec_ctx.session_id if exec_ctx is not None else None
        cwd_token = _workspace_cwd_var.set(cwd) if cwd else None
        # Bind the event emitter into the ContextVar so ``execute()``'s
        # heartbeat loop can push ``map_progress`` events to the WebUI
        # without changing the tool's public signature.
        emit_token = _on_tool_event_var.set(emit) if emit is not None else None
        # Allocate a per-call disk-spill path so the full raw output
        # is preserved on disk even when ``execute()`` returns only a
        # bounded summary to the agent. None when no file_base_path
        # is configured — execute() still runs, just without spill.
        log_path = _make_cmd_log_path(session_id)
        log_token = _cmd_log_path_var.set(log_path) if log_path is not None else None
        job_token = None
        gpu_token = None
        env_token = None
        if exec_ctx is not None:
            try:
                from copanion.utils.config import get_settings
                file_base_path = getattr(get_settings(), "file_base_path", None) or "/tmp"
            except Exception:
                file_base_path = "/tmp"
            job_token = _job_context_var.set({
                "session_id": exec_ctx.session_id,
                "file_base_path": file_base_path,
                "task_id": getattr(exec_ctx, "task_id", None) or "",
                "parent_task_id": getattr(exec_ctx, "parent_task_id", None) or "",
                "workspace_root": getattr(exec_ctx, "workspace_root", None) or "",
            })
            gpu_policy = getattr(exec_ctx, "metadata", {}).get("gpu_policy", {})
            gpu_token = _gpu_policy_var.set(gpu_policy if isinstance(gpu_policy, dict) else {})
            subprocess_env = dict(exec_ctx.subprocess_env)
            workspace_root = getattr(exec_ctx, "workspace_root", None) or cwd
            subprocess_env.pop("COPANION_WORKSPACE_ROOT", None)
            if workspace_root:
                workspace_value = os.path.realpath(os.fspath(workspace_root))
                subprocess_env["COPANION_WORKSPACE_ROOT"] = workspace_value
            env_token = _subprocess_env_var.set(subprocess_env)
        try:
            return await self.execute(**kwargs)
        finally:
            if cwd_token is not None:
                _workspace_cwd_var.reset(cwd_token)
            if emit_token is not None:
                _on_tool_event_var.reset(emit_token)
            if log_token is not None:
                _cmd_log_path_var.reset(log_token)
            if job_token is not None:
                _job_context_var.reset(job_token)
            if gpu_token is not None:
                _gpu_policy_var.reset(gpu_token)
            if env_token is not None:
                _subprocess_env_var.reset(env_token)

    async def execute(self, **kwargs) -> str:
        """Execute shell command.

        Args:
            **kwargs: Tool parameters (command, timeout)

        Returns:
            Command output
        """
        command = kwargs.get("command")
        if not command:
            raise ShellError("Command is required")

        if not self._is_safe_command(command):
            raise ShellError(f"Command not allowed in safe mode: {command}")

        # Hard cooldown: if this signature has already failed
        # ``_cooldown_threshold`` times in a row, reject the call
        # outright. Pure-text advisories aren't enough; the
        # rejection is the enforcement layer that forces the agent to
        # take a different action between consecutive same-signature
        # failures.
        self._check_cooldown(command)

        # Allow per-call timeout override, capped at MAX_TIMEOUT_OVERRIDE
        effective_timeout = self.timeout
        timeout_override = kwargs.get("timeout")
        if timeout_override is not None:
            effective_timeout = min(int(timeout_override), MAX_TIMEOUT_OVERRIDE)
            logger.debug(f"Using timeout override: {effective_timeout}s (requested {timeout_override}s)")
        else:
            cap = self._document_build_timeout_cap(command)
            if cap is not None and effective_timeout > cap:
                logger.info(
                    "Applying foreground document-build timeout cap: "
                    f"{effective_timeout}s -> {cap}s"
                )
                effective_timeout = cap

        run_cwd = _resolved_cwd()
        initial_progress_sig: Optional[str] = None
        if run_cwd:
            try:
                progress_stat = os.stat(
                    os.path.join(run_cwd, _PROGRESS_FILENAME)
                )
                initial_progress_sig = (
                    f"{progress_stat.st_mtime_ns}:{progress_stat.st_size}"
                )
            except OSError:
                pass
        validated_experiment_launches = self._check_validation_gate(command, run_cwd)
        gpu_reservation: Optional[GpuReservation] = None
        gpu_env_token = None
        try:
            command = self._rewrite_windows_python_heredoc(command)
            command = self._rewrite_windows_python_multiline_c(command)
            gpu_reservation = _reserve_gpus_for_command(command)
            if gpu_reservation is not None:
                gpu_env_token = _gpu_visible_devices_var.set(
                    gpu_reservation.visible_devices
                )
            else:
                soft_visible = _soft_gpu_visible_devices_for_command(command)
                if soft_visible is not None:
                    gpu_env_token = _gpu_visible_devices_var.set(soft_visible)
            logger.debug(
                f"Executing command (timeout={effective_timeout}s, cwd={run_cwd or '(inherited)'}): {command}"
            )
            if run_cwd and effective_timeout > 60:
                manager = _job_manager_from_context(run_cwd)
                same_workspace = [
                    r for r in manager.list_jobs(status="running")
                    if os.path.abspath(os.path.expanduser(r.working_dir))
                    == os.path.abspath(os.path.expanduser(run_cwd))
                ]
                if same_workspace:
                    ids = ", ".join(f"{r.job_id}(pid={r.pid})" for r in same_workspace[:3])
                    raise ShellError(
                        "A long-running foreground command cannot start while a "
                        f"background job owns the same workspace: {ids}. "
                        "Reattach to or stop the background job, or choose a "
                        "distinct working directory/output path."
                    )

            # Run command asynchronously.
            # ``executable=_BASH_EXECUTABLE`` forces /bin/bash so brace expansion
            # (``mkdir -p .../{a,b,c}``), ``[[ ]]`` tests, ``$()``, arrays, etc.
            # behave as the LLM expects. Without this, asyncio defaults to
            # ``/bin/sh -c`` (dash on Debian/Ubuntu) which silently treats
            # ``{a,b,c}`` as a literal directory name and creates an orphan
            # directory called ``{a,b,c}``.
            exec_args = self._windows_python_exec_args(command)
            if exec_args is not None:
                logger.debug(f"Executing Windows Python command via argv: {exec_args}")
                process = await asyncio.create_subprocess_exec(
                    *exec_args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=_build_subprocess_env(),
                    cwd=run_cwd,
                )
            else:
                process = await asyncio.create_subprocess_shell(
                    command,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    executable=_BASH_EXECUTABLE,
                    env=_build_subprocess_env(),
                    cwd=run_cwd,
                    start_new_session=(os.name != "nt"),
                )

            stdout, stderr = await self._wait_with_heartbeat(
                process,
                effective_timeout,
                run_cwd,
                command,
                initial_progress_sig=initial_progress_sig,
            )
            logger.debug(
                f"Command captured stdout={len(stdout or b'')} bytes "
                f"stderr={len(stderr or b'')} bytes"
            )

            # errors='replace' so Windows console output in legacy code
            # pages (cp936, cp1252, etc.) does not crash this tool with
            # 'utf-8' codec can't decode byte 0x83 ... — surface the
            # output to the agent with U+FFFD replacements instead.
            output = stdout.decode(errors='replace') if stdout else ""
            error = stderr.decode(errors='replace') if stderr else ""

            # Squash tqdm-style progress bars and ``Loading weights:``
            # model-shard noise BEFORE the threshold check + agent-
            # facing result formatting. The RAW (unsquashed) bytes
            # are already on disk via ``_wait_with_heartbeat``'s
            # streaming drain — this only filters what we send back
            # to the LLM, where 25 KB of zero-information tqdm output
            # is pure context pollution.
            output = _squash_progress_noise(output)
            error = _squash_progress_noise(error)

            if process.returncode != 0:
                logger.warning(f"Command failed with code {process.returncode}: {command}")
                # Track per-signature consecutive failures so we can
                # inject a STOP-AND-READ-STDERR advisory when the agent
                # is iterating CLI flags on a broken script.
                signature = self._command_signature(command)
                n_consecutive = self._record_failure(
                    signature,
                    process.returncode,
                    command=command,
                    output=output,
                    error=error,
                )
                advisory = ""
                if n_consecutive >= 3:
                    advisory = self._stop_iterating_advisory(signature, n_consecutive)
                raise ShellError(self._format_failure_result(
                    output, error, process.returncode, advisory,
                    _cmd_log_path_var.get(),
                    command=command,
                ))

            logger.debug(f"Command executed successfully: {command}")
            self._write_experiment_run_receipts(
                command=command,
                run_cwd=run_cwd,
                launches=validated_experiment_launches,
                exit_code=int(process.returncode or 0),
                log_path=_cmd_log_path_var.get(),
            )
            # Clear this signature's failure streak on success so a
            # later same-signature failure starts a fresh count.
            self._record_success(self._command_signature(command))
            return self._format_success_result(output, error, _cmd_log_path_var.get())

        except ShellError:
            raise
        except Exception as e:
            logger.error(f"Command execution failed: {str(e)}")
            raise ShellError(f"Command execution failed: {str(e)}")
        finally:
            if gpu_env_token is not None:
                _gpu_visible_devices_var.reset(gpu_env_token)
            if gpu_reservation is not None:
                gpu_reservation.release()

    async def _wait_with_heartbeat(
        self,
        process: "asyncio.subprocess.Process",
        effective_timeout: int,
        run_cwd: Optional[str],
        command: str,
        *,
        initial_progress_sig: Optional[str] = None,
    ) -> tuple[bytes, bytes]:
        """Drain stdout/stderr, save raw bytes to disk, optionally emit
        live chunks to the WebUI, and wait for ``process`` to exit.

        Always uses background drain tasks (one per pipe) so we can:
          * append each chunk to ``_cmd_log_path_var`` on disk in real
            time, so the agent can ``read_file`` the full raw output
            later even if the summary it received was truncated;
          * emit a ``tool_stdout`` event per chunk via
            ``_on_tool_event_var`` so the WebUI / CLI can render the
            child's output live (display-only — these events do NOT
            enter the conversation history);
          * poll ``<run_cwd>/progress.json`` every
            ``heartbeat_interval`` seconds and emit ``map_progress``
            events for orchestrator scripts.

        Raises :class:`ShellError` on timeout, mirroring the original
        contract.
        """
        try:
            from copanion.utils.config import get_settings
            heartbeat_interval = int(
                getattr(get_settings(), "execute_command_heartbeat_interval", 10)
            )
        except Exception:
            heartbeat_interval = 10

        emit = _on_tool_event_var.get()
        log_path = _ensure_cmd_log_file(_cmd_log_path_var.get())

        if emit is None:
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(),
                    timeout=effective_timeout,
                )
            except asyncio.CancelledError:
                _terminate_process_tree(
                    process.pid,
                    force=False,
                    grace_seconds=1.0,
                )
                raise
            except asyncio.TimeoutError:
                _terminate_process_tree(process.pid, force=False, grace_seconds=2.0)
                try:
                    await asyncio.wait_for(process.wait(), timeout=2)
                except asyncio.TimeoutError:
                    _terminate_process_tree(process.pid, force=True, grace_seconds=0)
                raise ShellError(self._format_timeout_result(
                    effective_timeout,
                    command,
                    run_cwd,
                    log_path,
                ))

            if log_path is not None:
                try:
                    with open(log_path, "wb") as log_fh:
                        if stdout:
                            log_fh.write(stdout)
                        if stderr:
                            log_fh.write(stderr)
                except OSError:
                    pass
            return stdout or b"", stderr or b""

        log_fh = None
        if log_path is not None:
            try:
                # Binary append so we preserve the exact bytes the child
                # wrote (no re-encoding surprises with non-UTF-8 output).
                log_fh = open(log_path, "wb")
            except OSError:
                log_fh = None
                log_path = None

        stdout_buf = bytearray()
        stderr_buf = bytearray()

        async def _drain(stream, buf, stream_name: str) -> None:
            if stream is None:
                return
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    return
                buf.extend(chunk)
                # Disk-spill (binary, exact bytes).
                if log_fh is not None:
                    try:
                        log_fh.write(chunk)
                        log_fh.flush()
                    except OSError:
                        # Best-effort; do not crash the command if disk
                        # is full or perms changed mid-stream.
                        pass
                # Live event to WebUI / CLI (display-only channel —
                # NOT added to conversation history).
                if emit is not None:
                    try:
                        emit({
                            "type": "tool_stdout",
                            "stream": stream_name,
                            "chunk": chunk.decode(errors="replace"),
                        })
                    except Exception:
                        logger.debug(
                            "on_tool_event emitter raised on chunk; ignoring",
                            exc_info=True,
                        )

        stdout_task = asyncio.create_task(_drain(process.stdout, stdout_buf, "stdout"))
        stderr_task = asyncio.create_task(_drain(process.stderr, stderr_buf, "stderr"))

        # Whether to interleave progress.json heartbeat ticks while we
        # wait for the child to exit. Same conditions as before: needs
        # an emitter bound, interval enabled, and the interval has to
        # fit at least once inside the overall timeout.
        do_heartbeat = (
            emit is not None
            and heartbeat_interval > 0
            and heartbeat_interval < effective_timeout
        )

        last_progress_sig = initial_progress_sig
        seen_progress_ids: set[str] = set()
        active_progress_ids: set[str] = set()
        start_t = time.monotonic()
        timed_out = False
        cancelled = False
        try:
            if do_heartbeat:
                while True:
                    elapsed = time.monotonic() - start_t
                    remaining = effective_timeout - elapsed
                    if remaining <= 0:
                        timed_out = True
                        break
                    wait_for = min(heartbeat_interval, remaining)
                    try:
                        await asyncio.wait_for(process.wait(), timeout=wait_for)
                        break  # child exited
                    except asyncio.TimeoutError:
                        last_progress_sig = _emit_progress_heartbeat(
                            run_cwd,
                            last_progress_sig,
                            seen_progress_ids,
                            active_progress_ids,
                        )
                        continue
            else:
                # No heartbeat — just wait for exit with the full timeout.
                try:
                    await asyncio.wait_for(
                        process.wait(), timeout=effective_timeout,
                    )
                except asyncio.TimeoutError:
                    timed_out = True
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if timed_out or cancelled:
                _terminate_process_tree(process.pid, force=False, grace_seconds=2.0)
                try:
                    await asyncio.wait_for(process.wait(), timeout=2)
                except asyncio.TimeoutError:
                    _terminate_process_tree(process.pid, force=True, grace_seconds=0)
            # Let the drain tasks finish reading any buffered bytes.
            for t in (stdout_task, stderr_task):
                try:
                    await asyncio.wait_for(t, timeout=2)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    t.cancel()
                except Exception:
                    pass
            if log_fh is not None:
                try:
                    log_fh.close()
                except OSError:
                    pass
            if do_heartbeat and run_cwd:
                progress_path = os.path.join(run_cwd, _PROGRESS_FILENAME)
                try:
                    progress_stat = os.stat(progress_path)
                    final_progress_sig = (
                        f"{progress_stat.st_mtime_ns}:{progress_stat.st_size}"
                    )
                except OSError:
                    final_progress_sig = None
                progress_is_current = (
                    final_progress_sig is not None
                    and final_progress_sig != initial_progress_sig
                )
                process_failed = (
                    timed_out
                    or cancelled
                    or process.returncode not in {0, None}
                )
                if process_failed:
                    final_progress_status = "failed"
                elif progress_is_current:
                    final_progress_status = _progress_terminal_status(
                        progress_completion_state(progress_path)
                    )
                else:
                    final_progress_status = "finished"
                if progress_is_current:
                    _emit_progress_file_snapshot(
                        progress_path,
                        status=final_progress_status,
                    )
                if emit is not None:
                    _emit_progress_cleanup(
                        seen_progress_ids,
                        emit,
                        status=final_progress_status,
                    )

        if timed_out:
            raise ShellError(self._format_timeout_result(
                effective_timeout,
                command,
                run_cwd,
                log_path,
            ))

        return bytes(stdout_buf), bytes(stderr_buf)


class ListDirectoryTool(BaseTool):
    """List directory contents."""

    # pure read, safe to parallelize.
    is_read_only = True

    def __init__(self, base_path: str = "."):
        """Initialize list directory tool.

        Args:
            base_path: Base path for directory operations (default: current directory)
        """
        self.base_path = base_path

    @property
    def name(self) -> str:
        """Tool name."""
        return "list_directory"

    @property
    def description(self) -> str:
        """Tool description."""
        return f"List contents of a directory (base path: {self.base_path})"

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "path": create_string_property(
                    description="Directory path",
                    default=".",
                ),
            },
        )

    async def execute_with_context(
        self,
        exec_ctx: "Optional[ExecutionContext]",
        **kwargs: Any,
    ) -> str:
        cwd = exec_ctx.cwd if (exec_ctx and exec_ctx.cwd) else None
        token = _workspace_cwd_var.set(cwd) if cwd else None
        try:
            return await self.execute(**kwargs)
        finally:
            if token is not None:
                _workspace_cwd_var.reset(token)

    async def execute(self, **kwargs) -> str:
        """Execute list directory tool.

        Args:
            **kwargs: Tool parameters (path)

        Returns:
            Directory listing
        """
        import os
        path = kwargs.get("path", ".")

        # Resolve path relative to the resolved task workspace when
        # available; fall back to ``base_path`` (legacy behavior).
        if not os.path.isabs(path):
            base = _resolved_cwd() or self.base_path
            path = os.path.join(base, path)
        path = os.path.normpath(path)

        try:
            logger.debug(f"Listing directory: {path}")
            if not os.path.exists(path):
                raise ShellError(f"Directory does not exist: {path}")
            if not os.path.isdir(path):
                raise ShellError(f"Path is not a directory: {path}")

            entries = sorted(os.scandir(path), key=lambda e: (not e.is_dir(), e.name.lower()))
            lines = [f"Directory: {path}", "type\tbytes\tmodified\tname"]
            for entry in entries:
                try:
                    stat = entry.stat()
                    size = stat.st_size
                    modified = datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds")
                except OSError:
                    size = "?"
                    modified = "?"
                kind = "dir" if entry.is_dir(follow_symlinks=False) else "file"
                lines.append(f"{kind}\t{size}\t{modified}\t{entry.name}")

            return "\n".join(lines)

        except ShellError:
            raise
        except Exception as e:
            logger.error(f"List directory failed: {str(e)}")
            raise ShellError(f"List directory failed: {str(e)}")


class FindFileTool(BaseTool):
    """Find files matching a pattern."""

    # pure read, safe to parallelize.
    is_read_only = True

    def __init__(self, base_path: str = "."):
        """Initialize find file tool.

        Args:
            base_path: Base path for search operations (default: current directory)
        """
        self.base_path = base_path

    @property
    def name(self) -> str:
        """Tool name."""
        return "find_file"

    @property
    def description(self) -> str:
        """Tool description."""
        return f"Find files matching a pattern (base path: {self.base_path})"

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema."""
        return create_json_schema(
            properties={
                "pattern": create_string_property(description="File pattern to search for"),
                "path": create_string_property(
                    description="Search path",
                    default=".",
                ),
            },
            required=["pattern"],
        )

    async def execute_with_context(
        self,
        exec_ctx: "Optional[ExecutionContext]",
        **kwargs: Any,
    ) -> str:
        cwd = exec_ctx.cwd if (exec_ctx and exec_ctx.cwd) else None
        token = _workspace_cwd_var.set(cwd) if cwd else None
        try:
            return await self.execute(**kwargs)
        finally:
            if token is not None:
                _workspace_cwd_var.reset(token)

    async def execute(self, **kwargs) -> str:
        """Execute find file tool.

        Args:
            **kwargs: Tool parameters (pattern, path)

        Returns:
            List of matching files
        """
        import os
        pattern = kwargs.get("pattern")
        path = kwargs.get("path", ".")

        # Resolve path relative to the resolved task workspace when
        # available; fall back to ``base_path`` (legacy behavior).
        if not os.path.isabs(path):
            base = _resolved_cwd() or self.base_path
            path = os.path.join(base, path)
        path = os.path.normpath(path)

        if not pattern:
            raise ShellError("Pattern is required")

        try:
            logger.debug(f"Finding files matching {pattern} in {path}")

            if not os.path.exists(path):
                raise ShellError(f"Search path does not exist: {path}")
            if not os.path.isdir(path):
                raise ShellError(f"Search path is not a directory: {path}")

            root = Path(path)
            matches = []
            for candidate in root.rglob(pattern):
                try:
                    if candidate.is_file():
                        matches.append(str(candidate))
                except OSError:
                    continue

            return "\n".join(sorted(matches)) if matches else "No files found"

        except ShellError:
            raise
        except Exception as e:
            logger.error(f"Find file failed: {str(e)}")
            raise ShellError(f"Find file failed: {str(e)}")


class StartBackgroundCommandTool(BaseTool):
    """Launch a long-running command as a background process.

    Designed for ML training jobs and other operations that run for minutes
    to hours. The command runs via nohup with output redirected to a log file.
    Use check_background_command to monitor progress (heartbeat pattern).
    """

    # Launches are quick and the jobs run concurrently afterward. Serialize
    # registration so two starts cannot race on durable output ownership.
    is_concurrency_safe = False

    def __init__(self, log_dir: str = "/tmp", safe_mode: bool = True):
        """Initialize background command tool.

        Args:
            log_dir: Directory for storing job log files
            safe_mode: Enable safe mode (restrict dangerous commands)
        """
        self.log_dir = log_dir
        self.safe_mode = safe_mode
        self.dangerous_commands = [
            "rm", "rmdir", "mkfs", "dd", "format",
            "fdisk", "shutdown", "reboot", "halt", "poweroff",
        ]

    @property
    def name(self) -> str:
        return "start_background_command"

    @property
    def description(self) -> str:
        return (
            "Launch a long-running command (e.g., ML training) as a background process. "
            "Returns immediately with a job ID, PID, and log file path. "
            "For bounded tasks, make batch jobs resumable and anytime: atomically "
            "commit a valid best-so-far artifact and write progress.json with "
            "status='complete' and artifact_committed=true when it is safe to stop. "
            "For a multi-day service that must outlive the current task, "
            "explicitly use persistent retention plus a structured metrics "
            "file and health policy. Batch jobs always inherit an active task "
            "deadline regardless of retention. Use "
            "check_background_command to monitor progress and "
            "stop_background_command to terminate the job if needed."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "command": create_string_property(
                    description="The command to run in the background (e.g., 'python train.py --epochs 50')",
                ),
                "working_dir": create_string_property(
                    description="Working directory for the command (optional). Defaults to the log directory.",
                ),
                "log_file": create_string_property(
                    description=(
                        "Custom path for the output log file (optional). "
                        "If not specified, a log file is auto-generated in the jobs directory."
                    ),
                ),
                "progress_file": create_string_property(
                    description=(
                        "Optional progress/heartbeat file written by the job. "
                        "Supplying this helps the durable job controller detect "
                        "conflicting jobs and reattach later."
                    ),
                ),
                "metrics_file": create_string_property(
                    description=(
                        "Optional JSON, JSONL, or JSON-history file containing "
                        "structured metric samples for trend-aware health reviews."
                    ),
                ),
                "expected_seconds": create_integer_property(
                    description=(
                        "Best estimate until a batch completes or a service is ready. "
                        "A batch launch is declined when it cannot fit before "
                        "the protected closure reserve. Only an explicitly "
                        "persistent service may outlive the current task."
                    ),
                    minimum=1,
                ),
                "max_runtime_seconds": create_integer_property(
                    description=(
                        "Optional explicit destructive runtime cap from job start. "
                        "Omit for an uncapped persistent service or an unbudgeted "
                        "batch; a batch with an active task deadline inherits "
                        "that deadline automatically."
                    ),
                    minimum=1,
                ),
                "retention": {
                    "type": "string",
                    "enum": ["task", "persistent"],
                    "default": "task",
                    "description": (
                        "task jobs are cleaned when the task ends; persistent jobs "
                        "survive task boundaries until completion, an explicit hard "
                        "runtime cap, or stop_background_command."
                    ),
                },
                "health_policy": {
                    "type": "object",
                    "additionalProperties": False,
                    "description": (
                        "Optional job-agnostic primary-metric policy used for "
                        "advisory trend reviews; it never stops a job by itself."
                    ),
                    "properties": {
                        "primary_metric": {
                            "type": "string",
                            "description": "Metric key or dotted key, e.g. loss or validation.accuracy.",
                        },
                        "direction": {
                            "type": "string",
                            "enum": ["minimize", "maximize"],
                            "default": "minimize",
                        },
                        "min_delta": {"type": "number", "minimum": 0, "default": 0},
                        "warmup_samples": {"type": "integer", "minimum": 1, "default": 3},
                        "patience_samples": {"type": "integer", "minimum": 2, "default": 5},
                        "expected_update_seconds": {"type": "number", "exclusiveMinimum": 0},
                    },
                },
                "job_kind": {
                    "type": "string",
                    "enum": ["batch", "service"],
                    "default": "batch",
                    "description": (
                        "Use batch for finite computation and service only for a "
                        "long-lived server required while task work continues."
                    ),
                },
                "preserve_on_cancel": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Preserve an explicitly required service if the agent is "
                        "cancelled. Invalid for batch jobs."
                    ),
                },
                "stop_on_completion": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "For a batch job, stop optional trailing work after its "
                        "progress file atomically declares a committed completion."
                    ),
                },
            },
            required=["command"],
        )

    def _is_safe_command(self, command: str) -> bool:
        if not self.safe_mode:
            return True
        cmd_name = command.split()[0].strip()
        return cmd_name not in self.dangerous_commands

    @staticmethod
    def _unsafe_custom_log_file_reason(log_file: str) -> Optional[str]:
        """Return why a caller-provided log path is unsafe, if it is.

        Background jobs can run large shell scripts. If the model
        accidentally binds that shell body into ``log_file`` instead of
        ``command``, blindly treating it as a path can raise low-level
        ``ENAMETOOLONG`` errors before the job starts. Keep explicit log
        paths for normal use, but reject values that look like command
        bodies or cannot fit within common filesystem component limits.
        """
        raw = str(log_file or "")
        if not raw.strip():
            return "empty log path"
        if "\x00" in raw:
            return "NUL byte in log path"
        if "\n" in raw or "\r" in raw:
            return "multi-line value looks like a command body, not a log path"
        if any(token in raw for token in (" && ", " || ", "; ", "|", "<<")):
            return "shell operator in log path"
        try:
            abs_path = os.path.abspath(os.path.expanduser(raw))
        except Exception:
            return "log path could not be normalized"
        if len(abs_path) > 3500:
            return "absolute log path is too long"
        parts = Path(abs_path).parts
        long_parts = [part for part in parts if len(part.encode("utf-8", errors="ignore")) > 240]
        if long_parts:
            return "log path contains a filesystem component longer than 240 bytes"
        return None

    async def execute_with_context(
        self,
        exec_ctx: "Optional[ExecutionContext]",
        **kwargs: Any,
    ) -> str:
        """Plumb workspace cwd into ``execute`` so a background job
        without an explicit ``working_dir`` defaults to the resolved
        task workspace, not the agent process's launch ``cwd``.

        Also bind the WebUI event emitter into the ContextVar so the
        in-execute() heartbeat spawner can push live ``map_progress``
        events from the orchestrator's ``progress.json`` independent
        of the agent's own polling cadence — see
        ``_spawn_bg_progress_heartbeat`` for rationale.
        """
        # Apply the write-permission policy. The user-supplied
        # ``working_dir`` (when set) is the directory the command
        # will run in; the policy uses it to resolve relative write
        # targets correctly.
        if "command" in kwargs:
            rewritten, replacements = _rewrite_workspace_scratch_targets(
                exec_ctx,
                kwargs.get("command") or "",
            )
            if replacements:
                logger.info(
                    "Rewrote background-command scratch target(s) into active workspace: "
                    + ", ".join(f"{src} -> {dst}" for src, dst in replacements.items())
                )
                kwargs["command"] = rewritten
        _enforce_command_write_policy(
            exec_ctx,
            kwargs.get("command") or "",
            explicit_working_dir=kwargs.get("working_dir"),
        )
        if kwargs.get("working_dir"):
            _enforce_workspace_cwd(exec_ctx, kwargs.get("working_dir"))
        cwd = exec_ctx.cwd if (exec_ctx and exec_ctx.cwd) else None
        emit = exec_ctx.on_tool_event if exec_ctx is not None else None
        cwd_token = _workspace_cwd_var.set(cwd) if cwd else None
        emit_token = _on_tool_event_var.set(emit) if emit is not None else None
        job_token = None
        gpu_token = None
        env_token = None
        if exec_ctx is not None:
            try:
                from copanion.utils.config import get_settings
                file_base_path = getattr(get_settings(), "file_base_path", None) or self.log_dir
            except Exception:
                file_base_path = self.log_dir
            job_token = _job_context_var.set({
                "session_id": exec_ctx.session_id,
                "file_base_path": file_base_path,
                "task_id": getattr(exec_ctx, "task_id", None) or "",
                "parent_task_id": getattr(exec_ctx, "parent_task_id", None) or "",
                "workspace_root": getattr(exec_ctx, "workspace_root", None) or "",
            })
            gpu_policy = getattr(exec_ctx, "metadata", {}).get("gpu_policy", {})
            gpu_token = _gpu_policy_var.set(gpu_policy if isinstance(gpu_policy, dict) else {})
            subprocess_env = dict(exec_ctx.subprocess_env)
            workspace_root = getattr(exec_ctx, "workspace_root", None) or cwd
            subprocess_env.pop("COPANION_WORKSPACE_ROOT", None)
            if workspace_root:
                workspace_value = os.path.realpath(os.fspath(workspace_root))
                subprocess_env["COPANION_WORKSPACE_ROOT"] = workspace_value
            env_token = _subprocess_env_var.set(subprocess_env)
            kwargs["_deadline"] = getattr(exec_ctx, "deadline", None)
        try:
            return await self.execute(**kwargs)
        finally:
            if cwd_token is not None:
                _workspace_cwd_var.reset(cwd_token)
            if emit_token is not None:
                _on_tool_event_var.reset(emit_token)
            if job_token is not None:
                _job_context_var.reset(job_token)
            if gpu_token is not None:
                _gpu_policy_var.reset(gpu_token)
            if env_token is not None:
                _subprocess_env_var.reset(env_token)

    async def execute(self, **kwargs) -> str:
        command = kwargs.get("command")
        if not command:
            raise ShellError("Command is required")

        if not self._is_safe_command(command):
            raise ShellError(f"Command not allowed in safe mode: {command}")

        working_dir = kwargs.get("working_dir") or _resolved_cwd()
        log_file = kwargs.get("log_file")
        progress_file = _resolve_job_observation_path(
            kwargs.get("progress_file"),
            working_dir,
        )
        metrics_file = _resolve_job_observation_path(
            kwargs.get("metrics_file"),
            working_dir,
        )
        deadline = kwargs.pop("_deadline", None)
        job_kind = str(kwargs.get("job_kind") or "batch")
        retention = str(kwargs.get("retention") or "task")
        preserve_on_cancel = bool(kwargs.get("preserve_on_cancel", False))
        stop_on_completion = bool(kwargs.get("stop_on_completion", True))
        try:
            health_policy = normalize_health_policy(kwargs.get("health_policy"))
        except ValueError as exc:
            raise ShellError(str(exc)) from exc
        expected_raw = kwargs.get("expected_seconds")
        max_runtime_raw = kwargs.get("max_runtime_seconds")
        try:
            expected_seconds = (
                float(expected_raw)
                if expected_raw is not None and not isinstance(expected_raw, bool)
                else None
            )
        except (TypeError, ValueError) as exc:
            raise ShellError("expected_seconds must be positive") from exc
        if job_kind not in {"batch", "service"}:
            raise ShellError("job_kind must be 'batch' or 'service'")
        if retention not in {"task", "persistent"}:
            raise ShellError("retention must be 'task' or 'persistent'")
        if preserve_on_cancel and job_kind != "service":
            raise ShellError("preserve_on_cancel is valid only for service jobs")
        if expected_raw is not None and expected_seconds is None:
            raise ShellError("expected_seconds must be positive")
        if expected_seconds is not None and (
            not math.isfinite(expected_seconds) or expected_seconds <= 0
        ):
            raise ShellError("expected_seconds must be positive")
        try:
            max_runtime_seconds = (
                float(max_runtime_raw)
                if max_runtime_raw is not None and not isinstance(max_runtime_raw, bool)
                else None
            )
        except (TypeError, ValueError) as exc:
            raise ShellError("max_runtime_seconds must be positive") from exc
        if max_runtime_raw is not None and (
            max_runtime_seconds is None
            or not math.isfinite(max_runtime_seconds)
            or max_runtime_seconds <= 0
        ):
            raise ShellError("max_runtime_seconds must be positive")
        inherits_deadline = job_kind == "batch" or retention == "task"
        deadline_active = bool(
            deadline is not None and getattr(deadline, "active", True)
        )
        if deadline_active:
            snapshot = deadline.snapshot()
            allowed = snapshot.work_remaining_seconds
            if allowed < 1 or (
                inherits_deadline
                and
                expected_seconds is not None and expected_seconds > allowed
            ):
                estimate = (
                    f"{expected_seconds:.0f}s" if expected_seconds is not None else "unknown"
                )
                return (
                    "Status: BUDGET_LIMIT\n"
                    "Job started: no\n"
                    f"Expected runtime: {estimate}\n"
                    f"New-work window: {allowed:.0f}s\n"
                    f"Closure reserve: {snapshot.closure_reserve_seconds:.0f}s\n"
                    "Recommended action: reduce the workload, resume from an "
                    "existing checkpoint, or produce and validate a minimal "
                    "best-so-far artifact before finalizing."
                )
            if inherits_deadline and (
                max_runtime_seconds is None or max_runtime_seconds > allowed
            ):
                max_runtime_seconds = allowed
        ExecuteCommandTool(timeout=10, safe_mode=False)._check_validation_gate(
            command,
            working_dir,
        )

        # Generate job ID and log file path
        job_id = f"job_{int(time.time())}_{uuid.uuid4().hex[:8]}"
        jobs_dir = os.path.join(self.log_dir, "bg_jobs", job_id)
        supervisor_file = os.path.join(jobs_dir, "supervisor.json")

        ignored_custom_log_file = ""
        if not log_file:
            log_file = os.path.join(jobs_dir, "output.log")
        else:
            unsafe_reason = self._unsafe_custom_log_file_reason(str(log_file))
            if unsafe_reason:
                ignored_custom_log_file = (
                    f"Ignored unsafe custom log_file ({unsafe_reason}); "
                    "using generated bounded job log instead."
                )
                logger.warning(
                    "Ignoring unsafe custom background log_file for {}: {}",
                    job_id,
                    unsafe_reason,
                )
                log_file = os.path.join(jobs_dir, "output.log")
            else:
                log_file = os.path.abspath(log_file)
        manager = _job_manager_from_context(self.log_dir)
        preflight_conflicts = _find_live_job_conflicts(
            manager,
            working_dir=working_dir or jobs_dir,
            log_file=log_file,
            progress_file=progress_file,
            metrics_file=metrics_file,
            command=command,
        )
        if preflight_conflicts:
            ids = ", ".join(c.job_id for c in preflight_conflicts[:3])
            raise ShellError(
                "A background job is already running against the same "
                f"workspace/output target: {ids}. Reattach to the existing "
                "job or wait for it before launching another command that "
                "writes the same artifacts. Only stop a running job when it "
                "is stalled, obsolete because its script/input changed, or "
                "the user explicitly asked you to abort it; otherwise choose "
                "a distinct output path for an intentional concurrent run."
            )
        completed_conflicts = manager.find_completed_conflicts(
            working_dir=working_dir or jobs_dir,
            log_file=log_file,
            progress_file=progress_file,
            metrics_file=metrics_file,
            command=command,
        )
        if completed_conflicts:
            ids = ", ".join(c.job_id for c in completed_conflicts[:3])
            raise ShellError(
                "A background job already completed against the same "
                f"workspace/output target: {ids}. Reattach to the completed "
                "job or choose a distinct output path for an intentional rerun."
            )
        os.makedirs(jobs_dir, exist_ok=True)
        if log_file:
            os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
        if log_file:
            # If the caller is reusing a log path that already exists with
            # non-trivial content (e.g. when an agent retries a failed
            # training config against the same output dir), rotate the
            # previous log out of the way before the new run truncates it.
            # Without this rotation, every retry overwrites the prior
            # error log and the agent loses the diagnostic trail of what
            # went wrong on the previous attempt.
            try:
                if os.path.exists(log_file) and os.path.getsize(log_file) > 0:
                    rotated = f"{log_file}.{int(time.time())}.bak"
                    # If a same-second rotated path already exists (rapid
                    # retries), append a small counter so we don't clobber
                    # that one either.
                    _ctr = 0
                    while os.path.exists(rotated):
                        _ctr += 1
                        rotated = f"{log_file}.{int(time.time())}.{_ctr}.bak"
                    try:
                        os.rename(log_file, rotated)
                    except OSError:
                        # Best-effort; if rename fails (e.g. cross-device)
                        # we fall through and let the new run truncate.
                        pass
            except OSError:
                pass

        meta_file = os.path.join(jobs_dir, "meta.txt")

        # Build the nohup background command.
        # We use `bash -c '...'` so that compound commands (e.g. "cd /x && python y")
        # work correctly under nohup — nohup on a bare builtin like `cd` fails because
        # `cd` is not an executable in PATH.
        import re as _re
        from shlex import quote

        actual_cmd = command
        # If the caller embedded "cd /path && ..." in the command and didn't set
        # working_dir, extract the directory as the working_dir so the cd is
        # handled by the subprocess cwd parameter instead.
        cd_prefix_match = _re.match(r'^cd\s+(\S+)\s*&&\s*(.+)$', command)
        if cd_prefix_match and not working_dir:
            working_dir = cd_prefix_match.group(1)
            actual_cmd = cd_prefix_match.group(2)

        if working_dir:
            cd_part = f"cd {quote(working_dir)} && "
        else:
            cd_part = ""

        # Wrap in bash -c so nohup runs a proper shell process, avoiding issues
        # when the command contains shell operators (&&, |, ;).
        inner_cmd = f"{cd_part}{actual_cmd}"
        gpu_reservation: Optional[GpuReservation] = None
        gpu_env_token = None
        process: Optional[asyncio.subprocess.Process] = None
        pid: Optional[int] = None
        registered = False

        try:
            logger.info(f"Starting background job {job_id}: {command}")
            gpu_reservation = _reserve_gpus_for_command(command, force=True)
            if gpu_reservation is not None:
                gpu_env_token = _gpu_visible_devices_var.set(
                    gpu_reservation.visible_devices
                )

            if deadline_active and inherits_deadline:
                allowed = deadline.snapshot().work_remaining_seconds
                if allowed < 1:
                    raise ShellError(
                        "The execution deadline reached its closure reserve "
                        "before the background job could start"
                    )
                max_runtime_seconds = min(
                    max_runtime_seconds or allowed,
                    allowed,
                )

            with open(meta_file, "w") as f:
                f.write(f"command: {command}\n")
                f.write(f"working_dir: {working_dir or jobs_dir}\n")
                f.write(f"log_file: {log_file}\n")
                job_ctx = _job_context_var.get() or {}
                for key in (
                    "session_id", "task_id", "parent_task_id", "workspace_root"
                ):
                    if job_ctx.get(key):
                        f.write(f"{key}: {job_ctx[key]}\n")
                f.write(f"job_kind: {job_kind}\n")
                f.write(f"retention: {retention}\n")
                f.write(
                    f"preserve_on_cancel: {str(preserve_on_cancel).lower()}\n"
                )
                if expected_seconds is not None:
                    f.write(f"expected_seconds: {expected_seconds:g}\n")
                if max_runtime_seconds is not None:
                    f.write(f"max_runtime_seconds: {max_runtime_seconds:g}\n")
                if progress_file:
                    f.write(f"progress_file: {progress_file}\n")
                if metrics_file:
                    f.write(f"metrics_file: {metrics_file}\n")
                f.write(f"started_at: {time.strftime('%Y-%m-%d %H:%M:%S')}\n")

            supervisor_args = [
                sys.executable,
                str(
                    Path(__file__).resolve().parents[2]
                    / "core"
                    / "job_supervisor.py"
                ),
                "--status-file",
                supervisor_file,
            ]
            if max_runtime_seconds is not None:
                supervisor_args.extend([
                    "--max-runtime-seconds",
                    f"{max_runtime_seconds:g}",
                ])
            supervisor_args.extend(["--", _BASH_EXECUTABLE, "-c", inner_cmd])
            supervisor_cmd = " ".join(quote(arg) for arg in supervisor_args)
            bg_cmd = (
                f"nohup {supervisor_cmd} > {quote(log_file)} "
                "2>&1 & echo $!"
            )

            # ``start_new_session=True`` (which calls ``setsid()`` in the
            # child before exec) puts the launched shell into its own
            # process group and session. Without it, the bash that
            # ``nohup`` spawns inherits the agent's process group;
            # signals delivered to the agent's group at exit time
            # (SIGHUP from job-control teardown, or any SIGTERM the
            # agent sends to its own group) propagate to the bash and
            # — because ``nohup`` only ignores SIGHUP, not SIGTERM —
            # tear down the trainer Python child along with it. A
            # detached session is the standard pattern for daemon-style
            # background commands and is required for genuinely
            # long-running training jobs to survive the agent exiting.
            process = await asyncio.create_subprocess_shell(
                bg_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                executable=_BASH_EXECUTABLE,
                env=_build_subprocess_env(),
            )

            # Read the PID line. We intentionally do NOT use
            # ``process.communicate()`` here — that waits for BOTH
            # stdout AND stderr to hit EOF AND for the outer bash to
            # fully exit. Under load (or when the backgrounded job's
            # heavy imports slow its startup), that exit can take >10s
            # even though the PID itself was printed to stdout
            # instantly by ``echo $!``. The earlier 10s communicate()
            # timeout was the cause of "Timed out waiting for
            # background process to start" failures observed in
            # production: the orchestrator was actually running fine
            # (visible via pgrep), but the tool returned an error
            # before the agent could attach the progress heartbeat.
            #
            # Read the first stdout line, give the outer bash a brief
            # grace period to drain, and move on regardless.
            pid_line: Optional[str] = None
            try:
                line_bytes = await asyncio.wait_for(
                    process.stdout.readline(), timeout=30,
                )
                pid_line = line_bytes.decode(errors="replace").strip()
            except asyncio.TimeoutError:
                # No PID printed in 30s — capture stderr for the
                # error message before raising.
                try:
                    err_bytes = await asyncio.wait_for(
                        process.stderr.read(2048), timeout=1,
                    )
                    err_text = err_bytes.decode(errors="replace").strip()
                except Exception:
                    err_text = ""
                raise ShellError(
                    "Timed out waiting for background process PID. "
                    f"Stderr: {err_text[:500] or '(none)'}"
                )

            # nohup may print extra diagnostic lines BEFORE the PID
            # (rare; usually nohup's stderr "ignoring input and
            # appending..." line goes to stderr not stdout, but be
            # defensive). If the first line wasn't a pure integer,
            # try the next line.
            if not pid_line.isdigit():
                try:
                    extra = await asyncio.wait_for(
                        process.stdout.readline(), timeout=2,
                    )
                    candidate = extra.decode(errors="replace").strip()
                    if candidate.isdigit():
                        pid_line = candidate
                except asyncio.TimeoutError:
                    pass

            if not pid_line.isdigit():
                try:
                    err_bytes = await asyncio.wait_for(
                        process.stderr.read(2048), timeout=1,
                    )
                    err_text = err_bytes.decode(errors="replace").strip()
                except Exception:
                    err_text = ""
                raise ShellError(
                    "Failed to start background process: "
                    f"non-numeric PID line {pid_line!r}. "
                    f"Stderr: {err_text[:500] or '(none)'}"
                )

            pid = int(pid_line)
            if gpu_reservation is not None:
                gpu_reservation.update_owner_pid(pid)

            # Save PID
            pid_file = os.path.join(jobs_dir, "pid.txt")
            with open(pid_file, "w") as f:
                f.write(str(pid))

            # Append PID to meta
            with open(meta_file, "a") as f:
                f.write(f"pid: {pid}\n")

            logger.info(f"Background job {job_id} started with PID {pid}")
            try:
                late_conflicts = _find_live_job_conflicts(
                    manager,
                    working_dir=working_dir or jobs_dir,
                    log_file=log_file,
                    progress_file=progress_file,
                    metrics_file=metrics_file,
                    command=command,
                )
                if late_conflicts:
                    ids = ", ".join(c.job_id for c in late_conflicts[:3])
                    raise RuntimeError(
                        "A background job began owning the same output target "
                        f"during launch: {ids}. Reattach to it or choose a "
                        "distinct output path."
                    )
                manager.register_start(
                    job_id=job_id,
                    pid=pid,
                    command=command,
                    working_dir=working_dir or jobs_dir,
                    log_file=log_file,
                    progress_file=progress_file,
                    metrics_file=metrics_file,
                    supervisor_file=supervisor_file,
                    job_kind=job_kind,
                    retention=retention,
                    preserve_on_cancel=preserve_on_cancel,
                    stop_on_completion=stop_on_completion,
                    expected_seconds=expected_seconds,
                    max_runtime_seconds=max_runtime_seconds,
                    health_policy=health_policy,
                    task_id=(_job_context_var.get() or {}).get("task_id") or None,
                    parent_task_id=(_job_context_var.get() or {}).get("parent_task_id") or None,
                    workspace_root=(_job_context_var.get() or {}).get("workspace_root") or None,
                )
                registered = True
            except RuntimeError as e:
                # The process has already been launched, so stop it
                # immediately when the durable controller detects an
                # output-target conflict. This prevents two jobs from
                # racing over the same results/log/progress files.
                _terminate_process_tree(pid, force=False, grace_seconds=2.0)
                raise ShellError(str(e))
            except Exception as exc:
                _terminate_process_tree(pid, force=False, grace_seconds=2.0)
                raise ShellError(
                    f"Background job started but registration failed: {exc}"
                ) from exc

            # Kick off a background progress.json poller so the WebUI
            # gets live map_progress events for as long as the job is
            # alive — without requiring the agent's stage-03 watchdog
            # to manually re-emit them. See _spawn_bg_progress_heartbeat.
            try:
                _spawn_bg_progress_heartbeat(pid, working_dir)
            except Exception:
                # Heartbeat is best-effort; failing here must not
                # prevent the background job from running.
                logger.debug(
                    "Failed to spawn progress heartbeat for background job",
                    exc_info=True,
                )

            note = f"\n Note: {ignored_custom_log_file}" if ignored_custom_log_file else ""
            return (
                f"Background job started successfully.\n"
                f" Job ID: {job_id}\n"
                f" job_id: {job_id}\n"
                f" PID: {pid}\n"
                f" Log file: {log_file}\n"
                f" Meta: {meta_file}\n\n"
                f" Job kind: {job_kind}\n"
                f" Retention: {retention}\n"
                f" Owner session: {manager.session_id}\n"
                f" Supervisor: {supervisor_file}\n"
                f"Use wait_for_background_command with job_id=\"{job_id}\" "
                f"or check_background_command with pid={pid} and log_file=\"{log_file}\" "
                f"to monitor progress."
                f"{note}"
            )

        except asyncio.CancelledError:
            cleanup_pid = pid or (process.pid if process is not None else None)
            if cleanup_pid:
                _terminate_process_tree(
                    int(cleanup_pid),
                    force=False,
                    grace_seconds=1.0,
                )
            if registered:
                try:
                    manager.mark_cancelled(job_id)
                except Exception:
                    pass
            if gpu_reservation is not None:
                gpu_reservation.release()
            raise
        except asyncio.TimeoutError:
            # Defensive: the readline-based PID extraction above turns
            # its own timeouts into ShellError before this handler runs.
            # Any TimeoutError that reaches here is from somewhere else
            # in the try block (none currently exist) — keep the
            # handler so future edits that add awaits still get a
            # readable error message.
            raise ShellError("Timed out waiting for background process to start")
        except ShellError:
            if gpu_reservation is not None:
                gpu_reservation.release()
            raise
        except Exception as e:
            if gpu_reservation is not None:
                gpu_reservation.release()
            logger.error(f"Failed to start background job: {e}")
            raise ShellError(f"Failed to start background job: {e}")
        finally:
            if gpu_env_token is not None:
                _gpu_visible_devices_var.reset(gpu_env_token)


class CheckBackgroundCommandTool(BaseTool):
    """Check the status and latest log output of a background command.

    Acts as a heartbeat monitor — call periodically to track training progress,
    detect failures, and read the latest metrics from log output.
    """

    # pure status read, safe to parallelize.
    is_read_only = True

    @property
    def name(self) -> str:
        return "check_background_command"

    @property
    def description(self) -> str:
        return (
            "Check the status of a background command (heartbeat). "
            "Returns whether the process is still running and the latest log output. "
            "Call periodically (e.g., every 30-60 seconds) to monitor long-running jobs like ML training."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "job_id": create_string_property(
                    description="Durable job id returned by start_background_command. If supplied, pid/log_file are optional.",
                ),
                "pid": create_integer_property(
                    description="Process ID returned by start_background_command",
                    minimum=1,
                ),
                "log_file": create_string_property(
                    description="Path to the log file returned by start_background_command",
                ),
                "tail_lines": create_integer_property(
                    description="Number of lines to read from the end of the log file (default: 50)",
                    minimum=1,
                    maximum=500,
                    default=50,
                ),
            },
            required=[],
        )

    async def execute_with_context(
        self,
        exec_ctx: "Optional[ExecutionContext]",
        **kwargs: Any,
    ) -> str:
        token = None
        if exec_ctx is not None:
            try:
                from copanion.utils.config import get_settings
                file_base_path = getattr(get_settings(), "file_base_path", None) or "/tmp"
            except Exception:
                file_base_path = "/tmp"
            token = _job_context_var.set({
                "session_id": exec_ctx.session_id,
                "file_base_path": file_base_path,
            })
        try:
            return await self.execute(**kwargs)
        finally:
            if token is not None:
                _job_context_var.reset(token)

    async def execute(self, **kwargs) -> str:
        job_id = kwargs.get("job_id") or ""
        record = None
        manager = None
        if job_id:
            manager = _job_manager_for_id(job_id)
            record = manager.get(job_id)
            if record is None:
                raise ShellError(_unknown_job_message(manager, job_id))
            # Refresh first so the returned heartbeat includes durable state
            # changes observed since the job was started.
            record = manager.refresh(job_id)

        pid = kwargs.get("pid") or (record.pid if record else None)
        log_file = kwargs.get("log_file") or (record.log_file if record else None)
        tail_lines = kwargs.get("tail_lines", 50)

        if not pid or not log_file:
            raise ShellError("Provide either 'job_id' or both 'pid' and 'log_file'")

        pid = int(pid)
        tail_lines = int(tail_lines)

        # Check if process is alive
        is_running = (
            manager.process_alive(job_id)
            if manager is not None and record is not None
            else _pid_alive(pid)
        )

        # Try to get exit code from /proc (works for any process, not just children).
        # os.waitpid() only works for child processes, but nohup launches a grandchild,
        # so we read /proc/<pid>/stat instead.
        exit_code = None
        if not is_running:
            release_dead_gpu_reservations()
            try:
                with open(f"/proc/{pid}/stat", "r") as f:
                    # Field 3 is state, but if we got here the process is gone.
                    # This shouldn't succeed if the process is truly gone.
                    pass
            except FileNotFoundError:
                # Process gone — /proc entry doesn't exist, which is expected.
                # We can't determine exit code from /proc for a dead process.
                pass

            # Check the log file for common success/failure indicators
            # to give a better status message than "unknown"
            try:
                if os.path.exists(log_file):
                    # Read last few KB of the log to look for error signals
                    with open(log_file, "rb") as f:
                        f.seek(0, 2) # seek to end
                        size = f.tell()
                        f.seek(max(0, size - 4096))
                        tail_bytes = f.read().decode("utf-8", errors="replace")
                    tail_lower = tail_bytes.lower()
                    # Heuristic: if the tail contains traceback/error patterns, likely failed
                    has_error = any(p in tail_lower for p in [
                        "traceback (most recent call last)",
                        "error:",
                        "exception:",
                        "killed",
                        "oom",
                        "out of memory",
                        "cuda error",
                        "runtimeerror",
                    ])
                    if has_error:
                        exit_code = 1 # inferred failure
                    else:
                        exit_code = 0 # no error signals → likely success
            except Exception:
                pass # Can't read log, leave exit_code as None

        # Read log tail
        log_tail = ""
        log_size = ""
        if os.path.exists(log_file):
            try:
                file_size = os.path.getsize(log_file)
                log_size = f"{file_size:,} bytes"

                process = await asyncio.create_subprocess_exec(
                    "tail",
                    "-n",
                    str(tail_lines),
                    "--",
                    str(log_file),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=_build_subprocess_env(),
                )
                stdout, _ = await asyncio.wait_for(
                    process.communicate(), timeout=10,
                )
                log_tail = stdout.decode(errors='replace') if stdout else "(empty)"
            except Exception as e:
                log_tail = f"(error reading log: {e})"
        else:
            log_tail = "(log file not found yet)"

        # Build status report
        if record is not None and record.status == "failed":
            status_str = "FAILED"
        elif record is not None and record.status == "cancelled":
            status_str = "CANCELLED"
        elif record is not None and record.status == "completed":
            status_str = "COMPLETED (success)"
        elif is_running:
            status_str = "RUNNING"
        elif exit_code == 0:
            status_str = "COMPLETED (success)"
        elif exit_code is not None and exit_code != 0:
            status_str = "FAILED (errors detected in log)"
        else:
            status_str = "FINISHED (check log for results)"

        health = (
            manager.assess_health(job_id)
            if manager is not None and record is not None
            else assess_job_health(
                process_alive=is_running,
                status="running" if is_running else "unknown",
                log_file=str(log_file),
                progress_file=None,
                metrics_file=None,
            ).to_dict()
        )
        return (
            f"Status: {status_str}\n"
            f"Job ID: {job_id or '(not registered)'}\n"
            f"PID: {pid}\n"
            f"Log file: {log_file} ({log_size})\n"
            f"Health: {json.dumps(health, sort_keys=True)}\n"
            f"--- Last {tail_lines} lines of log ---\n"
            f"{log_tail}"
        )


class WaitForBackgroundCommandTool(BaseTool):
    """Block one agent turn until a background command finishes,
    needs review, or a non-destructive observation window elapses.

    Designed to replace the agent's manual polling loop for long
    batch jobs that emit ``progress.json`` heartbeats. While this
    tool runs, the framework's own progress-poller keeps pushing
    ``map_progress`` events to the WebUI / CLI bar — so the user
    still sees live progress, but the agent only consumes ONE LLM
    turn (this tool call) per wait window instead of N polling
    turns.

    Exit conditions:
      - ``Status: COMPLETED`` — process exited with no error markers
        in its log tail.
      - ``Status: FAILED`` — process exited and the log tail matches
        error patterns (traceback, OOM, etc.).
      - ``Status: FINISHED`` — process exited but we couldn't infer
        success/failure from the log.
      - ``Status: NEEDS_REVIEW`` — conservative health evidence warrants
        an agent decision. This is advisory and does not terminate the job.
      - ``Status: RUNNING`` — the observation window elapsed while the job
        remained alive. The job is never killed merely because a wait ended.
      - ``Status: BUDGET_LIMIT`` — the protected task-finalization window
        was reached; finite batch work is stopped and control returns so the
        agent can validate committed artifacts and finish.

    All exit messages include the final progress snapshot and the
    last log tail.
    """

    # The wait may stop a job at an explicit hard cap or committed completion,
    # and persists health snapshots, so it is intentionally not read-only.
    is_read_only = False
    is_concurrency_safe = False

    @property
    def name(self) -> str:
        return "wait_for_background_command"

    @property
    def description(self) -> str:
        return (
            "Observe a background job until it finishes, needs review, the "
            "effective task budget expires, or a non-destructive observation "
            "window ends. A committed anytime result returns immediately. "
            "Use this INSTEAD of polling "
            "check_background_command in a loop. The framework keeps "
            "pushing live progress events to the UI while this tool "
            "is waiting, so the user still sees the progress bar "
            "advance — but only ONE agent step is consumed per wait."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "job_id": create_string_property(
                    description="Durable job id returned by start_background_command. Preferred over pid/log_file when available.",
                ),
                "pid": create_integer_property(
                    description="Process ID returned by start_background_command",
                    minimum=1,
                ),
                "log_file": create_string_property(
                    description="Path to the log file returned by start_background_command",
                ),
                "progress_file": create_string_property(
                    description=(
                        "Absolute path to the progress.json the orchestrator writes "
                        "after each item. Used as a liveness signal: if its mtime "
                        "advances within stall_seconds, the job is considered healthy. "
                        "Optional — when omitted, only PID liveness + log-tail change "
                        "are used."
                    ),
                ),
                "observation_seconds": create_integer_property(
                    description=(
                        "How long this tool call may observe before returning "
                        "Status: RUNNING. This never terminates a healthy job. "
                        "Use the returned health.next_check_seconds for later waits."
                    ),
                    minimum=1,
                    maximum=86400,
                    default=900,
                ),
                "timeout_seconds": create_integer_property(
                    description=(
                        "Deprecated alias for observation_seconds. It is now "
                        "non-destructive; configure max_runtime_seconds when "
                        "starting a job if an absolute cap is required."
                    ),
                    minimum=1,
                    maximum=86400,
                ),
                "stall_seconds": create_integer_property(
                    description=(
                        "Quiet period across log, progress, metrics, and heartbeat "
                        "file mtimes before returning NEEDS_REVIEW. This never "
                        "terminates the job."
                    ),
                    minimum=30,
                    maximum=3600,
                    default=600,
                ),
                "tail_lines": create_integer_property(
                    description="Number of log lines to include in the return value (default: 50).",
                    minimum=1,
                    maximum=500,
                    default=50,
                ),
            },
            required=[],
        )

    async def execute_with_context(
        self,
        exec_ctx: "Optional[ExecutionContext]",
        **kwargs: Any,
    ) -> str:
        token = None
        emit_token = None
        if exec_ctx is not None:
            try:
                from copanion.utils.config import get_settings
                file_base_path = getattr(get_settings(), "file_base_path", None) or "/tmp"
            except Exception:
                file_base_path = "/tmp"
            token = _job_context_var.set({
                "session_id": exec_ctx.session_id,
                "file_base_path": file_base_path,
            })
            if exec_ctx.on_tool_event is not None:
                emit_token = _on_tool_event_var.set(exec_ctx.on_tool_event)
            kwargs["_deadline"] = getattr(exec_ctx, "deadline", None)
        try:
            return await self.execute(**kwargs)
        except asyncio.CancelledError:
            job_id = str(kwargs.get("job_id") or "")
            try:
                manager = _job_manager_for_id(job_id)
                record = manager.get(job_id) if job_id else None
                pid = int(kwargs.get("pid") or (record.pid if record else 0) or 0)
                # A child only stops observing. Jobs share the root's session
                # and may belong to its parent or a sibling, even with no ID.
                preserve = getattr(exec_ctx, "subagent_depth", 0) > 0 or bool(
                    record is not None
                    and (
                        record.retention == "persistent"
                        or record.preserve_on_cancel
                    )
                )
                if pid > 0 and not preserve:
                    _terminate_process_tree(
                        pid,
                        force=False,
                        grace_seconds=1.0,
                    )
                    release_dead_gpu_reservations()
                    if record is not None:
                        manager.mark_cancelled(job_id)
                if pid > 0 and exec_ctx is not None and exec_ctx.on_tool_event is not None:
                    exec_ctx.on_tool_event({
                        "type": "map_progress",
                        "progress_id": f"wait-bg-{pid}",
                        "label": f"wait bg pid={pid}",
                        "done": 0,
                        "total": 0,
                        "status": "cancelled",
                    })
                    if not preserve:
                        progress_file = kwargs.get("progress_file") or (
                            record.progress_file if record is not None else None
                        )
                        _emit_progress_file_snapshot(
                            progress_file,
                            status="cancelled",
                            note="wait cancelled",
                        )
            except Exception:
                logger.debug(
                    "Failed to stop background job after wait cancellation",
                    exc_info=True,
                )
            raise
        finally:
            if token is not None:
                _job_context_var.reset(token)
            if emit_token is not None:
                _on_tool_event_var.reset(emit_token)

    async def execute(self, **kwargs) -> str:
        job_id = kwargs.get("job_id") or ""
        manager = _job_manager_for_id(job_id)
        record = None
        if job_id:
            record = manager.get(job_id)
            if record is None:
                raise ShellError(_unknown_job_message(manager, job_id))
            record = manager.refresh(job_id)
        pid = int(kwargs.get("pid") or (record.pid if record else 0) or 0)
        log_file = kwargs.get("log_file") or (record.log_file if record else "") or ""
        progress_file = kwargs.get("progress_file") or (record.progress_file if record else "") or ""
        observation_raw = kwargs.get("observation_seconds")
        if observation_raw is None:
            observation_raw = kwargs.get("timeout_seconds", 900)
        observation_seconds = max(0.05, float(observation_raw))
        stall_seconds = max(0.05, float(kwargs.get("stall_seconds", 600)))
        tail_lines = int(kwargs.get("tail_lines", 50))
        deadline = kwargs.pop("_deadline", None)

        if not pid or not log_file:
            raise ShellError("Provide either 'job_id' or both 'pid' and 'log_file'")

        def _log_tail_bytes() -> bytes:
            try:
                with open(log_file, "rb") as f:
                    f.seek(0, 2)
                    size = f.tell()
                    f.seek(max(0, size - 4096))
                    return f.read()
            except OSError:
                return b""

        def _read_progress_text() -> str:
            if not progress_file:
                return "(progress_file not provided)"
            try:
                with open(progress_file, "r", encoding="utf-8") as f:
                    return f.read()[:500]
            except OSError as e:
                return f"(error reading progress_file: {e})"

        def _read_log_tail() -> str:
            tail = _log_tail_bytes()
            if not tail:
                return "(log empty or unreadable)"
            text = tail.decode("utf-8", errors="replace")
            lines = text.splitlines()[-tail_lines:]
            return "\n".join(lines)

        def _looks_failed(tail_text: str) -> bool:
            t = tail_text.lower()
            return any(p in t for p in [
                "traceback (most recent call last)",
                "error:", "exception:", "killed",
                "oom", "out of memory", "cuda error", "runtimeerror",
            ])

        # Poll cadence inside this tool — the agent does NOT see these
        # ticks. Short enough to detect process exit quickly, long enough
        # not to hammer the filesystem.
        tick_seconds = 5

        wait_started_at = time.time()
        job_started_at = float(record.started_at) if record else wait_started_at
        previous_health = dict(record.last_health or {}) if record is not None else {}

        def _job_alive() -> bool:
            if record is not None:
                return manager.process_alive(job_id)
            return _pid_alive(pid)

        def _health_snapshot() -> dict[str, Any]:
            if record is not None:
                return assess_job_health(
                    process_alive=_job_alive(),
                    status=record.status,
                    log_file=record.log_file,
                    progress_file=record.progress_file,
                    metrics_file=record.metrics_file,
                    health_policy=record.health_policy,
                    default_stall_seconds=stall_seconds,
                ).to_dict()
            return assess_job_health(
                process_alive=_pid_alive(pid),
                status="running" if _pid_alive(pid) else "unknown",
                log_file=log_file,
                progress_file=progress_file,
                metrics_file=None,
                health_policy=None,
                default_stall_seconds=stall_seconds,
            ).to_dict()

        def _health_key(health: dict[str, Any]) -> tuple[object, ...]:
            return (
                health.get("state"),
                tuple(health.get("reasons") or ()),
            )

        def _persist_health(health: dict[str, Any]) -> None:
            if record is None:
                return
            try:
                manager.record_health(job_id, health)
            except Exception:
                logger.debug("Failed to persist job health", exc_info=True)

        # Stable label for the wait-heartbeat map_progress events. Keyed
        # by pid so multiple concurrent waits render distinct bars. Kept
        # constant for the whole wait so the renderer updates a single
        # bar in place rather than spawning new rows each tick.
        wait_label = f"wait bg pid={pid}"
        wait_emit = _on_tool_event_var.get()

        def _last_nonempty_log_line() -> str:
            """Most recent non-empty line of the log tail, truncated.

            Surfaced via the heartbeat ``note`` field so the spinner /
            WebUI card shows live training output (epoch counters, loss,
            etc.) instead of just an elapsed-time bar.
            """
            tail = _log_tail_bytes()
            if not tail:
                return ""
            text = tail.decode("utf-8", errors="replace")
            for line in reversed(text.splitlines()):
                s = line.strip()
                if s:
                    return s[:120]
            return ""

        def _emit_wait_heartbeat(elapsed_s: float, done: bool = False) -> None:
            """Push a ``map_progress`` event so the CLI / WebUI show a
            live bar + last log line during the wait, even when the
            background job writes no ``progress.json``.

            ``done=elapsed_s`` over ``total=observation_seconds`` gives a
            "budget used" bar; the orchestrator's own progress.json (if
            any) keeps rendering as a separate, distinctly-labeled bar.
            Safe to call frequently — emitter failures are swallowed.
            """
            if wait_emit is None:
                return
            elapsed_i = max(0, int(elapsed_s))
            remaining = max(0, int(observation_seconds - elapsed_s))
            event = {
                "type": "map_progress",
                "progress_id": f"wait-bg-{pid}",
                "label": wait_label,
                "done": elapsed_i,
                "total": max(1, int(observation_seconds)),
                "eta_s": remaining,
                "note": _last_nonempty_log_line(),
            }
            if done:
                event["status"] = "done"
                event["eta_s"] = 0
            try:
                wait_emit(event)
            except Exception:
                # Heartbeat is best-effort; never break the wait loop
                # on a dead websocket / closed channel.
                pass

        logger.info(
            f"wait_for_background_command: pid={pid} "
            f"observation={observation_seconds:g}s "
            f"stall_window={stall_seconds}s progress_file={progress_file or '(none)'}"
        )

        # Emit one heartbeat immediately so the bar appears right away
        # instead of waiting up to ``tick_seconds`` for the first update.
        _emit_wait_heartbeat(0.0)

        def _stop_finite_job(
            *,
            completed: bool,
            reason: str,
            preserve_persistent: bool = False,
        ) -> bool:
            if record is not None and record.job_kind != "batch":
                return False
            if (
                preserve_persistent
                and record is not None
                and record.retention == "persistent"
            ):
                return False
            # Legacy pid/log waits have no durable service declaration, so
            # conservatively treat them as finite batch work.
            try:
                _terminate_process_tree(pid, force=False, grace_seconds=1.0)
                release_dead_gpu_reservations()
                if record is None:
                    return True
                if completed:
                    manager.mark_completed(job_id, summary=reason)
                else:
                    manager.mark_cancelled(job_id)
                return True
            except Exception:
                logger.debug("Failed to stop finite background job", exc_info=True)
                return False

        while True:
            # 1) Exit conditions: process gone or timeout reached.
            refreshed_status = None
            if record is not None:
                refreshed_status = record.status
                supervisor_ready = bool(
                    record.supervisor_file
                    and os.path.exists(record.supervisor_file)
                )
                if supervisor_ready or not _job_alive():
                    try:
                        record = manager.refresh(job_id)
                        refreshed_status = record.status
                    except Exception:
                        pass
            if not _job_alive() or refreshed_status in {
                "completed",
                "failed",
                "cancelled",
                "unknown",
            }:
                release_dead_gpu_reservations()
                tail_text = _read_log_tail()
                progress_state = progress_completion_state(progress_file)
                if refreshed_status == "failed":
                    status = "FAILED"
                    progress_note = "\nThe supervisor recorded a failed process exit."
                elif refreshed_status == "cancelled":
                    status = "CANCELLED"
                    progress_note = "\nThe job was cancelled."
                elif progress_state.get("incomplete") is True:
                    status = "FAILED"
                    progress_note = (
                        "\nProgress was incomplete when the process exited "
                        f"({progress_state.get('done')}/{progress_state.get('total')})."
                    )
                elif progress_state.get("incomplete") is False and progress_state.get("has_failures"):
                    status = "FAILED"
                    progress_note = (
                        "\nProgress completed with failed items "
                        f"({progress_state.get('completed_failed')} failed; "
                        f"{progress_state.get('done')}/{progress_state.get('total')} total)."
                    )
                elif progress_state.get("incomplete") is False:
                    status = "COMPLETED"
                    progress_note = (
                        "\nProgress reached completion "
                        f"({progress_state.get('done')}/{progress_state.get('total')})."
                    )
                elif _looks_failed(tail_text):
                    status = "FAILED"
                    progress_note = ""
                elif tail_text and tail_text != "(log empty or unreadable)":
                    status = "COMPLETED"
                    progress_note = ""
                else:
                    status = "FINISHED"
                    progress_note = ""
                elapsed = int(time.time() - wait_started_at)
                total_elapsed = int(time.time() - job_started_at)
                final_progress_status = _progress_terminal_status(progress_state)
                if final_progress_status == "done":
                    final_progress_note = "completed"
                elif final_progress_status == "failed":
                    final_progress_note = "process exited before progress completed"
                else:
                    final_progress_note = "process exited"
                _emit_progress_file_snapshot(
                    progress_file,
                    status=final_progress_status,
                    note=final_progress_note,
                )
                _emit_wait_heartbeat(float(elapsed), done=True)
                if job_id and record:
                    try:
                        manager.refresh(job_id)
                    except Exception:
                        pass
                return (
                    f"Status: {status}\n"
                    f"Job ID: {job_id or '(not registered)'}\n"
                    f"PID: {pid} (exited)\n"
                    f"Elapsed: {elapsed}s this wait; {total_elapsed}s since job start\n"
                    f"Final progress: {_read_progress_text()}{progress_note}\n"
                    f"--- Last {tail_lines} log lines ---\n"
                    f"{tail_text}"
                )

            elapsed = time.time() - wait_started_at
            total_elapsed = time.time() - job_started_at
            progress_state = progress_completion_state(progress_file)
            if progress_state.get("completion_committed"):
                artifacts = progress_state.get("artifacts") or []
                should_stop = bool(
                    record is None
                    or (
                        record.job_kind == "batch"
                        and record.stop_on_completion
                    )
                )
                if should_stop:
                    _stop_finite_job(
                        completed=True,
                        reason="committed anytime result",
                    )
                _emit_wait_heartbeat(elapsed, done=True)
                return (
                    "Status: COMPLETED\n"
                    f"Job ID: {job_id or '(not registered)'}\n"
                    "Completion source: committed progress marker\n"
                    f"Optional trailing work stopped: {'yes' if should_stop else 'no'}\n"
                    f"Artifacts: {json.dumps(artifacts)}\n"
                    f"Final progress: {_read_progress_text()}\n"
                    "Recommended action: validate the committed artifact and finalize."
                )

            if deadline is not None:
                deadline_snapshot = deadline.snapshot()
                if deadline_snapshot.work_remaining_seconds < 1:
                    stopped = _stop_finite_job(
                        completed=False,
                        reason="operational deadline work window exhausted",
                        preserve_persistent=True,
                    )
                    _emit_wait_heartbeat(elapsed, done=True)
                    if stopped:
                        _emit_progress_file_snapshot(
                            progress_file,
                            status="failed",
                            note="stopped at operational deadline",
                        )
                    return (
                        "Status: BUDGET_LIMIT\n"
                        f"Job ID: {job_id or '(not registered)'}\n"
                        f"Job disposition: {'stopped' if stopped else 'preserved'}\n"
                        f"Elapsed since job start: {int(total_elapsed)}s\n"
                        f"Hard runtime remaining: "
                        f"{deadline_snapshot.remaining_seconds:.0f}s\n"
                        f"Closure reserve: "
                        f"{deadline_snapshot.closure_reserve_seconds:.0f}s\n"
                        f"Current progress: {_read_progress_text()}\n"
                        "Recommended action: inspect and validate any best-so-far "
                        "artifact, make only bounded repairs, and finalize."
                    )
            max_runtime_seconds = (
                float(record.max_runtime_seconds)
                if record is not None and record.max_runtime_seconds is not None
                else None
            )
            if (
                max_runtime_seconds is not None
                and total_elapsed >= max_runtime_seconds
            ):
                try:
                    _terminate_process_tree(pid, force=False, grace_seconds=5.0)
                    release_dead_gpu_reservations()
                    if job_id and record:
                        record = manager.refresh(job_id)
                        if record.status == "running":
                            _terminate_process_tree(pid, force=True, grace_seconds=1.0)
                            manager.mark_cancelled(job_id)
                except Exception:
                    pass
                _emit_wait_heartbeat(elapsed, done=True)
                _emit_progress_file_snapshot(
                    progress_file,
                    status="failed",
                    note="runtime cap exceeded",
                )
                return (
                    f"Status: DEADLINE_EXCEEDED\n"
                    f"Job ID: {job_id or '(not registered)'}\n"
                    f"PID: {pid} (runtime exceeded explicit cap of "
                    f"{max_runtime_seconds:g}s)\n"
                    f"Elapsed: {int(elapsed)}s this wait; {int(total_elapsed)}s since job start\n"
                    f"Current progress: {_read_progress_text()}\n"
                    f"--- Last {tail_lines} log lines ---\n"
                    f"{_read_log_tail()}\n"
                    "(The job exceeded its separately configured destructive "
                    "runtime cap and was terminated best-effort.)"
                )

            health = _health_snapshot()
            current_health_key = _health_key(health)
            review_states = {"plateau", "degrading", "stalled", "unhealthy"}
            if (
                health.get("state") in review_states
                and current_health_key != _health_key(previous_health)
            ):
                _persist_health(health)
                _emit_wait_heartbeat(elapsed, done=True)
                return (
                    "Status: NEEDS_REVIEW\n"
                    f"Job ID: {job_id or '(not registered)'}\n"
                    f"PID: {pid} (still running)\n"
                    f"Elapsed: {int(elapsed)}s this observation; "
                    f"{int(total_elapsed)}s since job start\n"
                    f"Health: {json.dumps(health, sort_keys=True)}\n"
                    f"Current progress: {_read_progress_text()}\n"
                    f"--- Last {tail_lines} log lines ---\n"
                    f"{_read_log_tail()}\n"
                    "No automatic stop was performed. Interpret the evidence "
                    "with the experiment plan before intervening."
                )
            previous_health = health

            # Heartbeat: push elapsed + last log line to the renderer so
            # the spinner area shows a live updating bar instead of just
            # the static "wait_for_background_command" tool name. Emitted
            # every tick (~5 s) — cheap relative to the wait itself.
            _emit_wait_heartbeat(elapsed)

            if elapsed >= observation_seconds:
                _persist_health(health)
                _emit_wait_heartbeat(elapsed, done=True)
                return (
                    "Status: RUNNING\n"
                    f"Job ID: {job_id or '(not registered)'}\n"
                    f"PID: {pid} (still running; not terminated)\n"
                    f"Elapsed: {int(elapsed)}s this observation; "
                    f"{int(total_elapsed)}s since job start\n"
                    f"Health: {json.dumps(health, sort_keys=True)}\n"
                    f"Current progress: {_read_progress_text()}\n"
                    f"--- Last {tail_lines} log lines ---\n"
                    f"{_read_log_tail()}\n"
                    "Recommended action: follow health.next_check_seconds for "
                    "the next observation, or inspect/stop explicitly if the "
                    "evidence warrants intervention."
                )

            sleep_seconds = float(tick_seconds)
            sleep_seconds = min(
                sleep_seconds,
                max(0.05, observation_seconds - elapsed),
            )
            if deadline is not None:
                # Wake just before the tool-runner's phase timeout so this
                # tool can return its structured BUDGET_LIMIT result (with
                # progress) instead of being cancelled at the same instant.
                remaining_work = deadline.snapshot().work_remaining_seconds
                sleep_seconds = min(
                    sleep_seconds,
                    max(0.05, remaining_work - 0.05),
                )
            await asyncio.sleep(sleep_seconds)


class StopBackgroundCommandTool(BaseTool):
    """Stop a running background command."""

    # two stops with different job_ids are independent; safe to run
    # concurrently. Same-id stop is idempotent.
    is_concurrency_safe = True

    @property
    def name(self) -> str:
        return "stop_background_command"

    @property
    def description(self) -> str:
        return (
            "Stop a background command by sending it a termination signal. "
            "Use SIGTERM (graceful) by default, or SIGKILL (force) if the process won't stop."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "job_id": create_string_property(
                    description="Durable job id returned by start_background_command.",
                ),
                "pid": create_integer_property(
                    description="Process ID of the background command to stop",
                    minimum=1,
                ),
                "force": {
                    "type": "boolean",
                    "description": "Use SIGKILL instead of SIGTERM (default: false). Use when graceful shutdown fails.",
                    "default": False,
                },
            },
            required=[],
        )

    async def execute_with_context(
        self,
        exec_ctx: "Optional[ExecutionContext]",
        **kwargs: Any,
    ) -> str:
        token = None
        if exec_ctx is not None:
            try:
                from copanion.utils.config import get_settings
                file_base_path = getattr(get_settings(), "file_base_path", None) or "/tmp"
            except Exception:
                file_base_path = "/tmp"
            token = _job_context_var.set({
                "session_id": exec_ctx.session_id,
                "file_base_path": file_base_path,
            })
        try:
            return await self.execute(**kwargs)
        finally:
            if token is not None:
                _job_context_var.reset(token)

    async def execute(self, **kwargs) -> str:
        job_id = kwargs.get("job_id") or ""
        manager = _job_manager_for_id(job_id)
        record = manager.get(job_id) if job_id else None
        pid = kwargs.get("pid") or (record.pid if record else None)
        force = kwargs.get("force", False)

        if not pid:
            raise ShellError("Provide either 'job_id' or 'pid'")

        pid = int(pid)
        sig_name = "SIGKILL" if force else "SIGTERM"

        if record is not None and not manager.process_alive(job_id):
            try:
                manager.refresh(job_id)
            except Exception:
                pass
            return f"Process {pid} is not running (or its PID was reused)."

        try:
            cleanup = _terminate_process_tree(pid, force=bool(force), grace_seconds=3.0)
            if job_id:
                try:
                    manager.mark_cancelled(job_id)
                except Exception:
                    pass
            logger.info(f"Sent {sig_name} to process tree rooted at PID {pid}: {cleanup}")
            killed = ", ".join(str(p) for p in cleanup.get("descendants", [])) or "none"
            alive = ", ".join(str(p) for p in cleanup.get("alive_after", [])) or "none"
            return (
                f"Sent {sig_name} to process tree rooted at {pid}.\n"
                f"Descendant PIDs signalled: {killed}\n"
                f"Alive after cleanup: {alive}"
            )
        except ProcessLookupError:
            if job_id:
                try:
                    manager.mark_cancelled(job_id)
                except Exception:
                    pass
            return f"Process {pid} is not running (already terminated)."
        except PermissionError:
            raise ShellError(f"Permission denied: cannot send signal to process {pid}")
        except Exception as e:
            raise ShellError(f"Failed to stop process {pid}: {e}")


class ListBackgroundJobsTool(BaseTool):
    """List background jobs for the current session or persistent data root."""

    is_read_only = True

    @property
    def name(self) -> str:
        return "list_background_jobs"

    @property
    def description(self) -> str:
        return "List background jobs recorded for this agent session, optionally filtered by status or workspace."

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "status": create_string_property(
                    description="Optional status filter.",
                    enum=["running", "completed", "failed", "stalled", "cancelled", "unknown"],
                ),
                "workspace": create_string_property(description="Optional exact working directory filter."),
                "include_persistent_from_other_sessions": {
                    "type": "boolean",
                    "default": True,
                    "description": (
                        "Also show persistent jobs launched by earlier sessions "
                        "within this agent's data root."
                    ),
                },
            },
            required=[],
        )

    async def execute_with_context(self, exec_ctx: "Optional[ExecutionContext]", **kwargs: Any) -> str:
        token = None
        if exec_ctx is not None:
            try:
                from copanion.utils.config import get_settings
                file_base_path = getattr(get_settings(), "file_base_path", None) or "/tmp"
            except Exception:
                file_base_path = "/tmp"
            token = _job_context_var.set({
                "session_id": exec_ctx.session_id,
                "file_base_path": file_base_path,
            })
        try:
            return await self.execute(**kwargs)
        finally:
            if token is not None:
                _job_context_var.reset(token)

    async def execute(self, **kwargs) -> str:
        manager = _job_manager_from_context()
        records = manager.list_jobs(
            status=kwargs.get("status"),
            workspace=kwargs.get("workspace"),
        )
        if kwargs.get("include_persistent_from_other_sessions", True):
            seen = {record.job_id for record in records}
            for other in _other_job_managers(manager):
                for record in other.list_jobs(
                    status=kwargs.get("status"),
                    workspace=kwargs.get("workspace"),
                ):
                    if record.retention == "persistent" and record.job_id not in seen:
                        records.append(record)
                        seen.add(record.job_id)
        records.sort(key=lambda record: record.started_at, reverse=True)
        release_dead_gpu_reservations()
        return json.dumps({"jobs": [r.__dict__ for r in records]}, indent=2, sort_keys=True)


class ReattachBackgroundJobTool(BaseTool):
    """Refresh and return a durable background job record."""

    is_read_only = True

    @property
    def name(self) -> str:
        return "reattach_background_job"

    @property
    def description(self) -> str:
        return "Reattach to a background job by job_id and return its latest durable state plus a short log tail."

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "job_id": create_string_property(description="Durable job id returned by start_background_command."),
                "tail_bytes": create_integer_property(description="Log tail bytes to include.", minimum=0, maximum=20000, default=4096),
            },
            required=["job_id"],
        )

    async def execute_with_context(self, exec_ctx: "Optional[ExecutionContext]", **kwargs: Any) -> str:
        token = None
        if exec_ctx is not None:
            try:
                from copanion.utils.config import get_settings
                file_base_path = getattr(get_settings(), "file_base_path", None) or "/tmp"
            except Exception:
                file_base_path = "/tmp"
            token = _job_context_var.set({
                "session_id": exec_ctx.session_id,
                "file_base_path": file_base_path,
            })
        try:
            return await self.execute(**kwargs)
        finally:
            if token is not None:
                _job_context_var.reset(token)

    async def execute(self, **kwargs) -> str:
        job_id = kwargs.get("job_id")
        if not job_id:
            raise ShellError("'job_id' is required")
        manager = _job_manager_for_id(job_id)
        if manager.get(job_id) is None:
            raise ShellError(_unknown_job_message(manager, job_id))
        record = manager.reattach(job_id)
        health = manager.assess_health(job_id)
        tail = read_log_tail(record.log_file, max_bytes=int(kwargs.get("tail_bytes", 4096)))
        return json.dumps(
            {
                "job": record.__dict__,
                "health": health,
                "tail_excerpt": tail[-2000:],
            },
            indent=2,
            sort_keys=True,
        )
