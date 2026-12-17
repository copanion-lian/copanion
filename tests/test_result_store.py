"""Tests for ToolResultStore."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest

from copanion.core.exceptions import FileOperationError
from copanion.tools.result_store import ToolResultStore
from copanion.tools.file.tools import ReadFileTool


def test_store_round_trip() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = ToolResultStore(td, "sess1")
        root = Path(td) / "sessions" / "sess1" / "tool_results"
        assert not root.exists()
        stored = store.store("call_1", "read_file", "hello world", preview_chars=20)
        assert root.exists()
        assert stored.tool_call_id == "call_1"
        assert stored.full_size_chars == len("hello world")
        assert stored.preview == "hello world"
        assert stored.path.exists()
        assert store.read("call_1") == "hello world"


def test_store_preview_truncation() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = ToolResultStore(td, "sess1")
        body = "A" * 2000
        stored = store.store("c", "x", body, preview_chars=50)
        assert len(stored.preview) <= 50
        assert stored.full_size_chars == 2000
        # Full content still readable from disk.
        assert store.read("c") == body


def test_store_atomic_overwrite() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = ToolResultStore(td, "sess1")
        store.store("id1", "t", "v1")
        store.store("id1", "t", "v2")
        assert store.read("id1") == "v2"
        # No leftover .tmp files.
        tmp_leftovers = list(Path(td).rglob("*.tmp"))
        assert tmp_leftovers == []


def test_to_message_text_format() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = ToolResultStore(td, "sess1")
        stored = store.store("x", "t", "abcdefghij", preview_chars=5)
        msg = stored.to_message_text()
        # New format directs the LLM to paginate via read_file(offset=...).
        assert msg.startswith("[Tool output saved to: ")
        assert "Total size: 10 chars" in msg
        assert "read_file(path=" in msg
        assert "offset=5" in msg
        assert "=== Preview (first 5 chars) ===" in msg
        assert "abcde" in msg


def test_enforce_budget_evicts_oldest() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = ToolResultStore(td, "sess1")
        # Three 1KB entries; budget = 1500 bytes → evict 2, keep 1 (the newest
        # still exceeds the budget alone, so eviction continues until empty
        # if budget is too tight; we give enough room for one).
        for i in range(3):
            store.store(f"id{i}", "t", "A" * 1000)
        evicted = store.enforce_budget(1500)
        assert evicted >= 1
        # The newest file (id2) should still exist.
        assert store.read("id2") is not None


def test_enforce_budget_counts_utf8_bytes() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = ToolResultStore(td, "sess1")
        store.store("id0", "t", "界" * 400)
        store.store("id1", "t", "界" * 400)

        evicted = store.enforce_budget(1500)

        assert evicted == 1
        assert store.read("id0") is None
        assert store.read("id1") is not None


def test_read_file_surfaces_eviction_marker_for_advertised_path() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = ToolResultStore(td, "sess1")
        oldest = store.store("id0", "t", "A" * 1000)
        store.store("id1", "t", "B" * 1000)
        store.enforce_budget(1000)

        output = asyncio.run(ReadFileTool(base_path=td).execute(path=str(oldest.path)))

        assert "Evicted under session budget" in output


def test_read_file_rejects_unrelated_eviction_sidecar() -> None:
    with tempfile.TemporaryDirectory() as td:
        missing = Path(td) / "missing.txt"
        Path(str(missing) + ".evicted").write_text(
            "[Evicted under session budget 1 bytes]",
            encoding="utf-8",
        )

        with pytest.raises(FileOperationError, match="File not found"):
            asyncio.run(ReadFileTool(base_path=td).execute(path=str(missing)))


def test_sanitize_id_against_path_traversal() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = ToolResultStore(td, "sess1")
        # Even with malicious ids, the file must land inside the session dir.
        stored = store.store("../escape", "t", "payload")
        assert Path(td) in stored.path.parents


def test_cleanup_session() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = ToolResultStore(td, "sess1")
        store.store("id", "t", "data")
        session_dir = Path(td) / "sessions" / "sess1" / "tool_results"
        assert session_dir.exists()
        store.cleanup_session()
        assert not session_dir.exists()
