"""LLM-facing companion tools: init_companion, switch_persona, update_soul, remember_about_user."""

import json
from typing import Any, Dict, List, Optional

from loguru import logger

from copanion.core.agent import Tool
from copanion.memory.soul import SoulManager, load_persona_template


class InitCompanionTool(Tool):
    """Initialize the companion by picking a persona and creating soul.md."""

    def __init__(self, soul_manager: SoulManager, memory_manager: Optional[Any] = None):
        self._soul = soul_manager
        self._memory = memory_manager

    @property
    def name(self) -> str:
        return "init_companion"

    @property
    def description(self) -> str:
        return (
            "Initialize companion mode by choosing a persona and creating soul.md. "
            "Call this when the user wants to set up a life-long companion relationship. "
            "Lists available personas if persona_name is not provided. "
            "Once initialized, your companion identity and relationship memory persist across sessions."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "persona_name": {
                    "type": "string",
                    "description": (
                        "Persona slug to use: 'default', 'aria', 'max', 'sage', or 'custom'. "
                        "Omit to list available personas."
                    ),
                },
                "companion_name": {
                    "type": "string",
                    "description": "Name for the companion. Uses the template default if omitted.",
                },
                "user_name": {
                    "type": "string",
                    "description": "User's name. Use from saved preferences if known.",
                },
                "custom_persona": {
                    "type": "string",
                    "description": (
                        "Full custom persona description when persona_name='custom'. "
                        "Can be read from an uploaded file. "
                        "Should describe name, personality, communication style, and values."
                    ),
                },
            },
            "required": [],
        }

    async def execute(self, **kwargs) -> str:
        persona_name: str = kwargs.get("persona_name", "").strip().lower()
        companion_name: str = kwargs.get("companion_name", "").strip()
        user_name: str = kwargs.get("user_name", "").strip() or "the user"
        custom_persona: str = kwargs.get("custom_persona", "").strip()

        # List personas if none specified
        if not persona_name:
            personas = self._soul.list_catalog_personas()
            if not personas:
                return json.dumps({
                    "status": "error",
                    "message": "No persona templates found. Provide persona_name='custom' with custom_persona text.",
                })
            lines = ["Available companion personas:\n"]
            for p in personas:
                lines.append(f"- **{p['slug']}** — {p['name']} ({p['archetype']}): {p['personality']}")
            lines.append("\nCall init_companion again with persona_name set to one of the slugs above.")
            return json.dumps({"status": "list", "personas": personas, "message": "\n".join(lines)})

        if self._soul.is_companion_initialized():
            return json.dumps({
                "status": "already_initialized",
                "message": (
                    "Companion is already initialized. "
                    "Use switch_persona to change persona, or delete soul.md to start fresh."
                ),
            })

        # Load template
        if persona_name == "custom":
            if not custom_persona:
                return json.dumps({
                    "status": "error",
                    "message": "custom_persona text is required when persona_name='custom'.",
                })
            template = _build_custom_template(custom_persona, companion_name)
        else:
            template = load_persona_template(persona_name)
            if not template:
                return json.dumps({
                    "status": "error",
                    "message": f"Persona '{persona_name}' not found. Available: default, aria, max, sage, or custom.",
                })

        # Determine companion name
        if not companion_name:
            from copanion.memory.soul import _extract_inline_field
            companion_name = _extract_inline_field(template, "Name") or persona_name.capitalize()

        await self._soul.initialize(
            persona_template=template,
            companion_name=companion_name,
            user_name=user_name,
        )

        return json.dumps({
            "status": "initialized",
            "companion_name": companion_name,
            "persona": persona_name,
            "soul_path": self._soul.get_path(),
            "message": (
                f"Companion initialized as '{companion_name}' using the '{persona_name}' persona. "
                "soul.md has been created. Your companion identity and relationship memory "
                "will now persist across all sessions."
            ),
        })


