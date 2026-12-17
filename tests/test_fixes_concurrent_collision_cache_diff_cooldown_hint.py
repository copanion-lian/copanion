"""Regression tests for three fixes landed together:

1. **Concurrent cross-task workspace collision** —
   ``WorkspaceRegistry.is_owned_by_other_live_task`` plus
   ``SetCurrentWorkspaceTool`` ownership guard now refuse to let a
   *fresh* task bind to a workspace whose recording process is still
   alive, while still allowing a resume against a dead-owner workspace.

2. **Cache-prefix break diff** —
   ``compute_cacheable_fingerprint_with_segments`` now exposes per-
   segment fingerprints and ``CacheFingerprintTracker.observe`` logs a
   structured diff (sys / tools / specific message positions) when a
   real break is detected.

3. **Cooldown rejection surfaces the recovery hint** —
   ``LocalShellTool._check_cooldown`` now re-uses the per-signature
   last-failure stash to prepend the same ``[recovery hint]`` (e.g.
   ``pip install <pkg>``) that the per-failure formatter produces,
   so the agent sees the targeted remediation at cooldown time
   instead of only a generic loop-breaker advisory.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from copanion.llm.cache_fingerprint import (
    CacheFingerprintTracker,
    compute_cacheable_fingerprint,
    compute_cacheable_fingerprint_with_segments,
)
from copanion.skills.workspace_registry import (
    WorkspaceRegistry,
    _is_pid_alive,
)
from copanion.tools.shell.tools import ExecuteCommandTool
from copanion.tools.workspace import SetCurrentWorkspaceTool


# ── Helpers ──────────────────────────────────────────────────────────


def _make_workspace(base: Path, slug: str) -> str:
    """Create a workspace directory and return its absolute path."""
    ws = base / "research" / slug / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return str(ws)


def _make_tool(
    registry: WorkspaceRegistry,
    task_hash: str,
    holder: list,
) -> SetCurrentWorkspaceTool:
    return SetCurrentWorkspaceTool(
        set_active_workspace=lambda p: holder.append(p),
        get_task_text=lambda: f"task text for {task_hash}",
        get_task_hash=lambda: task_hash,
        registry=registry,
    )


# ── 1. Concurrent cross-task workspace collision ─────────────────────


class TestConcurrentWorkspaceCollision:
    """Reproduces the T08↔T11 pattern from copanion255:

    * T08 (a fresh task) auto-provisions ``workspaces/ai-scientist-…``
      and records itself as the owner (owner_pid = its live process).
    * T11 (a different fresh task) starts a few seconds later, sees the
      same topic, and calls ``set_current_workspace`` on T08's path.
    * Before the fix, T11 happily rebinds and both tasks now mutate the
      same ``deliverables/report.md``.
    * After the fix, the second bind is refused because T08's owner_pid
      is still alive.
    """

    @pytest.mark.asyncio
    async def test_fresh_task_refused_when_owner_pid_alive(self, tmp_path):
        registry = WorkspaceRegistry(str(tmp_path))
        ws = _make_workspace(tmp_path, "ai-scientist-progress")

        # First task records itself as owner (owner_pid = this process,
        # which is by definition alive). The contamination guard treats
        # "owner_pid == os.getpid()" as a same-process record, so we
        # need a *different* PID to simulate a true concurrent peer.
        # Inject one directly via the registry's metadata parameter so
        # the test is hermetic and does not require a real subprocess.
        with patch("copanion.skills.workspace_registry.os.getpid",
                   return_value=os.getpid() + 1):
            # The recorded owner_pid is now a "foreign" pid that, when
            # the alive-check runs in this process, will be probed via
            # ``os.kill(pid, 0)`` and return alive because PID+1 is
            # very likely live on the same machine. Fall back to a
            # mocked _is_pid_alive to remove that dependency.
            registry.record(
                task_hash="taskA",
                path=ws,
                task_description="task A",
            )

        # Force the alive-check to say "yes, owner is live" deterministically.
        with patch(
            "copanion.skills.workspace_registry._is_pid_alive",
            return_value=True,
        ):
            holder_b: list = []
            tool_b = _make_tool(registry, task_hash="taskB", holder=holder_b)
            result = await tool_b.execute(
                path=ws, rationale="taskB tries to grab taskA's workspace"
            )

        assert '"status": "error"' in result
        payload = json.loads(result)
        # The error must clearly identify it as cross-task and mention
        # the owner's slug so the agent (and a human reading the log)
        # can immediately diagnose.
        assert "different task" in payload["error"]
        assert "ai-scientist-progress" in payload["error"]
        # The active-workspace holder must NOT have been mutated.
        assert holder_b == []

    @pytest.mark.asyncio
    async def test_fresh_task_allowed_when_owner_pid_dead(self, tmp_path):
        """Resume of a completed task's workspace must still work."""
        registry = WorkspaceRegistry(str(tmp_path))
        ws = _make_workspace(tmp_path, "prior-work")
        registry.record(
            task_hash="prior_task",
            path=ws,
            task_description="prior",
        )

        # Owner pid says dead → ``is_owned_by_other_live_task`` returns
        # None → rebind allowed (legitimate "lookup → resume").
        with patch(
            "copanion.skills.workspace_registry._is_pid_alive",
            return_value=False,
        ):
            holder: list = []
            tool = _make_tool(registry, task_hash="new_task", holder=holder)
            result = await tool.execute(
                path=ws, rationale="resuming completed work"
            )

        assert '"status": "ok"' in result
        assert holder == [ws]

    def test_is_pid_alive_handles_garbage(self):
        """The helper must never crash and must reject non-numeric /
        negative / current-process inputs."""
        assert _is_pid_alive(None) is False
        assert _is_pid_alive("not a number") is False
        assert _is_pid_alive(-1) is False
        assert _is_pid_alive(0) is False
        # Our own pid is treated as "not a foreign owner" so the
        # guard does not block a same-process re-record.
        assert _is_pid_alive(os.getpid()) is False
        # A pid we can almost certainly not match (very large) — most
        # systems cap pids well below 2^31, so this is reliably dead.
        assert _is_pid_alive(2 ** 31 - 1) is False

    def test_record_stamps_owner_pid(self, tmp_path):
        """Every recorded entry must carry ``metadata['owner_pid']`` so
        a later concurrent peer can run the alive-check."""
        registry = WorkspaceRegistry(str(tmp_path))
        ws = _make_workspace(tmp_path, "alpha")
        entry = registry.record(
            task_hash="t1", path=ws, task_description="t1"
        )
        assert entry is not None
        assert entry.metadata.get("owner_pid") == os.getpid()

    def test_is_owned_by_other_live_task_only_fires_cross_task(self, tmp_path):
        """Owner == current task must never trigger the guard, even
        when the owner pid is alive."""
        registry = WorkspaceRegistry(str(tmp_path))
        ws = _make_workspace(tmp_path, "alpha")
        registry.record(task_hash="t1", path=ws, task_description="t1")
        # Same task hash → guard returns None even though we'd say alive.
        with patch(
            "copanion.skills.workspace_registry._is_pid_alive",
            return_value=True,
        ):
            assert registry.is_owned_by_other_live_task(ws, "t1") is None
            other = registry.is_owned_by_other_live_task(ws, "t2")
            assert other is not None
            assert other.task_hash == "t1"


