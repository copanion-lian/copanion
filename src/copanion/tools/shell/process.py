"""Process-tree helpers for the shell tool package (liveness + teardown)."""

import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from loguru import logger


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


def _process_descendants(pid: int) -> list[int]:
    """Return descendant PIDs using /proc. Best-effort Linux helper."""
    if pid <= 0 or not os.path.isdir("/proc"):
        return []
    children_by_parent: dict[int, list[int]] = {}
    try:
        entries = [e for e in os.listdir("/proc") if e.isdigit()]
    except OSError:
        return []
    for entry in entries:
        stat_path = os.path.join("/proc", entry, "stat")
        try:
            stat = open(stat_path, "r", encoding="utf-8", errors="replace").read()
            # /proc/<pid>/stat: pid (comm) state ppid ...
            after_comm = stat.rsplit(")", 1)[1].strip().split()
            if len(after_comm) >= 2:
                ppid = int(after_comm[1])
                children_by_parent.setdefault(ppid, []).append(int(entry))
        except Exception:
            continue
    out: list[int] = []
    stack = list(children_by_parent.get(pid, []))
    while stack:
        child = stack.pop()
        if child in out:
            continue
        out.append(child)
        stack.extend(children_by_parent.get(child, []))
    return out


def _terminate_process_tree(pid: int, *, force: bool = False, grace_seconds: float = 2.0) -> dict[str, Any]:
    """Terminate a process group plus any visible descendants.

    Shell commands often spawn through bash/conda wrappers. Killing only
    the recorded parent leaves Python/GPU children alive. This helper
    targets the process group first, then enumerates descendants and
    escalates any survivors.
    """
    if pid <= 0:
        return {"pid": pid, "signals": [], "descendants": [], "alive_after": []}
    if os.name == "nt":
        args = ["taskkill", "/PID", str(pid), "/T"]
        if force:
            args.append("/F")
        signals_sent: list[str] = []
        try:
            subprocess.run(args, capture_output=True, text=True, timeout=max(5.0, grace_seconds + 3.0))
            signals_sent.append(("TASKKILL/F" if force else "TASKKILL") + f":pid:{pid}")
        except Exception as exc:
            logger.debug(f"taskkill failed for pid={pid}: {exc}")
        alive_after = [pid] if _pid_alive(pid) else []
        return {
            "pid": pid,
            "signals": signals_sent,
            "descendants": [],
            "alive_after": alive_after,
        }
    first_sig = signal.SIGKILL if force else signal.SIGTERM
    signals_sent: list[str] = []
    descendants_before = _process_descendants(pid)
    try:
        pgid = os.getpgid(pid)
    except (AttributeError, ProcessLookupError, PermissionError, OSError):
        pgid = pid
    try:
        os.killpg(pgid, first_sig)
        signals_sent.append(f"{signal.Signals(first_sig).name}:pgid:{pgid}")
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, first_sig)
            signals_sent.append(f"{signal.Signals(first_sig).name}:pid:{pid}")
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if not force and grace_seconds > 0:
        deadline = time.time() + grace_seconds
        while time.time() < deadline:
            targets = [pid] + _process_descendants(pid) + descendants_before
            if not any(_pid_alive(p) for p in set(targets)):
                break
            time.sleep(0.1)
    survivors = [p for p in set([pid] + descendants_before + _process_descendants(pid)) if _pid_alive(p)]
    if survivors and not force:
        for target in survivors:
            try:
                os.kill(target, signal.SIGKILL)
                signals_sent.append(f"SIGKILL:pid:{target}")
            except (ProcessLookupError, PermissionError, OSError):
                pass
    alive_after = [p for p in set([pid] + descendants_before + _process_descendants(pid)) if _pid_alive(p)]
    return {
        "pid": pid,
        "signals": signals_sent,
        "descendants": descendants_before,
        "alive_after": alive_after,
    }
