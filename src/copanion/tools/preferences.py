"""LLM-facing tools for reading and writing persistent user preferences."""

import json
from typing import Any, Dict

from loguru import logger

from copanion.core.agent import Tool
from copanion.utils.user_preferences import UserPreferencesManager, WELL_KNOWN_KEYS


_BUDGET_PREFERENCE_KEY = "max_task_cost_usd"


class SaveUserPreferenceTool(Tool):
    """Persist a user preference so it survives restarts."""

    def __init__(self, prefs: UserPreferencesManager):
        self._prefs = prefs

    @property
    def name(self) -> str:
        return "save_user_preference"

    @property
    def description(self) -> str:
        known = ", ".join(
            key for key in WELL_KNOWN_KEYS
            if key != _BUDGET_PREFERENCE_KEY
        )
        return (
            "Save a piece of information the user told you (e.g. their timezone, name, "
            "preferred language, location) so you can remember it across sessions. "
            f"Well-known keys: {known}. You may also use custom keys."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": (
                        "Preference key. Use well-known keys when applicable: "
                        + ", ".join(
                            f"'{key}'" for key in WELL_KNOWN_KEYS
                            if key != _BUDGET_PREFERENCE_KEY
                        )
                    ),
                },
                "value": {
                    "type": "string",
                    "description": "The value to store (e.g. 'Asia/Shanghai', 'English').",
                },
            },
            "required": ["key", "value"],
        }

    async def execute(self, **kwargs) -> str:
        key = kwargs["key"].strip().lower()
        value = kwargs["value"].strip()

        if key == _BUDGET_PREFERENCE_KEY:
            return json.dumps({
                "status": "error",
                "key": key,
                "message": (
                    "Use set_cost_budget to change the persistent cost ceiling."
                ),
            })

        # Normalize timezone values through the scheduler normalizer if available
        if key == "timezone":
            try:
                from copanion.scheduler.models import normalize_timezone
                value = normalize_timezone(value)
            except ImportError:
                pass

        if not self._prefs.set(key, value):
            return json.dumps({
                "status": "error",
                "key": key,
                "message": f"Preference '{key}' could not be persisted.",
            })
        return json.dumps({
            "status": "saved",
            "key": key,
            "value": value,
            "message": f"Preference '{key}' saved. It will be remembered across restarts.",
        })


class GetUserPreferenceTool(Tool):
    """Retrieve a previously saved user preference."""

    # pure read of preference store.
    is_read_only = True

    def __init__(self, prefs: UserPreferencesManager):
        self._prefs = prefs

    @property
    def name(self) -> str:
        return "get_user_preference"

    @property
    def description(self) -> str:
        return (
            "Retrieve a saved user preference by key, or get all saved preferences. "
            "Use this when you need to recall information the user previously told you."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": (
                        "Preference key to retrieve. "
                        "Omit or pass '*' to retrieve ALL preferences."
                    ),
                },
            },
            "required": [],
        }

    async def execute(self, **kwargs) -> str:
        key = kwargs.get("key", "*")
        if not key or key == "*":
            all_prefs = {k: v for k, v in self._prefs.get_all().items()
                         if not k.startswith("_")}
            if not all_prefs:
                return json.dumps({"status": "empty", "message": "No preferences saved yet."})
            return json.dumps({"status": "ok", "preferences": all_prefs}, indent=2)

        value = self._prefs.get(key.strip().lower())
        if value is None:
            return json.dumps({"status": "not_found", "key": key})
        return json.dumps({"status": "ok", "key": key, "value": value})


class DeleteUserPreferenceTool(Tool):
    """Delete a previously saved user preference."""

    # destructive removal.
    is_destructive = True

    def __init__(self, prefs: UserPreferencesManager):
        self._prefs = prefs

    @property
    def name(self) -> str:
        return "delete_user_preference"

    @property
    def description(self) -> str:
        return "Delete a saved user preference by key."

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "The preference key to delete.",
                },
            },
            "required": ["key"],
        }

    async def execute(self, **kwargs) -> str:
        key = kwargs["key"].strip().lower()
        if key == _BUDGET_PREFERENCE_KEY:
            return json.dumps({
                "status": "error",
                "key": key,
                "message": (
                    "Use set_cost_budget with amount_usd=0 to remove the "
                    "persistent cost ceiling."
                ),
            })
        deleted = self._prefs.delete(key)
        if deleted:
            return json.dumps({"status": "deleted", "key": key})
        return json.dumps({"status": "not_found", "key": key})


def create_preference_tools(prefs: UserPreferencesManager):
    """Return the list of preference tools for agent registration."""
    return [
        SaveUserPreferenceTool(prefs),
        GetUserPreferenceTool(prefs),
        DeleteUserPreferenceTool(prefs),
    ]
