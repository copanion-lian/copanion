"""Unified teardown coordination for the agent framework.

Registers signal handlers (SIGTERM, SIGINT, SIGHUP, and SIGBREAK on
Windows) plus an ``atexit``
hook so shutdown-critical resources — MCP subprocesses, result-store
session directories, ChromaDB handles — are released on every path
that Python can observe:

  * normal ``return`` from main
  * uncaught exception → SystemExit
  * Ctrl-C / SIGINT
  * SIGTERM from a supervisor
  * SIGHUP on terminal close
  * SIGBREAK / Ctrl-Break (Windows only)

SIGKILL is not recoverable — the kernel kills the process before any
handler runs — but Linux sends SIGHUP to child processes that share our
process group, which typically reaps MCP stdio servers regardless.

Registration is idempotent. Callables registered here MUST be:
  * synchronous (this module runs at interpreter teardown, where the
    event loop may already be closed)
  * fast (handlers are expected to complete in well under a second each)
  * non-raising (exceptions are logged and swallowed)

For async cleanup that needs a running event loop (e.g. closing the
Playwright browser cleanly), use the normal ``try/finally`` in the main
coroutine — this module cannot await.
"""

from __future__ import annotations

import atexit
import os
import signal
import sys
import threading
import time
from typing import Callable, List, Optional, Tuple

from loguru import logger


_Callback = Tuple[str, Callable[[], None]]

_callbacks: List[_Callback] = []
_lock = threading.Lock()
_installed = False
_fired = False

# Bounded hard-exit watchdog. On a terminal/supervisor signal (SIGHUP/SIGTERM)
# we attempt a clean shutdown but also guarantee the process actually dies
# within ``_hard_exit_grace_seconds`` — otherwise a non-daemon thread or a
# pending event-loop task (e.g. a background experience-update call blocked on
# the network) can stall interpreter teardown for minutes, keeping the PID
# alive and blocking a supervisor slot. Set the grace via ``install()``.
_hard_exit_grace_seconds: float = 10.0
_hard_exit_armed = False


def register(name: str, fn: Callable[[], None]) -> None:
    """Register a synchronous cleanup callback.

    Callbacks run in LIFO order (later registrations clean up first,
    which matches construction/teardown symmetry for layered resources).

    Duplicate names replace the earlier entry — this keeps the list
    stable across re-bootstrap in long-lived processes (e.g. tests).
    """
    with _lock:
        # Replace-by-name keeps the registry idempotent when bootstrap is
        # called more than once in the same process.
        for i, (existing, _) in enumerate(_callbacks):
            if existing == name:
                _callbacks[i] = (name, fn)
                return
        _callbacks.append((name, fn))


def unregister(name: str) -> None:
    """Remove a previously-registered callback by name."""
    with _lock:
        _callbacks[:] = [(n, f) for (n, f) in _callbacks if n != name]


def _log_safe(level: str, msg: str, **kwargs) -> None:
    """Log without letting a closed stdout/stderr abort teardown.

    ``atexit`` runs after pytest and some CI harnesses close the I/O
    streams loguru writes to. Swallow those errors so cleanup proceeds.
    """
    try:
        getattr(logger, level)(msg, **kwargs)
    except (ValueError, OSError):
        pass


def run_all(reason: str = "normal") -> None:
    """Run all registered callbacks once, in LIFO order.

    Subsequent invocations are no-ops — each callback fires at most
    once per process lifetime. Safe to call from a signal handler, from
    ``atexit``, and from explicit ``try/finally`` blocks.
    """
    global _fired
    with _lock:
        if _fired:
            return
        _fired = True
        pending = list(_callbacks)

    # At atexit time, pytest / CI harnesses may have already closed the
    # stdio streams loguru writes to. Loguru's own emit() catches the
    # resulting write error and prints "Logging error in Loguru Handler
    # #N" directly to stderr — bypassing our ``_log_safe`` guard. Drop
    # loguru's handlers before running callbacks so neither our logs
    # nor subsystem-issued logs land in a closed stream.
    if reason == "atexit":
        try:
            logger.remove()
        except Exception:
            pass

    if pending:
        _log_safe(
            "info",
            f"Running {len(pending)} cleanup callback(s) (reason={reason})",
        )
    for name, fn in reversed(pending):
        try:
            fn()
        except Exception:  # noqa: BLE001 — we deliberately swallow
            _log_safe("exception", f"cleanup callback failed: {name}")


