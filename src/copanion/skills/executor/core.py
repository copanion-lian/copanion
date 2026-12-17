"""SkillExecutor core: construction, state accessors, and the mixin composition.

The bulk of the executor lives in cohesive mixins (workflow_state, workspace,
completion, critical_stages, assets); this module wires them together and
holds construction + the shared workspace-scoped state accessors.
"""

from copanion.skills.executor._common import (
    glob, json, os, re, shutil, subprocess, sys, tempfile, time,
    Path, Any, Dict, List, Optional, TYPE_CHECKING, logger,
    Skill, SkillLoader, SkillRegistry, get_skill_registry, WorkspaceRegistry,
    _SESSION_WORKSPACE_KEY, WORKFLOW_PLAN_FILENAME,
    _PRIOR_OWN_WORKSPACE_STALENESS_SEC, _DEFAULT_WORKSPACE_FALLBACK_MAX_AGE_HOURS,
    _glob_fallback_max_age_hours, _safe_mtime, _slug_from_workspace_path,
)

from copanion.skills.executor.workflow_state import WorkflowStateMixin
from copanion.skills.executor.workspace import WorkspaceMixin
from copanion.skills.executor.completion import CompletionValidationMixin
from copanion.skills.executor.critical_stages import CriticalStagesMixin
from copanion.skills.executor.assets import AssetsMixin

if TYPE_CHECKING:
    from copanion.core.agent import Agent


