"""
User Preferences Manager — persistent key-value store for user-provided information.

The agent can learn facts about the user during conversation (timezone, name,
preferred language, location, …) and persist them so they survive restarts.

Storage format: a single JSON file (default: ``<FILE_BASE_PATH>/user_preferences.json``).
"""

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from loguru import logger


# Well-known preference keys that the system prompt will highlight
WELL_KNOWN_KEYS = {
    "timezone":  "User's IANA timezone (e.g. Asia/Shanghai, America/New_York)",
    "name":      "User's preferred name or display name",
    "language":  "User's preferred language (e.g. English, Chinese)",
    "location":  "User's city / region / country",
    "max_task_cost_usd": "Default per-task cost ceiling in USD that the user wants applied to all future tasks (e.g. 30). Overrides the MAX_TASK_COST_USD config default.",
}


class UserPreferencesManager:
    """Thread-safe, file-backed user preferences store."""

    def __init__(self, path: str = "./user_preferences.json"):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = {}
        self._load()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get(self, key: str, default: Any = None) -> Any:
        """Return the value for *key*, or *default* if not set."""
        with self._lock:
            return self._data.get(key, default)

    def get_all(self) -> Dict[str, Any]:
        """Return a shallow copy of all preferences."""
        with self._lock:
            return dict(self._data)

    def set(self, key: str, value: Any) -> bool:
        """Set *key* transactionally and report durable persistence."""
        with self._lock:
            previous = dict(self._data)
            self._data[key] = value
            self._data["_updated_at"] = datetime.now(timezone.utc).isoformat()
            if not self._save():
                self._data = previous
                return False
        logger.info(f"[preferences] saved  {key}={value!r}")
        return True

    def delete(self, key: str) -> bool:
        """Delete *key*.  Returns True if the key existed."""
        with self._lock:
            if key in self._data:
                previous = dict(self._data)
                del self._data[key]
                self._data["_updated_at"] = datetime.now(timezone.utc).isoformat()
                if not self._save():
                    self._data = previous
                    return False
                logger.info(f"[preferences] deleted  {key}")
                return True
            return False

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------

    def _load(self) -> None:
        """Load preferences from disk (if the file exists)."""
        if self._path.exists():
            try:
                with open(self._path, "r", encoding="utf-8") as fh:
                    self._data = json.load(fh)
                logger.info(
                    f"[preferences] loaded {len(self._data)} entries from {self._path}"
                )
            except Exception as exc:
                logger.warning(f"[preferences] failed to load {self._path}: {exc}")
                self._data = {}
        else:
            logger.info(f"[preferences] no existing file at {self._path} — starting fresh")

    def _save(self) -> bool:
        """Atomic write: write to a temp file, then rename."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(".tmp")
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(self._data, fh, indent=2, ensure_ascii=False)
            os.replace(str(tmp_path), str(self._path))
            return True
        except Exception as exc:
            logger.error(f"[preferences] failed to save: {exc}")
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            return False

    # ------------------------------------------------------------------
    # Convenience
    # ------------------------------------------------------------------

    def __repr__(self) -> str:
        return f"UserPreferencesManager(path={self._path!r}, keys={list(self._data.keys())})"
