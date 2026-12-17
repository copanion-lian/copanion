"""ChannelManager — central orchestrator for multi-channel messaging."""

import asyncio
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from loguru import logger

from copanion.channels.access import AccessController
from copanion.channels.base import BaseChannel
from copanion.channels.commands import handle_command, is_channel_command
from copanion.channels.session import ChannelSession
from copanion.channels.types import (
    ChannelType,
    ChatType,
    InboundMessage,
    OutboundMessage,
)
from copanion.core.context import Context
from copanion.utils.deliverables import (
    extract_deliverables_from_text,
    rewrite_download_links_for_attachments,
)


class ChannelManager:
    """Central orchestrator for multi-channel messaging.

    Responsibilities:
        1. Manage channel plugin lifecycles (start / stop)
        2. Route inbound messages → Agent
        3. Route agent responses → originating channel
        4. Manage sessions (one :class:`Context` per ``chat_id``)
        5. Enforce access control
    """

    def __init__(self, agent: Any, settings: Any) -> None:
        self._agent = agent
        self._settings = settings
        self._channels: Dict[ChannelType, BaseChannel] = {}
        self._sessions: Dict[str, ChannelSession] = {}
        self._session_locks: Dict[str, asyncio.Lock] = {}
        self._access_controller = AccessController(settings)

        # Session expiry (default 1 hour)
        self._session_timeout = timedelta(
            seconds=getattr(settings, "session_timeout", 3600),
        )

    # ── Channel lifecycle ──────────────────────────────────────────────

    async def register_channel(self, channel: BaseChannel) -> None:
        """Register a channel and wire up its message callback."""
        channel.on_message(self._handle_inbound)
        self._channels[channel.channel_type] = channel
        logger.info(f"Channel registered: {channel.name} ({channel.channel_type.value})")

    async def start_all(self) -> None:
        """Start all registered channels concurrently."""
        if not self._channels:
            logger.info("No channels registered — nothing to start")
            return
        tasks = [ch.start() for ch in self._channels.values()]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for ch, result in zip(self._channels.values(), results):
            if isinstance(result, Exception):
                logger.error(f"Failed to start channel {ch.name}: {result}")
            else:
                logger.info(f"Channel started: {ch.name}")

    async def stop_all(self) -> None:
        """Gracefully stop all channels."""
        tasks = [ch.stop() for ch in self._channels.values()]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for ch, result in zip(self._channels.values(), results):
            if isinstance(result, Exception):
                logger.warning(f"Error stopping channel {ch.name}: {result}")
            else:
                logger.info(f"Channel stopped: {ch.name}")

    # ── Inbound message handling ───────────────────────────────────────

    async def _handle_inbound(self, message: InboundMessage) -> None:
        """Core message handler — called by every channel on each message."""
        channel = self._channels.get(message.channel)
        if channel is None:
            logger.warning(f"No channel registered for {message.channel}")
            return

        # 1. Access control
        result = self._access_controller.check_access(message)
        if not result.allowed:
            if result.silent:
                return  # e.g. bot not @mentioned — just ignore
            if result.pairing_code:
                await channel.send(OutboundMessage(
                    channel=message.channel,
                    chat_id=message.chat_id,
                    text=f"Pairing code: **{result.pairing_code}**\nAsk an admin to approve with:\n`python -m copanion.main channel approve {result.pairing_code}`",
                    reply_to_message_id=message.id,
                ))
            else:
                await channel.send(OutboundMessage(
                    channel=message.channel,
                    chat_id=message.chat_id,
                    text=f"Access denied: {result.reason}",
                    reply_to_message_id=message.id,
                ))
            return

        # ── ask_human intercept ────────────────────────────────────────
        # If the agent is waiting for human input in this session, route
        # the message directly into the ask_human queue instead of starting
        # a new agent run.  This must happen *before* acquiring the per-
        # session lock — the lock is held by the agent.run() that is
        # blocked on ask_human_queue.get().
        session_key = f"{message.channel.value}:{message.chat_id}"
        session = self._sessions.get(session_key)
        if session and session.ask_human_pending:
            session.touch()
            await session.ask_human_queue.put(message.text)
            logger.info(f"Routed message to ask_human queue for session {session_key}")
            return

        # 2. Per-session lock — serialize agent calls within a session
        lock = self._session_locks.setdefault(session_key, asyncio.Lock())

        async with lock:
            session = self._get_or_create_session(message)
            session.touch()

            # Save the agent's current context so we can restore it after
            # the channel call.  This prevents channel sessions from
            # clobbering the web-portal / CLI context.
            original_ctx = self._agent.context

            # 3. Handle commands internally
            if is_channel_command(message.text):
                # Swap context so command handlers see the right session
                self._agent.context = session.context
                try:
                    reply_text = await handle_command(message, self._agent)
                finally:
                    self._agent.context = original_ctx
                if reply_text:
                    await channel.send(OutboundMessage(
                        channel=message.channel,
                        chat_id=message.chat_id,
                        text=reply_text,
                        reply_to_message_id=message.id,
                    ))
                return

            # 4. Forward to agent
            try:
                # Tag the context so scheduler tools know the originating channel
                session.context.channel_info = {
                    'channel': message.channel.value,
                    'chat_id': message.chat_id,
                    'delivery': (
                        'attachments'
                        if getattr(channel, "supports_file_attachments", False)
                        else 'download_links'
                    ),
                }

                # Set the ContextVar so ask_human routes through this channel.
                # The agent runs in the current coroutine (same Task) via
                # run_events(), so the ContextVar value is visible throughout
                # the call.
                from copanion.tools.human_ai_coo.ask_human import ask_human_input_fn_var
                ask_human_input_fn_var.set(
                    self._make_ask_human_input_fn(session, channel, message)
                )

                response = await self._run_agent_events(
                    task=message.text,
                    context=session.context,
                    images=self._inbound_images(message),
                    on_thought=self._make_thought_emitter(channel, message),
                    on_progress=self._make_progress_emitter(channel, message),
                )
            except Exception as e:
                logger.exception(f"Agent error for session {session_key}")
                response = "Something went wrong while processing your message. The error has been logged."
            finally:
                # Restore the agent's original context so API / CLI mode
                # is not affected by channel calls.
                self._agent.context = original_ctx
                session.ask_human_pending = False

            # 5. Send response back through the channel
            await self._send_chunked(channel, message, response)

    @staticmethod
    def _inbound_images(message: InboundMessage) -> list:
        """Extract native image attachments from an inbound channel message.

        Converts the channel-normalized ``image_url`` (remote/data URL) and an
        image ``file_path`` (local download) into ``ImageInput`` entries so the
        agent backbone receives them as native image content. Non-image file
        attachments are left for tool-side handling and are not attached here.
        """
        from copanion.core.multimodal import ImageInput
        from copanion.channels.types import MessageType

        images: list = []
        if message.image_url:
            images.append(ImageInput(source=message.image_url, role="user_input"))
        if message.file_path and getattr(message, "message_type", None) == MessageType.IMAGE:
            images.append(ImageInput(source=message.file_path, role="user_input"))
        return images

    async def _run_agent_events(
        self,
        *,
        task: str,
        context: Context,
        images=None,
        on_thought=None,
        on_progress=None,
    ) -> str:
        """Drive the agent via the canonical event stream and return final text.

        Channels consume ``run_events()`` (the single agent output contract)
        rather than reaching into ``Agent.run()``. Progress ``human_response``
        events are forwarded immediately; other intermediate events remain
        internal, and the final response is sent once at completion.

        ``images`` carries optional native image attachments parsed from the
        inbound channel message (image messages / image file uploads).

        Mirrors ``Agent.run()``'s terminal-event handling so behavior is
        identical: returns the ``final_result`` content, or the ``aborted``
        message, and surfaces an ``error`` event as an exception (caught by
        the caller's try/except).
        """
        final_result: Optional[str] = None
        aborted_result: Optional[str] = None

        async for event in self._agent.run_events(task, context, images=images):
            etype = event.get("type")
            if etype == "final_result":
                final_result = str(event.get("content") or "")
            elif etype == "aborted":
                aborted_result = str(event.get("message") or "Task aborted.")
            elif etype == "tool_result" and on_thought is not None and event.get("tool_name") == "deep_think":
                # Optional, opt-in (deep_think_show_in_channels): surface the
                # deliberation memo as a small channel message. Off by default.
                memo = str(event.get("output", "") or "")
                if memo.strip():
                    try:
                        await on_thought(memo.strip())
                    except Exception:
                        logger.debug("on_thought callback failed", exc_info=True)
            elif etype == "human_response" and on_progress is not None:
                try:
                    await on_progress(event)
                except Exception:
                    logger.debug("on_progress callback failed", exc_info=True)
            elif etype == "error":
                raise RuntimeError(str(event.get("message") or "Agent execution failed"))

        if final_result is not None:
            return final_result
        if aborted_result is not None:
            return aborted_result
        raise RuntimeError("Agent execution ended without a final result")

    async def _send_chunked(
        self,
        channel: BaseChannel,
        original: InboundMessage,
        text: str,
        *,
        reply_to_first: bool = True,
    ) -> bool:
        """Send *text* back through *channel*, chunking if necessary."""
        deliverables = []
        if getattr(channel, "supports_file_attachments", False):
            deliverables = extract_deliverables_from_text(text)
            if deliverables:
                text = rewrite_download_links_for_attachments(text)
                if not text:
                    count = len(deliverables)
                    noun = "file" if count == 1 else "files"
                    text = f"I've attached the requested {noun}."

        ch_type = original.channel.value
        limit = 2000  # default
        if ch_type == ChannelType.FEISHU.value:
            limit = getattr(self._settings, "feishu_text_chunk_limit", 2000)
        elif ch_type == ChannelType.TEAMS.value:
            limit = getattr(self._settings, "teams_text_chunk_limit", 4000)

        chunks = _split_text(text, limit)
        delivered = True
        for i, chunk in enumerate(chunks):
            success = await channel.send(OutboundMessage(
                channel=original.channel,
                chat_id=original.chat_id,
                text=chunk,
                reply_to_message_id=(
                    getattr(original, "id", None)
                    if reply_to_first and i == 0
                    else None
                ),
            ))
            if not success:
                delivered = False
                logger.warning(f"Failed to send chunk {i + 1}/{len(chunks)} to {ch_type}:{original.chat_id}")

        for ref in deliverables:
            success = await channel.send(OutboundMessage(
                channel=original.channel,
                chat_id=original.chat_id,
                file_path=str(ref.path),
                reply_to_message_id=None,
                metadata={"label": ref.label, "source": ref.source},
            ))
            if not success:
                delivered = False
                logger.warning(
                    f"Failed to send deliverable attachment {ref.path} "
                    f"to {ch_type}:{original.chat_id}"
                )
        return delivered

    # ── ask_human channel support ─────────────────────────────────────

    def _make_thought_emitter(self, channel: "BaseChannel", original_msg: "InboundMessage"):
        """Return an async callback that forwards `deep_think` memos to *channel*.

        Returns ``None`` unless ``deep_think_show_in_channels`` is enabled, in
        which case deliberation memos are surfaced as small reasoning messages.
        Memos are internal by default, so the default is to keep them hidden.
        """
        if not getattr(self._settings, "deep_think_show_in_channels", False):
            return None

        async def _emit(memo: str) -> None:
            await channel.send(OutboundMessage(
                channel=original_msg.channel,
                chat_id=original_msg.chat_id,
                text=f"🧠 {memo}",
                reply_to_message_id=None,
            ))

        return _emit

    def _make_progress_emitter(
        self,
        channel: "BaseChannel",
        original_msg: "InboundMessage",
    ):
        async def _emit(event: dict) -> None:
            reporter = getattr(self._agent, "_progress_reporter", None)
            try:
                delivered = await ChannelManager._send_chunked(
                    self,
                    channel,
                    original_msg,
                    str(event.get("content") or ""),
                    reply_to_first=False,
                )
            except Exception as exc:
                if reporter is not None:
                    reporter.record_delivery(
                        event,
                        status="channel_failed",
                        error=str(exc),
                        details={"channel": original_msg.channel.value},
                    )
                raise
            if reporter is not None:
                reporter.record_delivery(
                    event,
                    status=("channel_delivered" if delivered else "channel_failed"),
                    details={"channel": original_msg.channel.value},
                )

        return _emit


    def _make_ask_human_input_fn(
        self,
        session: ChannelSession,
        channel: BaseChannel,
        original_msg: InboundMessage,
    ):
        """Return an async input_fn that sends the question through *channel*
        and blocks until the user's next message arrives in the session queue.
        """

        async def _input_fn(question: str) -> str:
            # Send the question to the user through the channel
            await channel.send(OutboundMessage(
                channel=original_msg.channel,
                chat_id=original_msg.chat_id,
                text=f"🤔 **Agent needs your input:**\n\n{question}",
                reply_to_message_id=original_msg.id,
            ))
            session.ask_human_pending = True
            try:
                response = await asyncio.wait_for(
                    session.ask_human_queue.get(),
                    timeout=3600,  # 1 hour
                )
                logger.info(
                    f"ask_human: received channel response "
                    f"({len(response)} chars) for session {session.session_id}"
                )
                return response
            except asyncio.TimeoutError:
                logger.warning(f"ask_human: timeout for session {session.session_id}")
                return "[No response received within timeout. Proceeding with defaults.]"
            finally:
                session.ask_human_pending = False

        return _input_fn

    # ── Session management ─────────────────────────────────────────────

    def _get_or_create_session(self, message: InboundMessage) -> ChannelSession:
        key = f"{message.channel.value}:{message.chat_id}"

        session = self._sessions.get(key)
        if session is not None:
            # Check expiry
            if datetime.now() - session.last_active > self._session_timeout:
                logger.info(f"Session {key} expired — creating new session")
                del self._sessions[key]
                session = None

        if session is None:
            session = ChannelSession(
                session_id=key,
                channel=message.channel,
                chat_id=message.chat_id,
                chat_type=message.chat_type,
                context=Context(),
            )
            self._sessions[key] = session
            logger.info(f"New session created: {key}")

        return session

    # ── Pairing approval (called from CLI) ─────────────────────────────

    def approve_pairing(self, code: str) -> Optional[Dict[str, str]]:
        """Approve a pending pairing code.  Returns the record or ``None``."""
        return self._access_controller.pairing_store.approve(code)

    def list_pending_pairings(self, channel: Optional[str] = None):
        return self._access_controller.pairing_store.list_pending(channel)

    # ── Health ─────────────────────────────────────────────────────────

    async def health(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {"channels": {}, "sessions": len(self._sessions)}
        for ch in self._channels.values():
            try:
                result["channels"][ch.channel_type.value] = await ch.health_check()
            except Exception as e:
                result["channels"][ch.channel_type.value] = {"status": "error", "error": str(e)}
        return result


# ── Helpers ────────────────────────────────────────────────────────────


def _split_text(text: str, max_len: int) -> list[str]:
    """Split *text* into chunks of at most *max_len* characters.

    Prefers splitting at paragraph or sentence boundaries.
    """
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break

        # Try to split at double newline (paragraph)
        cut = remaining.rfind("\n\n", 0, max_len)
        if cut > max_len // 2:
            chunks.append(remaining[: cut].rstrip())
            remaining = remaining[cut:].lstrip("\n")
            continue

        # Try single newline
        cut = remaining.rfind("\n", 0, max_len)
        if cut > max_len // 2:
            chunks.append(remaining[:cut].rstrip())
            remaining = remaining[cut:].lstrip("\n")
            continue

        # Try sentence boundary
        for sep in (". ", "。", "! ", "? "):
            cut = remaining.rfind(sep, 0, max_len)
            if cut > max_len // 2:
                chunks.append(remaining[: cut + len(sep)].rstrip())
                remaining = remaining[cut + len(sep):].lstrip()
                break
        else:
            # Hard cut at space
            cut = remaining.rfind(" ", 0, max_len)
            if cut > max_len // 2:
                chunks.append(remaining[:cut])
                remaining = remaining[cut:].lstrip()
            else:
                # Absolute hard cut
                chunks.append(remaining[:max_len])
                remaining = remaining[max_len:]

    return chunks
