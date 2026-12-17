"""Detached command supervisor with a portable monotonic runtime limit."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Sequence


def _process_start_time(pid: int) -> int | None:
    """Return Linux process start ticks for PID-reuse-safe status checks."""

    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = stat.rsplit(")", 1)[1].strip().split()
        return int(fields[19])
    except (IndexError, OSError, ValueError):
        return None


def _signal_process(process: subprocess.Popen[bytes], signum: int) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":  # pragma: no cover - background shell is POSIX today
        if signum == signal.SIGKILL:
            process.kill()
        else:
            process.terminate()
        return
    try:
        os.killpg(process.pid, signum)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.send_signal(signum)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _stop_process(
    process: subprocess.Popen[bytes],
    *,
    grace_seconds: float,
) -> None:
    _signal_process(process, signal.SIGTERM)
    try:
        process.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        _signal_process(process, signal.SIGKILL)
        process.wait()


def _write_status(path: Path, exit_code: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(
        json.dumps({
            "exit_code": exit_code,
            "finished_at": time.time(),
            "supervisor_pid": os.getpid(),
            "supervisor_start_time": _process_start_time(os.getpid()),
        }) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def supervise(
    command: Sequence[str],
    *,
    status_file: Path,
    max_runtime_seconds: float | None,
    termination_grace_seconds: float = 1.0,
) -> int:
    """Run one command and return 124 when its monotonic limit expires."""

    process = subprocess.Popen(list(command), start_new_session=True)
    received_signal = 0

    def request_stop(signum: int, _frame: object) -> None:
        nonlocal received_signal
        received_signal = signum

    handled_signals = [signal.SIGTERM, signal.SIGINT]
    if hasattr(signal, "SIGHUP"):
        handled_signals.append(signal.SIGHUP)
    previous_handlers = {
        signum: signal.signal(signum, request_stop)
        for signum in handled_signals
    }
    started_at = time.monotonic()
    timed_out = False
    try:
        while process.poll() is None:
            if received_signal:
                break
            if (
                max_runtime_seconds is not None
                and time.monotonic() - started_at >= max_runtime_seconds
            ):
                timed_out = True
                break
            time.sleep(0.05)

        if process.poll() is None:
            _stop_process(
                process,
                grace_seconds=max(0.0, termination_grace_seconds),
            )
        if timed_out:
            exit_code = 124
        elif received_signal:
            exit_code = 128 + received_signal
        else:
            exit_code = int(process.returncode or 0)
        _write_status(status_file, exit_code)
        return exit_code
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--status-file", type=Path, required=True)
    parser.add_argument("--max-runtime-seconds", type=float)
    parser.add_argument("--termination-grace-seconds", type=float, default=1.0)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = list(args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("a command is required after --")
    if args.max_runtime_seconds is not None and args.max_runtime_seconds <= 0:
        parser.error("--max-runtime-seconds must be positive")
    return supervise(
        command,
        status_file=args.status_file,
        max_runtime_seconds=args.max_runtime_seconds,
        termination_grace_seconds=args.termination_grace_seconds,
    )


if __name__ == "__main__":  # pragma: no cover - exercised through subprocess
    sys.exit(main())