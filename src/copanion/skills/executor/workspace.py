"""SkillExecutor · WorkspaceMixin (verbatim method group; see executor/core.py)."""

from copanion.skills.executor._common import (
    glob, json, os, re, shutil, subprocess, sys, tempfile, time,
    Path, Any, Dict, List, Optional, TYPE_CHECKING, logger,
    Skill, SkillLoader, SkillRegistry, get_skill_registry, WorkspaceRegistry,
    _SESSION_WORKSPACE_KEY, WORKFLOW_PLAN_FILENAME,
    _PRIOR_OWN_WORKSPACE_STALENESS_SEC, _DEFAULT_WORKSPACE_FALLBACK_MAX_AGE_HOURS,
    _glob_fallback_max_age_hours, _safe_mtime, _slug_from_workspace_path,
)


class WorkspaceMixin:
    def bind_workspace_scope(self, path: Optional[str]) -> None:
        """Bind workflow state to a concrete workspace path.

        This preserves the prior session-scope migration behavior while hiding
        the storage details from the generic agent core.
        """
        old_workspace_key = self._current_workspace_key
        old_validation_scope = self._completion_validation_scope_key(
            old_workspace_key
        )
        new_key = path or _SESSION_WORKSPACE_KEY
        if new_key == old_workspace_key:
            return
        if self.has_active_helper():
            logger.warning(
                "Discarding temporary helper stack before workspace rebind"
            )
            self._active_skill = None
            self._active_orchestrator = None
            self._suspended_skill_stack.clear()
        if old_workspace_key == _SESSION_WORKSPACE_KEY and new_key != _SESSION_WORKSPACE_KEY:
            session_stages = self._activated_stages_by_ws.get(
                _SESSION_WORKSPACE_KEY, set()
            )
            if session_stages:
                self._activated_stages_by_ws.setdefault(new_key, set()).update(
                    session_stages
                )
                logger.debug(
                    f"set_current_workspace: migrated {len(session_stages)} "
                    f"session-scoped stage(s) to workspace key"
                )
            session_completed = self._completed_stages_by_ws.get(
                _SESSION_WORKSPACE_KEY, set()
            )
            if session_completed:
                self._completed_stages_by_ws.setdefault(new_key, set()).update(
                    session_completed
                )
            for stage, count in self._stage_revisit_counts_by_ws.pop(
                _SESSION_WORKSPACE_KEY, {}
            ).items():
                counts = self._stage_revisit_counts_by_ws.setdefault(new_key, {})
                counts[stage] = max(counts.get(stage, 0), count)
            self._migrate_completion_validation_state(
                old_validation_scope,
                self._completion_validation_scope_key(new_key),
            )
        self._current_workspace_key = new_key
        self._hydrate_workflow_state(new_key)
        orchestrator_name = str(self._workflow_state.get("orchestrator") or "")
        moving_between_concrete_workspaces = (
            old_workspace_key != _SESSION_WORKSPACE_KEY
            and new_key != _SESSION_WORKSPACE_KEY
        )
        if moving_between_concrete_workspaces:
            self._active_skill = None
        if moving_between_concrete_workspaces and not orchestrator_name:
            self._active_orchestrator = None
        if (
            orchestrator_name
            and self._active_orchestrator is not None
            and self._active_orchestrator.name != orchestrator_name
        ):
            self._active_skill = None
            self._active_orchestrator = None

    # ── Mid-task resume: durable skill workflow-stage state ──────────
    _WORKFLOW_STATE_FILENAME = ".workflow_state.json"

    def _workflow_persistence_enabled(self) -> bool:
        """Whether durable workflow-stage state is enabled (cached)."""
        cached = getattr(self, "_workflow_persistence_enabled_cache", None)
        if cached is None:
            try:
                from copanion.utils.config import get_settings

                cached = bool(
                    getattr(
                        get_settings(),
                        "skill_workflow_state_persistence_enabled",
                        True,
                    )
                )
            except Exception:
                cached = True
            self._workflow_persistence_enabled_cache = cached
        return cached

    def _workflow_state_path(self, ws_key: Optional[str]) -> Optional[Path]:
        """Return the on-disk path for a workspace's workflow state.

        Only concrete workspace directories are persistable; the session
        sentinel (skills without a workspace) has no durable home and returns
        ``None``.
        """
        if not ws_key or ws_key == _SESSION_WORKSPACE_KEY:
            return None
        try:
            base = Path(ws_key)
        except Exception:
            return None
        if not base.is_dir():
            return None
        return base / self._WORKFLOW_STATE_FILENAME

    def _save_workflow_state(self, ws_key: Optional[str] = None) -> None:
        """Persist workflow stage state for a workspace (best-effort).

        Captures activated/skipped stages, skip reasons, and the orchestrator
        workflow steps to ``<workspace>/.workflow_state.json`` so a restarted
        process can resume a skill pipeline without redoing completed stages.
        Session-scoped state (no real workspace) is never persisted, and any
        I/O failure is swallowed — durability here is an optimisation, not a
        correctness requirement.
        """
        key = ws_key or self._current_workspace_key
        sync_plan = None
        if key == self._current_workspace_key:
            # Never persist downstream stages as complete while an unresolved
            # revisit may already have invalidated them.
            self._resolve_rollback_watch()
            sync_plan = getattr(self.agent, "_sync_current_plan_from_workflow", None)
        if not self._workflow_persistence_enabled():
            if callable(sync_plan):
                try:
                    sync_plan(self.get_active_workflow_status())
                except Exception:
                    logger.debug("Failed to synchronize plan from workflow", exc_info=True)
            return
        path = self._workflow_state_path(key)
        if path is None:
            if callable(sync_plan):
                try:
                    sync_plan(self.get_active_workflow_status())
                except Exception:
                    logger.debug("Failed to synchronize plan from workflow", exc_info=True)
            return
        payload = {
            "schema_version": 2,
            "task_hash": self._workflow_task_hash(key),
            "activated": sorted(self._activated_stages_by_ws.get(key, set())),
            "completed": sorted(self._completed_stages_by_ws.get(key, set())),
            "skipped": sorted(self._skipped_stages_by_ws.get(key, set())),
            "skip_reasons": dict(self._skip_reasons_by_ws.get(key, {})),
            "workflow": self._workflow_states_by_ws.get(key),
        }
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(tmp, path)
        except Exception:
            logger.debug("Failed to persist workflow state", exc_info=True)
            return
        if callable(sync_plan):
            try:
                sync_plan(self.get_active_workflow_status())
            except Exception:
                logger.debug("Failed to synchronize plan from workflow", exc_info=True)

    def _hydrate_workflow_state(self, ws_key: str) -> None:
        """Load persisted workflow stage state for ``ws_key`` once.

        Merges disk state into the in-memory per-workspace records: stage
        sets are unioned (so any state carried over from the session scope is
        preserved) and the orchestrator workflow is restored only when no
        live pipeline is already in memory for this key. Runs at most once per
        key per process so a live session never overwrites its own state with
        an older snapshot.
        """
        if not ws_key or ws_key == _SESSION_WORKSPACE_KEY:
            return
        if ws_key in self._hydrated_workflow_keys:
            return
        # Mark hydrated up-front so a missing/corrupt file is only tried once.
        self._hydrated_workflow_keys.add(ws_key)
        if not self._workflow_persistence_enabled():
            return
        path = self._workflow_state_path(ws_key)
        if path is None or not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.debug("Failed to read persisted workflow state", exc_info=True)
            return
        if not isinstance(data, dict):
            return
        current_task_hash = self._get_task_hash()
        workspace_task_hash = self._workflow_task_hash(ws_key)
        persisted_task_hash = str(data.get("task_hash") or "").strip()
        accepted_task_hashes = {
            task_hash
            for task_hash in (current_task_hash, workspace_task_hash)
            if task_hash != self._EMPTY_TASK_HASH
        }
        if persisted_task_hash not in accepted_task_hashes:
            logger.info(
                "Ignored persisted workflow state with missing or mismatched "
                f"task identity: {path}"
            )
            return
        activated = data.get("activated") or []
        completed = data.get("completed") or []
        skipped = data.get("skipped") or []
        skip_reasons = data.get("skip_reasons") or {}
        workflow = data.get("workflow")
        if activated:
            self._activated_stages_by_ws.setdefault(ws_key, set()).update(
                str(s) for s in activated
            )
        if completed:
            self._completed_stages_by_ws.setdefault(ws_key, set()).update(
                str(s) for s in completed
            )
        if skipped:
            self._skipped_stages_by_ws.setdefault(ws_key, set()).update(
                str(s) for s in skipped
            )
        if isinstance(skip_reasons, dict) and skip_reasons:
            self._skip_reasons_by_ws.setdefault(ws_key, {}).update(
                {str(k): str(v) for k, v in skip_reasons.items()}
            )
        if isinstance(workflow, dict) and workflow.get("steps"):
            existing = self._workflow_states_by_ws.get(ws_key)
            if not existing or not existing.get("steps"):
                self._workflow_states_by_ws[ws_key] = workflow
        logger.info(f"Restored persisted workflow state for workspace: {path}")

    def _workspace_pattern_for(self, skill: Skill) -> Optional[str]:
        """Look up the workspace_pattern for ``skill``, walking up to
        the master skill when a workflow step doesn't declare its own
        pattern (the typical case — master owns the pattern).
        """
        if skill.metadata.workspace_pattern:
            return skill.metadata.workspace_pattern
        if skill.metadata.parent_skill:
            parent = self.registry.get(skill.metadata.parent_skill)
            if parent and parent.metadata.workspace_pattern:
                return parent.metadata.workspace_pattern
        if not self.is_legacy_stage_alias(skill):
            return None
        # Legacy stage alias — find the master that shares this path
        # (or the path's parent) in the registry.
        for candidate_path in (skill.path, skill.path.parent):
            for reg_name in self.registry.list_skills():
                obj = self.registry.get(reg_name)
                if obj and obj.path == candidate_path and not self.is_legacy_stage_alias(obj):
                    if obj.metadata.workspace_pattern:
                        return obj.metadata.workspace_pattern
        return None

    def _resolve_workspace_root(self, skill: Skill) -> Optional[str]:
        """Resolve the most-recent workspace directory for this skill.

        Checks the in-memory binding first (set by set_current_workspace),
        then the persisted .active_workspace registry (per-task-hash
        lookup), and finally a glob + recency heuristic.
        """
        # Fast path 0: honour the in-memory key when it is already
        # bound to a real workspace directory. This is the canonical
        # binding set by ``set_current_workspace`` and must never be
        # overridden by the shared on-disk registry or a glob scan,
        # which can return a *sibling* task's workspace under parallel
        # load.
        if (
            self._current_workspace_key
            and self._current_workspace_key != _SESSION_WORKSPACE_KEY
            and os.path.isdir(self._current_workspace_key)
        ):
            return self._current_workspace_key

        # Fast path 1: per-task-hash registry lookup
        persisted = self._load_persisted_workspace()
        if persisted:
            return persisted

        pattern = self._workspace_pattern_for(skill)
        if not pattern:
            return None
        file_base = os.environ.get("FILE_BASE_PATH", "")
        if not file_base:
            return None
        full_pattern = os.path.join(file_base, pattern)
        candidates = glob.glob(full_pattern)
        if not candidates:
            return None
        now = time.time()
        max_age_hours = _glob_fallback_max_age_hours()
        fresh = [
            c
            for c in candidates
            if (now - _safe_mtime(c)) / 3600.0 < max_age_hours
        ]
        # Only auto-pick when exactly one fresh workspace exists. Under
        # parallel load, the legacy "most-recently-modified" heuristic
        # picked whichever project most recently wrote to disk, which is
        # often a *sibling* task's workspace — leading to cross-project
        # contamination once we feed that path into validator messages
        # or persist it. If the caller is ambiguous, return None so the
        # resolver falls through to the next layer (explicit
        # set_current_workspace, persisted registry by task hash, or
        # new-workspace creation) instead of guessing.
        #
        # The freshness window (default 30 days, override via
        # ``COPANION_WORKSPACE_FALLBACK_MAX_AGE_HOURS``) covers long-
        # horizon research tasks that may pause for days at a time.
        # The primary resume path is still the per-task-hash registry
        # lookup (``_load_persisted_workspace``), which has no time
        # cap; this glob fallback only fires when the registry has no
        # entry for the current task hash.
        if len(fresh) == 1:
            return os.path.realpath(fresh[0])
        if len(fresh) > 1:
            slugs = sorted({_slug_from_workspace_path(c) for c in fresh})
            logger.debug(
                f"_resolve_workspace_root: refusing to guess between "
                f"{len(fresh)} candidate workspaces ({slugs}); waiting "
                f"for an explicit workspace binding."
            )
        return None

    def _update_workspace_scope(self, skill: Skill) -> None:
        """Point the executor's state-scope at the right workspace key.

        Called on every ``activate_skill``. When the resolved workspace
        OR the master-skill path changes, we pivot ``_current_workspace_key``
        and, when appropriate, drop stale in-memory state for the prior
        workspace so it cannot leak into the new task.
        """
        workspace_root = self._resolve_workspace_root(skill)
        new_key = workspace_root or _SESSION_WORKSPACE_KEY

        # Master-skill change: if the active skill belongs to a different
        # master directory than the last workflow-step activation, the
        # previous pipeline's in-memory state is no longer relevant.
        # ``skill.path`` is the master directory regardless of whether
        # the active skill is the master itself or a legacy child step
        # (the registry sets ``stage.path = parent_path``), so a
        # single equality check is sufficient.
        new_master_path = self._resource_skill_for(skill).path
        master_changed = (
            self._last_master_skill_path is not None
            and new_master_path != self._last_master_skill_path
        )

        if new_key != self._current_workspace_key:
            # Carry over session-scoped stages to the new workspace key.
            # This handles the first-step → second-step transition: the
            # first step may run with key=__session__, create the workspace,
            # then the second step resolves the new key. Without this
            # carry-over, the first step's visit record is lost.
            old_key = self._current_workspace_key
            old_validation_scope = self._completion_validation_scope_key(old_key)
            if old_key == _SESSION_WORKSPACE_KEY and new_key != _SESSION_WORKSPACE_KEY:
                session_stages = self._activated_stages_by_ws.get(_SESSION_WORKSPACE_KEY, set())
                if session_stages:
                    ws_stages = self._activated_stages_by_ws.setdefault(new_key, set())
                    ws_stages.update(session_stages)
                    logger.debug(
                        f"Carried over {len(session_stages)} session-scoped stage(s) "
                        f"to workspace key"
                    )
                self._migrate_completion_validation_state(
                    old_validation_scope,
                    self._completion_validation_scope_key(new_key),
                )
            self._current_workspace_key = new_key
            # Persist the resolved workspace for cross-restart recovery
            if new_key != _SESSION_WORKSPACE_KEY:
                self._persist_active_workspace(new_key)
            self._hydrate_workflow_state(new_key)
            logger.debug(
                f"Skill workspace scope switched to "
                f"{'<session>' if new_key == _SESSION_WORKSPACE_KEY else new_key}"
            )

        if master_changed:
            # Drop state for the session-scoped fallback; workspace-scoped
            # entries will naturally age out because each workspace gets
            # a distinct key.
            self._activated_stages_by_ws.pop(_SESSION_WORKSPACE_KEY, None)
            self._skipped_stages_by_ws.pop(_SESSION_WORKSPACE_KEY, None)
            logger.info(
                f"Master-skill changed to {new_master_path.name} — "
                f"reset session-scoped stage state"
            )

    def _get_task_hash(self) -> str:
        """Short hash of the current task text for cache invalidation.

        Returns ``_EMPTY_TASK_HASH`` when the task text is not yet
        available (early bootstrap, sub-agent, etc.) so callers can
        detect the ambiguous case and skip registry lookups that
        would collide with other tasks.
        """
        import hashlib
        task_text = ""
        try:
            task_text = getattr(self.agent.context.state, "current_task", "") or ""
        except Exception:
            pass
        if not isinstance(task_text, str):
            return self._EMPTY_TASK_HASH
        if not task_text:
            return self._EMPTY_TASK_HASH
        return hashlib.sha256(task_text.encode()).hexdigest()[:12]

    def _workflow_task_hash(self, ws_key: Optional[str]) -> str:
        """Return the stable task hash recorded by a bound workspace."""

        if ws_key and ws_key != _SESSION_WORKSPACE_KEY:
            try:
                task = json.loads(
                    (Path(ws_key) / "task.json").read_text(encoding="utf-8")
                )
                initial_request = task.get("initial_request")
                if isinstance(initial_request, str) and initial_request:
                    import hashlib

                    return hashlib.sha256(
                        initial_request.encode("utf-8")
                    ).hexdigest()[:12]
            except (OSError, ValueError, TypeError):
                pass
        return self._get_task_hash()

    def _persist_active_workspace(self, workspace_root: str) -> None:
        """Persist the resolved workspace into the shared registry.

        The registry is a single ``.active_workspace`` JSON document
        at ``FILE_BASE_PATH`` root with up to ``MAX_ENTRIES`` records,
        keyed by task-hash. Two concurrent agents on different tasks
        each get their own row; concurrent writers serialise on an
        ``fcntl`` advisory lock + atomic ``os.replace``.

        Cross-project safety: if this task already has a registry entry
        whose path slug differs from the new workspace's slug, refuse
        to overwrite. This prevents a single task from being redirected
        (e.g. by an out-of-date validator message under parallel load)
        into another concurrent task's workspace and silently writing
        deliverables there.

        Per-task-hash satellite files
        (``.active_workspace.<task_hash>``) written by older versions
        of this code are still honoured on read for backwards
        compatibility, but new persistence goes through the registry.
        """
        file_base = os.environ.get("FILE_BASE_PATH", "")
        if not file_base:
            return
        task_hash = self._get_task_hash()
        if task_hash == self._EMPTY_TASK_HASH:
            logger.debug("_persist_active_workspace: skipping — task hash is empty sentinel")
            return
        try:
            registry = WorkspaceRegistry(file_base)
            task_text = ""
            try:
                task_text = (
                    getattr(self.agent.context.state, "current_task", "") or ""
                )
            except Exception:
                pass
            existing = registry.get_by_task_hash(task_hash)
            new_slug = _slug_from_workspace_path(workspace_root)
            # Concurrent-collision guard: refuse to record this task as
            # owner of a path that is currently owned by a *different*
            # task whose process is still alive. The same check is
            # mirrored in ``SetCurrentWorkspaceTool`` so both the LLM
            # tool path and this internal path share one rule.
            live_other_owner = registry.is_owned_by_other_live_task(
                workspace_root, task_hash
            )
            if live_other_owner is not None:
                logger.warning(
                    f"Refusing to record task {task_hash[:8]}'s "
                    f"workspace at {workspace_root}: currently owned "
                    f"by live task {live_other_owner.task_hash[:8]} "
                    f"(slug={live_other_owner.slug!r}, pid="
                    f"{live_other_owner.metadata.get('owner_pid')!r}). "
                    f"Concurrent collision — caller should provision a "
                    f"fresh workspace."
                )
                return
            if existing and existing.path != workspace_root:
                existing_slug = (
                    existing.slug
                    or _slug_from_workspace_path(existing.path)
                )
                # Cross-slug overwrite signals likely contamination
                # (the agent was redirected mid-task into a different
                # project's workspace). Allow it only when the previous
                # entry is stale — otherwise refuse to re-anchor.
                if (
                    existing_slug
                    and new_slug
                    and existing_slug != new_slug
                ):
                    age = time.time() - float(getattr(existing, "last_used_at", 0) or 0)
                    if age < _PRIOR_OWN_WORKSPACE_STALENESS_SEC:
                        logger.warning(
                            f"Refusing to repoint task {task_hash[:8]}'s "
                            f"workspace from slug={existing_slug!r} "
                            f"({existing.path}) to slug={new_slug!r} "
                            f"({workspace_root}); previous entry was used "
                            f"{int(age)}s ago, likely the same task is "
                            f"still active. Cross-project contamination "
                            f"guard: start a new task to switch projects."
                        )
                        return
            registry.record(
                task_hash=task_hash,
                path=workspace_root,
                task_description=task_text,
            )
            logger.debug(f"Persisted active workspace: {workspace_root}")
        except Exception as e:
            logger.debug(f"Failed to persist active workspace via registry: {e}")

    def _load_persisted_workspace(self) -> Optional[str]:
        """Look up the workspace persisted for the current task, if any.

        The ``WorkspaceRegistry`` is the single source of truth: a
        shared ``.active_workspace`` JSON document at ``FILE_BASE_PATH``
        root holding up to ``MAX_ENTRIES`` task→workspace records.
        Returns ``None`` when no entry matches the current task hash
        or the recorded path is gone from disk.
        """
        task_hash = self._get_task_hash()
        # Skip when the task text is unavailable — the empty-hash
        # sentinel would match *any* other task that also had no text
        # at registration time, leading to cross-task contamination.
        if task_hash == self._EMPTY_TASK_HASH:
            return None
        file_base = os.environ.get("FILE_BASE_PATH", "")
        if not file_base:
            return None
        try:
            registry = WorkspaceRegistry(file_base)
            entry = registry.get_by_task_hash(task_hash)
            if entry and os.path.isdir(entry.path):
                registry.touch(entry.task_hash)
                return entry.path
        except Exception as e:
            logger.debug(f"Workspace registry load failed: {e}")
        return None

    def _explicit_workspace_from_task(self) -> Optional[str]:
        """Try to resolve the workspace directly from the user's task text.

        Two forms are recognised:

          1. An **absolute path** that is a real directory and lives
             under ``FILE_BASE_PATH`` (or anywhere on disk if no
             ``FILE_BASE_PATH`` is set). Quoted or unquoted.
          2. A **slug** that matches a directory name under
             ``FILE_BASE_PATH/research/<slug>/workspace`` — e.g.
             ``ternary-scaling-laws``. Recognised in patterns like
             ``workspace: "<slug>"``, ``project: <slug>``, or just a
             standalone bare token that exactly matches an existing
             slug.

        Returns the resolved absolute workspace path, or ``None`` if
        the task text doesn't unambiguously name an existing
        workspace.
        """
        task_text = ""
        try:
            task_text = getattr(self.agent.context.state, "current_task", "") or ""
        except Exception:
            return None
        if not task_text:
            return None

        import re as _re

        file_base = os.environ.get("FILE_BASE_PATH", "")

        # Form 1: absolute path tokens — accept the longest first-match
        # that points to a real directory. We only honour paths that
        # live under FILE_BASE_PATH (when set), so a user mentioning
        # an unrelated directory in passing doesn't get latched as the
        # workspace.
        for m in _re.finditer(r'(?:["\']|\b)(/[^\s"\'<>]+)', task_text):
            candidate = m.group(1).rstrip(".,);")
            if not os.path.isdir(candidate):
                continue
            try:
                from copanion.tools.workspace import workspace_path_rejection_reason
                if workspace_path_rejection_reason(candidate):
                    continue
            except Exception:
                pass
            if file_base and not os.path.realpath(candidate).startswith(
                os.path.realpath(file_base)
            ):
                continue
            return os.path.realpath(candidate)

        # Form 2: slug matches under FILE_BASE_PATH/research/.
        if not file_base:
            return None
        existing_slugs: dict[str, str] = {}
        try:
            research_dir = os.path.join(file_base, "research")
            for entry in os.listdir(research_dir):
                ws = os.path.join(research_dir, entry, "workspace")
                if os.path.isdir(ws):
                    existing_slugs[entry.lower()] = ws
        except OSError:
            return None
        if not existing_slugs:
            return None

        # First try the structured patterns (workspace: foo, project: foo, etc.).
        slug_patterns = (
            r'(?:workspace|project|directory|folder|dir|topic)\s*[:=]\s*["\']?([A-Za-z0-9._-]+)',
            r'["\']([A-Za-z0-9._-]+)["\']\s*(?:project|workspace|directory|folder)',
            r'(?:continue|polish|update|finish|extend|resume)\s+(?:the\s+)?["\']?([A-Za-z0-9._-]+)["\']?\s+(?:project|workspace)',
        )
        lowered = task_text.lower()
        for pat in slug_patterns:
            m = _re.search(pat, lowered, _re.IGNORECASE)
            if m:
                slug = m.group(1).lower().strip()
                if slug in existing_slugs:
                    return existing_slugs[slug]

        # Last resort: any bare token in the task that exactly matches
        # an existing slug AND is more than 4 chars (so generic words
        # like "the" don't latch onto a slug). Uses word-boundary so
        # partial matches don't fire.
        for slug, path in existing_slugs.items():
            if len(slug) < 5:
                continue
            if _re.search(r'\b' + _re.escape(slug) + r'\b', lowered):
                return path
        return None

    def _resolve_task_workspace(self) -> Optional[str]:
        """Resolve the active workspace for the current task, with caching.

        Resolution order:
          1. In-memory cache (``context.environment_state['active_workspace']``).
          2. ``WorkspaceRegistry`` lookup by task hash.
          3. Explicit path / slug parsed from the user's task text
             (``_explicit_workspace_from_task``). Lets the agent skip
             the lookup-then-set tool round-trip when the user
             dictates the workspace.
          4. Glob scan over ``research/*/workspace/goal.md`` with a
             slug-keyword heuristic.

        Whichever path resolves, the result is written to the
        registry and the in-memory cache so subsequent stage
        activations hit the fast path.
        """
        # 1. In-memory cache (environment_state is the actual Dict[str, Any];
        # AgentState is a dataclass so it has no .get).
        try:
            cached = self.agent.context.get_environment_state("active_workspace")
            if cached and os.path.isdir(cached):
                reject_cached = False
                try:
                    from copanion.tools.workspace import workspace_path_rejection_reason
                    if workspace_path_rejection_reason(str(cached)):
                        reject_cached = True
                except Exception:
                    pass
                if not reject_cached:
                    return cached
        except Exception:
            pass

        # 2. On-disk persistence
        persisted = self._load_persisted_workspace()
        if persisted:
            try:
                from copanion.tools.workspace import workspace_path_rejection_reason
                if workspace_path_rejection_reason(str(persisted)):
                    persisted = None
            except Exception:
                pass
        if persisted:
            try:
                self.agent.context.set_environment_state("active_workspace", persisted)
            except Exception:
                pass
            return persisted

        # 3. Explicit workspace in the user's task text — short-circuit
        # the heuristic for the common "continue at /path/to/foo" case.
        # Two forms are recognised:
        #   (a) an absolute path under FILE_BASE_PATH that is a real
        #       directory — we accept it verbatim.
        #   (b) a slug that matches one of the existing workspace
        #       directory names — we resolve to that path.
        explicit = self._explicit_workspace_from_task()
        if explicit:
            try:
                self.agent.context.set_environment_state("active_workspace", explicit)
            except Exception:
                pass
            self._persist_active_workspace(explicit)
            return explicit

        # 4. Fresh scan — find workspace via goal.md files
        file_base = os.environ.get("FILE_BASE_PATH", "")
        if not file_base:
            return None

        import glob as _glob
        goal_files = _glob.glob(
            os.path.join(file_base, "research", "*", "workspace", "goal.md")
        )
        if not goal_files:
            return None

        # Filter to recent workspaces (< 24 hours)
        now = time.time()
        candidates = []
        for gf in goal_files:
            try:
                mtime = os.path.getmtime(gf)
                age_hours = (now - mtime) / 3600
                if age_hours < 24:
                    # workspace root is the directory containing goal.md
                    ws_root = os.path.dirname(gf)
                    slug = os.path.basename(os.path.dirname(ws_root))
                    # Read first 200 chars of goal.md for matching
                    try:
                        goal_preview = open(gf, "r", encoding="utf-8").read(200)
                    except Exception:
                        goal_preview = ""
                    candidates.append((mtime, ws_root, slug, goal_preview))
            except OSError:
                pass

        if not candidates:
            return None

        if len(candidates) == 1:
            chosen = candidates[0][1]
        else:
            # Multiple candidates — first check if the user explicitly named a dir
            task_text = ""
            try:
                task_text = (getattr(self.agent.context.state, "current_task", "") or "").lower()
            except Exception:
                pass

            # Extract explicit workspace dir from task text patterns like:
            #   use this dir as workspace: "my-dir"
            #   working dir: my-dir
            #   output to: "my-folder"
            #   use "xyz" as workspace
            import re as _re
            _explicit_dir = None
            for _pat in (
                r'use\s+(?:this\s+)?dir\s+as\s+workspace\s*:\s*["\']([^"\']+)["\']',
                r'(?:workspace|dir|directory|folder|output\s+to)\s*[:=]\s*["\']([^"\']+)["\']',
                r'(?:workspace|dir|directory|folder|output\s+to)\s*[:=]\s*(\S+)',
                r'["\']([^"\']+)["\']\s*(?:as\s+)?(?:workspace|directory)',
            ):
                _m = _re.search(_pat, task_text, _re.IGNORECASE)
                if _m:
                    _explicit_dir = _m.group(1).strip()
                    break

            if _explicit_dir:
                # Exact slug match — user specified the directory name
                for _mt, _ws, _sl, _gp in candidates:
                    if _sl == _explicit_dir or _sl.lower() == _explicit_dir.lower():
                        chosen = _ws
                        logger.info(
                            f"Workspace resolution: explicit dir '{_explicit_dir}' "
                            f"matched slug '{_sl}'"
                        )
                        break
                else:
                    # No exact match — fall through to scoring
                    _explicit_dir = None

            if _explicit_dir is None:
                # Do not guess from keyword overlap when multiple
                # workspaces coexist. Shared entities and generic
                # research words are not strong ownership evidence, and
                # guessing here can route a new task into a sibling
                # project's deliverables directory.
                logger.debug(
                    f"Workspace resolution: refusing to guess between "
                    f"{len(candidates)} recent workspaces; require an "
                    f"explicit set_current_workspace binding"
                )
                return None

        # Persist the choice
        self._persist_active_workspace(chosen)
        try:
            self.agent.context.set_environment_state("active_workspace", chosen)
        except Exception:
            pass
        return chosen

    def _current_workspace_path(self) -> Optional[Path]:
        """Return the filesystem Path for the currently-scoped workspace.

        ``None`` when scope is session-only (no workspace declared /
        resolved) — callers should treat evidence/plan lookups as
        unavailable in that case.
        """
        if self._current_workspace_key == _SESSION_WORKSPACE_KEY:
            return None
        return Path(self._current_workspace_key)

    def _script_workspace_path(self) -> Optional[Path]:
        """Return the active task workspace for skill script execution.

        Skill package files live under the skill directory, but script
        side-effects should land in the task workspace. The executor keeps
        that binding here so individual skills can use portable relative
        paths instead of knowing the host framework's storage layout.
        """
        candidates: List[Any] = []
        exec_ctx = getattr(self.agent, "_exec_ctx", None)
        if exec_ctx is not None:
            for candidate in (
                getattr(exec_ctx, "workspace_root", None),
                getattr(exec_ctx, "cwd", None),
            ):
                try:
                    raw_path = os.fspath(candidate) if candidate else ""
                except TypeError:
                    continue
                if (
                    isinstance(raw_path, (str, bytes))
                    and raw_path
                    and os.path.isabs(raw_path)
                ):
                    candidates.append(raw_path)
        if self._current_workspace_key and self._current_workspace_key != _SESSION_WORKSPACE_KEY:
            candidates.append(self._current_workspace_key)

        try:
            candidates.append(self._load_persisted_workspace())
        except Exception:
            pass

        for candidate in candidates:
            if not candidate:
                continue
            if not isinstance(candidate, (str, os.PathLike)):
                continue
            try:
                path = Path(str(candidate)).expanduser()
            except (TypeError, ValueError):
                continue
            if not path.is_absolute():
                path = path.resolve()
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError:
                continue
            if path.is_dir():
                return path
        return None

    @staticmethod
    def _bind_subprocess_workspace(
        env: Dict[str, str],
        workspace: Optional[str | os.PathLike[str]],
    ) -> Dict[str, str]:
        """Bind one workspace consistently for a skill subprocess."""
        keys = (
            "COPANION_WORKSPACE_ROOT",
            "SKILL_WORKSPACE",
            "ACTIVE_WORKSPACE",
            "_COPANION_VALIDATOR_WORKSPACE",
        )
        for key in keys:
            env.pop(key, None)
        if workspace:
            value = os.path.realpath(os.fspath(workspace))
            for key in keys:
                env[key] = value
        return env

    def _resolve_validator_workspace(self) -> Optional[str]:
        """Resolve the workspace passed to on_complete validators.

        Keep this in one place so validation caching fingerprints the same
        workspace that the subprocess receives via _COPANION_VALIDATOR_WORKSPACE.
        """
        workspace = self._script_workspace_path()
        return str(workspace) if workspace is not None else None

    def get_active_workspace_path(self) -> Optional[str]:
        """Return the active task's workspace directory, or ``None``.

        Exposes the executor's internal workspace key so other
        subsystems (e.g. the reflection judge's scoped read_file tool)
        can scope their access to the same directory the validator
        uses. Returns ``None`` when no workspace is bound (early in a
        run, or for skills that don't use workspaces).
        """
        return self._resolve_validator_workspace()
