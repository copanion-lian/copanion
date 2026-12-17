from __future__ import annotations

import errno
import json
import stat

import pytest

from copanion.core.context import Context
from copanion.utils.token_tracker import TokenTracker


def test_task_log_write_failure_preserves_prior_json(tmp_path, monkeypatch) -> None:
    from copanion.utils import atomic

    target = tmp_path / "task.json"
    target.write_text('{"prior": true}', encoding="utf-8")

    def fail_replace(*_args) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(atomic.os, "replace", fail_replace)

    assert Context.write_task_log_entry(str(target), {"new": True}) is None
    assert json.loads(target.read_text(encoding="utf-8")) == {"prior": True}
    assert list(tmp_path.glob(".task.json.*.tmp")) == []


def test_token_tracker_write_failure_preserves_prior_json(tmp_path, monkeypatch) -> None:
    from copanion.utils import atomic

    target = tmp_path / "token_usage.json"
    tracker = TokenTracker(str(target), timezone_str="UTC")
    tracker.record(10, 2, model="gpt-4o")
    prior = json.loads(target.read_text(encoding="utf-8"))

    def fail_replace(*_args) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(atomic.os, "replace", fail_replace)
    tracker.record(20, 4, model="gpt-4o")

    assert json.loads(target.read_text(encoding="utf-8")) == prior
    assert list(tmp_path.glob(".token_usage.json.*.tmp")) == []


def test_atomic_replacement_preserves_existing_file_mode(tmp_path) -> None:
    from copanion.utils.atomic import atomic_write_text

    target = tmp_path / "shared.json"
    target.write_text("old", encoding="utf-8")
    target.chmod(0o664)

    atomic_write_text(target, "new")

    assert target.read_text(encoding="utf-8") == "new"
    assert stat.S_IMODE(target.stat().st_mode) == 0o664


def test_atomic_write_without_directory_flag(tmp_path, monkeypatch) -> None:
    from copanion.utils import atomic

    target = tmp_path / "portable.json"
    monkeypatch.delattr(atomic.os, "O_DIRECTORY", raising=False)

    atomic.atomic_write_text(target, "{}")

    assert target.read_text(encoding="utf-8") == "{}"


def test_atomic_write_propagates_directory_sync_io_error(
    tmp_path,
    monkeypatch,
) -> None:
    from copanion.utils import atomic

    target = tmp_path / "durable.json"
    real_fsync = atomic.os.fsync
    calls = 0

    def fail_directory_sync(descriptor):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError(errno.EIO, "I/O error")
        return real_fsync(descriptor)

    monkeypatch.setattr(atomic.os, "fsync", fail_directory_sync)

    with pytest.raises(OSError, match="I/O error"):
        atomic.atomic_write_text(target, "{}")

    assert target.read_text(encoding="utf-8") == "{}"