class SkillExecutor(
    WorkflowStateMixin,
    WorkspaceMixin,
    CompletionValidationMixin,
    CriticalStagesMixin,
    AssetsMixin,
):
    """Executes file-based skills within an agent context.
    
    The executor:
    - Discovers skills from configured directories
    - Matches user input to relevant skills
    - Injects skill instructions into agent context
    - Provides access to skill scripts and resources
    """

    # Sentinel task-hash used when no task text is available — distinguishes
    # the "no task" case from a real hash so callers can skip the ambiguous
    # contamination. Using a sentinel lets callers detect and skip
    # the ambiguous case.
    _EMPTY_TASK_HASH = "__no_task__"

    def __init__(
        self,
        agent: "Agent",
        registry: Optional[SkillRegistry] = None,
        skill_dirs: Optional[List[Path]] = None,
    ):
        """Initialize skill executor.
        
        Args:
            agent: Agent instance to use for execution
            registry: Skill registry (uses global if not provided)
            skill_dirs: Additional directories to scan for skills
        """
        self.agent = agent
        self.registry = registry or get_skill_registry()
        self._loader = SkillLoader(lazy_load_resources=False)
        self._active_skill: Optional[Skill] = None
        self._active_orchestrator: Optional[Skill] = None
        # Permission to leave the checked stage; handoff prose is not parsed.
        self._transition_ready: Optional[Dict[str, Any]] = None
        self._suspended_skill_stack: List[Skill] = []
        self._last_skill_path: Optional[Path] = None  # Path of last activated workflow skill.
        self._last_master_skill_path: Optional[Path] = None  # Master skill directory of the current workflow family. Used by the cross-skill guard to detect when the LLM names a step from a different skill family.
        self._last_skill_family_key: Optional[str] = None
        self._installed_skill_deps: set[str] = set()
        # Stage-tracking state is workspace-scoped so in-memory state
        # from a previous task does not leak into a new task that lives
        # in a different workspace.  Keys are workspace roots (resolved
        # from the skill's ``workspace_pattern``) or the sentinel
        # ``_SESSION_WORKSPACE_KEY`` for skills without workspaces.
        self._activated_stages_by_ws: Dict[str, set[str]] = {}
        self._stage_revisit_counts_by_ws: Dict[str, Dict[str, int]] = {}
        self._completed_stages_by_ws: Dict[str, set[str]] = {}
        self._skipped_stages_by_ws: Dict[str, set[str]] = {}
        # Per-stage explanation of *why* a stage was skipped. Populated
        # by ``skip_stages(reason=…)`` and surfaced in the rejection
        # message when something later tries to re-activate or backward-
        # transition into a skipped stage. Workspace-scoped so reasons
        # don't leak across tasks.
        self._skip_reasons_by_ws: Dict[str, Dict[str, str]] = {}
        self._workflow_states_by_ws: Dict[str, Dict[str, Any]] = {}
        # Set while an earlier stage is being revisited, so downstream work is
        # discarded only if the visit actually edits the workspace.
        self._rollback_watch_by_ws: Dict[str, Optional[Dict[str, Any]]] = {}
        self._current_workspace_key: str = _SESSION_WORKSPACE_KEY
        # Workspace keys whose persisted workflow-stage state has already
        # been loaded from disk this process. Hydration happens at most once
        # per key (when the scope is first bound) so a restarted process can
        # resume a skill pipeline without redoing completed stages, while a
        # live session never re-reads stale on-disk state over its own.
        self._hydrated_workflow_keys: set[str] = set()
        # Transient: filled by the most recent ``skip_stages`` call with
        # the list of (stage_id, critical_id) tuples that were rejected for
        # being required by the workflow plan or critical-stage policy.
        # Consumed (and cleared) by ``SkipStagesTool`` to surface a
        # detailed error back to the agent in the same turn.
        self._last_skip_blocked: list[tuple[str, str]] = []
        # ── Prerequisite-loading bookkeeping ─────────────────────────
        # Tracks the set of skill names whose SKILL.md instructions
        # have already been injected into the current session, plus a
        # transient guard for cycle detection during recursive
        # prerequisite resolution. Used by ``activate_skill`` to honour
        # the ``requires:`` frontmatter field and by ``is_skill_loaded``
        # / ``list_loaded_skills`` for the agent's "already loaded?"
        # check (see ``ml-trainer-recsys/SKILL.md`` Prerequisites
        # section).
        self._loaded_skills_session: set[str] = set()
        self._requires_in_progress: set[str] = set()
        # Cache completion validator results for the same stage/artifact
        # snapshot. This removes duplicate on_complete subprocess runs when
        # deactivation, forward activation, and reflection all ask the same
        # question before any workspace file changes.
        self._completion_validation_cache: Dict[tuple[Any, ...], Optional[str]] = {}
        self._completion_validation_generation_by_scope: Dict[str, int] = {}
        self._unresolved_completion_blocks_by_scope: Dict[str, Dict[str, Any]] = {}

        # Add skill directories if provided
        if skill_dirs:
            for d in skill_dirs:
                self.registry.add_skill_directory(d)

        logger.debug(f"SkillExecutor initialized with {len(self.registry.list_skills())} skills")

    def _build_subprocess_env(self) -> Dict[str, str]:
        """Return process environment plus task-local runtime values."""

        env = os.environ.copy()
        exec_ctx = getattr(self.agent, "_exec_ctx", None)
        task_env = getattr(exec_ctx, "subprocess_env", None)
        if isinstance(task_env, dict):
            env.update({str(key): str(value) for key, value in task_env.items()})
        return env

    _CHECKPOINT_SET_FIELDS = (
        "_installed_skill_deps", "_loaded_skills_session", "_hydrated_workflow_keys",
    )
    _CHECKPOINT_STAGE_SETS = (
        "_activated_stages_by_ws", "_completed_stages_by_ws", "_skipped_stages_by_ws",
    )
    _CHECKPOINT_FIELDS = (
        "_transition_ready", "_current_workspace_key", "_last_skill_family_key",
        "_stage_revisit_counts_by_ws", "_skip_reasons_by_ws",
        "_workflow_states_by_ws", "_rollback_watch_by_ws",
        "_unresolved_completion_blocks_by_scope",
    )

    def export_execution_state(self) -> Dict[str, Any]:
        """Export workflow progress without running activation/completion hooks."""
        import copy

        data = {key: copy.deepcopy(getattr(self, key)) for key in self._CHECKPOINT_FIELDS}
        data.update({key: sorted(getattr(self, key)) for key in self._CHECKPOINT_SET_FIELDS})
        data.update({key: {ws: sorted(stages) for ws, stages in getattr(self, key).items()}
                     for key in self._CHECKPOINT_STAGE_SETS})
        data["skills"] = {
            "active": self._active_skill.name if self._active_skill else None,
            "orchestrator": self._active_orchestrator.name if self._active_orchestrator else None,
            "suspended": [skill.name for skill in self._suspended_skill_stack],
        }
        data["paths"] = {key: str(getattr(self, key)) if getattr(self, key) else None
                         for key in ("_last_skill_path", "_last_master_skill_path")}
        # Runtime bundles can be extracted under a new absolute directory on
        # another node. Persist skill identity as well as the old resource path.
        data["path_skills"] = {}
        for key in data["paths"]:
            path = getattr(self, key)
            if path:
                for name in self.registry.list_skills():
                    item = self.registry.get(name)
                    if item and item.path == path:
                        data["path_skills"][key] = item.name
                        break
        return data

    def validate_execution_state(self, data: Dict[str, Any]) -> None:
        names = data["skills"]
        for name in [names["active"], names["orchestrator"], *names["suspended"]]:
            if name and self.registry.get(name) is None:
                raise ValueError(f"Checkpoint skill unavailable: {name}")
        for key in (*self._CHECKPOINT_FIELDS, *self._CHECKPOINT_SET_FIELDS,
                    *self._CHECKPOINT_STAGE_SETS):
            if key not in data:
                raise ValueError("Incomplete workflow checkpoint")

    def restore_execution_state(self, data: Dict[str, Any]) -> None:
        """Restore live pointers and stage bookkeeping, with no stage replay."""
        import copy

        self.validate_execution_state(data)
        for key in self._CHECKPOINT_FIELDS:
            setattr(self, key, copy.deepcopy(data[key]))
        for key in self._CHECKPOINT_SET_FIELDS:
            setattr(self, key, set(data[key]))
        for key in self._CHECKPOINT_STAGE_SETS:
            setattr(self, key, {ws: set(stages) for ws, stages in data[key].items()})
        def skill(name):
            item = self.registry.get(name) if name else None
            if item:
                self._loader.load_skill_resources(item)
            return item
        names = data["skills"]
        self._active_skill = skill(names["active"])
        self._active_orchestrator = skill(names["orchestrator"])
        self._suspended_skill_stack = [skill(name) for name in names["suspended"]]
        for key, value in data["paths"].items():
            if key in ("_last_skill_path", "_last_master_skill_path"):
                resource_skill = self.registry.get(data.get("path_skills", {}).get(key, ""))
                setattr(self, key, resource_skill.path if resource_skill else Path(value) if value else None)
        self._completion_validation_cache.clear()

    @property
    def _activated_stages(self) -> set[str]:
        return self._activated_stages_by_ws.setdefault(
            self._current_workspace_key, set()
        )

    @property
    def _stage_revisit_counts(self) -> Dict[str, int]:
        return self._stage_revisit_counts_by_ws.setdefault(
            self._current_workspace_key, {}
        )

    @property
    def _completed_stages(self) -> set[str]:
        return self._completed_stages_by_ws.setdefault(
            self._current_workspace_key, set()
        )

    @property
    def _rollback_watch(self) -> Optional[Dict[str, Any]]:
        return self._rollback_watch_by_ws.get(self._current_workspace_key)

    @_rollback_watch.setter
    def _rollback_watch(self, value: Optional[Dict[str, Any]]) -> None:
        self._rollback_watch_by_ws[self._current_workspace_key] = value

    @property
    def _skipped_stages(self) -> set[str]:
        return self._skipped_stages_by_ws.setdefault(
            self._current_workspace_key, set()
        )

    @property
    def _skip_reasons(self) -> Dict[str, str]:
        return self._skip_reasons_by_ws.setdefault(
            self._current_workspace_key, {}
        )

    @property
    def _workflow_state(self) -> Dict[str, Any]:
        return self._workflow_states_by_ws.setdefault(
            self._current_workspace_key,
            {
                "orchestrator": None,
                "steps": [],
            },
        )

    def get_active_skill(self) -> Optional[Skill]:
        """Return the currently active skill, or None."""
        return self._active_skill

    def reset_live_state(self) -> None:
        """Clear transient skill state at a session boundary.

        Workspace-scoped stage records are left intact so an existing task
        workspace can still be resumed later. Session-scoped fallback state is
        dropped because it has no durable workspace key and would otherwise be
        visible to the next session handled by the same agent process.
        """
        self._transition_ready = None
        self._active_skill = None
        self._active_orchestrator = None
        self._suspended_skill_stack = []
        self._last_skill_path = None
        self._last_master_skill_path = None
        self._last_skill_family_key = None
        old_validation_scope = self._completion_validation_scope_key()
        self._current_workspace_key = _SESSION_WORKSPACE_KEY
        self._loaded_skills_session = set()
        self._requires_in_progress = set()
        self._last_skip_blocked = []
        self._completion_validation_cache = {}
        if not self._is_workspace_completion_scope(old_validation_scope):
            self._clear_completion_validation_scope(old_validation_scope)
        self._clear_completion_validation_scope(
            self._completion_validation_scope_key()
        )
        self._activated_stages_by_ws.pop(_SESSION_WORKSPACE_KEY, None)
        self._stage_revisit_counts_by_ws.pop(_SESSION_WORKSPACE_KEY, None)
        self._completed_stages_by_ws.pop(_SESSION_WORKSPACE_KEY, None)
        self._skipped_stages_by_ws.pop(_SESSION_WORKSPACE_KEY, None)
        self._skip_reasons_by_ws.pop(_SESSION_WORKSPACE_KEY, None)
        self._workflow_states_by_ws.pop(_SESSION_WORKSPACE_KEY, None)
        self._hydrated_workflow_keys.discard(_SESSION_WORKSPACE_KEY)

    def is_skill_loaded(self, name: str) -> bool:
        """Return True if ``name``'s SKILL.md was already injected this
        session (either via direct activation or as a prerequisite).
        Used by the agent to memoize the ``## Prerequisites`` convention
        so it does not re-read parent skills on every sub-skill load.
        """
        return name in self._loaded_skills_session

    def list_loaded_skills(self) -> List[str]:
        """Return a sorted snapshot of skills loaded this session."""
        return sorted(self._loaded_skills_session)

    def add_skill_directory(self, directory: Path) -> int:
        """Add a directory to scan for skills.
        
        Args:
            directory: Path to directory containing skill folders
            
        Returns:
            Number of skills found
        """
        self.registry.add_skill_directory(directory)
        return len(self.registry.list_skills())

    def get_active_skill(self) -> Optional[Skill]:
        """Get the currently active skill.
        
        Returns:
            Active Skill or None
        """
        return self._active_skill

    def finish_ready_transition(self) -> None:
        """Finish the checked stage immediately before replacing it or ending."""
        active = self._active_skill
        workspace = self.get_active_workspace_path()
        ready = self._transition_ready
        if (active is None or workspace is None or not isinstance(ready, dict)
                or ready.get("workspace") != str(Path(workspace).resolve())
                or ready.get("skill_name") != active.name):
            raise ValueError("The active stage has not completed its exit checks")
        if ready.get("decision", "ACCEPT") == "ACCEPT":
            self.complete_workflow_step(active.name, result="completed")
        self.deactivate_skill()
        self._transition_ready = None
        self._last_stage_block = None

    def deactivate_skill(self) -> Optional[Skill]:
        """Deactivate the current skill and restore a suspended parent skill."""
        active = self._active_skill
        if active is None:
            return None
        # Only the revisited stage's own exit ends the watch; an unrelated
        # sub-skill leaving must not discard it before the edits land.
        watch = self._rollback_watch
        self._resolve_rollback_watch(
            final=bool(watch)
            and self._tracking_name_for_input(active.name) == watch["stage_id"]
        )
        if self.workflow_stage_order(active) is not None:
            compact = getattr(self.agent, "_compact_at_skill_transition", None)
            if callable(compact):
                compact(active.name)
        logger.info(f"Deactivated skill: {active.name}")
        if self._suspended_skill_stack:
            restored = self._suspended_skill_stack.pop()
            self._active_skill = restored
            logger.info(f"Restored suspended skill: {restored.name}")
            return restored
        self._active_skill = None
        return None

    def has_history(self) -> bool:
        """Return True if any skill stage was activated during this run."""
        return self._active_orchestrator is not None or len(self._activated_stages) > 0
