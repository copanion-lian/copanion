"""Multi-channel messaging support for copanion.

This package provides a plugin-based channel system that allows
the agent to communicate through external messaging platforms
(Feishu, Microsoft Teams) in addition to the existing
CLI and WebSocket interfaces.
"""

from copanion.channels.types import (
    ChannelType,
    ChatType,
    MessageType,
    InboundMessage,
    OutboundMessage,
    Sender,
)
from copanion.channels.base import BaseChannel
from copanion.channels.manager import ChannelManager

__all__ = [
    "ChannelType",
    "ChatType",
    "MessageType",
    "InboundMessage",
    "OutboundMessage",
    "Sender",
    "BaseChannel",
    "ChannelManager",
]
