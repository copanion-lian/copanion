"""Tests for FileStateCache and its integration with file tools."""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from pathlib import Path

import pytest

from copanion.core.execution_context import ExecutionContext
from copanion.tools.file.state_cache import FileFingerprint, FileStateCache
from copanion.tools.file.tools import DeleteFileTool, ReadFileTool, WriteFileTool


# ── Pure cache tests ───────────────────────────────────────────────────


pytestmark = pytest.mark.asyncio


async def test_is_stale_none_when_untracked() -> None:
    cache = FileStateCache()
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"x")
        path = f.name
    try:
        assert await cache.is_stale(path) is None
    finally:
        os.unlink(path)


async def test_record_then_stale_false() -> None:
    cache = FileStateCache()
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"hello")
        path = f.name
    try:
        fp = await cache.record_read(path)
        assert fp is not None
        assert await cache.is_stale(path) is False
    finally:
        os.unlink(path)


async def test_stale_detected_after_mtime_advance() -> None:
    cache = FileStateCache()
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"v1")
        path = f.name
    try:
        await cache.record_read(path)
        # Touch with an advanced mtime — os.utime gives nanosecond precision.
        new_mtime_ns = os.stat(path).st_mtime_ns + 1_000_000_000
        os.utime(path, ns=(new_mtime_ns, new_mtime_ns))
        # Also append bytes so the size differs (one of the two is enough).
        with open(path, "ab") as f:
            f.write(b"-v2")
        assert await cache.is_stale(path) is True
    finally:
        os.unlink(path)


async def test_invalidate_drops_entry() -> None:
    cache = FileStateCache()
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"x")
        path = f.name
    try:
        await cache.record_read(path)
        await cache.invalidate(path)
        assert await cache.is_stale(path) is None
    finally:
        os.unlink(path)


async def test_lru_eviction() -> None:
    cache = FileStateCache(maxsize=2)
    paths = []
    try:
        for i in range(3):
            fd, p = tempfile.mkstemp()
            os.close(fd)
            Path(p).write_text(str(i))
            paths.append(p)
            await cache.record_read(p)
        # First-inserted path should have been evicted.
        assert await cache.is_stale(paths[0]) is None
        assert await cache.is_stale(paths[1]) is False
        assert await cache.is_stale(paths[2]) is False
    finally:
        for p in paths:
            os.unlink(p)


async def test_snapshot_and_restore() -> None:
    cache = FileStateCache(maxsize=8)
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"x")
        path = f.name
    try:
        await cache.record_read(path)
        snap = cache.snapshot()
        restored = FileStateCache.from_snapshot(snap, maxsize=8)
        assert await restored.is_stale(path) is False
    finally:
        os.unlink(path)


async def test_parallel_record_is_safe() -> None:
    """Many concurrent record_read calls on the same file — LRU stays consistent."""
    cache = FileStateCache()
    with tempfile.NamedTemporaryFile(delete=False) as f:
        f.write(b"a" * 1024)
        path = f.name
    try:
        await asyncio.gather(*(cache.record_read(path) for _ in range(50)))
        assert await cache.is_stale(path) is False
    finally:
        os.unlink(path)


# ── File-tool integration ──────────────────────────────────────────────


async def test_read_tool_records_then_sees_stale(tmp_path: Path) -> None:
    target = tmp_path / "doc.txt"
    target.write_text("original")

    cache = FileStateCache()
    ctx = ExecutionContext(session_id="t", cwd=str(tmp_path), file_state=cache)
    tool = ReadFileTool(base_path=str(tmp_path))

    out1 = await tool.execute_with_context(ctx, path=str(target))
    assert out1 == "original"
    # No stale notice on first read (cache was empty beforehand).
    assert "[[AGENT_HINT: StaleFile]]" not in out1

    # Simulate external edit. Bump mtime forward so detection is deterministic
    # even on filesystems where two writes in the same millisecond may share
    # a mtime.
    target.write_text("MODIFIED CONTENT")
    future_ns = os.stat(target).st_mtime_ns + 1_000_000_000
    os.utime(target, ns=(future_ns, future_ns))

    out2 = await tool.execute_with_context(ctx, path=str(target))
    assert "[[AGENT_HINT: StaleFile]]" in out2
    assert "MODIFIED CONTENT" in out2


async def test_write_tool_invalidates_cache(tmp_path: Path) -> None:
    target = tmp_path / "w.txt"
    target.write_text("before")

    cache = FileStateCache()
    ctx = ExecutionContext(session_id="t", cwd=str(tmp_path), file_state=cache)
    read_tool = ReadFileTool(base_path=str(tmp_path))
    write_tool = WriteFileTool(base_path=str(tmp_path))

    await read_tool.execute_with_context(ctx, path=str(target))
    # Now cache has an entry.
    assert await cache.is_stale(str(target)) is False

    await write_tool.execute_with_context(ctx, path=str(target), content="after")
    # Write should have invalidated the entry.
    assert await cache.is_stale(str(target)) is None


async def test_delete_tool_invalidates_cache(tmp_path: Path) -> None:
    target = tmp_path / "d.txt"
    target.write_text("hi")

    cache = FileStateCache()
    ctx = ExecutionContext(session_id="t", cwd=str(tmp_path), file_state=cache)
    read_tool = ReadFileTool(base_path=str(tmp_path))
    delete_tool = DeleteFileTool(base_path=str(tmp_path))

    await read_tool.execute_with_context(ctx, path=str(target))
    await delete_tool.execute_with_context(ctx, path=str(target))
    assert await cache.is_stale(str(target)) is None
