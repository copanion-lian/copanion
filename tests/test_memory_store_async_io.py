from __future__ import annotations

import asyncio
import threading
from types import MethodType

import pytest

from copanion.memory.store import ChromaMemoryStore
from copanion.memory.types import MemoryType, SemanticMemory


class _RecordingCollection:
    def __init__(self) -> None:
        self.operation_threads: list[int] = []

    def add(self, **_kwargs) -> None:
        self.operation_threads.append(threading.get_ident())

    def get(self, **_kwargs) -> dict:
        self.operation_threads.append(threading.get_ident())
        return {"documents": []}


def _store_with_recording_collection(
    collection: _RecordingCollection,
) -> tuple[ChromaMemoryStore, list[int]]:
    store = object.__new__(ChromaMemoryStore)
    store.metadata_max_length = 500
    lookup_threads: list[int] = []

    def get_collection(
        _self: ChromaMemoryStore,
        _memory_type: MemoryType,
    ) -> _RecordingCollection:
        lookup_threads.append(threading.get_ident())
        return collection

    store._get_collection = MethodType(get_collection, store)
    return store, lookup_threads


@pytest.mark.asyncio
async def test_add_offloads_complete_chroma_transaction() -> None:
    event_loop_thread = threading.get_ident()
    collection = _RecordingCollection()
    store, lookup_threads = _store_with_recording_collection(collection)
    memory = SemanticMemory(content="fact", category="test")

    assert await store.add(memory, [0.25, 0.75]) == memory.id
    assert lookup_threads and all(thread != event_loop_thread for thread in lookup_threads)
    assert collection.operation_threads and all(
        thread != event_loop_thread for thread in collection.operation_threads
    )


@pytest.mark.asyncio
async def test_get_all_offloads_complete_chroma_transaction() -> None:
    event_loop_thread = threading.get_ident()
    collection = _RecordingCollection()
    store, lookup_threads = _store_with_recording_collection(collection)

    assert await store.get_all(MemoryType.EPISODIC) == []
    assert lookup_threads and all(thread != event_loop_thread for thread in lookup_threads)
    assert collection.operation_threads and all(
        thread != event_loop_thread for thread in collection.operation_threads
    )


@pytest.mark.asyncio
async def test_chroma_io_does_not_stall_event_loop() -> None:
    collection = _RecordingCollection()
    operation_started = threading.Event()
    operation_release = threading.Event()
    original_get = collection.get

    def blocking_get(**kwargs) -> dict:
        operation_started.set()
        operation_release.wait(timeout=1)
        return original_get(**kwargs)

    collection.get = blocking_get
    store, _lookup_threads = _store_with_recording_collection(collection)
    task = asyncio.create_task(store.get_all(MemoryType.EPISODIC))

    await asyncio.wait_for(asyncio.to_thread(operation_started.wait), timeout=1)
    await asyncio.wait_for(asyncio.sleep(0), timeout=0.1)
    operation_release.set()

    assert await asyncio.wait_for(task, timeout=1) == []