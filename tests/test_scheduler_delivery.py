from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor

import pytest

from copanion.scheduler.delivery import DeliveryManager
from copanion.api.server import _scheduled_delivery_target_session_id
from copanion.scheduler.manager import SchedulerManager
from copanion.scheduler.models import ExecutionRecord, PendingDelivery, ScheduledTask
from copanion.scheduler.store import TaskStore


class _FakeWebSocket:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send_json(self, message: dict) -> None:
        self.messages.append(message)


@pytest.mark.asyncio
async def test_webui_scheduler_delivery_delegates_active_tab_targeting(tmp_path) -> None:
    ws = _FakeWebSocket()
    delivery = DeliveryManager(str(tmp_path), ws_connections={ws})
    delivered_to: list[tuple[str, dict, bool]] = []

    async def broadcaster(
        session_id: str,
        message: dict,
        *,
        prefer_active_session: bool = True,
    ) -> bool:
        delivered_to.append((session_id, message, prefer_active_session))
        return True

    delivery.web_session_broadcaster = broadcaster
    task = ScheduledTask(
        id="task-1",
        name="Tell a joke",
        delivery_session_id="session-origin",
    )
    record = ExecutionRecord(
        id="record-1",
        task_id=task.id,
        finished_at="2026-06-06T16:00:00+00:00",
        status="success",
        full_result="A scheduled result",
    )

    await delivery.queue(task, record)

    assert len(delivered_to) == 1
    session_id, message, prefer_active_session = delivered_to[0]
    assert session_id == "session-origin"
    assert prefer_active_session is True
    assert message["type"] == "scheduled_result"
    assert "session_id" not in message
    assert message["content"] == "A scheduled result"
    assert ws.messages == []


@pytest.mark.asyncio
async def test_successful_delivery_marks_execution_history(tmp_path) -> None:
    store = TaskStore(str(tmp_path))
    record = ExecutionRecord(
        id="record-1",
        task_id="task-1",
        finished_at="2026-06-06T16:00:00+00:00",
        status="success",
        full_result="Delivered result",
    )
    store.add_execution_record(record)
    delivery = DeliveryManager(str(tmp_path), task_store=store)
    delivery.cli_callback = lambda name, result: None
    task = ScheduledTask(id="task-1", name="Tracked task")

    await delivery.queue(task, record)

    persisted = store.get_execution_history("task-1")[0]
    assert persisted.delivered is True
    assert persisted.delivered_at is not None


@pytest.mark.asyncio
async def test_immediate_delivery_is_durable_before_external_send(tmp_path) -> None:
    delivery = DeliveryManager(str(tmp_path))
    task = ScheduledTask(id="task-durable", name="Durable task")
    record = ExecutionRecord(
        id="record-durable",
        task_id=task.id,
        status="success",
        full_result="Durable result",
    )
    observed_claims = []

    async def deliver(*args, **kwargs):
        observed_claims.extend(
            (tmp_path / "pending_delivery").glob("*.sending")
        )
        return True

    delivery._deliver = deliver

    await delivery.queue(task, record)

    assert len(observed_claims) == 1


@pytest.mark.asyncio
async def test_delayed_delivery_marks_execution_history(tmp_path) -> None:
    store = TaskStore(str(tmp_path))
    record = ExecutionRecord(
        id="record-delayed",
        task_id="task-delayed",
        finished_at="2026-06-06T16:00:00+00:00",
        status="success",
        full_result="Delayed result",
    )
    store.add_execution_record(record)
    delivery = DeliveryManager(str(tmp_path), task_store=store)
    delivery.cli_callback = lambda name, result: None
    task = ScheduledTask(id="task-delayed", name="Delayed task")
    due = datetime.now(timezone.utc) - timedelta(seconds=1)

    await delivery.queue(task, record, deliver_at=due.isoformat())
    await delivery.flush_pending(datetime.now(timezone.utc))

    persisted = store.get_execution_history("task-delayed")[0]
    assert persisted.delivered is True
    assert persisted.delivered_at is not None
    assert delivery.get_undelivered() == []


@pytest.mark.asyncio
async def test_delivery_retries_history_without_sending_result_twice(tmp_path) -> None:
    store = TaskStore(str(tmp_path))
    record = ExecutionRecord(
        id="record-retry",
        task_id="task-retry",
        finished_at="2026-06-06T16:00:00+00:00",
        status="success",
        full_result="Retry history only",
    )
    store.add_execution_record(record)

    class _FlakyStore:
        def __init__(self):
            self.attempts = 0

        def mark_execution_delivered(self, record_id, delivered_at):
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("history unavailable")
            return store.mark_execution_delivered(record_id, delivered_at)

    flaky_store = _FlakyStore()
    delivery = DeliveryManager(str(tmp_path), task_store=flaky_store)
    delivered = []
    delivery.cli_callback = lambda name, result: delivered.append((name, result))
    task = ScheduledTask(id=record.task_id, name="Retry task")

    await delivery.queue(task, record)

    assert len(delivered) == 1
    tombstones = list((tmp_path / "pending_delivery").glob("*.json"))
    assert len(tombstones) == 1
    assert delivery._read_pending(tombstones[0]).delivered is True
    assert store.get_execution_history(record.task_id)[0].delivered is False

    await delivery.flush_pending(datetime.now(timezone.utc))

    assert len(delivered) == 1
    assert flaky_store.attempts == 2
    assert store.get_execution_history(record.task_id)[0].delivered is True
    assert list((tmp_path / "pending_delivery").glob("*.json")) == []


