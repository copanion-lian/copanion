"""Normalize Bot Framework Activity objects into InboundMessage."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Optional

from copanion.channels.types import (
    ChannelType,
    ChatType,
    InboundMessage,
    MessageType,
    Sender,
)


def normalize_teams_activity(
    activity: Dict[str, Any],
    bot_id: str = "",
) -> Optional[InboundMessage]:
    """Convert a Bot Framework ``Activity`` dict into an :class:`InboundMessage`.

    Returns ``None`` for non-message activities or activities from the bot itself.
    """
    # Only handle "message" activities
    if activity.get("type") != "message":
        return None

    from_account = activity.get("from", {})
    sender_id = from_account.get("id", "")

    # Ignore messages from our own bot
    if bot_id and sender_id == bot_id:
        return None

    text = activity.get("text", "").strip()

    # Strip @mention of the bot from the text
    entities = activity.get("entities") or []
    for entity in entities:
        if entity.get("type") == "mention":
            mentioned = entity.get("mentioned", {})
            if mentioned.get("id") == bot_id:
                mention_text = entity.get("text", "")
                if mention_text:
                    text = text.replace(mention_text, "").strip()

    if not text:
        return None

    # Determine chat type
    conversation = activity.get("conversation", {})
    is_group = conversation.get("isGroup", False)
    conversation_type = conversation.get("conversationType", "")
    chat_type = ChatType.GROUP if (is_group or conversation_type == "channel") else ChatType.DIRECT

    # Check if bot was @mentioned
    mentions_bot = False
    for entity in entities:
        if entity.get("type") == "mention":
            mentioned = entity.get("mentioned", {})
            if mentioned.get("id") == bot_id:
                mentions_bot = True
                break

    conversation_id = conversation.get("id", "")
    activity_id = activity.get("id", "")
    sender_name = from_account.get("name", "")

    return InboundMessage(
        id=activity_id,
        channel=ChannelType.TEAMS,
        chat_type=chat_type,
        chat_id=conversation_id,
        sender=Sender(
            id=sender_id,
            name=sender_name,
            channel=ChannelType.TEAMS,
            raw_metadata=from_account,
        ),
        message_type=MessageType.TEXT,
        text=text,
        mentions_bot=mentions_bot,
        timestamp=datetime.now(),
        raw=activity,
    )
