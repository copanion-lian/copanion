"""Tests for the bounded hard-exit watchdog and background-task
cancellation on shutdown — the "post-cancel hang" fix.

Background: a SIGHUP'd ``copanion run`` could stay alive for minutes after its
agent stream was cancelled, because ``sys.exit()`` in the signal handler does
not force termination when a non-daemon thread or a pending event-loop task
(e.g. a background experience-update call blocked on the network) stalls
interpreter teardown. The watchdog arms a daemon thread that ``os._exit``s within a
bounded grace on SIGHUP/SIGTERM; background-task cancellation clears in-flight tasks so the
clean path can converge.
"""

from __future__ import annotations

import signal
import threading
import types

import pytest

import copanion.core.cleanup as cleanup
from copanion.core.agent import Agent


@pytest.fixture(autouse=True)
def _reset_cleanup_state():
    """Isolate the cleanup module's global state for each test."""
    saved = (
        cleanup._installed,
        cleanup._fired,
        cleanup._hard_exit_armed,
        cleanup._hard_exit_grace_seconds,
        list(cleanup._callbacks),
    )
    cleanup._installed = False
    cleanup._fired = False
    cleanup._hard_exit_armed = False
    cleanup._hard_exit_grace_seconds = 10.0
    cleanup._callbacks.clear()
    try:
        yield
    finally:
        (
            cleanup._installed,
            cleanup._fired,
            cleanup._hard_exit_armed,
            cleanup._hard_exit_grace_seconds,
            cb,
        ) = saved
        cleanup._callbacks[:] = cb


# ── bounded hard-exit watchdog ─────────────────────────────────────────


def test_arm_hard_exit_fires_os_exit_after_grace(monkeypatch):
    fired = {}
    done = threading.Event()

    def fake_exit(code):  # never actually exit the test process
        fired["code"] = code
        done.set()

    monkeypatch.setattr(cleanup.os, "_exit", fake_exit)
    cleanup._hard_exit_grace_seconds = 0.05

    cleanup._arm_hard_exit(signal.SIGHUP)

    assert done.wait(2.0), "watchdog never fired os._exit"
    assert fired["code"] == 128 + int(signal.SIGHUP)


def test_arm_hard_exit_is_idempotent(monkeypatch):
    calls = []
    done = threading.Event()

    def fake_exit(code):
        calls.append(code)
        done.set()

    monkeypatch.setattr(cleanup.os, "_exit", fake_exit)
    cleanup._hard_exit_grace_seconds = 0.05

    cleanup._arm_hard_exit(signal.SIGTERM)
    cleanup._arm_hard_exit(signal.SIGTERM)  # second call must be a no-op

    assert done.wait(2.0)
    # Give any erroneously-spawned second watchdog time to also fire.
    threading.Event().wait(0.2)
    assert calls == [128 + int(signal.SIGTERM)], f"expected one fire, got {calls}"


def test_arm_hard_exit_disabled_when_grace_zero(monkeypatch):
    fired = threading.Event()
    monkeypatch.setattr(cleanup.os, "_exit", lambda code: fired.set())
    cleanup._hard_exit_grace_seconds = 0

    cleanup._arm_hard_exit(signal.SIGHUP)

    assert not fired.wait(0.3), "watchdog fired even though grace was 0 (disabled)"


def test_signal_handler_arms_for_sighup(monkeypatch):
    armed = []
    monkeypatch.setattr(cleanup, "_arm_hard_exit", lambda s: armed.append(s))

    with pytest.raises(SystemExit):
        cleanup._signal_handler(int(signal.SIGHUP), None)

    assert armed == [int(signal.SIGHUP)]


def test_signal_handler_does_not_arm_for_sigint(monkeypatch):
    armed = []
    monkeypatch.setattr(cleanup, "_arm_hard_exit", lambda s: armed.append(s))

    # SIGINT keeps the KeyboardInterrupt unwind and must NOT arm the watchdog.
    with pytest.raises(KeyboardInterrupt):
        cleanup._signal_handler(int(signal.SIGINT), None)

    assert armed == []


def test_install_updates_grace_even_after_installed(monkeypatch):
    # Don't touch the real process signal/atexit handlers in the test.
    monkeypatch.setattr(cleanup.signal, "signal", lambda *a, **k: None)
    monkeypatch.setattr(cleanup.atexit, "register", lambda *a, **k: None)

    cleanup.install(hard_exit_grace_seconds=3.5)
    assert cleanup._hard_exit_grace_seconds == 3.5
    assert cleanup._installed is True

    # A later settings-aware call still overrides the grace.
    cleanup.install(hard_exit_grace_seconds=7.0)
    assert cleanup._hard_exit_grace_seconds == 7.0

    # A bare call leaves the grace untouched.
    cleanup.install()
    assert cleanup._hard_exit_grace_seconds == 7.0


# ── cancel in-flight background tasks on shutdown ───────────────────────


class _FakeTask:
    def __init__(self, done: bool):
        self._done = done
        self.cancelled = False

    def done(self) -> bool:
        return self._done

    def cancel(self) -> None:
        self.cancelled = True


def test_cancel_background_tasks_cancels_only_pending():
    pending1, finished, pending2 = _FakeTask(False), _FakeTask(True), _FakeTask(False)
    stub = types.SimpleNamespace(_bg_tasks={pending1, finished, pending2})

    n = Agent.cancel_background_tasks(stub)

    assert n == 2
    assert pending1.cancelled and pending2.cancelled
    assert not finished.cancelled  # already done → left alone


def test_cancel_background_tasks_no_attr_is_safe():
    assert Agent.cancel_background_tasks(types.SimpleNamespace()) == 0


def test_cancel_background_tasks_swallows_cancel_errors():
    class _BadTask:
        def done(self):
            return False

        def cancel(self):
            raise RuntimeError("boom")

    stub = types.SimpleNamespace(_bg_tasks=[_BadTask()])
    # Must not raise, and counts nothing it couldn't cancel.
    assert Agent.cancel_background_tasks(stub) == 0


def test_weakref_registration_does_not_pin_the_owner():
    """The shutdown-cancel callback must not keep its Agent alive.

    Agent.__init__ registers the cancel callback via a weakref closure so the
    module-global cleanup registry does not pin Agent instances (subagents
    carry full conversation history). This replicates that pattern and asserts
    the owner is still garbage-collectable and the dead-ref callback is a safe
    no-op.
    """
    import gc
    import weakref as _weakref

    class _Owner:
        def __init__(self, sid):
            self._session_id = sid
            ref = _weakref.ref(self)

            def _cb(_ref=ref):
                obj = _ref()
                if obj is not None:
                    obj.cancel_background_tasks()

            cleanup.register(f"agent-background-tasks-{sid}", _cb)

        def cancel_background_tasks(self):
            return 0

    owner = _Owner("sess-x")
    owner_ref = _weakref.ref(owner)
    assert any(n == "agent-background-tasks-sess-x" for n, _ in cleanup._callbacks)

    del owner
    gc.collect()
    assert owner_ref() is None, "registry pinned the owner (memory leak)"

    # The now-dead-ref callback must still run as a harmless no-op.
    for name, fn in cleanup._callbacks:
        if name == "agent-background-tasks-sess-x":
            fn()

