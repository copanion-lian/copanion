"""Channel message types and enums."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional


class ChannelType(str, Enum):
    """Supported channel types."""
    FEISHU = "feishu"
    TEAMS = "teams"
    WEBSOCKET = "websocket"
    CLI = "cli"


class MessageType(str, Enum):
    """Inbound message content types."""
    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    COMMAND = "command"


class ChatType(str, Enum):
    """Conversation type."""
    DIRECT = "direct"
    GROUP = "group"


@dataclass
class Sender:
    """Platform-agnostic sender identity."""
    id: str
    name: str = ""
    channel: ChannelType = ChannelType.CLI
    raw_metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class InboundMessage:
    """Normalized message received from a channel."""
    id: str
    channel: ChannelType
    chat_type: ChatType
    chat_id: str
    sender: Sender
    message_type: MessageType
    text: str = ""
    image_url: Optional[str] = None
    file_path: Optional[str] = None
    reply_to_message_id: Optional[str] = None
    mentions_bot: bool = False
    timestamp: datetime = field(default_factory=datetime.now)
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class OutboundMessage:
    """Message to be sent to a channel."""
    channel: ChannelType
    chat_id: str
    text: str = ""
    image_path: Optional[str] = None
    file_path: Optional[str] = None
    reply_to_message_id: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