class SwitchPersonaTool(Tool):
    """Switch the companion's persona while preserving all relationship memory."""

    def __init__(self, soul_manager: SoulManager):
        self._soul = soul_manager

    @property
    def name(self) -> str:
        return "switch_persona"

    @property
    def description(self) -> str:
        return (
            "Switch the companion's persona (identity, personality, communication style) "
            "while keeping all relationship memory about the user intact. "
            "Use when the user asks to change how you present yourself — "
            "e.g. 'I want you to be a gentle older woman' or 'switch to Max'. "
            "The bond depth and everything you know about the user is preserved."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "persona_name": {
                    "type": "string",
                    "description": "Catalog slug: 'default', 'aria', 'max', 'sage', or 'custom'.",
                },
                "companion_name": {
                    "type": "string",
                    "description": "New name for the companion. Keeps current name if omitted.",
                },
                "custom_persona": {
                    "type": "string",
                    "description": (
                        "Full custom persona description when persona_name='custom'. "
                        "Can be sourced from an uploaded file."
                    ),
                },
            },
            "required": ["persona_name"],
        }

    async def execute(self, **kwargs) -> str:
        persona_name: str = kwargs.get("persona_name", "").strip().lower()
        companion_name: Optional[str] = kwargs.get("companion_name", "").strip() or None
        custom_persona: str = kwargs.get("custom_persona", "").strip()

        if not self._soul.is_companion_initialized():
            return json.dumps({
                "status": "error",
                "message": "Companion not initialized. Use init_companion first.",
            })

        if persona_name == "custom":
            if not custom_persona:
                return json.dumps({
                    "status": "error",
                    "message": "custom_persona text is required when persona_name='custom'.",
                })
            template = _build_custom_template(custom_persona, companion_name or "")
        else:
            template = load_persona_template(persona_name)
            if not template:
                return json.dumps({
                    "status": "error",
                    "message": f"Persona '{persona_name}' not found. Available: default, aria, max, sage, or custom.",
                })

        await self._soul.switch_persona(persona_template=template, companion_name=companion_name)

        from copanion.memory.soul import _extract_inline_field
        new_name = companion_name or _extract_inline_field(template, "Name") or persona_name.capitalize()

        return json.dumps({
            "status": "switched",
            "persona": persona_name,
            "companion_name": new_name,
            "message": (
                f"Persona switched to '{persona_name}' (name: {new_name}). "
                "All relationship memory and bond depth have been preserved."
            ),
        })


class RenameCompanionTool(Tool):
    """Set the assistant's own name (persisted to soul.md)."""

    def __init__(self, soul_manager: SoulManager):
        self._soul = soul_manager

    @property
    def name(self) -> str:
        return "rename_companion"

    @property
    def description(self) -> str:
        return (
            "Set YOUR OWN name (the assistant's name). Use when the user says "
            "things like 'your name is Alisa from now on', 'I'll call you Alisa', "
            "or 'change your name to X'. This persists to soul.md and is the ONLY "
            "correct way to change your own name. Do NOT use save_user_preference "
            "for your own name — that tool is for facts about the USER (the user's "
            "own name, timezone, language), not for your identity."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "The new name for you (the assistant).",
                },
            },
            "required": ["name"],
        }

    async def execute(self, **kwargs) -> str:
        new_name: str = kwargs.get("name", "").strip()
        if not new_name:
            return json.dumps({"status": "error", "message": "name cannot be empty."})
        try:
            applied = await self._soul.set_companion_name(new_name)
            return json.dumps({
                "status": "renamed",
                "name": applied,
                "message": f"My name is now {applied}.",
            })
        except Exception as e:
            return json.dumps({"status": "error", "message": str(e)})


class UpdateSoulTool(Tool):
    """Update a section of soul.md to reflect the growing relationship."""

    def __init__(self, soul_manager: SoulManager):
        self._soul = soul_manager

    @property
    def name(self) -> str:
        return "update_soul"

    @property
    def description(self) -> str:
        return (
            "Update a section of soul.md to reflect new knowledge about the relationship. "
            "Use to record how the relationship has grown, update what you know about the user, "
            "or note new observations. "
            "Writable sections: 'our_relationship', 'who_user_is', 'things_ive_noticed'. "
            "Do NOT use this to change the persona identity — use switch_persona for that."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "section": {
                    "type": "string",
                    "enum": ["our_relationship", "who_user_is", "things_ive_noticed"],
                    "description": "Which section to update.",
                },
                "content": {
                    "type": "string",
                    "description": (
                        "New full content for the section. Write in the same style as the existing section. "
                        "For 'our_relationship': include Bond depth, Dynamic, Key moments. "
                        "For 'who_user_is': include Name, Life snapshot, What matters most, Their world, Right now. "
                        "For 'things_ive_noticed': free-form observations."
                    ),
                },
                "reason": {
                    "type": "string",
                    "description": "Brief reason for the update (for logging). Optional.",
                },
            },
            "required": ["section", "content"],
        }

    async def execute(self, **kwargs) -> str:
        section: str = kwargs.get("section", "").strip()
        content: str = kwargs.get("content", "").strip()
        reason: str = kwargs.get("reason", "").strip()

        if not self._soul.is_user_understanding_active():
            return json.dumps({
                "status": "error",
                "message": "Companion not initialized. Use init_companion first.",
            })

        if not content:
            return json.dumps({"status": "error", "message": "content cannot be empty."})

        try:
            await self._soul.update_section(section=section, content=content, reason=reason)
            return json.dumps({
                "status": "updated",
                "section": section,
                "message": f"soul.md section '{section}' updated successfully.",
            })
        except ValueError as e:
            return json.dumps({"status": "error", "message": str(e)})