@pytest.mark.asyncio
async def test_concurrent_flushes_claim_delivery_once(tmp_path) -> None:
    store = TaskStore(str(tmp_path))
    record = ExecutionRecord(
        id="record-concurrent",
        task_id="task-concurrent",
        status="success",
    )
    store.add_execution_record(record)
    first = DeliveryManager(str(tmp_path), task_store=store)
    second = DeliveryManager(str(tmp_path), task_store=store)
    pending = PendingDelivery(
        id="delivery-concurrent",
        execution_record_id=record.id,
        task_id=record.task_id,
        task_name="Concurrent task",
    )
    first._write_pending(pending)
    sends = []

    async def deliver(*args, **kwargs):
        sends.append("sent")
        await asyncio.sleep(0)
        return True

    first._deliver = deliver
    second._deliver = deliver

    await asyncio.gather(
        first.flush_pending(datetime.now(timezone.utc)),
        second.flush_pending(datetime.now(timezone.utc)),
    )

    assert sends == ["sent"]
    assert store.get_execution_history(record.task_id)[0].delivered is True


@pytest.mark.asyncio
async def test_active_delivery_renews_claim_past_stale_cutoff(tmp_path) -> None:
    store = TaskStore(str(tmp_path))
    record = ExecutionRecord(
        id="record-old",
        task_id="task-old",
        status="success",
    )
    store.add_execution_record(record)
    first = DeliveryManager(str(tmp_path), task_store=store)
    second = DeliveryManager(str(tmp_path), task_store=store)
    first._STALE_CLAIM_SECONDS = 0.2
    second._STALE_CLAIM_SECONDS = 0.2
    pending = PendingDelivery(
        id="delivery-old",
        execution_record_id=record.id,
        task_id=record.task_id,
        task_name="Old task",
    )
    first._write_pending(pending)
    path = tmp_path / "pending_delivery" / f"{pending.id}.json"
    old = datetime.now(timezone.utc).timestamp() - 600
    os.utime(path, (old, old))
    started = asyncio.Event()
    release = asyncio.Event()
    sends = []

    async def first_deliver(*args, **kwargs):
        sends.append("first")
        started.set()
        await release.wait()
        return True

    async def second_deliver(*args, **kwargs):
        sends.append("second")
        return True

    first._deliver = first_deliver
    second._deliver = second_deliver
    first_flush = asyncio.create_task(
        first.flush_pending(datetime.now(timezone.utc))
    )
    await started.wait()
    claim = next((tmp_path / "pending_delivery").glob("*.sending"))
    claimed_at = claim.stat().st_mtime
    try:
        await asyncio.sleep(0.35)
        renewed_at = claim.stat().st_mtime
        await second.flush_pending(datetime.now(timezone.utc))
    finally:
        release.set()
        await first_flush

    assert renewed_at > claimed_at
    assert sends == ["first"]


def test_stale_claim_does_not_overwrite_delivered_tombstone(tmp_path) -> None:
    delivery = DeliveryManager(str(tmp_path))
    pending = PendingDelivery(
        id="delivery-crash",
        task_id="task-crash",
        delivered=True,
    )
    delivery._write_pending(pending)
    tombstone = tmp_path / "pending_delivery" / f"{pending.id}.json"
    claim = tombstone.with_suffix(".sending")
    claim.write_text(
        '{"id":"delivery-crash","task_id":"task-crash","delivered":false}',
        encoding="utf-8",
    )

    delivery._restore_claim(claim)

    assert claim.exists() is False
    assert delivery._read_pending(tombstone).delivered is True


@pytest.mark.asyncio
async def test_missing_execution_record_retains_delivered_tombstone(tmp_path) -> None:
    store = TaskStore(str(tmp_path))
    delivery = DeliveryManager(str(tmp_path), task_store=store)
    delivery.cli_callback = lambda name, result: None
    task = ScheduledTask(id="task-missing", name="Missing history")
    record = ExecutionRecord(
        id="record-missing",
        task_id=task.id,
        status="success",
        full_result="Delivered once",
    )

    await delivery.queue(task, record)

    tombstones = list((tmp_path / "pending_delivery").glob("*.json"))
    assert len(tombstones) == 1
    assert delivery._read_pending(tombstones[0]).delivered is True


