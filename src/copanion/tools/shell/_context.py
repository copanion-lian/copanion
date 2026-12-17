"""Shared ContextVars and marker-file constants for the shell tool package.

These module-level globals are referenced across the shell tool modules
(``tools``, ``gpu``, ``progress``). Keeping them in one dependency-free module
ensures a single ContextVar instance per name (duplicating them would silently
break cwd / GPU / event propagation) and avoids import cycles.
"""

import contextvars
from pathlib import Path
from typing import Any, Callable, Dict, Optional


_workspace_cwd_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "copanion_shell_workspace_cwd", default=None
)

# Per-call event emitter. Set inside ``execute_with_context`` from
# ``ExecutionContext.on_tool_event`` and read by ``execute()`` to push
# heartbeat / progress events out to the WebUI while a long-running
# child process is still alive. Same ContextVar pattern as
# ``_workspace_cwd_var`` — keeps the value scoped to the current async
# task so concurrent tool calls don't cross-emit.
_on_tool_event_var: contextvars.ContextVar[
    Optional[Callable[[Dict[str, Any]], None]]
] = contextvars.ContextVar("copanion_shell_on_tool_event", default=None)

# Per-call disk-spill path for the current ``execute_command`` call's
# full raw stdout+stderr. Set inside ``execute_with_context`` from the
# resolved file_base_path + session_id, read by ``_wait_with_heartbeat``
# to append each chunk to disk as it streams out of the child process.
# When ``None`` (no file_base_path, or path creation failed), the call
# runs without disk-spill — its raw output is only available via the
# tool's normal return value. See ``_make_cmd_log_path``.
_cmd_log_path_var: contextvars.ContextVar[Optional["Path"]] = contextvars.ContextVar(
    "copanion_shell_cmd_log_path", default=None
)
_job_context_var: contextvars.ContextVar[Dict[str, str]] = contextvars.ContextVar(
    "copanion_shell_job_context", default={}
)
_gpu_policy_var: contextvars.ContextVar[Dict[str, Any]] = contextvars.ContextVar(
    "copanion_shell_gpu_policy", default={}
)
_gpu_visible_devices_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "copanion_shell_gpu_visible_devices", default=None
)
_subprocess_env_var: contextvars.ContextVar[Dict[str, str]] = contextvars.ContextVar(
    "copanion_shell_subprocess_env", default={}
)
_gpu_visible_cache: Dict[str, Any] = {"expires_at": 0.0, "value": None}
_VALIDATION_STATE_FILE = ".copanion_validation_state.json"
_EXPERIMENT_RUN_RECEIPT_FILE = ".copanion_experiment_run_receipt.json"