# ── 2. Cache-prefix break diff ───────────────────────────────────────


class TestCachePrefixDiff:
    """``CacheFingerprintTracker`` must, on a real break, log a structured
    diff identifying which segment changed (``sys``, ``tools``, or
    specific message positions). Without this signal, operators have no
    way to find the source of the per-turn prefix mutation that drives
    BUG-E8 cost regressions."""

    def test_segments_returned_alongside_overall_hash(self):
        sys = "sys"
        tools = [{"name": "t1"}]
        msgs = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
        overall, segments = compute_cacheable_fingerprint_with_segments(
            sys, tools, msgs
        )
        # Overall hash must match the legacy compute_cacheable_fingerprint
        # so callers can adopt the new API without changing behavior.
        assert overall == compute_cacheable_fingerprint(sys, tools, msgs)
        # Segment dict must have the documented keys.
        assert set(segments) == {"sys", "tools", "msg_count", "msgs"}
        assert segments["msg_count"] == 2
        assert len(segments["msgs"]) == 2
        # Per-message hashes must be stable strings.
        assert all(isinstance(h, str) and len(h) == 16 for h in segments["msgs"])

    def test_diff_log_identifies_sys_change(self, caplog):
        """A break whose only delta is the system prompt must surface
        ``sys changed`` in the warning so the operator knows where to
        look."""
        tracker = CacheFingerprintTracker()
        sys_a, sys_b = "sys A", "sys B"
        tools = [{"name": "t"}]
        msgs = [{"role": "user", "content": "hi"}]
        fp_a, seg_a = compute_cacheable_fingerprint_with_segments(
            sys_a, tools, msgs
        )
        fp_b, seg_b = compute_cacheable_fingerprint_with_segments(
            sys_b, tools, msgs
        )
        # Pretend the first turn warmed the cache so the SECOND turn's
        # break crosses the prev_cached > 0 threshold and emits WARNING.
        tracker.observe(
            fp_a,
            cached_input_tokens=1000,
            input_tokens=2000,
            output_tokens=10,
            segments=seg_a,
        )
        from loguru import logger as _logger
        import io
        sink = io.StringIO()
        handler_id = _logger.add(sink, level="DEBUG", format="{message}")
        try:
            tracker.observe(
                fp_b,
                cached_input_tokens=0,
                input_tokens=2100,
                output_tokens=10,
                segments=seg_b,
            )
        finally:
            _logger.remove(handler_id)
        log_text = sink.getvalue()
        assert "Cache prefix break" in log_text
        assert "sys changed" in log_text

    def test_diff_log_identifies_message_positions(self):
        """A break caused by mutating a historical message must report
        the changed position(s), not just ``sys`` or ``tools``."""
        tracker = CacheFingerprintTracker()
        sys = "sys"
        msgs_a = [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
        ]
        # Mutate position 1 in-place.
        msgs_b = [
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1-EDITED"},
            {"role": "user", "content": "u2"},
        ]
        fp_a, seg_a = compute_cacheable_fingerprint_with_segments(sys, None, msgs_a)
        fp_b, seg_b = compute_cacheable_fingerprint_with_segments(sys, None, msgs_b)
        tracker.observe(
            fp_a, cached_input_tokens=500, input_tokens=1000, segments=seg_a,
        )
        from loguru import logger as _logger
        import io
        sink = io.StringIO()
        handler_id = _logger.add(sink, level="DEBUG", format="{message}")
        try:
            tracker.observe(
                fp_b, cached_input_tokens=0, input_tokens=1000, segments=seg_b,
            )
        finally:
            _logger.remove(handler_id)
        log_text = sink.getvalue()
        assert "msgs:" in log_text
        # Position 1 must appear in the diff sample.
        assert "[1]" in log_text or " 1," in log_text or " 1]" in log_text

    def test_diff_silent_when_segments_omitted(self):
        """When the caller does not supply segments, the tracker must
        still emit the legacy break log without crashing."""
        tracker = CacheFingerprintTracker()
        tracker.observe("aaaaaaaaaaaaaaaa", cached_input_tokens=500)
        tracker.observe("bbbbbbbbbbbbbbbb", cached_input_tokens=0)
        # No exception is the test.


