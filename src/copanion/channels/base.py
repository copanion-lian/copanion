"""Abstract base class for messaging channel adapters."""

from abc import ABC, abstractmethod
from typing import Any, Awaitable, Callable, Dict

from copanion.channels.types import ChannelType, InboundMessage, OutboundMessage


class BaseChannel(ABC):
    """Abstract base class for messaging channel adapters.

    Lifecycle::

        1. ``__init__(config)``   — construct with channel-specific config
        2. ``on_message(cb)``     — register the inbound message callback
        3. ``start()``            — connect to platform, begin receiving
        4. ``send(msg)``          — send an outbound message
        5. ``stop()``             — gracefully disconnect
    """

    supports_file_attachments: bool = False

    @property
    @abstractmethod
    def channel_type(self) -> ChannelType:
        """Return the channel type enum."""
        ...

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable channel name."""
        ...

    @abstractmethod
    async def start(self) -> None:
        """Connect to the messaging platform and start listening.

        Must be idempotent: calling ``start()`` when already running is a no-op.
        """
        ...

    @abstractmethod
    async def stop(self) -> None:
        """Gracefully disconnect and release resources."""
        ...

    @abstractmethod
    async def send(self, message: OutboundMessage) -> bool:
        """Send a message to the platform.

        Returns:
            ``True`` on success, ``False`` on failure.
        """
        ...

    @abstractmethod
    def on_message(
        self,
        callback: Callable[[InboundMessage], Awaitable[None]],
    ) -> None:
        """Register the callback invoked for every inbound message."""
        ...

    @abstractmethod
    async def health_check(self) -> Dict[str, Any]:
        """Return channel health/status information."""
        ...

    # ── Shared helpers ─────────────────────────────────────────────────

    def is_command(self, text: str) -> bool:
        """Check if *text* is a bot command (e.g. ``/status``)."""
        return text.strip().startswith("/")
