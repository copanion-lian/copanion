"""skills.executor package — re-exports SkillExecutor for import stability.

The executor was split from a single module into a mixin package. This
``__init__`` preserves the original public surface so existing imports
(``from copanion.skills.executor import SkillExecutor`` and the module-level
helpers/constants the tests reference) keep resolving unchanged.
"""

from copanion.skills.executor.core import SkillExecutor
from copanion.skills.executor._common import (
    WORKFLOW_PLAN_FILENAME,
    _DEFAULT_WORKSPACE_FALLBACK_MAX_AGE_HOURS,
    _PRIOR_OWN_WORKSPACE_STALENESS_SEC,
    _SESSION_WORKSPACE_KEY,
    _glob_fallback_max_age_hours,
    _safe_mtime,
    _slug_from_workspace_path,
)

__all__ = [
    "SkillExecutor",
    "WORKFLOW_PLAN_FILENAME",
    "_SESSION_WORKSPACE_KEY",
    "_PRIOR_OWN_WORKSPACE_STALENESS_SEC",
    "_DEFAULT_WORKSPACE_FALLBACK_MAX_AGE_HOURS",
    "_glob_fallback_max_age_hours",
    "_safe_mtime",
    "_slug_from_workspace_path",
]
