"""Channel session management — one Context per (channel, chat_id)."""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime

from copanion.channels.types import ChannelType, ChatType
from copanion.core.context import Context


@dataclass
class ChannelSession:
    """Binds a (channel, chat_id) pair to an agent :class:`Context`.

    Each direct-message conversation and each group chat gets its own session
    so conversation histories are fully isolated.
    """

    session_id: str        # "{channel}:{chat_id}"
    channel: ChannelType
    chat_id: str
    chat_type: ChatType
    context: Context
    created_at: datetime = field(default_factory=datetime.now)
    last_active: datetime = field(default_factory=datetime.now)
    message_count: int = 0

    # ask_human support: when the agent pauses for human input, the question
    # is sent through the channel and the next inbound message is routed here.
    ask_human_pending: bool = False
    ask_human_queue: asyncio.Queue = field(default_factory=asyncio.Queue)

    def touch(self) -> None:
        """Update last-active timestamp and increment message counter."""
        self.last_active = datetime.now()
        self.message_count += 1
