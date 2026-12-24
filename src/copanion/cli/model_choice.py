"""Model list and reasoning effort for one ``copanion chat`` session."""

from __future__ import annotations

from typing import Any, Optional

from copanion.llm.model_catalog import ModelCatalog
from copanion.llm.model_selection import match_reasoning_effort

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

    @property
    def model(self) -> str:
        return self.catalog.default_model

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