def _signal_handler(signum: int, frame) -> None:
    try:
        sig_name = signal.Signals(signum).name
    except ValueError:
        sig_name = str(signum)
    _log_safe("warning", f"Received {sig_name}; running cleanup")
    # For terminal/supervisor signals (SIGHUP terminal-close, SIGTERM
    # supervisor-kill, SIGBREAK Ctrl-Break on Windows) arm a bounded hard-exit
    # BEFORE running cleanup, so the process is guaranteed to die within the
    # grace window even if a cleanup callback, a non-daemon thread, or a pending
    # event-loop task would otherwise stall teardown. SIGINT is intentionally
    # excluded: Ctrl-C keeps the KeyboardInterrupt unwind so the async path can
    # still drain background work cleanly for an interactive user.
    if signum != signal.SIGINT:
        _arm_hard_exit(signum)
    run_all(reason=sig_name)
    # Re-raise the default behavior so the caller (or the main loop's
    # finally blocks) still observes the interruption. For SIGINT we
    # raise KeyboardInterrupt so asyncio can unwind normally; for other
    # signals we exit with the conventional 128+signum code.
    if signum == signal.SIGINT:
        raise KeyboardInterrupt()
    sys.exit(128 + signum)


def _arm_hard_exit(signum: int) -> None:
    """Start a daemon watchdog that force-exits after the grace period.

    ``sys.exit()`` only raises ``SystemExit`` on the main thread; the
    interpreter then blocks at teardown waiting for non-daemon threads
    (asyncio's default executor threads doing embeddings / Chroma writes are
    non-daemon) and for un-stopped loop work. A single stuck network call can
    therefore hang the process for minutes. This watchdog is a daemon thread —
    so it never itself blocks exit — that sleeps for the grace period and then
    calls ``os._exit`` (which bypasses thread joins and finalizers, terminating
    immediately). If the clean ``sys.exit`` path finishes first, the process is
    already gone and the watchdog dies with it. Idempotent: arms at most once.

    Lock-free on purpose: this is the last-resort guarantee that the process
    exits even when something is stuck, so it must NOT depend on acquiring
    ``_lock`` — a signal can interrupt the main thread mid-``_lock``-hold, and a
    re-entrant acquire here would deadlock the very rescue path. The
    check-and-set is GIL-atomic; a rare double-arm merely starts two identical
    daemons (the first ``os._exit`` wins), which is harmless.
    """
    global _hard_exit_armed
    if _hard_exit_armed:
        return
    _hard_exit_armed = True
    grace = _hard_exit_grace_seconds
    if grace is None or grace <= 0:
        return  # disabled

    def _hard_exit() -> None:
        time.sleep(grace)
        _log_safe(
            "warning",
            f"Clean shutdown did not finish within {grace:g}s; forcing exit",
        )
        os._exit(128 + signum)

    threading.Thread(
        target=_hard_exit, name="hard-exit-watchdog", daemon=True
    ).start()


def install(hard_exit_grace_seconds: Optional[float] = None) -> None:
    """Install signal + atexit handlers. Idempotent across calls.

    Args:
        hard_exit_grace_seconds: When provided, updates the bounded hard-exit
            grace (see ``_arm_hard_exit``). This is applied on every call that
            supplies it — even after handlers are already installed — so a
            later, settings-aware caller (``bootstrap_agent``) can override the
            default that an earlier bare ``install()`` left in place.
    """
    global _installed, _hard_exit_grace_seconds
    with _lock:
        if hard_exit_grace_seconds is not None:
            _hard_exit_grace_seconds = float(hard_exit_grace_seconds)
        if _installed:
            return
        _installed = True

    # atexit always fires on clean interpreter shutdown, SystemExit, and
    # uncaught exceptions that propagate to the top-level handler.
    atexit.register(run_all, reason="atexit")

    # Signal handlers supplement atexit by covering SIGTERM (supervisor
    # kill) and giving us a chance to log SIGHUP before exit.
    # Portability: SIGHUP doesn't exist on Windows and SIGBREAK (Ctrl-Break)
    # exists only on Windows; resolve both via getattr so the list stays valid
    # on every platform (missing entries are None and skipped below).
    _signals = [
        signal.SIGTERM,
        getattr(signal, "SIGHUP", None),
        getattr(signal, "SIGBREAK", None),
        signal.SIGINT,
    ]
    for sig in _signals:
        if sig is None:
            continue
        try:
            signal.signal(sig, _signal_handler)
        except (ValueError, OSError):
            # Not available on this platform or not on the main thread.
            pass


def reap_process_children(grace_seconds: float = 5.0) -> int:
    """Send SIGTERM to all descendant processes, wait, then SIGKILL.

    Covers MCP stdio subprocesses, browser chromium processes started
    by Playwright, and any shell-tool subprocess that outlived its
    parent for any reason.

    Returns the number of processes actually killed; safe to call when
    there are no children (returns 0). Uses psutil which is already a
    project dependency for process introspection.
    """
    try:
        import psutil
    except ImportError:
        logger.debug("psutil not available — skipping child-process reap")
        return 0

    try:
        me = psutil.Process()
        children = me.children(recursive=True)
    except psutil.Error:
        return 0

    if not children:
        return 0

    for child in children:
        try:
            child.terminate()
        except psutil.Error:
            pass

    _, alive = psutil.wait_procs(children, timeout=grace_seconds)
    for child in alive:
        try:
            child.kill()
        except psutil.Error:
            pass

    if children:
        _log_safe(
            "info",
            f"Reaped {len(children)} child process(es) "
            f"({len(alive)} required SIGKILL)",
        )
    return len(children)
