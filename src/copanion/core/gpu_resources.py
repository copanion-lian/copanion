"""Primitive GPU quota parsing and cooperative reservations.

This module is intentionally small. It does not try to be a cluster
scheduler; it gives Copanion a deterministic boundary for GPU use:

* admins may optionally restrict visible GPUs through environment variables;
* users may state a per-task maximum in natural language;
* shell tools can reserve a subset with lock files and inject
  CUDA_VISIBLE_DEVICES.

The default admin policy is unlimited, which is appropriate for a user running
Copanion on their own workstation.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional


@dataclass(frozen=True)
class GpuPolicy:
    """Task-local GPU visibility policy."""

    max_gpus: Optional[int] = None
    allowed_devices: Optional[tuple[str, ...]] = None
    source: str = "unlimited"

    @property
    def constrained(self) -> bool:
        return self.max_gpus is not None or self.allowed_devices is not None

    def to_dict(self) -> dict:
        return {
            "max_gpus": self.max_gpus,
            "allowed_devices": list(self.allowed_devices) if self.allowed_devices is not None else None,
            "source": self.source,
            "constrained": self.constrained,
        }

    @classmethod
    def from_dict(cls, data: object) -> "GpuPolicy":
        if not isinstance(data, dict):
            return cls()
        allowed = data.get("allowed_devices")
        max_gpus = data.get("max_gpus")
        try:
            max_value = int(max_gpus) if max_gpus is not None else None
        except (TypeError, ValueError):
            max_value = None
        return cls(
            max_gpus=max_value,
            allowed_devices=tuple(str(x) for x in allowed) if isinstance(allowed, list) else None,
            source=str(data.get("source") or "unlimited"),
        )


@dataclass
class GpuReservation:
    """A cooperative reservation represented by lock files."""

    devices: tuple[str, ...]
    lock_paths: tuple[Path, ...]
    owner: str

    @property
    def visible_devices(self) -> str:
        return ",".join(self.devices)

    def update_owner_pid(self, pid: int) -> None:
        for path in self.lock_paths:
            try:
                data = _read_json(path)
                if not isinstance(data, dict):
                    data = {}
                data["pid"] = int(pid)
                data["updated_at"] = time.time()
                path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
            except OSError:
                pass

    def release(self) -> None:
        for path in self.lock_paths:
            try:
                data = _read_json(path)
                if isinstance(data, dict) and data.get("owner") not in {None, self.owner}:
                    continue
                path.unlink(missing_ok=True)
            except OSError:
                pass


def policy_from_instruction(text: str) -> GpuPolicy:
    """Parse a dynamic task instruction into a GPU policy.

    The parser is deliberately conservative. It only extracts common quota
    phrasings and explicit GPU lists; everything else remains unlimited.
    Admin caps are merged later by ``merge_with_admin_policy``.
    """
    raw = text or ""
    lower = raw.lower()
    if re.search(
        r"\b(no\s+gpus?\s+limit|no\s+limit\s+on\s+gpus?|unlimited\s+gpus?|"
        r"use\s+(?:all|any)\s+gpus?|all\s+gpus?\s+allowed)\b",
        lower,
    ):
        return GpuPolicy(source="user:unlimited")
    if re.search(r"\b(cpu\s*only|no\s+gpus?|without\s+gpus?|do\s+not\s+use\s+gpus?)\b", lower):
        return GpuPolicy(max_gpus=0, allowed_devices=(), source="user:cpu-only")

    explicit = _extract_explicit_gpu_list(raw)
    if explicit is not None:
        return GpuPolicy(
            max_gpus=len(explicit),
            allowed_devices=tuple(explicit),
            source="user:explicit-devices",
        )

    count = _extract_gpu_count(lower)
    if count is not None:
        return GpuPolicy(max_gpus=max(0, count), source="user:max-count")
    return GpuPolicy()


def merge_with_admin_policy(user_policy: GpuPolicy) -> GpuPolicy:
    """Merge task policy with optional admin environment caps."""
    admin_devices = _admin_allowed_devices()
    admin_max = _admin_max_gpus()

    allowed: Optional[tuple[str, ...]] = admin_devices
    if user_policy.allowed_devices is not None:
        if allowed is None:
            allowed = user_policy.allowed_devices
        else:
            allowed = tuple(d for d in user_policy.allowed_devices if d in set(allowed))

    max_values = [v for v in (admin_max, user_policy.max_gpus) if v is not None]
    max_gpus = min(max_values) if max_values else None
    if allowed is not None and max_gpus is not None:
        allowed = allowed[:max_gpus]
    if allowed is not None and max_gpus is None and user_policy.allowed_devices is not None:
        max_gpus = len(allowed)

    sources = []
    if admin_devices is not None or admin_max is not None:
        sources.append("admin")
    if user_policy.constrained or user_policy.source != "unlimited":
        sources.append(user_policy.source)
    return GpuPolicy(
        max_gpus=max_gpus,
        allowed_devices=allowed,
        source="+".join(sources) if sources else "unlimited",
    )


def resolve_task_gpu_policy(text: str) -> GpuPolicy:
    return merge_with_admin_policy(policy_from_instruction(text))


def acquire_gpu_reservation(
    policy: GpuPolicy,
    *,
    command_visible_devices: Optional[tuple[str, ...]] = None,
    owner: str,
    lock_dir: Optional[str] = None,
) -> Optional[GpuReservation]:
    """Reserve GPUs for a subprocess, or return None when unconstrained."""
    if not policy.constrained and command_visible_devices is None:
        return None

    allowed = _effective_allowed_devices(policy)
    if policy.max_gpus == 0:
        if command_visible_devices and len(command_visible_devices) > 0:
            raise ValueError("GPU quota is zero, but command requests CUDA_VISIBLE_DEVICES")
        return GpuReservation(devices=(), lock_paths=(), owner=owner)
    if allowed == ():
        raise ValueError("no GPU devices are allowed by the current quota")

    if command_visible_devices is not None:
        requested = tuple(command_visible_devices)
        if policy.max_gpus is not None and len(requested) > policy.max_gpus:
            raise ValueError(
                f"command requests {len(requested)} GPU(s), exceeding quota {policy.max_gpus}"
            )
        if allowed is not None:
            disallowed = [d for d in requested if d not in set(allowed)]
            if disallowed:
                raise ValueError(
                    "command requests GPU device(s) outside allowed quota: "
                    + ",".join(disallowed)
                )
        devices = requested
        paths = _acquire_lock_files(devices, owner=owner, lock_dir=lock_dir)
    else:
        pool = allowed if allowed is not None else tuple(visible_gpu_ids())
        needed = policy.max_gpus if policy.max_gpus is not None else len(pool)
        devices, paths = _acquire_available_lock_files(
            pool,
            needed=max(0, needed),
            owner=owner,
            lock_dir=lock_dir,
        )

    if not devices:
        return GpuReservation(devices=(), lock_paths=(), owner=owner)
    return GpuReservation(devices=devices, lock_paths=tuple(paths), owner=owner)


def visible_devices_for_policy(policy: GpuPolicy) -> Optional[str]:
    """Return a CUDA_VISIBLE_DEVICES value that respects a policy without locking.

    This soft view is useful for commands that are not obviously GPU jobs but
    may still import CUDA-capable libraries from a generic script name.
    """
    if not policy.constrained:
        return None
    if policy.max_gpus == 0:
        return ""
    allowed = _effective_allowed_devices(policy)
    if allowed == ():
        return ""
    pool = allowed if allowed is not None else tuple(visible_gpu_ids())
    if policy.max_gpus is not None:
        pool = pool[: policy.max_gpus]
    if not pool:
        return None
    return ",".join(pool)


def release_dead_gpu_reservations(lock_dir: Optional[str] = None) -> int:
    """Remove lock files whose recorded owner PID is no longer alive."""
    root = Path(lock_dir or os.environ.get("COPANION_GPU_LOCK_DIR") or "/tmp/copanion-gpu-locks")
    try:
        paths = list(root.glob("gpu_*.lock"))
    except OSError:
        return 0
    removed = 0
    for path in paths:
        before = path.exists()
        _remove_stale_lock(path)
        if before and not path.exists():
            removed += 1
    return removed


def command_may_use_gpu(command: str) -> bool:
    """Best-effort command classifier for when a GPU quota should be enforced.

    This is intentionally a small lexical primitive, not a scheduler. It avoids
    reserving GPUs for ordinary file/status commands while still catching the
    common ways GPU work is launched: explicit CUDA variables, GPU runtimes,
    ML frameworks, and training/evaluation script names.

    Remote-dispatch commands (``ssh``, ``scp``, ``rsync``, …) are
    classified as non-GPU regardless of body content: the work runs on
    another host, so the local quota is irrelevant. Without this guard,
    a literal ``ssh host 'python train.py'`` would match the
    ``python``/``train`` patterns below and consume a phantom local-GPU
    reservation even though no local GPU was needed.
    """
    from copanion.core.remote_dispatch import is_remote_dispatch_command

    text = command or ""
    if is_remote_dispatch_command(text):
        return False
    lower = text.lower()
    if "cuda_visible_devices" in lower:
        return True
    patterns = (
        r"\b(cuda|cudnn|nvidia-smi|gpu|gpus)\b",
        r"\b(torchrun|deepspeed|accelerate|horovodrun|mpirun|srun)\b",
        r"\b(pytorch|torch|tensorflow|jax|cupy|triton|vllm|transformers)\b",
        r"\b(train|training|finetune|fine[-_ ]?tune|benchmark|eval|inference|generate|run_matrix)\b",
        r"\b(llama|mistral|qwen|gpt|bert|clip|diffusion|stable[-_ ]?diffusion)\b",
    )
    return any(re.search(pattern, lower) for pattern in patterns)


def parse_command_cuda_visible_devices(command: str) -> Optional[tuple[str, ...]]:
    """Return explicit CUDA_VISIBLE_DEVICES from shell text if present."""
    matches = list(
        re.finditer(
            r"(?:^|[\s;&|]|\benv\s+)CUDA_VISIBLE_DEVICES\s*=\s*(['\"]?)([^'\"\s;&|]*)\1",
            command or "",
        )
    )
    if not matches:
        return None
    raw = matches[-1].group(2).strip()
    if raw in {"", "-1", "none", "None", "cpu", "CPU"}:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def visible_gpu_ids() -> list[str]:
    """Return physical GPU ids visible to nvidia-smi."""
    if not _which("nvidia-smi"):
        return []
    try:
        result = subprocess.run(
            ["nvidia-smi", "-L"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:
        return []
    if result.returncode != 0:
        return []
    return [m.group(1) for m in re.finditer(r"GPU\s+(\d+)\s*:", result.stdout or "")]


def gpu_policy_hint(policy: GpuPolicy) -> str:
    if not policy.constrained:
        return "gpu_quota: unlimited"
    if policy.max_gpus == 0 or policy.allowed_devices == ():
        return "gpu_quota: CPU only; do not launch CUDA/GPU jobs."
    parts = ["gpu_quota:"]
    if policy.max_gpus is not None:
        parts.append(f"max {policy.max_gpus} GPU(s)")
    if policy.allowed_devices:
        parts.append(f"allowed CUDA_VISIBLE_DEVICES={','.join(policy.allowed_devices)}")
    parts.append(f"source={policy.source}")
    return " ".join(parts)


def _extract_gpu_count(lower: str) -> Optional[int]:
    patterns = (
        r"\b(?:at\s+most|no\s+more\s+than|maximum|max|up\s+to|limit(?:ed)?\s+to)\s+(\d+)\s+gpus?\b",
        r"\bdo\s+not\s+use\s+more\s+than\s+(\d+)\s+gpus?\b",
        r"\buse\s+(?:only\s+)?(\d+)\s+gpus?\b",
        r"\b(\d+)\s+gpus?\s+(?:max|maximum|limit)\b",
    )
    for pattern in patterns:
        match = re.search(pattern, lower)
        if match:
            return int(match.group(1))
    if re.search(r"\bsingle\s+gpu\b|\bone\s+gpu\b", lower):
        return 1
    return None


def _extract_explicit_gpu_list(text: str) -> Optional[list[str]]:
    patterns = (
        r"\bCUDA_VISIBLE_DEVICES\s*=\s*([0-9,\s]+)",
        r"\b(?:use|restrict(?:ed)?\s+to|only)\s+gpus?\s+([0-9,\sand]+)",
        r"\bgpus?\s*[:=]\s*([0-9,\sand]+)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        raw = match.group(1)
        devices = re.findall(r"\d+", raw)
        if devices:
            return devices
    return None


def _admin_allowed_devices() -> Optional[tuple[str, ...]]:
    raw = (
        os.environ.get("COPANION_GPU_ADMIN_VISIBLE_DEVICES")
        or os.environ.get("COPANION_ADMIN_VISIBLE_GPUS")
    )
    if raw is None:
        raw = os.environ.get("CUDA_VISIBLE_DEVICES")
    if raw is None or raw.strip() == "":
        return None
    if raw.strip() in {"-1", "none", "None", "cpu", "CPU"}:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _admin_max_gpus() -> Optional[int]:
    raw = (
        os.environ.get("COPANION_GPU_ADMIN_MAX_COUNT")
        or os.environ.get("COPANION_ADMIN_MAX_GPUS")
    )
    if raw is None or raw.strip() == "":
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        return None


def _effective_allowed_devices(policy: GpuPolicy) -> Optional[tuple[str, ...]]:
    allowed = policy.allowed_devices
    if allowed is None:
        admin = _admin_allowed_devices()
        if admin is not None:
            allowed = admin
    if allowed is not None:
        return allowed
    return None


def _acquire_lock_files(
    devices: Iterable[str],
    *,
    owner: str,
    lock_dir: Optional[str],
) -> list[Path]:
    root = Path(lock_dir or os.environ.get("COPANION_GPU_LOCK_DIR") or "/tmp/copanion-gpu-locks")
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o777)
    except OSError:
        pass
    acquired: list[Path] = []
    try:
        for device in devices:
            path = root / f"gpu_{_safe_device_name(device)}.lock"
            _remove_stale_lock(path)
            payload = {
                "device": device,
                "owner": owner,
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "created_at": time.time(),
                "updated_at": time.time(),
            }
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, indent=2, sort_keys=True))
            acquired.append(path)
    except FileExistsError as exc:
        for path in acquired:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise ValueError(
            "GPU device is already reserved by another Copanion process: "
            f"{getattr(exc, 'filename', '')}"
        ) from exc
    except Exception:
        for path in acquired:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    return acquired


def _acquire_available_lock_files(
    devices: Iterable[str],
    *,
    needed: int,
    owner: str,
    lock_dir: Optional[str],
) -> tuple[tuple[str, ...], list[Path]]:
    if needed <= 0:
        return (), []
    selected: list[str] = []
    acquired: list[Path] = []
    for device in devices:
        try:
            paths = _acquire_lock_files([device], owner=owner, lock_dir=lock_dir)
        except ValueError:
            continue
        selected.append(str(device))
        acquired.extend(paths)
        if len(selected) >= needed:
            break
    if not selected:
        raise ValueError("no allowed GPU devices are currently available")
    return tuple(selected), acquired


def _remove_stale_lock(path: Path) -> None:
    data = _read_json(path)
    if not isinstance(data, dict):
        return
    pid = data.get("pid")
    try:
        pid_i = int(pid)
    except (TypeError, ValueError):
        pid_i = 0
    if pid_i <= 0 or not _pid_alive(pid_i):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _pid_alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        suffix = stat.rsplit(")", 1)[1].strip().split()
        if suffix and suffix[0] == "Z":
            return False
    except (IndexError, OSError):
        pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _safe_device_name(device: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(device))


def _which(name: str) -> Optional[str]:
    for part in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(part) / name
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None