@pytest.mark.parametrize("delivered", [False, True])
@pytest.mark.asyncio
async def test_scheduler_start_preserves_old_durable_deliveries(
    tmp_path,
    delivered,
) -> None:
    manager = SchedulerManager(
        object(),
        store_path=str(tmp_path),
        check_interval=3600,
        stale_threshold=1,
    )
    pending = PendingDelivery(
        id=f"old-{'delivered' if delivered else 'pending'}",
        execution_record_id="missing-record",
        task_id="task-old",
        task_name="Old durable delivery",
        deliver_at=(
            None
            if delivered
            else (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        ),
        delivered=delivered,
    )
    assert manager.delivery._write_pending(pending) is True
    path = tmp_path / "pending_delivery" / f"{pending.id}.json"
    old = datetime.now(timezone.utc).timestamp() - 3600
    os.utime(path, (old, old))

    await manager.start()
    try:
        await asyncio.sleep(0.05)
        assert path.exists()
    finally:
        await manager.stop()


def test_execution_history_mutations_are_serialized(tmp_path) -> None:
    def append(index: int) -> None:
        TaskStore(str(tmp_path)).add_execution_record(ExecutionRecord(
            id=f"record-{index}",
            task_id="task-shared",
            status="success",
        ))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(append, range(24)))

    records = TaskStore(str(tmp_path)).get_execution_history(
        "task-shared", limit=30
    )
    assert {record.id for record in records} == {
        f"record-{index}" for index in range(24)
    }


def test_acknowledge_marks_execution_history(tmp_path) -> None:
    store = TaskStore(str(tmp_path))
    record = ExecutionRecord(
        id="record-ack",
        task_id="task-ack",
        status="success",
    )
    store.add_execution_record(record)
    delivery = DeliveryManager(str(tmp_path), task_store=store)
    pending = PendingDelivery(
        id="delivery-ack",
        execution_record_id=record.id,
        task_id=record.task_id,
        task_name="Ack task",
    )
    delivery._write_pending(pending)

    assert delivery.acknowledge(pending.id) is True
    persisted = store.get_execution_history(record.task_id)[0]
    assert persisted.delivered is True
    assert persisted.delivered_at is not None


@pytest.mark.asyncio
async def test_scheduler_delivery_falls_back_to_websocket_without_session(tmp_path) -> None:
    ws = _FakeWebSocket()
    delivery = DeliveryManager(str(tmp_path), ws_connections={ws})
    task = ScheduledTask(id="task-1", name="Legacy task")
    record = ExecutionRecord(
        id="record-1",
        task_id=task.id,
        finished_at="2026-06-06T16:00:00+00:00",
        status="success",
        full_result="A legacy scheduled result",
    )

    await delivery.queue(task, record)

    assert len(ws.messages) == 1
    assert ws.messages[0]["type"] == "scheduled_result"
    assert "session_id" not in ws.messages[0]
    assert ws.messages[0]["content"] == "A legacy scheduled result"


@pytest.mark.asyncio
async def test_targeted_scheduler_delivery_without_broadcaster_stays_pending(tmp_path) -> None:
    ws = _FakeWebSocket()
    delivery = DeliveryManager(str(tmp_path), ws_connections={ws})
    task = ScheduledTask(
        id="task-1",
        name="Targeted task",
        delivery_session_id="session-origin",
    )
    record = ExecutionRecord(
        id="record-1",
        task_id=task.id,
        finished_at="2026-06-06T16:00:00+00:00",
        status="success",
        full_result="A targeted scheduled result",
    )

    await delivery.queue(task, record)

    assert ws.messages == []
    pending = delivery.get_undelivered()
    assert len(pending) == 1
    assert pending[0].delivery_session_id == "session-origin"
    assert pending[0].result == "A targeted scheduled result"


@pytest.mark.asyncio
async def test_client_connect_flushes_pending_without_active_tab_targeting(tmp_path) -> None:
    delivery = DeliveryManager(str(tmp_path))
    delivered_to: list[tuple[str, dict, bool]] = []

    async def broadcaster(
        session_id: str,
        message: dict,
        *,
        prefer_active_session: bool = True,
    ) -> bool:
        delivered_to.append((session_id, message, prefer_active_session))
        return True

    delivery.web_session_broadcaster = broadcaster
    delivery._write_pending(
        PendingDelivery(
            id="delivery-1",
            task_id="task-1",
            task_name="Pending task",
            executed_at="2026-06-06T16:00:00+00:00",
            result="A previously pending scheduled result",
            status="success",
            delivery_session_id="session-origin",
        )
    )

    await delivery.on_client_connect()

    assert len(delivered_to) == 1
    session_id, message, prefer_active_session = delivered_to[0]
    assert session_id == "session-origin"
    assert prefer_active_session is False
    assert "session_id" not in message
    assert message["content"] == "A previously pending scheduled result"
    assert delivery.get_undelivered() == []


def test_scheduled_delivery_target_prefers_active_webui_session() -> None:
    shared_state = {"active_webui_session_id": "session-active"}

    target = _scheduled_delivery_target_session_id(
        shared_state,
        "session-origin",
        prefer_active_session=True,
    )

    assert target == "session-active"


def test_scheduled_delivery_target_can_use_originating_session() -> None:
    shared_state = {"active_webui_session_id": "session-active"}

    target = _scheduled_delivery_target_session_id(
        shared_state,
        "session-origin",
        prefer_active_session=False,
    )

    assert target == "session-origin"
