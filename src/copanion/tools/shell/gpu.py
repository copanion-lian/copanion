"""GPU reservation / CUDA-visibility helpers for the shell tool package."""

import hashlib
import os
import re
import shutil
import subprocess
import time
from typing import Any, Dict, Optional

from loguru import logger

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
from copanion.tools.shell._context import (
    _gpu_policy_var,
    _gpu_visible_devices_var,
    _gpu_visible_cache,
    _job_context_var,
)


def _gpu_policy_from_context() -> GpuPolicy:
    return GpuPolicy.from_dict(_gpu_policy_var.get() or {})


def _gpu_owner_label(command: str) -> str:
    job_ctx = _job_context_var.get() or {}
    session = job_ctx.get("session_id") or "default"
    task = job_ctx.get("task_id") or ""
    digest = hashlib.sha1((command or "").encode("utf-8")).hexdigest()[:10]
    return f"{session}:{task}:{digest}:{os.getpid()}"


def _reserve_gpus_for_command(command: str, *, force: bool = False) -> Optional[GpuReservation]:
    policy = _gpu_policy_from_context()
    explicit = parse_command_cuda_visible_devices(command or "")
    if explicit is None and policy.max_gpus != 0 and not force and not command_may_use_gpu(command or ""):
        return None
    try:
        return acquire_gpu_reservation(
            policy,
            command_visible_devices=explicit,
            owner=_gpu_owner_label(command),
        )
    except ValueError as exc:
        raise ShellError(
            "GPU QUOTA: "
            f"{exc}. Ask the user whether to wait for GPUs, reduce the GPU "
            "requirement, switch to a CPU/smaller plan, or change the task plan."
        ) from exc


def _soft_gpu_visible_devices_for_command(command: str) -> Optional[str]:
    policy = _gpu_policy_from_context()
    explicit = parse_command_cuda_visible_devices(command or "")
    if explicit is not None:
        return None
    return visible_devices_for_policy(policy)


def _healthy_cuda_visible_devices() -> Optional[str]:
    """Return a comma-list of healthy NVIDIA GPU ids when masking is useful.

    A single unhealthy GPU can make CUDA initialization fail globally in
    PyTorch even when other GPUs are fine. We cheaply probe each visible
    NVIDIA device and, only when at least one device fails while another
    succeeds, set CUDA_VISIBLE_DEVICES to the healthy subset for child
    commands. Results are cached briefly so normal shell usage does not
    pay an nvidia-smi tax on every command.
    """
    now = time.time()
    cached = _gpu_visible_cache.get("value")
    if now < float(_gpu_visible_cache.get("expires_at") or 0):
        return cached
    _gpu_visible_cache["expires_at"] = now + 60
    _gpu_visible_cache["value"] = None
    if not shutil.which("nvidia-smi"):
        return None
    try:
        listing = subprocess.run(
            ["nvidia-smi", "-L"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        return None
    ids = [int(m.group(1)) for m in re.finditer(r"GPU\s+(\d+)\s*:", listing.stdout or "")]
    if not ids:
        return None
    healthy: list[int] = []
    for idx in ids:
        try:
            probe = subprocess.run(
                [
                    "nvidia-smi",
                    "-i",
                    str(idx),
                    "--query-gpu=index",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if probe.returncode == 0 and str(idx) in (probe.stdout or ""):
                healthy.append(idx)
        except Exception:
            continue
    if healthy and len(healthy) < len(ids):
        value = ",".join(str(i) for i in healthy)
        _gpu_visible_cache["value"] = value
        logger.warning(
            f"GPU preflight masked unhealthy device(s); CUDA_VISIBLE_DEVICES={value}"
        )
        return value
    return None
