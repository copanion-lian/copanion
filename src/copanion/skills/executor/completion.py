"""SkillExecutor · CompletionValidationMixin (verbatim method group; see executor/core.py)."""

from copanion.skills.executor._common import (
    glob, json, os, re, shutil, subprocess, sys, tempfile, time,
    Path, Any, Dict, List, Optional, TYPE_CHECKING, logger,
    Skill, SkillLoader, SkillRegistry, get_skill_registry, WorkspaceRegistry,
    _SESSION_WORKSPACE_KEY, WORKFLOW_PLAN_FILENAME,
    _PRIOR_OWN_WORKSPACE_STALENESS_SEC, _DEFAULT_WORKSPACE_FALLBACK_MAX_AGE_HOURS,
    _glob_fallback_max_age_hours, _safe_mtime, _slug_from_workspace_path,
)


_STAGE_SCOPE_NOTE = (
    "\n\nScope: judge only whether the active stage's own deliverables are "
    "finished. Stages that run after this one are omitted on purpose -- they "
    "start only once this stage closes, so their being unfinished is expected "
    "and is never a reason to keep this stage open."
)


class CompletionValidationMixin:
    def is_blocking_validation_message(self, message: Optional[str]) -> bool:
        """Return True when a validator message is a hard/blocking failure."""
        return bool(message and "HARD BLOCK:" in message)

    def _completion_validator_timeout(self, default_seconds: float = 900.0) -> float:
        """Bound a synchronous validator without changing unlimited runs."""

        deadline = getattr(
            getattr(getattr(self, "agent", None), "_exec_ctx", None),
            "deadline",
            None,
        )
        if deadline is None:
            return float(default_seconds)
        try:
            available = deadline.snapshot().foreground_remaining_seconds
        except Exception:
            return float(default_seconds)
        if not isinstance(available, (int, float)) or isinstance(available, bool):
            return float(default_seconds)
        return max(0.0, min(float(default_seconds), float(available)))

    def _terminal_hook_timeout(self, default_seconds: float = 900.0) -> float:
        """Use all hard-runtime headroom once foreground work has ended."""
        deadline = getattr(
            getattr(getattr(self, "agent", None), "_exec_ctx", None),
            "deadline",
            None,
        )
        if deadline is None:
            return float(default_seconds)
        try:
            available = deadline.snapshot().remaining_seconds
        except Exception:
            return float(default_seconds)
        if not isinstance(available, (int, float)) or isinstance(available, bool):
            return float(default_seconds)
        return max(0.0, min(float(default_seconds), float(available)))

    def _completion_validation_scope_key(
        self,
        workspace_key: Optional[str] = None,
    ) -> str:
        """Return the isolation key for validation cache/block state.

        Completion validation state is scoped by the strongest concrete
        identity available:

        1. Workspace path, when a concrete task workspace path is bound.
        2. Runtime task id, when the agent has one but no workspace.
        3. Current task hash, for no-workspace one-shot tasks.
        4. Session id, as a final fallback.
        """
        key = self._current_workspace_key if workspace_key is None else workspace_key
        if key and key != _SESSION_WORKSPACE_KEY:
            return f"workspace:{os.path.realpath(str(key))}"

        exec_ctx = getattr(self.agent, "_exec_ctx", None)
        if exec_ctx is not None:
            raw_task_id = getattr(exec_ctx, "task_id", None)
            task_id = (
                str(raw_task_id).strip()
                if isinstance(raw_task_id, (str, int))
                else ""
            )
            if task_id:
                raw_session_id = getattr(exec_ctx, "session_id", None)
                session_id = (
                    str(raw_session_id).strip()
                    if isinstance(raw_session_id, (str, int))
                    else ""
                )
                raw_parent_task_id = getattr(exec_ctx, "parent_task_id", None)
                parent_task_id = (
                    str(raw_parent_task_id).strip()
                    if isinstance(raw_parent_task_id, (str, int))
                    else ""
                )
                parent_part = f"{parent_task_id}/" if parent_task_id else ""
                return f"task:{session_id or '<no-session>'}:{parent_part}{task_id}"

        task_hash = self._get_task_hash()
        if task_hash and task_hash != self._EMPTY_TASK_HASH:
            raw_agent_session_id = getattr(self.agent, "_session_id", None)
            session_id = (
                str(raw_agent_session_id).strip()
                if isinstance(raw_agent_session_id, (str, int))
                else ""
            )
            return f"task-hash:{session_id or '<no-session>'}:{task_hash}"

        raw_agent_session_id = getattr(self.agent, "_session_id", None)
        session_id = (
            str(raw_agent_session_id).strip()
            if isinstance(raw_agent_session_id, (str, int))
            else ""
        )
        if not session_id and exec_ctx is not None:
            raw_session_id = getattr(exec_ctx, "session_id", None)
            session_id = (
                str(raw_session_id).strip()
                if isinstance(raw_session_id, (str, int))
                else ""
            )
        return f"session:{session_id or _SESSION_WORKSPACE_KEY}"

    def _clear_completion_validation_scope(self, scope_key: str) -> None:
        if not scope_key:
            return
        self._completion_validation_generation_by_scope.pop(scope_key, None)
        self._unresolved_completion_blocks_by_scope.pop(scope_key, None)

    def _is_workspace_completion_scope(self, scope_key: str) -> bool:
        return bool(scope_key and scope_key.startswith("workspace:"))

    def _completion_validation_generation(self) -> int:
        key = self._completion_validation_scope_key()
        return self._completion_validation_generation_by_scope.get(key, 0)

    def _bump_completion_validation_generation(self, reason: str) -> None:
        key = self._completion_validation_scope_key()
        generation = self._completion_validation_generation_by_scope.get(key, 0) + 1
        self._completion_validation_generation_by_scope[key] = generation
        self._completion_validation_cache.clear()
        logger.info(
            "Completion validation generation advanced: "
            f"scope={key} "
            f"generation={generation} reason={reason}"
        )
        # Stage state just changed (skip/unskip/mark/update/rollback all bump
        # the generation) — persist it so a restart can resume mid-pipeline.
        self._save_workflow_state()

    def _migrate_completion_validation_state(
        self,
        old_scope: str,
        new_scope: str,
    ) -> None:
        """Carry validation state into a stronger completion scope."""
        if not old_scope or not new_scope or old_scope == new_scope:
            return
        generation = self._completion_validation_generation_by_scope.get(old_scope)
        if generation is not None:
            self._completion_validation_generation_by_scope[new_scope] = max(
                generation,
                self._completion_validation_generation_by_scope.get(new_scope, 0),
            )
        block = self._unresolved_completion_blocks_by_scope.get(old_scope)
        if block and new_scope not in self._unresolved_completion_blocks_by_scope:
            self._unresolved_completion_blocks_by_scope[new_scope] = dict(block)
        if generation is not None or block:
            self._clear_completion_validation_scope(old_scope)
            self._completion_validation_cache.clear()

    def _record_completion_contract_block(
        self,
        *,
        message: str,
        active_stage: str,
        validation_skill: Optional[Skill],
        reason: str,
    ) -> None:
        """Remember a blocking validator failure until the matching contract passes."""
        if (
            self.has_active_helper()
            and validation_skill is self._active_skill
        ):
            return
        self._unresolved_completion_blocks_by_scope[
            self._completion_validation_scope_key()
        ] = {
            "message": message[:2000],
            "active_stage": active_stage,
            "skill": validation_skill.name if validation_skill else "",
            "generation": self._completion_validation_generation(),
            "reason": reason,
        }

    def _clear_completion_contract_block_if_resolved(
        self,
        *,
        active_stage: str,
        validation_skill: Optional[Skill],
        allow_final_contract_resolution: bool = True,
    ) -> None:
        scope_key = self._completion_validation_scope_key()
        block = self._unresolved_completion_blocks_by_scope.get(scope_key)
        if not block:
            return

        blocked_stage = str(block.get("active_stage") or "")
        blocked_skill = str(block.get("skill") or "")
        current_skill = validation_skill.name if validation_skill else ""
        resolves_same_stage = bool(active_stage and active_stage == blocked_stage)
        resolves_final_contract = allow_final_contract_resolution and active_stage == "" and (
            not blocked_skill or current_skill == blocked_skill
        )
        resolves_same_skill_without_stage = (
            not blocked_stage
            and bool(current_skill)
            and current_skill == blocked_skill
        )
        if (
            resolves_same_stage
            or resolves_final_contract
            or resolves_same_skill_without_stage
        ):
            self._unresolved_completion_blocks_by_scope.pop(scope_key, None)

    def clear_completion_contract_block(self, *, reason: str = "") -> None:
        """Clear the current validation block after an authoritative decision.

        Deterministic validators are evidence for the semantic completion
        judge. When that judge accepts completion anyway, stale block state must
        not keep reappearing as an independent veto on the next loop.
        """
        scope_key = self._completion_validation_scope_key()
        if self._unresolved_completion_blocks_by_scope.pop(scope_key, None):
            logger.info(
                "Completion contract block cleared: "
                f"scope={scope_key} reason={reason or 'authoritative decision'}"
            )

    def completion_contract_block_reason(self) -> Optional[str]:
        """Return the currently unresolved blocking validator message, if any."""
        block = self._unresolved_completion_blocks_by_scope.get(
            self._completion_validation_scope_key()
        )
        if not block:
            return None
        message = str(block.get("message") or "").strip()
        if not message:
            return None
        stage = str(block.get("active_stage") or "").strip() or "<final>"
        return (
            "Previous completion validator hard-block remains unresolved "
            f"for {stage}: {message}"
        )

    def validation_repeat_key(
        self,
        *,
        current_skill_name: Optional[str],
        validation_msg: str,
    ) -> tuple[str, str]:
        """Return a stable key for repeated validation-failure detection."""
        import hashlib

        stage_key = ""
        if current_skill_name:
            skill = self.registry.get(current_skill_name)
            stage_key = self.workflow_stage_id(skill or current_skill_name)
        norm_msg = re.sub(r"\d+", "#", validation_msg[:600])
        norm_msg = re.sub(r"\s+", " ", norm_msg).strip()
        msg_hash = hashlib.sha1(norm_msg.encode()).hexdigest()[:12]
        return stage_key, msg_hash

    def validation_revert_skill_name(self, validation_msg: str) -> Optional[str]:
        """Resolve a validator's legacy "Go back to Stage N" hint to a skill.

        New skills are ordinary named skills, so numeric validator hints are
        mapped through the active orchestrator workflow order first. Legacy
        ordinal stage aliases remain supported as a fallback.
        """
        match = re.search(r"Go back to Stage\s+(\d+)", validation_msg)
        if not match:
            return None
        target_index = int(match.group(1))

        steps = self._workflow_state.get("steps") or []
        if 1 <= target_index <= len(steps):
            skill_name = str(steps[target_index - 1].get("skill") or "").strip()
            if skill_name and self.registry.get(skill_name):
                return skill_name

        target_prefix = f"{target_index:02d}-"
        for skill_name in self.registry.list_skills():
            skill = self.registry.get(skill_name)
            tracking = self.stage_tracking_name(skill or skill_name)
            if tracking.startswith(target_prefix):
                return skill_name
        return None

    def render_reflection_pipeline_state(self, scope: str = "task") -> str:
        """Return a compact workflow-state block for completion judging.

        With ``scope="skill"`` the block is trimmed to the stage under
        judgement. Later stages are always pending while the current stage is
        still open, so listing them invites the judge to hold the stage open
        until the whole pipeline is finished -- which can never happen, because
        those stages only start after this one closes.
        """
        stage_scope = scope == "skill"
        active = self.get_active_skill()
        active_name = active.name if active else "(none)"
        steps = self._workflow_state.get("steps") or []
        # The orchestrator itself has no own step, and its exit really does
        # depend on every stage, so it keeps the untrimmed view.
        trim = stage_scope and self._active_workflow_step_index(steps) is not None
        workflow = self.get_active_workflow_context(include_upcoming=not trim)
        if workflow:
            block = f"\n\n## Pipeline State\nActive skill: {active_name}\n{workflow}"
            return block + _STAGE_SCOPE_NOTE if trim else block

        stage_names = self.get_plan_stage_names()
        if not stage_names:
            return ""
        activated = set(self.get_activated_stage_names())
        trim = stage_scope and active_name in stage_names
        lines = []
        for stage in stage_names:
            visited = stage in activated
            if trim and not visited:
                continue
            marker = "[visited]" if visited else "[unvisited]"
            lines.append(f" {marker} {stage}")
        block = (
            f"\n\n## Pipeline State\n"
            f"Active skill/stage: {active_name}\n"
            f"Stages ([visited]=visited, [unvisited]=not yet visited):\n"
            + "\n".join(lines)
        )
        return block + _STAGE_SCOPE_NOTE if trim else block

    def render_authoritative_pipeline_state(self) -> str:
        """Return dynamic context describing current skill/workflow state."""
        active = self.get_active_skill()
        active_name = active.name if active else "(none)"
        visited = self.get_activated_stage_names()
        critical_unvisited = self.get_critical_unvisited_stages()
        workspace = self.get_active_workspace_path()
        label_visited = "visited_steps"
        label_unvisited = "critical_unvisited_steps"
        return (
            "## Authoritative Pipeline State\n"
            f"active_skill: {active_name}\n"
            f"workspace: {workspace or '(none bound)'}\n"
            f"{label_visited}: {', '.join(visited) if visited else '(none)'}\n"
            f"{label_unvisited}: "
            f"{', '.join(critical_unvisited) if critical_unvisited else '(none)'}\n"
            "Do not roll the workflow back to an earlier step unless you "
            "explicitly activate that earlier step; activation changes the "
            "workflow's visited state."
        )

    def _find_master_skill_for_path(self, path: Optional[Path]) -> Optional[Skill]:
        """Return the master workflow skill registered for ``path``."""
        if path is None:
            return None
        for name in self.registry.list_skills():
            if self.is_legacy_stage_alias(name):
                continue
            candidate = self.registry.get(name)
            if candidate and candidate.path == path:
                return candidate
        return None

    def _completion_validation_target(
        self, *, whole_task: bool = False
    ) -> tuple[Optional[Skill], str]:
        """Resolve the skill whose completion contract should be checked.

        A staged pipeline can have no active sub-skill after its final
        deactivation, but the task still needs the master skill's completion
        validator before the framework can safely publish a successful final
        answer. Returning an empty active-stage name asks validators to run
        their whole-pipeline check.
        """
        if whole_task:
            orchestrator = self.get_active_orchestrator()
            if orchestrator is not None:
                return orchestrator, ""
        if whole_task and self._active_skill:
            if self._active_skill.metadata.kind == "orchestrator":
                return self._active_skill, ""
            master_name = self._get_master_skill_name()
            master = self.registry.get(master_name) if master_name else None
            if master is not None and master.metadata.kind == "orchestrator":
                return master, ""
        if self._active_skill:
            return self._active_skill, self._active_skill.name
        if self._activated_stages:
            master = self._find_master_skill_for_path(self._last_master_skill_path)
            if master is None:
                master = self._find_master_skill_for_path(self._last_skill_path)
            if master is not None:
                return master, ""
        return None, ""

    def _resolve_on_complete_contract(
        self, *, whole_task: bool = False
    ) -> tuple[Optional[Skill], str, Optional[str], Optional[Path]]:
        """Resolve the active/master ``on_complete`` contract.

        Returns ``(skill, active_stage, script_name, skill_dir)``.  Workflow
        steps inherit their master workflow's completion hook when they do
        not declare one directly.
        """
        validation_skill, active_stage = self._completion_validation_target(
            whole_task=whole_task
        )
        if not validation_skill:
            return None, active_stage, None, None

        on_complete = validation_skill.metadata.on_complete
        skill_dir = validation_skill.path

        if not on_complete:
            master_name = self._get_master_skill_name()
            if master_name:
                master_skill = self.registry.get(master_name)
                if master_skill and master_skill.metadata.on_complete:
                    on_complete = master_skill.metadata.on_complete
                    skill_dir = master_skill.path
                    validation_skill = master_skill

        if (
            whole_task
            and not on_complete
            and self.get_active_orchestrator() is None
            and self._active_skill is not None
            and self._active_skill.name != validation_skill.name
            and self._active_skill.metadata.on_complete
        ):
            validation_skill = self._active_skill
            active_stage = self._active_skill.name
            on_complete = self._active_skill.metadata.on_complete
            skill_dir = self._active_skill.path

        return validation_skill, active_stage, on_complete, skill_dir

    def _should_skip_whole_workflow_validation(
        self,
        validation_skill: Skill,
        active_stage: str,
    ) -> bool:
        """Return True when a master workflow contract would be premature.

        Orchestrator skills are containers for step skills. Deactivating the
        container to enter its first step, or checking completion after a
        partial step while later critical steps remain, should not run the
        whole-pipeline validator and create a sticky "final deliverables
        missing" block. Step-specific validators still run because their
        ``active_stage`` is the canonical step name.
        """
        if validation_skill.metadata.kind != "orchestrator":
            return False
        if active_stage and active_stage != validation_skill.name:
            return False
        workflow = self._workflow_state or {}
        if workflow.get("orchestrator") != validation_skill.name:
            return False
        try:
            if self.get_critical_unvisited_stages():
                return True
        except Exception:
            pass
        steps = workflow.get("steps") or []
        for step in steps:
            stage_name = str(step.get("skill") or "").strip()
            if not stage_name:
                continue
            stage_id = self.workflow_stage_id(stage_name)
            if stage_id not in self._activated_stages and stage_id not in self._skipped_stages:
                return True
        return False

    @staticmethod
    def _is_final_completion_check(reason: str) -> bool:
        """Return True when validate_completion runs as a whole-task gate.

        Stage-transition / deactivation calls use the default reason and keep
        the lenient "skip while steps remain" behavior. Only a final completion
        gate (the completion controller asking "is the whole task done?") should
        hard-block on an unfinished orchestrator pipeline.
        """
        return (reason or "").strip().lower() in {
            "task_completion",
            "final_completion",
        }

    def _incomplete_pipeline_block_message(
        self,
        validation_skill: Skill,
    ) -> Optional[str]:
        """Build a HARD BLOCK for finalizing while critical stages remain.

        Generic across orchestrator skills: it derives the remaining work from
        ``get_critical_unvisited_stages`` rather than hardcoding any stage or
        deliverable name, so it applies to any multi-stage workflow.
        """
        try:
            unvisited = self.get_critical_unvisited_stages()
        except Exception:
            unvisited = []
        if not unvisited:
            return None
        preview = ", ".join(unvisited[:8])
        if len(unvisited) > 8:
            preview += ", …"
        message = (
            "HARD BLOCK: cannot finalize the task yet — the "
            f"{validation_skill.name} workflow still has {len(unvisited)} "
            f"unfinished critical stage(s): {preview}. Activate and complete "
            "each remaining stage so the pipeline produces its terminal "
            "deliverables, then finalize. Do not present an intermediate "
            "artifact (e.g. an unrevised draft) as the final result."
        )
        prior_block = self.completion_contract_block_reason()
        if prior_block:
            message += f" Previous validator failure: {prior_block}"
        return message

    def has_completion_validator(self) -> bool:
        """Return True when the current completion target has a runnable hook."""
        _skill, _stage, on_complete, skill_dir = self._resolve_on_complete_contract()
        if not on_complete or skill_dir is None:
            return False
        return (skill_dir / "scripts" / on_complete).is_file()

    def has_completion_criteria(self) -> bool:
        """Return True when the current completion target exposes an LLM rubric."""
        return bool(self.get_completion_criteria())

    def _completion_workspace_fingerprint(
        self,
        workspace: Optional[str],
    ) -> tuple[tuple[str, int, int], ...]:
        """Return a cheap artifact fingerprint for validator cache invalidation.

        We stat workspace files rather than trying to know each skill's full
        dependency graph. This is intentionally conservative: any artifact
        edit invalidates the cached validator result, while repeated checks
        with no file changes reuse the last answer.
        """
        if not workspace or not os.path.isdir(workspace):
            return ()

        ignored_dirs = {
            ".git",
            "__pycache__",
            ".pytest_cache",
            ".mypy_cache",
            "cmd_output",
            "subagents",
        }
        entries: list[tuple[str, int, int]] = []
        root_path = Path(workspace)
        try:
            for root, dirs, files in os.walk(workspace):
                dirs[:] = sorted(d for d in dirs if d not in ignored_dirs)
                for name in sorted(files):
                    path = Path(root) / name
                    try:
                        st = path.stat()
                        rel = path.relative_to(root_path).as_posix()
                    except OSError:
                        continue
                    entries.append((rel, int(st.st_size), int(st.st_mtime_ns)))
                    # Avoid pathological workspaces making validation slower
                    # than the validator itself. Hitting this cap disables
                    # useful reuse for the tail, but remains safe.
                    if len(entries) >= 5000:
                        return tuple(sorted(entries))
        except OSError:
            return ()
        return tuple(sorted(entries))

    def _completion_cache_get(self, key: tuple[Any, ...]) -> tuple[bool, Optional[str]]:
        if key in self._completion_validation_cache:
            return True, self._completion_validation_cache[key]
        return False, None

    def _completion_cache_put(self, key: tuple[Any, ...], value: Optional[str]) -> None:
        self._completion_validation_cache[key] = value
        if len(self._completion_validation_cache) > 64:
            oldest = next(iter(self._completion_validation_cache))
            self._completion_validation_cache.pop(oldest, None)

    def _completion_cache_key(
        self,
        *,
        script_path: Path,
        script_sig: tuple[int, int],
        workspace: Optional[str],
        active_stage: str,
        visited_csv: str,
    ) -> Optional[tuple[Any, ...]]:
        if not workspace or not os.path.isdir(workspace):
            return None
        task_env = getattr(getattr(self.agent, "_exec_ctx", None), "subprocess_env", {})
        if isinstance(task_env, dict) and task_env.get(
            "COPANION_TIME_AWARENESS_SNAPSHOT"
        ):
            return None
        return (
            str(script_path.resolve()),
            script_sig,
            str(workspace),
            self._completion_validation_generation(),
            active_stage,
            visited_csv,
            self._completion_workspace_fingerprint(workspace),
        )

    def validate_completion(self, *, reason: str = "validation") -> Optional[str]:
        """Run the active skill's on_complete validation script.

        If the skill (or its parent master skill) defines an ``on_complete``
        script name in its YAML frontmatter, run that script from the skill's
        ``scripts/`` directory.  The script receives the log directory
        (FILE_BASE_PATH) as its first argument.

        Returns:
            None if validation passes (or no script configured).
            A rejection message string if validation fails.
        """
        controller = getattr(
            getattr(self, "agent", None),
            "_completion_controller",
            None,
        )
        if getattr(controller, "reflection_disabled", False) is True:
            logger.info(
                "Skipping skill completion validation because completion "
                "reflection/gating is disabled"
            )
            return None
        final_check = self._is_final_completion_check(reason)
        if final_check:
            # A revisit may have edited artifacts that later stages already
            # signed off on; settle that before trusting their "done" status.
            self._resolve_rollback_watch()
            workflow_skill, _ = self._completion_validation_target(whole_task=True)
            if workflow_skill and workflow_skill.metadata.kind == "orchestrator":
                block = self._incomplete_pipeline_block_message(workflow_skill)
                if block:
                    logger.info(
                        "Blocking task completion: critical workflow stages "
                        f"remain for skill={workflow_skill.name}"
                    )
                    return block

        validation_skill, active_stage, on_complete, skill_dir = (
            self._resolve_on_complete_contract(
                whole_task=final_check
            )
        )
        if not validation_skill:
            return None

        if not final_check and self._should_skip_whole_workflow_validation(
            validation_skill, active_stage
        ):
            # Intermediate transitions should not run a whole-pipeline
            # validator while later workflow steps remain.
            logger.info(
                "Skipping whole-workflow completion validation while "
                f"critical workflow stages remain: skill={validation_skill.name} "
                f"active_stage={active_stage or '<final>'}"
            )
            return None

        import os

        if not on_complete or skill_dir is None:
            return None

        # Resolve script path
        script_path = skill_dir / "scripts" / on_complete
        if not script_path.exists():
            logger.warning(f"on_complete script not found: {script_path}")
            if final_check:
                return (
                    "HARD BLOCK: final completion validator is missing: "
                    f"{script_path}"
                )
            return None

        # Build arguments
        log_dir = os.environ.get("FILE_BASE_PATH", "/tmp")
        # Pass visited stages so the script can detect back-transitions
        visited_csv = ",".join(sorted(self._activated_stages))
        validator_workspace = self._resolve_validator_workspace()

        try:
            script_stat = script_path.stat()
            script_sig = (int(script_stat.st_size), int(script_stat.st_mtime_ns))
        except OSError:
            script_sig = (0, 0)
        # Only cache when a concrete workspace is bound. Without one the
        # validator may fall back to a glob scan, which is intentionally not
        # treated as a stable cacheable target.
        cache_key = self._completion_cache_key(
            script_path=script_path,
            script_sig=script_sig,
            workspace=validator_workspace,
            active_stage=active_stage,
            visited_csv=visited_csv,
        )
        if cache_key is not None:
            hit, cached = self._completion_cache_get(cache_key)
            if hit:
                fingerprint = cache_key[-1]
                logger.info(
                    "on_complete validation reused: "
                    f"stage={active_stage or '<final>'} "
                    f"generation={self._completion_validation_generation()} "
                    f"fingerprint_entries={len(fingerprint)} reason={reason}"
                )
                return cached

        # Build subprocess environment: inherit parent env + ensure
        # settings loaded from .env by Pydantic are propagated.
        # Pydantic BaseSettings reads .env into the Settings object but
        # does NOT export all values into os.environ, so the subprocess
        # may not see them.  Propagate all boolean/string settings that
        # end with common suffixes the validation script might check.
        sub_env = self._build_subprocess_env()
        from copanion.utils.config import get_settings
        _settings = get_settings()
        for attr in dir(_settings):
            if attr.startswith("_"):
                continue
            val = getattr(_settings, attr, None)
            if isinstance(val, (bool, str, int, float)) and val is not None:
                env_key = attr.upper()
                sub_env.setdefault(env_key, str(val).lower() if isinstance(val, bool) else str(val))

        # Private IPC channel to the validator subprocess so it knows
        # which workspace THIS task owns and never has to guess. The
        # leading underscore in the name is intentional: this is NOT a
        # user-tunable knob — do not set it in your shell or .env. The
        # executor freshly populates it on every validator invocation
        # from the in-memory ``_current_workspace_key`` (which is itself
        # updated per turn / per task in multi-turn conversations), so
        # parallel agents and back-to-back user tasks each get the
        # correct value without any global / sticky state.
        if validator_workspace:
            sub_env["_COPANION_VALIDATOR_WORKSPACE"] = validator_workspace
            logger.debug(
                f"validate_completion: workspace={validator_workspace} "
                f"(key={self._current_workspace_key!r})"
            )
        else:
            logger.warning(
                f"validate_completion: NO workspace resolved! "
                f"_current_workspace_key={self._current_workspace_key!r}, "
                f"active_stage={active_stage}. "
                f"Validator will fall back to glob scan."
            )

        validator_timeout = self._completion_validator_timeout()
        if validator_timeout < 0.05:
            message = (
                "final completion validator could not start before the "
                "protected final-response window"
            )
            logger.warning(message)
            if final_check:
                return f"HARD BLOCK: {message}"
            return None

        try:
            result = subprocess.run(
                [sys.executable, str(script_path), log_dir, active_stage, visited_csv],
                capture_output=True,
                text=True,
                timeout=validator_timeout,
                cwd=str(skill_dir),
                env=sub_env,
            )
            if result.returncode == 0:
                logger.info(f"on_complete validation passed: {result.stdout.strip()[:200]}")
                try:
                    self._last_stage_block = None
                except Exception:
                    pass
                allow_final_resolution = True
                if (
                    active_stage == ""
                    and self._active_skill is not None
                    and self._active_skill.name != validation_skill.name
                ):
                    try:
                        allow_final_resolution = not self.get_critical_unvisited_stages()
                    except Exception:
                        allow_final_resolution = False
                self._clear_completion_contract_block_if_resolved(
                    active_stage=active_stage,
                    validation_skill=validation_skill,
                    allow_final_contract_resolution=allow_final_resolution,
                )
                if cache_key is not None:
                    self._completion_cache_put(cache_key, None)
                    after_key = self._completion_cache_key(
                        script_path=script_path,
                        script_sig=script_sig,
                        workspace=validator_workspace,
                        active_stage=active_stage,
                        visited_csv=visited_csv,
                    )
                    if after_key is not None:
                        self._completion_cache_put(after_key, None)
                return None  # Validation passed
            else:
                msg = result.stdout.strip() or result.stderr.strip()
                # Include stderr diagnostics (e.g. workspace resolution
                # trace) when available, for easier debugging of validator
                # failures under concurrent execution.
                if result.stderr.strip() and msg:
                    logger.debug(f"validate_completion stderr: {result.stderr.strip()[:300]}")
                logger.info(f"on_complete validation failed (rc={result.returncode}): {msg[:300]}")
                value = msg[:2000] if msg else "Skill completion validation failed"
                if self.is_blocking_validation_message(value):
                    self._bump_completion_validation_generation(
                        f"blocking validation failure at {active_stage or '<final>'}"
                    )
                    self._record_completion_contract_block(
                        message=value,
                        active_stage=active_stage,
                        validation_skill=validation_skill,
                        reason=reason,
                    )
                return value
        except subprocess.TimeoutExpired:
            logger.warning(
                f"on_complete script timed out ({validator_timeout:g}s)"
            )
            return (
                "HARD BLOCK: completion validator timed out after "
                f"{validator_timeout:g} seconds; completion could not be "
                "verified [NON_OVERRIDABLE]"
            )
        except Exception as e:
            logger.warning(f"on_complete script error: {e}")
            if final_check:
                return (
                    "HARD BLOCK: final completion validator could not run: "
                    f"{type(e).__name__}: {e}"
                )[:2000]
            return None

    def reconcile_successful_final_stage(self) -> Optional[bool]:
        """Persist a validated active final stage after successful task completion.

        Agents normally finish stages through ``deactivate_skill``. A model may
        instead produce its final answer immediately after the final stage and
        whole-workflow validators pass. Reconcile only that narrow case: the
        active skill must be the final workflow row, every earlier row must be
        done/skipped, and both stage and whole-workflow validators must pass.
        """
        active = self.get_active_skill()
        if (
            active is None
            or active.metadata.kind == "orchestrator"
            or self.has_active_helper()
            or not self.is_workflow_step_skill(active.name)
        ):
            return None
        stage_id = self.workflow_stage_id(active)
        if stage_id != self.get_final_stage_id():
            return None
        rows = self._workflow_state.get("steps") or []
        active_row = next(
            (
                row for row in rows
                if self.workflow_stage_id(str(row.get("skill") or "")) == stage_id
            ),
            None,
        )
        if active_row is None:
            return None
        status = str(active_row.get("status") or "todo").lower()
        if status == "done":
            return True
        if status == "skipped":
            return None
        for row in rows:
            row_id = self.workflow_stage_id(str(row.get("skill") or ""))
            if row_id == stage_id:
                continue
            if str(row.get("status") or "todo").lower() not in {"done", "skipped"}:
                return None

        stage_issue = self.validate_completion(
            reason="successful_run_stage_reconciliation"
        )
        if stage_issue:
            logger.warning(
                "Successful-run workflow reconciliation left final stage active: "
                f"{stage_issue[:300]}"
            )
            return False

        prior_status = active_row.get("status")
        prior_result = active_row.get("result")
        self.complete_workflow_step(stage_id, result="completed")
        whole_issue = self.validate_completion(reason="task_completion")
        if whole_issue:
            active_row["status"] = prior_status
            active_row["result"] = prior_result
            self._save_workflow_state()
            logger.warning(
                "Successful-run workflow reconciliation rolled back final stage: "
                f"{whole_issue[:300]}"
            )
            return False
        logger.info(f"Reconciled successful final workflow stage: {stage_id}")
        return True

    def run_terminal_hook(self) -> Optional[str]:
        """Run the active orchestrator's blocking terminal-finalize script."""
        orchestrator = self.get_active_orchestrator()
        if orchestrator is None:
            active = self.get_active_skill()
            if active is not None and active.metadata.kind == "orchestrator":
                orchestrator = active
            elif active is not None and active.metadata.parent_skill:
                orchestrator = self.registry.get(active.metadata.parent_skill)
        if orchestrator is None:
            return None
        script_name = getattr(orchestrator.metadata, "on_terminal", None)
        if not script_name:
            return None
        script_path = orchestrator.path / "scripts" / script_name
        if not script_path.is_file():
            return f"terminal hook is missing: {script_path}"
        workspace = self._resolve_validator_workspace() or ""
        if not workspace:
            return "terminal hook workspace could not be resolved"
        sub_env = self._build_subprocess_env()
        sub_env["_COPANION_VALIDATOR_WORKSPACE"] = workspace
        timeout = self._terminal_hook_timeout()
        if timeout < 0.05:
            return "terminal hook could not start before the hard runtime deadline"
        try:
            result = subprocess.run(
                [sys.executable, str(script_path), workspace],
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=str(orchestrator.path),
                env=sub_env,
            )
        except subprocess.TimeoutExpired:
            return "terminal hook timed out"
        except Exception as exc:
            return f"terminal hook failed: {type(exc).__name__}: {exc}"
        if result.returncode == 0:
            logger.info(
                f"on_terminal passed: {(result.stdout or '').strip()[:200]}"
            )
            return None
        return (result.stdout or result.stderr or "terminal hook failed").strip()[:2000]

    def run_step_transition_hook(
        self, skill: "Skill", event: str, stage_name: Optional[str] = None,
        workspace: Optional[str] = None,
    ) -> Optional[str]:
        """Run an orchestrator-declared ``on_step_transition`` script.

        Generic framework hook (spec §8): when a child workflow-step skill of an
        orchestrator is activated or deactivated, the orchestrator may declare a
        script that the framework runs at that boundary. Its stdout is returned
        so the caller can surface it to the agent as a NON-BLOCKING advisory.

        The hook is invoked as
        ``python <script> <workspace> <event> <stage_name>``. It is fully
        generic — the framework knows nothing about milestones/LSM; the declared
        script owns all domain logic and is expected to be cheap and to no-op
        when there is nothing to report (e.g. uninitialized state).

        Returns the script's stdout (truncated) or ``None`` when no script is
        declared, the script is missing, it errors, or it produced no output.
        Never raises and never blocks.
        """
        try:
            if skill is None or event not in ("activate", "deactivate", "workflow_update", "resume"):
                return None
            # Resolve the orchestrator that owns this step.
            orchestrator: Optional["Skill"] = None
            if getattr(skill.metadata, "kind", "atomic") == "orchestrator":
                orchestrator = skill
            else:
                parent_name = getattr(skill.metadata, "parent_skill", None)
                if parent_name:
                    orchestrator = self.registry.get(parent_name)
            if orchestrator is None:
                return None
            script_name = getattr(
                orchestrator.metadata, "on_step_transition", None
            )
            if not script_name:
                return None
            script_path = orchestrator.path / "scripts" / script_name
            if not script_path.exists():
                logger.warning(
                    f"on_step_transition script not found: {script_path}"
                )
                return None

            workspace = workspace or self._resolve_validator_workspace() or ""
            stage = stage_name or skill.name
            sub_env = self._build_subprocess_env()
            if workspace:
                sub_env["_COPANION_VALIDATOR_WORKSPACE"] = workspace
            result = subprocess.run(
                [sys.executable, str(script_path), workspace, event, stage],
                capture_output=True,
                text=True,
                timeout=30,
                cwd=str(orchestrator.path),
                env=sub_env,
            )
            out = (result.stdout or "").strip()
            if not out:
                if result.returncode != 0 and (result.stderr or "").strip():
                    logger.debug(
                        "on_step_transition stderr: "
                        f"{result.stderr.strip()[:300]}"
                    )
                return None
            logger.info(
                f"on_step_transition[{event}:{stage}] -> {out[:160]}"
            )
            return out[:1800]
        except subprocess.TimeoutExpired:
            logger.warning("on_step_transition script timed out (30s)")
            return None
        except Exception as e:
            logger.warning(f"on_step_transition hook error: {e}")
            return None

    def run_step_transition_guard(
        self,
        skill: "Skill",
        stage_name: Optional[str] = None,
        workspace: Optional[str] = None,
    ) -> Optional[str]:
        """Run an orchestrator's declared hook before activating a child step.

        Unlike the advisory transition hook, this generic guard interprets a
        non-zero ``pre_activate`` result as a blocking operational policy. The
        orchestrator script owns the policy and message; the framework knows
        nothing about deadlines, milestones, or research stages. A missing or
        undeclared hook is inert. Hook failures fail closed only when the script
        explicitly runs and exits non-zero.
        """
        try:
            if skill is None:
                return None
            parent_name = getattr(skill.metadata, "parent_skill", None)
            orchestrator = self.registry.get(parent_name) if parent_name else None
            if orchestrator is None:
                return None
            script_name = getattr(
                orchestrator.metadata, "on_step_transition", None
            )
            if not script_name:
                return None
            script_path = orchestrator.path / "scripts" / script_name
            if not script_path.is_file():
                return None
            workspace = workspace or self._resolve_validator_workspace() or ""
            stage = stage_name or skill.name
            sub_env = self._build_subprocess_env()
            if workspace:
                sub_env["_COPANION_VALIDATOR_WORKSPACE"] = workspace
            result = subprocess.run(
                [
                    sys.executable,
                    str(script_path),
                    workspace,
                    "pre_activate",
                    stage,
                ],
                capture_output=True,
                text=True,
                timeout=30,
                cwd=str(orchestrator.path),
                env=sub_env,
            )
            if result.returncode == 0:
                return None
            detail = (result.stdout or result.stderr or "").strip()
            return detail[:1800] or (
                f"Transition guard blocked activation of '{stage}' "
                f"(exit code {result.returncode})."
            )
        except subprocess.TimeoutExpired:
            return "Transition guard timed out; activation was not attempted."
        except Exception as exc:
            logger.warning(f"on_step_transition guard error: {exc}")
            return f"Transition guard failed; activation was not attempted: {exc}"

    def run_resume_transition_hook(self, workspace: Optional[str] = None) -> Optional[str]:
        """Fire the ``on_step_transition`` hook with a ``resume`` event for the
        orchestrator whose workflow was restored when an existing task workspace
        is reused. This lets a declared state script re-sync its bookkeeping and
        surface a finalize/quality gate even when the agent continues in repair
        mode without re-activating any step skill. When ``workspace`` is given it
        targets that path (e.g. a prior task workspace the continuation will work
        in) instead of the active one. Never raises.
        """
        try:
            orchestrator = getattr(self, "_active_orchestrator", None)
            if orchestrator is None:
                state = getattr(self, "_workflow_state", None) or {}
                name = state.get("orchestrator") if isinstance(state, dict) else None
                if name:
                    orchestrator = self.registry.get(name)
            if orchestrator is None:
                # No restored orchestrator (e.g. a fresh workspace continuing a
                # prior task): fall back to any registered orchestrator that
                # declares the hook. The script itself is inert unless the target
                # workspace actually holds its state.
                for cand in self.registry.list_skills():
                    skill = self.registry.get(cand)
                    if skill is not None and getattr(
                        skill.metadata, "on_step_transition", None
                    ) and getattr(skill.metadata, "kind", "") == "orchestrator":
                        orchestrator = skill
                        break
            if orchestrator is None:
                return None
            return self.run_step_transition_hook(
                orchestrator, "resume", workspace=workspace
            )
        except Exception as e:
            logger.debug(f"resume transition hook error: {e}")
            return None

    def get_completion_criteria(self) -> Optional[str]:
        """Return the LLM-judged completion criteria for the active skill.

        Reads ``completion_criteria.md`` (or whatever filename the skill's
        ``completion_criteria`` frontmatter field names) from the skill
        directory and returns its raw markdown content. An explicit False
        disables the judge without inheriting parent criteria. Sub-skills inherit
        their master skill's criteria when they don't declare their own
        — this matches the existing fallback used by ``on_complete``.

        The returned text is **prose, not code**: it describes what a
        human reviewer would check to decide whether the agent's output
        is genuinely complete. The agent's reflection judge receives it
        as additional context alongside the structural signals from
        ``validate_completion()``.

        Returns:
            The markdown content of the criteria file, or ``None`` when
            the skill (and its master) declare no criteria, or the file
            is missing / unreadable.
        """
        target_skill, _active_stage = self._completion_validation_target()
        if not target_skill:
            return None

        criteria_filename = target_skill.metadata.completion_criteria
        if criteria_filename is False:
            return None
        skill_dir = target_skill.path

        if not criteria_filename:
            # Sub-skill fallback: look up the master skill's criteria,
            # mirroring the on_complete fallback above.
            master_name = self._get_master_skill_name()
            if master_name:
                master_skill = self.registry.get(master_name)
                if master_skill and master_skill.metadata.completion_criteria:
                    criteria_filename = master_skill.metadata.completion_criteria
                    skill_dir = master_skill.path

        if not criteria_filename:
            return None

        criteria_path = skill_dir / criteria_filename
        if not criteria_path.is_file():
            logger.warning(
                f"completion_criteria file not found: {criteria_path}"
            )
            return None

        try:
            return criteria_path.read_text(encoding="utf-8")
        except Exception as e:
            logger.warning(
                f"Failed to read completion_criteria {criteria_path}: {e}"
            )
            return None

    def get_stage_required_deliverables(self) -> Optional[list[str]]:
        """Return the list of required deliverable files for the current stage.

        Parses the validate_completion script's ``_PER_STAGE_REQUIRED``
        dict to find what files the validator will check when the agent
        tries to deactivate the current stage. Returns ``None`` if the
        active skill has no validation script or the stage number cannot
        be determined.

        The result is used by the agent's dynamic-context hint to show
        the agent a "before deactivating" checklist every turn, reducing
        premature stage transitions that waste steps on HARD BLOCK
        retries.
        """
        if not self._active_skill:
            return None

        # Determine validator stage number from active workflow order.
        # Numeric skill names are only a legacy alias; canonical workflow
        # steps such as ``research-literature-search`` use orchestrator order.
        stage_num = self.workflow_stage_order(self._active_skill)
        if stage_num is None:
            return None

        # Find the validate_completion script
        on_complete = self._active_skill.metadata.on_complete
        skill_dir = self._active_skill.path
        if not on_complete:
            master_name = self._get_master_skill_name()
            if master_name:
                master_skill = self.registry.get(master_name)
                if master_skill and master_skill.metadata.on_complete:
                    on_complete = master_skill.metadata.on_complete
                    skill_dir = master_skill.path
        if not on_complete:
            return None

        script_path = skill_dir / "scripts" / on_complete
        if not script_path.exists():
            return None

        # Parse _PER_STAGE_REQUIRED from the script. We do a lightweight
        # text parse rather than importing the script to avoid side effects.
        try:
            import re
            text = script_path.read_text(encoding="utf-8", errors="replace")
            # Find the dict literal assigned to _PER_STAGE_REQUIRED.
            # Pattern: stage_num: ["file1", "file2", ...]
            pattern = rf'^\s*{stage_num}\s*:\s*\[([^\]]*)\]'
            match = re.search(pattern, text, re.MULTILINE)
            if not match:
                return None
            raw = match.group(1).strip()
            if not raw:
                return []
            # Extract quoted strings
            files = re.findall(r'"([^"]+)"|\'([^\']+)\'', raw)
            return [f[0] or f[1] for f in files]
        except Exception:
            logger.debug(
                f"Failed to parse _PER_STAGE_REQUIRED for stage {stage_num}",
                exc_info=True,
            )
            return None

    def _get_master_skill_name(self) -> Optional[str]:
        """Get the master skill name if a workflow step is active."""
        if not self._active_skill:
            return None
        if self._active_skill.metadata.parent_skill:
            return self._active_skill.metadata.parent_skill
        if self.is_legacy_stage_alias(self._active_skill):
            active_path = self._active_skill.path
            # Legacy sub-skills share their master's directory as their
            # path, so match on path equality first, then containment.
            all_skills = self.registry.list_skills()
            for s in all_skills:
                if not self.is_legacy_stage_alias(s):
                    master = self.registry.get(s)
                    if master and master.path == active_path:
                        return s
            # Secondary: check if active skill path is under the master's tree
            for s in all_skills:
                if not self.is_legacy_stage_alias(s):
                    master = self.registry.get(s)
                    if master and active_path.is_relative_to(master.path):
                        return s
            # No path match — return None rather than guessing.
            # Picking an unrelated master skill (e.g. auto-research when
            # deep-research is active) causes wrong stage IDs and
            # validation scripts to run.
            logger.debug(
                f"No master skill path match for active skill at {active_path}"
            )
        return None

    def get_master_skill_metadata(self):
        """Get metadata for the master skill (useful for max_steps/max_reflections)."""
        master_name = self._get_master_skill_name()
        if master_name:
            master = self.registry.get(master_name)
            if master:
                return master.metadata
        if self._active_skill:
            return self._active_skill.metadata
        return None
