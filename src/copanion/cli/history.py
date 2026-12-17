"""Display saved human/assistant dialogue without modifying model context."""

from copanion.core.context import Context


def recent_dialogue(context, turns: int | None = 20) -> list:
    history = getattr(context, "interaction_history", None)
    if not history:
        history = getattr(context, "conversation_history", [])
    messages = [message for message in history if Context._is_interaction_message(
        message.role, message.content, getattr(message, "metadata", {})
    )]
    if turns is None:
        return messages
    if turns <= 0:
        return []
    user_turns = 0
    for index in range(len(messages) - 1, -1, -1):
        role = getattr(messages[index].role, "value", messages[index].role)
        if role == "user":
            user_turns += 1
            if user_turns == turns:
                return messages[index:]
    return messages


def dialogue_text(content) -> str:
    """Show multimodal text and attachment markers, never inline image data."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type", "")
        if kind in {"text", "input_text", "output_text"}:
            parts.append(str(part.get("text", "")))
        elif kind in {"image_url", "input_image"}:
            parts.append("[Image attachment]")
        else:
            parts.append("[Attachment]")
    return "\n".join(parts)


def render_dialogue(context, renderer, turns: int | None = 20) -> None:
    messages = recent_dialogue(context, turns)
    if not messages:
        renderer.render_slash_result("No saved dialogue available to display.")
        return
    count = sum(getattr(m.role, "value", m.role) == "user" for m in messages)
    renderer.render_slash_result(f"── Saved conversation ({count} recent turns) ──")
    for message in messages:
        role = getattr(message.role, "value", message.role)
        renderer.render_history_message(role, dialogue_text(message.content))
    renderer.render_slash_result("── End of saved conversation · /history [n|all] to view more ──")
