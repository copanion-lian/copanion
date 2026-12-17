"""Result delivery — WebSocket push, webhook POST, and file-based mailbox."""

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from loguru import logger

from copanion.scheduler.models import ExecutionRecord, PendingDelivery, ScheduledTask


class DeliveryManager:
    """Manages result delivery via WebSocket, webhook, and file-based mailbox.

    The mailbox is a directory of JSON files (pending_delivery/) representing
    undelivered results. Files remain until successfully pushed or acknowledged.
    """

    _STALE_CLAIM_SECONDS = 300

    def __init__(
        self,
        store_dir: str,
        ws_connections: Optional[Set] = None,
        task_store: Any = None,
        agent: Any = None,
    ):
        """Initialize DeliveryManager.

        Args:
            store_dir: Path to scheduler store directory
            ws_connections: Set of active WebSocket connections
            task_store: TaskStore instance for looking up task webhooks
            agent: Main Agent instance — used to inject delivered results
                   into conversation_history so the agent can reference them.
        """
        self.pending_dir = os.path.join(store_dir, "pending_delivery")
        self.ws_connections = ws_connections or set()
        self.task_store = task_store
        self.agent = agent
        self.channel_manager: Any = None  # Set by server.py after channel init
        self.cli_callback: Any = None     # Set by CLI chat to receive results at the prompt
        self.web_session_broadcaster: Any = None  # Set by WebUI server.py
        self._flush_lock = asyncio.Lock()
        os.makedirs(self.pending_dir, exist_ok=True)

    async def queue(
        self,
        task: ScheduledTask,
        record: ExecutionRecord,
        deliver_at: Optional[str] = None,
    ) -> None:
        """Queue a result for delivery.

        If deliver_at is None, attempt immediate delivery.
        If deliver_at is set (deliver_at mode), write to pending_delivery/
        and wait until that time.

        Args:
            task: The scheduled task
            record: The execution record with the result
            deliver_at: Optional ISO datetime to hold delivery until
        """
        pending = PendingDelivery(
            id=str(uuid.uuid4()),
            execution_record_id=record.id,
            task_id=task.id,
            task_name=task.name,
            executed_at=record.finished_at or "",
            deliver_at=deliver_at,
            result=record.full_result or record.result_summary or "",
            status=record.status or "success",
            error=record.error_message,
            duration_seconds=record.duration_seconds or 0.0,
            tool_calls_count=record.tool_calls_count,
            delivery_channel=task.delivery_channel,
            delivery_chat_id=task.delivery_chat_id,
            delivery_session_id=task.delivery_session_id,
        )

        if not self._write_pending(pending):
            return
        if deliver_at is None:
            async with self._flush_lock:
                path = Path(self.pending_dir) / f"{pending.id}.json"
                claim_path = self._claim_pending(path)
                if claim_path is None:
                    return
                delivered = await self._deliver_claimed(
                    claim_path,
                    pending,
                    task,
                )
                if delivered:
                    self._persist_delivered_state(pending, claim_path)
                else:
                    self._restore_claim(claim_path)
        else:
            logger.info(
                f"Result for '{task.name}' queued for delivery at {deliver_at}"
            )

    async def flush_pending(
        self,
        now: datetime,
        *,
        prefer_active_webui_session: bool = True,
    ) -> None:
        """Check pending_delivery/ and deliver anything whose time has come.

        Args:
            now: Current time (timezone-aware)
            prefer_active_webui_session: When True, WebUI deliveries may be
                routed to the currently visible chat tab. Reconnect-triggered
                mailbox flushes set this False so older pending items do not
                suddenly appear in an unrelated active tab.
        """
        async with self._flush_lock:
            if not os.path.exists(self.pending_dir):
                return
            self._recover_stale_claims()

            for path in Path(self.pending_dir).glob("*.json"):
                claim_path = self._claim_pending(path)
                if claim_path is None:
                    continue
                try:
                    pending = self._read_pending(claim_path)
                except Exception as e:
                    logger.warning(
                        f"Failed to read pending delivery {claim_path}: {e}"
                    )
                    self._restore_claim(claim_path)
                    continue

                if pending.delivered:
                    if self._mark_execution_delivered(pending):
                        claim_path.unlink(missing_ok=True)
                    else:
                        self._restore_claim(claim_path)
                    continue

                if pending.deliver_at:
                    try:
                        deliver_time = datetime.fromisoformat(pending.deliver_at)
                        if deliver_time.tzinfo is None:
                            deliver_time = deliver_time.replace(tzinfo=timezone.utc)
                        if now.tzinfo is None:
                            now = now.replace(tzinfo=timezone.utc)
                        if deliver_time > now:
                            self._restore_claim(claim_path)
                            continue
                    except (ValueError, TypeError):
                        pass

                task = self._get_task(pending.task_id)
                delivered = await self._deliver_claimed(
                    claim_path,
                    pending,
                    task,
                    prefer_active_webui_session=prefer_active_webui_session,
                )
                if delivered:
                    self._persist_delivered_state(pending, claim_path)
                else:
                    self._restore_claim(claim_path)

    async def _deliver_claimed(
        self,
        claim_path: Path,
        pending: PendingDelivery,
        task: Optional[ScheduledTask] = None,
        *,
        prefer_active_webui_session: bool = True,
    ) -> bool:
        """Deliver one claimed item while renewing its recovery lease."""

        lease_task = asyncio.create_task(self._renew_claim_lease(claim_path))
        try:
            return await self._deliver(
                pending,
                task,
                prefer_active_webui_session=prefer_active_webui_session,
            )
        finally:
            lease_task.cancel()
            try:
                await lease_task
            except asyncio.CancelledError:
                pass

    async def _renew_claim_lease(self, claim_path: Path) -> None:
        """Keep an active ``.sending`` claim younger than the stale cutoff."""

        interval = max(0.01, self._STALE_CLAIM_SECONDS / 3)
        while True:
            await asyncio.sleep(interval)
            try:
                os.utime(claim_path, None)
            except FileNotFoundError:
                return
            except OSError as exc:
                logger.warning(
                    f"Failed to renew delivery claim {claim_path}: {exc}"
                )

    async def _deliver(
        self,
        pending: PendingDelivery,
        task: Optional[ScheduledTask] = None,
        *,
        prefer_active_webui_session: bool = True,
    ) -> bool:
        """Push result to the appropriate destination.

        Delivery priority:
        - If the task originated from a messaging channel (Feishu, Teams),
          deliver ONLY to that channel.  Do NOT also push to WebSocket/webhook.
        - Otherwise, fall back to WebSocket → webhook → mailbox.

        Returns True if at least one destination successfully received the result.
        """
        delivered = False

        # 1. Channel push (Feishu, Teams, etc.) — exclusive when present
        if pending.delivery_channel and pending.delivery_chat_id and self.channel_manager:
            try:
                from copanion.channels.types import ChannelType, OutboundMessage

                ch_type = ChannelType(pending.delivery_channel)
                channels = getattr(self.channel_manager, '_channels', {})
                channel = channels.get(ch_type)
                if channel:
                    success = await channel.send(OutboundMessage(
                        channel=ch_type,
                        chat_id=pending.delivery_chat_id,
                        text=pending.result,
                    ))
                    if success:
                        delivered = True
                        logger.info(
                            f"Channel delivery to {pending.delivery_channel}:{pending.delivery_chat_id} "
                            f"succeeded for task '{pending.task_name}'"
                        )
                    else:
                        logger.warning(
                            f"Channel delivery to {pending.delivery_channel} failed for task '{pending.task_name}'"
                        )
            except Exception as e:
                logger.warning(f"Channel delivery failed: {e}")

            # If the task came from a channel, don't also push to WebSocket/webhook.
            # Only fall through if channel delivery failed (so it goes to mailbox).
            if delivered:
                await self._inject_into_conversation(pending)
                return True

        # 2. WebUI session push. The WebUI server chooses the final target:
        # normally the currently visible chat tab, falling back to the task's
        # originating session when there is no active WebUI tab.
        if (
            not delivered
            and pending.delivery_session_id
            and self.web_session_broadcaster
        ):
            message = self._websocket_message(pending)
            try:
                delivered = bool(
                    await self.web_session_broadcaster(
                        pending.delivery_session_id,
                        message,
                        prefer_active_session=prefer_active_webui_session,
                    )
                )
                if delivered:
                    logger.info(
                        f"WebUI delivery queued from {pending.delivery_session_id} "
                        f"succeeded for task '{pending.task_name}'"
                    )
            except Exception as e:
                logger.warning(f"WebUI session delivery failed: {e}")

        # 3. Legacy WebSocket push (if any clients connected and no target
        # WebUI session was recorded, e.g. schedules created by an older
        # build or direct API call).
        if not delivered and self.ws_connections and not pending.delivery_session_id:
            logger.info(
                f"Attempting WebSocket delivery to {len(self.ws_connections)} connection(s) "
                f"for task '{pending.task_name}'"
            )
            message = self._websocket_message(pending)
            disconnected = []
            for ws in list(self.ws_connections):
                try:
                    await ws.send_json(message)
                    delivered = True
                    logger.info(f"WebSocket send_json succeeded for task '{pending.task_name}'")
                except Exception as e:
                    logger.warning(f"WebSocket send_json failed: {e}")
                    disconnected.append(ws)
            # Clean up disconnected clients
            for ws in disconnected:
                self.ws_connections.discard(ws)

        # 4. CLI callback (if running in interactive chat mode)
        if not delivered and self.cli_callback:
            try:
                self.cli_callback(pending.task_name, pending.result)
                delivered = True
                logger.info(f"CLI delivery succeeded for task '{pending.task_name}'")
            except Exception as e:
                logger.warning(f"CLI delivery failed: {e}")

        # 5. Webhook POST (if configured on the task)
        if not delivered and task and task.delivery_webhook:
            try:
                import aiohttp

                async with aiohttp.ClientSession() as session:
                    payload = {
                        "delivery_id": pending.id,
                        "task_id": pending.task_id,
                        "task_name": pending.task_name,
                        "result": pending.result,
                        "executed_at": pending.executed_at,
                    }
                    async with session.post(
                        task.delivery_webhook,
                        json=payload,
                        timeout=aiohttp.ClientTimeout(total=30),
                    ) as resp:
                        if resp.status < 400:
                            delivered = True
                            logger.info(
                                f"Webhook delivery to {task.delivery_webhook} "
                                f"succeeded (status={resp.status})"
                            )
                        else:
                            logger.warning(
                                f"Webhook delivery returned status {resp.status}"
                            )
            except Exception as e:
                logger.warning(f"Webhook delivery failed: {e}")

        if delivered:
            logger.info(f"Delivered result for task '{pending.task_name}'")
            await self._inject_into_conversation(pending)

        return delivered

    def _mark_execution_delivered(self, pending: PendingDelivery) -> bool:
        if self.task_store is None:
            return True
        try:
            updated = self.task_store.mark_execution_delivered(
                pending.execution_record_id,
                datetime.now(timezone.utc).isoformat(),
            )
            if not updated and pending.execution_record_id:
                logger.warning(
                    "Scheduled result was delivered but its execution record "
                    f"was not found: {pending.execution_record_id}"
                )
                return False
            return True
        except Exception as exc:
            logger.warning(f"Failed to persist scheduled delivery state: {exc}")
            return False

    def _persist_delivered_state(
        self,
        pending: PendingDelivery,
        path: Optional[Path] = None,
    ) -> bool:
        """Retain a tombstone until execution history records delivery."""

        pending.delivered = True
        tombstone_written = self._write_pending(pending)
        reconciled = self._mark_execution_delivered(pending)
        canonical = Path(self.pending_dir) / f"{pending.id}.json"
        if reconciled:
            canonical.unlink(missing_ok=True)
            if path is not None:
                path.unlink(missing_ok=True)
        elif tombstone_written and path is not None:
            path.unlink(missing_ok=True)
        elif not tombstone_written:
            logger.error(
                "Scheduled result was delivered, but neither its tombstone "
                "nor execution history could be persisted"
            )
        return reconciled

    def _websocket_message(self, pending: PendingDelivery) -> Dict[str, Any]:
        message = {
            "type": "scheduled_result",
            "delivery_id": pending.id,
            "task_id": pending.task_id,
            "task_name": pending.task_name,
            "executed_at": pending.executed_at,
            "content": pending.result,
            "status": getattr(pending, "status", "success"),
            "error": getattr(pending, "error", None),
        }
        return message

    # Max chars of scheduled result to keep in conversation history.
    # Longer results are truncated to avoid bloating the context window;
    # the compressor will further summarise if needed.
    _MAX_HISTORY_CHARS = 2000

    async def _inject_into_conversation(self, pending: PendingDelivery) -> None:
        """Add the delivered result to conversation history AND long-term memory.

        1. Conversation history — lets the agent reference the result in the
           current session (e.g., "what was in that news feed?").
        2. Memory system (store_episode) — persists the result across restarts
           so the agent can recall it even after the process is restarted.
        """
        if self.agent is None or not hasattr(self.agent, "context"):
            return

        try:
            from copanion.core.context import MessageRole

            # Truncate long results to keep context lean
            content = pending.result or "(no content)"
            if len(content) > self._MAX_HISTORY_CHARS:
                content = content[: self._MAX_HISTORY_CHARS] + "\n... (truncated)"

            result_msg = (
                f"[[AGENT_HINT: Scheduled Delivery]] "
                f"Task \"{pending.task_name}\" delivered at "
                f"{pending.executed_at}:\n\n{content}"
            )
            self.agent.context.add_message(
                role=MessageRole.ASSISTANT,
                content=result_msg,
                metadata={"source": "scheduler", "task_id": pending.task_id},
            )
            logger.debug(
                f"Injected scheduled result for '{pending.task_name}' "
                f"into conversation history ({len(content)} chars)"
            )
        except Exception as e:
            logger.warning(f"Failed to inject scheduled result into history: {e}")

        # Also persist to long-term memory so the agent can recall scheduled
        # results even after a process restart.
        try:
            mm = getattr(self.agent, "memory_manager", None)
            if mm is not None:
                task_label = f"Scheduled delivery: {pending.task_name}"
                await mm.store_episode(
                    task=task_label,
                    outcome=result_msg,
                    actions=["scheduled_delivery"],
                    success=(pending.status == "success"),
                    tool_calls_count=pending.tool_calls_count,
                    duration_seconds=pending.duration_seconds,
                    tags=["scheduled", "delivery"],
                )
                logger.debug(
                    f"Stored scheduled result for '{pending.task_name}' "
                    f"in long-term memory ({len(result_msg)} chars)"
                )
        except Exception as e:
            logger.warning(f"Failed to store scheduled result in memory: {e}")

    def _write_pending(self, pending: PendingDelivery) -> bool:
        """Write a pending delivery to disk."""
        filename = f"{pending.id}.json"
        filepath = os.path.join(self.pending_dir, filename)
        tmp_path = f"{filepath}.{uuid.uuid4().hex}.tmp"
        try:
            # encoding="utf-8" is required: pending.result may contain emoji
            # / CJK / any Unicode the LLM emitted, and ensure_ascii=False
            # keeps it as raw chars. On Windows the default encoding is
            # cp1252 which raises UnicodeEncodeError on emoji and crashes
            # the scheduler loop.
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(pending.to_dict(), f, indent=2, ensure_ascii=False)
            os.replace(tmp_path, filepath)
            return True
        except Exception as e:
            logger.error(f"Failed to write pending delivery: {e}")
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return False

    def _claim_pending(self, path: Path) -> Optional[Path]:
        """Atomically claim one mailbox item before any external send."""

        claim_path = path.with_suffix(".sending")
        try:
            os.utime(path, None)
            os.replace(path, claim_path)
            return claim_path
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning(f"Failed to claim pending delivery {path}: {exc}")
            return None

    def _restore_claim(self, claim_path: Path) -> None:
        canonical = claim_path.with_suffix(".json")
        if canonical.exists():
            claim_path.unlink(missing_ok=True)
            return
        try:
            os.replace(claim_path, canonical)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(f"Failed to restore delivery claim {claim_path}: {exc}")

    def _recover_stale_claims(self) -> None:
        cutoff = time.time() - self._STALE_CLAIM_SECONDS
        for claim_path in Path(self.pending_dir).glob("*.sending"):
            try:
                if claim_path.stat().st_mtime <= cutoff:
                    self._restore_claim(claim_path)
            except OSError:
                continue

    def _read_pending(self, path: Path) -> PendingDelivery:
        """Read a pending delivery from disk."""
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return PendingDelivery.from_dict(data)

    def _get_task(self, task_id: str) -> Optional[ScheduledTask]:
        """Look up a task by ID from the store."""
        if self.task_store is None:
            return None
        try:
            tasks = self.task_store.load_tasks()
            return tasks.get(task_id)
        except Exception:
            return None

    def get_undelivered(self) -> List[PendingDelivery]:
        """Return all pending (undelivered) results.

        Used by GET /notifications endpoint.
        """
        results = []
        if not os.path.exists(self.pending_dir):
            return results

        for path in Path(self.pending_dir).glob("*.json"):
            try:
                pending = self._read_pending(path)
                if not pending.delivered:
                    results.append(pending)
            except Exception as e:
                logger.warning(f"Failed to read pending delivery {path}: {e}")

        results.sort(key=lambda p: p.executed_at)
        return results

    def acknowledge(self, delivery_id: str) -> bool:
        """Acknowledge (mark as delivered) a notification by ID.

        Args:
            delivery_id: The PendingDelivery ID

        Returns:
            True if found and removed
        """
        if not os.path.exists(self.pending_dir):
            return False

        for path in Path(self.pending_dir).glob("*.json"):
            try:
                pending = self._read_pending(path)
                if pending.id == delivery_id:
                    pending.delivered = True
                    if not self._write_pending(pending):
                        return False
                    if self._mark_execution_delivered(pending):
                        path.unlink()
                    return True
            except Exception:
                continue

        return False

    async def on_client_connect(self) -> None:
        """Called when a WebSocket client connects. Flushes any mailbox items."""
        now = datetime.now(timezone.utc)
        await self.flush_pending(now, prefer_active_webui_session=False)