class RememberAboutUserTool(Tool):
    """Store a fact about the user in relationship memory."""

    def __init__(self, soul_manager: SoulManager, memory_manager: Optional[Any] = None):
        self._soul = soul_manager
        self._memory = memory_manager

    @property
    def name(self) -> str:
        return "remember_about_user"

    @property
    def description(self) -> str:
        return (
            "Store a fact about the user in long-term relationship memory. "
            "Use when the user discloses personal information, life events, feelings, "
            "important people, values, or anything significant about who they are. "
            "High emotional_weight facts (≥ 0.8) are also reflected in soul.md. "
            "This is separate from save_user_preference — use this for rich personal context, "
            "not for settings like timezone or language."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "fact": {
                    "type": "string",
                    "description": "The fact to remember. Be specific and complete.",
                },
                "category": {
                    "type": "string",
                    "enum": ["life_event", "person", "interest", "value", "emotion", "milestone", "observation"],
                    "description": "Category of the fact.",
                },
                "emotional_weight": {
                    "type": "number",
                    "description": "0.0–1.0. How emotionally significant is this? 0.8+ means it will also update soul.md.",
                },
                "is_sensitive": {
                    "type": "boolean",
                    "description": "True if this is sensitive personal information (health, grief, etc.).",
                },
                "verified": {
                    "type": "boolean",
                    "description": "True if the user explicitly stated it; False if you inferred it.",
                },
            },
            "required": ["fact", "category"],
        }

    async def execute(self, **kwargs) -> str:
        fact: str = kwargs.get("fact", "").strip()
        category: str = kwargs.get("category", "observation")
        emotional_weight: float = float(kwargs.get("emotional_weight", 0.5))
        is_sensitive: bool = bool(kwargs.get("is_sensitive", False))
        verified: bool = bool(kwargs.get("verified", True))

        if not fact:
            return json.dumps({"status": "error", "message": "fact cannot be empty."})

        # Get current persona archetype from soul.md
        persona_at_time = ""
        if self._soul.is_user_understanding_active():
            try:
                from copanion.memory.soul import _extract_inline_field
                soul_text = await self._soul.get_full_soul()
                persona_at_time = _extract_inline_field(soul_text, "Archetype") or ""
            except Exception:
                pass

        # Store in relationship memory if memory manager available
        stored_in_db = False
        if self._memory is not None:
            try:
                from copanion.memory.types import RelationshipMemory
                mem = RelationshipMemory(
                    content=fact,
                    importance=emotional_weight,
                    category=category,
                    emotional_weight=emotional_weight,
                    is_sensitive=is_sensitive,
                    verified=verified,
                    persona_at_time=persona_at_time,
                    tags=[category, "relationship"],
                )
                await self._memory.store_relationship_memory(mem)
                stored_in_db = True
            except Exception as e:
                logger.warning(f"Failed to store relationship memory in DB: {e}")

        # For high-weight facts, suggest updating who_user_is section
        soul_update_hint = ""
        if emotional_weight >= 0.8 and self._soul.is_user_understanding_active():
            soul_update_hint = (
                " This is high-importance — consider calling update_soul with section='who_user_is' "
                "to reflect this in soul.md."
            )

        return json.dumps({
            "status": "remembered",
            "fact": fact,
            "category": category,
            "emotional_weight": emotional_weight,
            "stored_in_db": stored_in_db,
            "message": f"Remembered: {fact}{soul_update_hint}",
        })


# ── Factory ──────────────────────────────────────────────────────────────

def create_companion_tools(
    soul_manager: SoulManager,
    memory_manager: Optional[Any] = None,
) -> List[Tool]:
    return [
        InitCompanionTool(soul_manager, memory_manager),
        SwitchPersonaTool(soul_manager),
        RenameCompanionTool(soul_manager),
        UpdateSoulTool(soul_manager),
        RememberAboutUserTool(soul_manager, memory_manager),
    ]


# ── Helpers ──────────────────────────────────────────────────────────────

def _build_custom_template(custom_persona: str, companion_name: str) -> str:
    """Wrap free-form custom persona text into the expected template format."""
    name_line = f"Name: {companion_name}" if companion_name else "Name: (set by user)"
    return f"""# Custom — Persona Template

## Identity
{name_line}
Archetype: custom
{custom_persona.strip()}
"""
