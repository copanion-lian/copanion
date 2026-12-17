"""Feishu event → InboundMessage normalization."""

import json
from datetime import datetime
from typing import Any, Dict, Optional

from loguru import logger

from copanion.channels.types import (
    ChatType,
    ChannelType,
    InboundMessage,
    MessageType,
    Sender,
)


def normalize_feishu_event(event_data: Dict[str, Any], bot_open_id: str = "") -> Optional[InboundMessage]:
    """Convert a raw Feishu ``im.message.receive_v1`` event into an
    :class:`InboundMessage`.

    Args:
        event_data: The ``event`` dict from the Feishu callback body.
        bot_open_id: The bot's own open_id (used to detect @mentions).

    Returns:
        Normalized :class:`InboundMessage`, or ``None`` if the event
        cannot be converted (e.g. unsupported message type).
    """
    try:
        message = event_data.get("message", {})
        sender = event_data.get("sender", {})

        message_id = message.get("message_id", "")
        chat_id = message.get("chat_id", "")
        chat_type_raw = message.get("chat_type", "p2p")
        message_type_raw = message.get("message_type", "text")
        content_str = message.get("content", "{}")

        # Parse sender
        sender_id_obj = sender.get("sender_id", {})
        open_id = sender_id_obj.get("open_id", "")

        # Parse content JSON
        try:
            content = json.loads(content_str)
        except (json.JSONDecodeError, TypeError):
            content = {}

        # Determine chat type
        chat_type = ChatType.DIRECT if chat_type_raw == "p2p" else ChatType.GROUP

        # Determine message type and extract text
        text = ""
        image_url = None
        file_path = None
        msg_type = MessageType.TEXT

        if message_type_raw == "text":
            text = content.get("text", "")
        elif message_type_raw == "post":
            # Rich text — extract plain text from the post structure
            text = _extract_text_from_post(content)
        elif message_type_raw == "image":
            msg_type = MessageType.IMAGE
            image_url = content.get("image_key", "")
        elif message_type_raw == "file":
            msg_type = MessageType.FILE
            file_path = content.get("file_key", "")
        else:
            logger.debug(f"Unsupported Feishu message type: {message_type_raw}")
            return None

        # Check if bot is @mentioned
        mentions = message.get("mentions", [])
        mentions_bot = False
        if mentions and bot_open_id:
            for m in mentions:
                mention_id = m.get("id", {})
                if isinstance(mention_id, dict):
                    mention_id = mention_id.get("open_id", "")
                if mention_id == bot_open_id:
                    mentions_bot = True
                    break
        # In group chats, any @mention implies the bot if we have no bot_open_id
        if chat_type == ChatType.GROUP and mentions and not bot_open_id:
            mentions_bot = True

        # Strip @mention tags from text (Feishu embeds them as @_user_N)
        if mentions:
            for m in mentions:
                tag = m.get("key", "")
                if tag and tag in text:
                    text = text.replace(tag, "").strip()

        # Check for command
        if text.strip().startswith("/"):
            msg_type = MessageType.COMMAND

        return InboundMessage(
            id=message_id,
            channel=ChannelType.FEISHU,
            chat_type=chat_type,
            chat_id=chat_id,
            sender=Sender(
                id=open_id,
                channel=ChannelType.FEISHU,
                raw_metadata=sender,
            ),
            message_type=msg_type,
            text=text,
            image_url=image_url,
            file_path=file_path,
            reply_to_message_id=message.get("parent_id"),
            mentions_bot=mentions_bot,
            timestamp=datetime.now(),
            raw=event_data,
        )

    except Exception as e:
        logger.error(f"Failed to normalize Feishu event: {e}")
        return None


def _extract_text_from_post(content: Dict[str, Any]) -> str:
    """Recursively extract plain text from a Feishu post (rich-text) message."""
    parts = []
    # Post format: {"title": "...", "content": [[{tag, text}, ...], ...]}
    title = content.get("title", "")
    if title:
        parts.append(title)

    for line in content.get("content", []):
        if isinstance(line, list):
            for elem in line:
                if isinstance(elem, dict):
                    tag = elem.get("tag", "")
                    if tag == "text":
                        parts.append(elem.get("text", ""))
                    elif tag == "a":
                        parts.append(elem.get("text", "") or elem.get("href", ""))
                    elif tag == "at":
                        # @mention — handled separately
                        pass

    return " ".join(parts).strip()
