"""Model list, reasoning effort and context settings for one ``copanion chat`` session."""

from __future__ import annotations

from typing import Any, Optional

from copanion.llm.model_catalog import ModelCatalog
from copanion.llm.model_selection import (
    COMPACT_AT_RANGE,
    CONTEXT_WINDOW_RANGE,
    context_window_known,
    match_reasoning_effort,
    token_setting,
)

# ``disabled`` sends no effort, so the model uses its own default. The web UI
# calls it Auto too.
AUTO_EFFORT = "auto"


def effort_name(effort: str) -> str:
    return AUTO_EFFORT if effort == "disabled" else effort


class ModelChoice:
    """What ``/model`` and ``/effort`` offer, and the effort picked here.

    The model itself lives on the agent's client (``use_model``). The effort
    is passed to each run, so nothing outside this session is affected.
    """

    def __init__(self, llm_client: Any) -> None:
        self.catalog = ModelCatalog(llm_client)
        self._picked_effort: Optional[str] = None
        self.compact_at: Optional[int] = None
        # By model, for those whose window size is not known.
        self._windows: dict[str, int] = {}

    @property
    def model(self) -> str:
        return self.catalog.default_model

    @property
    def context_window(self) -> Optional[int]:
        return self._windows.get(self.model)

    @property
    def window_is_known(self) -> bool:
        return context_window_known(self.model)

    def pick_compact_at(self, tokens: Optional[int]) -> None:
        self.compact_at = token_setting("compact point", tokens, COMPACT_AT_RANGE)

    def pick_context_window(self, tokens: Optional[int]) -> None:
        tokens = token_setting("window size", tokens, CONTEXT_WINDOW_RANGE)
        if tokens is None:
            self._windows.pop(self.model, None)
        else:
            self._windows[self.model] = tokens

    def run_context(self) -> dict[str, int]:
        """The context settings to run with, those that were picked."""
        picked = {"context_window": self.context_window, "compact_at": self.compact_at}
        return {name: tokens for name, tokens in picked.items() if tokens}

    def efforts(self) -> list[str]:
        return self.catalog.reasoning_efforts_for(self.model)

    @property
    def picked_effort(self) -> Optional[str]:
        """The pick, kept while the current model does not offer it."""
        return self._picked_effort

    def run_effort(self) -> Optional[str]:
        """The effort to run with; ``None`` keeps the configured one."""
        return self._picked_effort if self._picked_effort in self.efforts() else None

    def current_effort(self) -> str:
        return self.run_effort() or self.catalog.default_reasoning_effort()

    def pick_effort(self, value: str) -> bool:
        """Pick a level the current model offers; ``False`` if it has none such."""
        raw = "disabled" if value.strip().lower() == AUTO_EFFORT else value
        effort = match_reasoning_effort(raw, self.efforts())
        if effort is None:
            return False
        is_default = effort == self.catalog.default_reasoning_effort()
        self._picked_effort = None if is_default else effort
        return True