# ── 3. Cooldown rejection surfaces recovery hint ─────────────────────


class TestCooldownRecoveryHint:
    """The cooldown rejection used to be a generic loop-breaker
    advisory. When the root cause is ``ModuleNotFoundError``, the
    targeted ``[recovery hint]`` (with the exact ``pip install …``
    command) is the difference between recovery and another cooldown
    cycle. Verify the hint now rides on top of the cooldown error."""

    def _drive_to_cooldown_with_module_error(
        self, tool: ExecuteCommandTool, signature: str, command: str
    ) -> None:
        err = "ModuleNotFoundError: No module named 'scperturb'"
        # The tool's configured threshold of consecutive failures with
        # the same signature pushes it into
        # the cooled-down set, and each call stashes the (cmd, out, err)
        # for the cooldown handler to re-extract a hint from.
        for _ in range(tool._cooldown_threshold):
            tool._record_failure(
                signature, 1, command=command, output="", error=err,
            )

    def test_cooldown_rejection_prepends_recovery_hint(self):
        tool = ExecuteCommandTool()
        command = (
            "cd /work && conda run -n deep_research python experiment.py "
            "--method full --dataset norman_2019"
        )
        signature = tool._command_signature(command)
        self._drive_to_cooldown_with_module_error(tool, signature, command)
        assert signature in tool._cooled_down_signatures

        from copanion.tools.shell.tools import ShellError
        with pytest.raises(ShellError) as excinfo:
            tool._check_cooldown(command)
        msg = str(excinfo.value)
        # The recovery hint must appear ABOVE the cooldown banner.
        recovery_idx = msg.find("[recovery hint]")
        cooldown_idx = msg.find("COMMAND IN COOLDOWN")
        assert recovery_idx != -1, "recovery hint missing from cooldown rejection"
        assert cooldown_idx != -1
        assert recovery_idx < cooldown_idx, (
            "recovery hint must come before the generic cooldown banner"
        )
        # The hint must mention the missing package AND the correct
        # conda-aware install command derived from the recorded failure.
        assert "scperturb" in msg
        assert "conda run -n deep_research pip install" in msg

    def test_cooldown_rejection_falls_back_to_generic_when_no_hint(self):
        """Failures that carry no extractable recovery hint (e.g. a
        plain non-zero exit with no traceback) must still trigger the
        generic cooldown banner — the recovery prefix is purely
        additive."""
        tool = ExecuteCommandTool()
        command = "ls /nonexistent"
        signature = tool._command_signature(command)
        for _ in range(tool._cooldown_threshold):
            tool._record_failure(
                signature, 2, command=command,
                output="", error="ls: cannot access '/nonexistent': No such file",
            )
        from copanion.tools.shell.tools import ShellError
        with pytest.raises(ShellError) as excinfo:
            tool._check_cooldown(command)
        msg = str(excinfo.value)
        assert "COMMAND IN COOLDOWN" in msg
        # No ModuleNotFoundError → no recovery hint → message starts
        # directly with the cooldown banner.
        assert not msg.startswith("[recovery hint]")

    def test_record_success_clears_stashed_failure(self):
        """A successful run must drop the cached failure so a *later*
        unrelated cooldown on the same signature does not surface a
        stale recovery hint from an old failure mode."""
        tool = ExecuteCommandTool()
        command = "echo hi"
        signature = tool._command_signature(command)
        tool._record_failure(
            signature, 1, command=command, output="",
            error="ModuleNotFoundError: No module named 'foo'",
        )
        assert signature in tool._last_failure_for_signature
        tool._record_success(signature)
        assert signature not in tool._last_failure_for_signature

    def test_cooldown_persists_until_intervention_or_script_change(self, tmp_path):
        """After the threshold, the same unchanged script should not be
        executed repeatedly. Editing the script is a legitimate
        intervention, so the next verification run is allowed."""
        tool = ExecuteCommandTool()
        script = tmp_path / "experiment.py"
        script.write_text("raise SystemExit(1)\n", encoding="utf-8")
        command = f"cd {tmp_path} && python experiment.py --dataset a"
        signature = tool._command_signature(command)
        for _ in range(tool._cooldown_threshold):
            tool._record_failure(
                signature, 1, command=command, output="", error="boom",
            )

        from copanion.tools.shell.tools import ShellError
        with pytest.raises(ShellError):
            tool._check_cooldown(command)
        assert signature in tool._cooled_down_signatures

        # A blind retry remains blocked because nothing changed.
        with pytest.raises(ShellError):
            tool._check_cooldown(command)

        script.write_text("print('fixed')\n", encoding="utf-8")
        tool._check_cooldown(command)
        assert signature not in tool._cooled_down_signatures
