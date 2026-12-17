"""SkillExecutor · WorkflowStateMixin (verbatim method group; see executor/core.py)."""

import hashlib
import fnmatch

from copanion.skills.executor._common import (
    glob, json, os, re, shutil, subprocess, sys, tempfile, time,
    Path, Any, Dict, List, Optional, TYPE_CHECKING, logger,
    Skill, SkillLoader, SkillRegistry, get_skill_registry, WorkspaceRegistry,
    _SESSION_WORKSPACE_KEY, WORKFLOW_PLAN_FILENAME,
    _PRIOR_OWN_WORKSPACE_STALENESS_SEC, _DEFAULT_WORKSPACE_FALLBACK_MAX_AGE_HOURS,
    _glob_fallback_max_age_hours, _safe_mtime, _slug_from_workspace_path,
)


class WorkflowStateMixin:
    def _is_framework_pipeline_resume(self) -> bool:
        """Whether routing classified this task as a pipeline continuation."""
        exec_ctx = getattr(self.agent, "_exec_ctx", None)
        metadata = getattr(exec_ctx, "metadata", None)
        return bool(
            isinstance(metadata, dict)
            and metadata.get("workspace_continuation_scope") == "pipeline_resume"
        )

    def get_plan_stage_names(self) -> list[str]:
        """Return workflow step names for plan-tool compatibility.

        The agent core should treat this as an opaque skill-runtime summary and
        should not inspect ``_activated_stages`` / ``_skipped_stages`` directly.
        """
        try:
            workflow_steps = [
                str(step.get("skill"))
                for step in self._workflow_state.get("steps", [])
                if step.get("skill")
            ]
            if workflow_steps:
                return workflow_steps
            unvisited = self.get_unvisited_stages()
            all_stages = sorted(
                set(unvisited) | set(self._activated_stages) | set(self._skipped_stages)
            )
            return [
                s for s in all_stages
                if self.is_legacy_stage_alias(s) or self.is_workflow_step_skill(s)
            ]
        except Exception:
            return []

    def get_activated_stage_names(self) -> list[str]:
        """Return activated workflow step names for plan-tool compatibility."""
        try:
            workflow_skills = {
                str(step.get("skill"))
                for step in self._workflow_state.get("steps", [])
                if step.get("skill")
            }
            if workflow_skills:
                return [
                    s for s in sorted(self._activated_stages)
                    if s in workflow_skills
                ]
            return [
                s for s in sorted(self._activated_stages)
                if self.is_legacy_stage_alias(s) or self.is_workflow_step_skill(s)
            ]
        except Exception:
            return []

    def final_stage_visit_status(self) -> tuple[Optional[str], bool]:
        """Return the final workflow stage ID and whether it was visited."""
        final_stage_id = self.get_final_stage_id()
        if final_stage_id is None:
            return None, False
        return final_stage_id, final_stage_id in self._activated_stages

    def split_unvisited_after_final_visit(
        self,
        unvisited: list[str],
    ) -> tuple[list[str], list[str]]:
        """Split unvisited stages into early-skippable and late-critical."""
        orders = sorted({
            order
            for stage in list(self._activated_stages) + list(unvisited)
            for order in [self.workflow_stage_order(stage)]
            if order is not None
        })
        if not orders:
            return [], list(unvisited)
        midpoint = orders[len(orders) // 2]
        early: list[str] = []
        late: list[str] = []
        for stage in unvisited:
            order = self.workflow_stage_order(stage)
            if order is not None and order < midpoint:
                early.append(stage)
            else:
                late.append(stage)
        return early, late

    def has_workflow_step_visit(self) -> bool:
        return any(
            self.is_legacy_stage_alias(stage) or self.is_workflow_step_skill(stage)
            for stage in self._activated_stages
        )

    def has_numbered_workflow_visit(self) -> bool:
        """Compatibility alias for callers not yet migrated."""
        return self.has_workflow_step_visit()

    def unreferenced_unvisited_stages_for_plan(
        self,
        unvisited: list[str],
        plan_text: str,
    ) -> list[str]:
        """Return unvisited stages omitted from a legacy ordinal plan."""
        unreferenced: list[str] = []
        for stage in unvisited:
            tracking = self.stage_tracking_name(stage)
            match = re.match(r"^(\d{2})-", tracking)
            if not match:
                continue
            num = int(match.group(1))
            pattern = rf"(?:[Ss]tage\s+0?{num}\b|\b{num:02d}-)"
            if not re.search(pattern, plan_text):
                unreferenced.append(stage)

        plan_has_any_stage_ref = bool(
            re.search(r"(?:[Ss]tage\s+\d{1,2}\b|\b\d{2}-)", plan_text)
        )
        if (
            unreferenced
            and len(unreferenced) == len(unvisited)
            and plan_has_any_stage_ref
        ):
            return unreferenced
        return []

    def filter_forward_unvisited_stages(
        self,
        unvisited: list[str],
    ) -> tuple[list[str], Optional[int]]:
        """Filter out unvisited stages earlier than the furthest activation."""
        highest = 0
        for stage in self._activated_stages:
            order = self.workflow_stage_order(stage)
            if order is not None:
                highest = max(highest, order)
        if highest <= 0:
            return list(unvisited), None
        forward = [
            stage for stage in unvisited
            if (self.workflow_stage_order(stage) or 0) >= highest
        ]
        return forward, highest

    def unvisited_workflow_severity_facts(
        self,
        unvisited: list[str],
    ) -> dict[str, Any]:
        """Return workflow-runtime facts for unvisited-step completion policy.

        This hides legacy step numbering and activation internals from the
        agent core. The returned shape is intentionally simple so it can be
        converted into generic policy signals.
        """
        final_stage_id = self.get_final_stage_id()
        has_final_unvisited = bool(
            final_stage_id and final_stage_id in unvisited
        )
        visited_workflow_steps = [
            stage for stage in self._activated_stages
            if self.workflow_stage_order(stage) is not None
            and stage not in set(unvisited)
        ]
        barely_entered = len(visited_workflow_steps) < len(unvisited)
        return {
            "has_final_unvisited": has_final_unvisited,
            "barely_entered": barely_entered,
            "should_block": has_final_unvisited or barely_entered,
        }

    def stage_tracking_name(self, skill_or_name) -> str:
        """Return the legacy stage alias for backward compatibility.

        New framework logic should use :meth:`workflow_stage_id`. This
        adapter remains only for old workspaces, legacy validator hints,
        and tests that still pass names such as ``03-literature-search``.
        """
        skill = skill_or_name if isinstance(skill_or_name, Skill) else self.registry.get(str(skill_or_name))
        if skill and skill.metadata.legacy_stage_name:
            return skill.metadata.legacy_stage_name
        if skill:
            return skill.name
        return str(skill_or_name)

    def _canonical_skill_name(self, name: str) -> str:
        """Return registry canonical name, tolerating simple test doubles."""
        canonical_name = getattr(self.registry, "canonical_name", None)
        if callable(canonical_name):
            try:
                value = canonical_name(name)
                if isinstance(value, str) and value:
                    return value
            except Exception:
                pass
        return name

    def workflow_stage_id(self, skill_or_name) -> str:
        """Return the semantic workflow stage ID for ``skill_or_name``.

        Stage identity is the canonical skill name, not an ordinal prefix.
        Legacy inputs such as ``"03-literature-search"`` are accepted at
        the boundary and resolved through the active orchestrator order
        when possible.
        """
        raw = str(skill_or_name.name if isinstance(skill_or_name, Skill) else skill_or_name)
        skill = skill_or_name if isinstance(skill_or_name, Skill) else self.registry.get(raw)
        if skill:
            canonical = self._canonical_skill_name(skill.name)
            for step in self._workflow_state.get("steps", []) or []:
                step_skill = str(step.get("skill") or "").strip()
                if self._canonical_skill_name(step_skill) == canonical:
                    return step_skill
            return skill.name

        # Legacy ordinal alias: map by workflow order when an orchestrator
        # workflow is active. The suffix is intentionally ignored because
        # old stage names differed across skills.
        match = re.match(r"^(\d{2})-", raw)
        if match:
            order = int(match.group(1))
            step = self._workflow_step_for_order(order)
            if step:
                return str(step.get("skill") or raw)
        return raw

    def _workflow_step_for_order(self, order: int) -> Optional[Dict[str, Any]]:
        for step in self._workflow_state.get("steps", []) or []:
            if self._coerce_workflow_order(step.get("order")) == order:
                return step
        return None

    @staticmethod
    def _coerce_workflow_order(value: Any, fallback: Optional[int] = None) -> Optional[int]:
        if isinstance(value, bool):
            return fallback
        try:
            return int(value)
        except (TypeError, ValueError):
            return fallback

    def is_noncanonical_workflow_step(self, skill_name: str) -> bool:
        """Return whether a live workflow row was added outside the definition."""
        canonical = self._canonical_skill_name(skill_name)
        return any(
            self._canonical_skill_name(str(step.get("skill") or "")) == canonical
            and step.get("origin") != "canonical"
            for step in self._workflow_state.get("steps", []) or []
        )

    def workflow_stage_order(self, skill_or_name) -> Optional[int]:
        """Return the active workflow order for a stage ID or legacy alias."""
        stage_id = self.workflow_stage_id(skill_or_name)
        canonical = self._canonical_skill_name(stage_id)
        for step in self._workflow_state.get("steps", []) or []:
            step_skill = str(step.get("skill") or "").strip()
            if self._canonical_skill_name(step_skill) == canonical:
                return self._coerce_workflow_order(step.get("order"))
        tracking = self.stage_tracking_name(skill_or_name)
        match = re.match(r"^(\d{2})-", tracking)
        if match:
            return int(match.group(1))
        return None

    def is_legacy_stage_alias(self, skill_or_name) -> bool:
        """Return True when the input resolves to an old ordinal stage alias."""
        name = self.stage_tracking_name(skill_or_name)
        return bool(re.match(r"^\d{2}-", name))

    def is_numbered_workflow_step(self, skill_or_name) -> bool:
        """Compatibility alias for legacy callers."""
        return self.is_legacy_stage_alias(skill_or_name)

    def _parent_skill_for(self, skill: Skill) -> Optional[Skill]:
        if skill.metadata.parent_skill:
            return self.registry.get(skill.metadata.parent_skill)
        return None

    def _family_key_for(self, skill: Skill) -> str:
        if skill.metadata.kind == "orchestrator":
            return f"parent:{skill.name}"
        if skill.metadata.parent_skill:
            return f"parent:{skill.metadata.parent_skill}"
        if (
            self.is_legacy_stage_alias(skill)
            and skill.path.parent.name == "stages"
        ):
            return f"path:{skill.path.parent.parent}"
        if self.is_legacy_stage_alias(skill) and skill.path.name != skill.name:
            return f"path:{skill.path}"
        return f"skill:{skill.name}"

    def _resource_skill_for(self, skill: Skill) -> Skill:
        return self._parent_skill_for(skill) or skill

    def _registered_skill_objects(self) -> list[Skill]:
        get_all = getattr(self.registry, "get_all", None)
        if callable(get_all):
            try:
                all_skills = get_all()
                if isinstance(all_skills, dict):
                    values = all_skills.values()
                    return [skill for skill in values if isinstance(skill, Skill)]
            except Exception:
                pass
        skills: list[Skill] = []
        seen: set[str] = set()
        for name in self.registry.list_skills():
            skill = self.registry.get(name)
            if skill and skill.name not in seen:
                seen.add(skill.name)
                skills.append(skill)
        return skills

    def _current_family_key(self) -> Optional[str]:
        if self._active_skill:
            return self._family_key_for(self._active_skill)
        return self._last_skill_family_key

    def get_active_orchestrator(self) -> Optional[Skill]:
        """Return the root orchestrator for the current workflow, if any."""
        return self._active_orchestrator

    def can_overlay_atomic_helper(self, skill_or_name) -> bool:
        """True when a standalone atomic skill can temporarily overlay a workflow."""
        skill = (
            self.registry.get(skill_or_name)
            if isinstance(skill_or_name, str)
            else skill_or_name
        )
        if (
            skill is None
            or skill.metadata.kind != "atomic"
            or skill.metadata.parent_skill
            or self.is_workflow_step_skill(skill.name)
        ):
            return False
        if self._active_skill is not None and skill.name == self._active_skill.name:
            return False
        if any(suspended.name == skill.name for suspended in self._suspended_skill_stack):
            return False
        if self._suspended_skill_stack:
            return True
        orchestrator = self.get_active_orchestrator()
        if orchestrator is None and self._active_skill is not None:
            parent = self._parent_skill_for(self._active_skill)
            if parent is not None and parent.metadata.kind == "orchestrator":
                orchestrator = parent
        if orchestrator is None:
            return False
        if self._active_skill is None:
            return True
        return (
            self._active_skill.name == orchestrator.name
            or self._active_skill.metadata.parent_skill == orchestrator.name
            or self.is_workflow_step_skill(self._active_skill.name)
        )

    def has_active_helper(self) -> bool:
        """Return whether the active skill temporarily overlays another skill."""
        return bool(self._suspended_skill_stack)

    def _activate_atomic_helper(self, skill: Skill) -> str:
        """Activate an atomic helper without mutating workflow or workspace state."""
        suspended = self._active_skill or self.get_active_orchestrator()
        if suspended is None:
            raise RuntimeError("atomic helper overlay requires an active workflow")
        prereq_context = self._load_prerequisites(skill)
        self._ensure_skill_deps(skill)
        self._loader.load_skill_resources(skill)
        self._suspended_skill_stack.append(suspended)
        self._active_skill = skill
        self._loaded_skills_session.add(skill.name)
        logger.info(f"Activated temporary helper skill: {skill.name}")
        own_context = skill.get_full_context(include_references=False)
        return prereq_context + own_context if prereq_context else own_context

    def _workflow_step_skills_for_current_family(self) -> list[Skill]:
        family_key = self._current_family_key()
        if not family_key:
            return []
        workflow_steps = self._workflow_state.get("steps") or []
        if workflow_steps:
            steps: list[Skill] = []
            seen: set[str] = set()
            for raw_step in workflow_steps:
                skill_name = str(raw_step.get("skill") or "").strip()
                skill = self.registry.get(skill_name)
                if (
                    skill
                    and skill.name not in seen
                ):
                    seen.add(skill.name)
                    steps.append(skill)
            if steps:
                return steps
        steps: list[Skill] = []
        seen: set[str] = set()
        for skill in self._registered_skill_objects():
            if skill.name in seen:
                continue
            seen.add(skill.name)
            if (
                (self.is_legacy_stage_alias(skill) or skill.metadata.parent_skill)
                and self._family_key_for(skill) == family_key
            ):
                steps.append(skill)
        return sorted(steps, key=lambda s: self.stage_tracking_name(s))

    def _legacy_prefix_for_stage_name(self, stage_name: str) -> Optional[str]:
        """Return a two-digit legacy alias prefix for boundary compatibility."""
        order = self.workflow_stage_order(stage_name)
        if order is not None and order > 0:
            return f"{order:02d}"
        return None

    def _critical_prefix_for_stage_name(self, stage_name: str) -> Optional[str]:
        """Backward-compatible alias for old tests/callers."""
        return self._legacy_prefix_for_stage_name(stage_name)

    def _tracking_name_for_input(self, skill_name: str) -> str:
        return self.workflow_stage_id(skill_name)

    def _workflow_step_in_current_family_by_order(self, order: int) -> Optional[str]:
        """Return the current workflow family's step name at ``order``."""
        for candidate in self._workflow_step_skills_for_current_family():
            if self.workflow_stage_order(candidate) == order:
                return candidate.name
        for step in self._workflow_state.get("steps", []) or []:
            if step.get("order") == order:
                skill_name = str(step.get("skill") or "").strip()
                skill = self.registry.get(skill_name)
                if (
                    skill
                    and self._last_skill_family_key is not None
                    and self._family_key_for(skill) == self._last_skill_family_key
                ):
                    return skill.name
        return None

    def activate_skill(self, skill_name: str) -> Optional[str]:
        """Activate a skill and return its instructions for context injection.

        Args:
            skill_name: Name of skill to activate

        Returns:
            Skill instructions to inject into context, or None if not found
        """
        requested_name = skill_name
        self._last_activation_guard = None
        skill = self.registry.get(skill_name)
        if not skill:
            logger.warning(f"Skill not found: {skill_name}")
            return None
        skill_name = skill.name
        stage_id = self.workflow_stage_id(skill)

        if self.can_overlay_atomic_helper(skill):
            return self._activate_atomic_helper(skill)
        if self._suspended_skill_stack:
            logger.warning(
                f"Cannot activate '{skill_name}' while temporary helper "
                f"'{self._active_skill.name}' is active; deactivate it first"
            )
            return None

        # ── Cross-skill stage guard ──────────────────────────────────
        # When a workflow step is requested and a master skill is already
        # known, verify the step belongs to the same master. If the LLM
        # accidentally names a legacy alias from a different skill family,
        # try to map it to the current family's step at the same workflow
        # order.
        #
        # Path conventions (see ``SkillRegistry._scan_*``):
        #   • master skill loaded from its own directory:
        #         ``skill.path == <skills_root>/<master>/``  (path.name == name)
        #   • legacy STAGE registered via ``_scan_stages``:
        #         ``skill.path == <skills_root>/<master>/``  (path.name != name)
        #         — stages inherit their master's directory as ``path``
        #   • legacy STANDALONE skill (its own SKILL.md dir, no master):
        #         ``skill.path == <skills_root>/<NN-name>/`` (path.name == name)
        #
        # The guard must apply ONLY when both sides are stage sub-skills
        # of a master pipeline. For standalone legacy aliases there is
        # no "active pipeline" to guard against — they belong to no
        # family. We detect "is a stage sub-skill" via
        # ``skill.path.name != skill.name``.
        incoming_is_legacy_alias = self.is_legacy_stage_alias(skill)
        incoming_is_workflow_step = bool(
            incoming_is_legacy_alias
            or skill.metadata.parent_skill
            or self.is_workflow_step_skill(skill.name)
        )
        incoming_has_pipeline = bool(
            skill.metadata.parent_skill
            or skill.path.parent.name == "stages"
            or skill.path.name != skill.name
        )
        dynamic_workflow_step = incoming_is_workflow_step and not incoming_has_pipeline
        if incoming_is_workflow_step and incoming_has_pipeline and self._last_skill_family_key is not None:
            stage_family = self._family_key_for(skill)
            if stage_family != self._last_skill_family_key:
                if not incoming_is_legacy_alias:
                    logger.warning(
                        f"Cross-skill workflow guard: '{requested_name}' belongs to "
                        f"'{stage_family}', not the active workflow "
                        f"'{self._last_skill_family_key}'. Refusing activation - "
                        f"call ``deactivate_skill`` first if you really "
                        f"need to switch skill families."
                    )
                    return None
                requested_order = self.workflow_stage_order(skill)
                correct_name = (
                    self._workflow_step_in_current_family_by_order(requested_order)
                    if requested_order is not None
                    else None
                )
                if correct_name:
                    logger.warning(
                        f"Cross-skill stage guard: '{requested_name}' belongs to "
                        f"'{stage_family}', not the active pipeline "
                        f"'{self._last_skill_family_key}'. Redirecting "
                        f"to '{correct_name}' (same workflow order "
                        f"{requested_order})."
                    )
                    skill = self.registry.get(correct_name)
                    skill_name = correct_name
                    stage_id = self.workflow_stage_id(skill)
                else:
                    logger.warning(
                        f"Cross-skill stage guard: '{requested_name}' belongs to "
                        f"'{stage_family}', not the active pipeline "
                        f"'{self._last_skill_family_key}', and no "
                        f"matching step at order {requested_order} was found "
                        f"under the active master. Refusing activation — "
                        f"call ``deactivate_skill`` first if you really "
                        f"need to switch skill families."
                    )
                    return None

        # Refuse to activate stages that were explicitly skipped via
        # ``skip_stages``. Without this guard the backward-transition
        # path in ``ActivateSkillTool`` lets the agent walk every
        # supposedly-skipped stage with vacuous on_complete passes
        # whenever a later stage HARD-BLOCKs. The ``ActivateSkillTool``
        # layer also has a more informative rejection message; this is
        # defense-in-depth for any callers that bypass the tool wrapper.
        if (
            incoming_is_workflow_step
            and stage_id in self._skipped_stages
        ):
            logger.warning(
                f"Refusing to activate skipped stage '{skill_name}' "
                f"(reason: {self._skip_reasons.get(stage_id, 'n/a')}). "
                f"Call unskip_stages(['{skill_name}'], reason=…) first if "
                f"this stage is now actually required."
            )
            return None

        guard = getattr(self, "run_step_transition_guard", None)
        prechecked = getattr(self, "_prechecked_activation_guard", None) == stage_id
        self._prechecked_activation_guard = None
        if incoming_is_workflow_step and callable(guard) and not prechecked:
            guard_message = guard(skill, stage_name=stage_id)
            if guard_message:
                self._last_activation_guard = guard_message
                logger.warning(
                    f"Pre-activation guard blocked '{skill_name}': "
                    f"{guard_message[:300]}"
                )
                return None

        # Install skill-specific dependencies on first activation. Promoted
        # workflow-step skills can inherit scripts/assets from their
        # orchestrator parent, so resolve the resource owner first.
        self._ensure_skill_deps(self._resource_skill_for(skill))

        # Recursively resolve any ``requires:`` prerequisites BEFORE
        # injecting this skill's body. The returned string contains
        # already-deduplicated prerequisite SKILL.md bodies in
        # bottom-up dependency order and is prepended to the active
        # skill's context. Prerequisite resolution is memoized in
        # ``self._loaded_skills_session`` so the same parent is never
        # injected twice in one session, and cycles are broken
        # gracefully (with a warning).
        prereq_context = self._load_prerequisites(skill)

        # Load full resources
        self._loader.load_skill_resources(skill)
        # Preparation and guards above must succeed before leaving the old stage.
        if self._transition_ready is not None:
            self.finish_ready_transition()
        self._active_skill = skill

        # Switch workspace scope for stage-tracking state. If the
        # resolved workspace root (or its parent master-skill path)
        # changed since the last workflow-step activation, stale state from
        # the previous task MUST NOT leak into the new one.
        if not dynamic_workflow_step:
            self._update_workspace_scope(skill)

        if skill.metadata.kind == "orchestrator":
            self._active_orchestrator = skill
            self._start_orchestrator_workflow(skill)
        elif self._workflow_state.get("orchestrator"):
            orchestrator = self.registry.get(
                str(self._workflow_state.get("orchestrator") or "")
            )
            if orchestrator is not None and orchestrator.metadata.kind == "orchestrator":
                self._active_orchestrator = orchestrator
            self._mark_workflow_step_in_progress(skill.name)

        logger.info(f"Activated skill: {skill_name}")
        # Track workflow-step activations by semantic stage ID. Legacy
        # ordinal names remain accepted as aliases at API boundaries, but
        # executor state should not depend on ordinal aliases.
        if incoming_is_workflow_step:
            stage_order = self.workflow_stage_order(stage_id)
            if self._rollback_watch and self._rollback_watch["stage_id"] != stage_id:
                self._resolve_rollback_watch(final=True)
            # An existing watch for this same stage must survive, or edits made
            # earlier in the visit would be fingerprinted away as "no change".
            if stage_order is not None and self._rollback_watch is None:
                downstream = {
                    s for s in self._activated_stages
                    if (self.workflow_stage_order(s) or 0) > stage_order
                }
                has_completed_downstream = downstream or any(
                    isinstance(step.get("order"), int)
                    and step["order"] > stage_order
                    and (step.get("status") != "todo" or step.get("result"))
                    for step in self._workflow_state.get("steps", [])
                )
                if has_completed_downstream:
                    fingerprint = self._workspace_fingerprint()
                    self._rollback_watch = {
                        "stage_id": stage_id,
                        "stage_order": stage_order,
                        "fingerprint": fingerprint,
                    }
                    if fingerprint is None:
                        self._resolve_rollback_watch(final=True)
                    else:
                        logger.info(
                            f"Workflow revisit of {stage_id}: downstream stage state "
                            "retained pending a workspace change"
                        )
                        self._bump_completion_validation_generation(
                            f"workflow revisit of {stage_id}"
                        )
            self._activated_stages.add(stage_id)
            self._stage_revisit_counts.setdefault(stage_id, 0)
            resource_skill = self._resource_skill_for(skill)
            self._last_skill_path = resource_skill.path
            # Only update the cross-skill guard's "active pipeline" hint
            # when this workflow step is actually part of a master pipeline.
            # We detect that via ``skill.path.name != skill.name``:
            #   • stage sub-skills inherit their master's directory as
            #     ``path`` (so ``path.name`` == master name != stage name);
            #   • standalone legacy aliases have ``path.name`` == own name
            #     and don't belong to any pipeline.
            # Setting the guard for standalone skills would falsely treat
            # every standalone legacy alias as its own incompatible
            # family, blocking the next standalone activation.
            orchestrator = self.get_active_orchestrator()
            if dynamic_workflow_step and orchestrator is not None:
                self._last_master_skill_path = orchestrator.path
                self._last_skill_family_key = self._family_key_for(orchestrator)
            elif incoming_has_pipeline:
                self._last_master_skill_path = resource_skill.path
                self._last_skill_family_key = self._family_key_for(skill)
            else:
                self._last_master_skill_path = None
                self._last_skill_family_key = None
            # Continuation support: if this is the first workflow stage
            # activated and its order is > 1, assume all earlier stages
            # were completed in a previous run.  This prevents
            # get_unvisited_stages() from forcing the agent back to
            # stages whose work already exists on disk.
            # Guard: only auto-mark if there's evidence of prior work
            # (workspace with goal.md exists). Without this guard, the
            # agent can skip critical early stages by jumping directly
            # to a later stage.
            if (
                stage_order is not None
                and stage_order > 1
                and len(self._activated_stages) == 1
                and (
                    self._workflow_state.get("orchestrator") != "auto-research"
                    or self._is_framework_pipeline_resume()
                )
            ):
                # Use persistent workspace resolution — checks in-memory
                # cache, on-disk .active_workspace, then falls back to
                # glob + slug/goal heuristic. Result is cached so this
                # is fast on all subsequent calls.
                _resolved = self._resolve_task_workspace()
                _has_prior_work = _resolved is not None

                if _has_prior_work:
                    for s_obj in self._workflow_step_skills_for_current_family():
                        s = self.workflow_stage_id(s_obj)
                        s_order = self.workflow_stage_order(s)
                        if s_order is not None and s_order < stage_order:
                            self._activated_stages.add(s)
                    if len(self._activated_stages) > 1:
                        logger.info(
                            f"Continuation detected: first workflow step is {stage_id} "
                            f"(order {stage_order}), pre-marking {len(self._activated_stages) - 1} "
                            f"earlier stages as visited"
                        )
                else:
                    logger.info(
                        f"First workflow step is {stage_id} (order {stage_order}) but no prior "
                        f"workspace found — NOT marking earlier stages as visited"
                    )
        else:
            # Master skill activation. Refresh the
            # cross-skill guard's notion of the active pipeline so the
            # first workflow step activated under this master isn't
            # rejected as belonging to a "different family". Without
            # this, switching between master skills mid-session (e.g.
            # ``activate_skill("auto-research")`` after working on
            # ``deep-research``'s stages) would be blocked by the
            # guard above on the next workflow-step activation.
            self._last_master_skill_path = self._resource_skill_for(skill).path
            self._last_skill_family_key = self._family_key_for(skill)
        # Mark this skill as loaded so subsequent ``is_skill_loaded``
        # checks (and any sub-skill that ``requires:`` it) see it as
        # already in session. This MUST happen after the main activation
        # path so partial failures above leave the loaded-set untouched.
        self._loaded_skills_session.add(skill_name)
        # Persist stage/workflow state (covers the stage add above plus any
        # orchestrator-start / in-progress marking done earlier in this call)
        # so a restarted process can resume the pipeline mid-task.
        self._save_workflow_state()
        own_context = skill.get_full_context(include_references=False)
        if prereq_context:
            return prereq_context + own_context
        return own_context

    def _start_orchestrator_workflow(self, skill: Skill) -> None:
        """Initialise generic workflow state from an orchestrator skill."""
        existing = self._workflow_state
        if existing.get("orchestrator") == skill.name and existing.get("steps"):
            existing_steps = existing.get("steps") or []
            current_by_skill = {
                self._canonical_skill_name(str(step.get("skill") or "")): step
                for step in existing_steps
                if isinstance(step, dict) and step.get("skill")
            }
            desired_skills = {
                self._canonical_skill_name(step.skill)
                for step in skill.metadata.steps
            }
            reconciled: List[Dict[str, Any]] = []
            added: List[str] = []
            for index, step in enumerate(skill.metadata.steps, start=1):
                canonical = self._canonical_skill_name(step.skill)
                prior = current_by_skill.get(canonical)
                if prior is None:
                    state_step: Dict[str, Any] = {
                        "id": step.id or step.skill,
                        "skill": step.skill,
                        "description": step.description or step.skill.replace("-", " "),
                        "status": "todo",
                        "result": "",
                        "order": index,
                        "origin": "canonical",
                    }
                    added.append(step.skill)
                else:
                    state_step = dict(prior)
                    state_step["id"] = step.id or step.skill
                    state_step["skill"] = step.skill
                    state_step["description"] = (
                        step.description
                        or str(prior.get("description") or "")
                        or step.skill.replace("-", " ")
                    )
                    state_step["order"] = index
                    state_step.setdefault("status", "todo")
                    state_step.setdefault("result", "")
                    state_step["origin"] = "canonical"
                if step.required:
                    state_step["required"] = step.required
                else:
                    state_step.pop("required", None)
                reconciled.append(state_step)

            extras: List[Dict[str, Any]] = []
            retired: List[Dict[str, Any]] = []
            for raw_step in existing_steps:
                if not isinstance(raw_step, dict):
                    continue
                step_name = str(raw_step.get("skill") or "")
                if self._canonical_skill_name(step_name) in desired_skills:
                    continue
                step = dict(raw_step)
                registered = self.registry.get(step_name) if step_name else None
                same_parent = bool(
                    registered
                    and self._canonical_skill_name(
                        str(registered.metadata.parent_skill or "")
                    ) == self._canonical_skill_name(skill.name)
                )
                origin = step.get("origin")
                if origin == "dynamic" or origin not in {"canonical", "dynamic"}:
                    # Older persisted workflows predate origin tracking, so an
                    # extra row may be a user-inserted step or a removed
                    # canonical step. Preserve ambiguous legacy rows rather
                    # than silently deleting user workflow state.
                    step["origin"] = (
                        "dynamic" if origin == "dynamic" else "legacy_unclassified"
                    )
                    extras.append(step)
                elif registered and not same_parent:
                    step["origin"] = "dynamic"
                    extras.append(step)
                else:
                    step["retired"] = True
                    retired.append(step)
            for offset, step in enumerate(extras, start=len(reconciled) + 1):
                step["order"] = offset
                reconciled.append(step)

            retired_history = [
                dict(step) for step in existing.get("retired_steps", [])
                if isinstance(step, dict)
            ]
            retired_keys = {
                (str(step.get("skill") or ""), str(step.get("result") or ""))
                for step in retired_history
            }
            for step in retired:
                key = (str(step.get("skill") or ""), str(step.get("result") or ""))
                if key not in retired_keys:
                    retired_history.append(step)
                    retired_keys.add(key)
                retired_id = self._canonical_skill_name(str(step.get("skill") or ""))
                self._activated_stages.discard(retired_id)
                self._skipped_stages.discard(retired_id)
                self._skip_reasons.pop(retired_id, None)

            if reconciled != existing_steps:
                existing["steps"] = reconciled
                if retired_history:
                    existing["retired_steps"] = retired_history
                self._save_workflow_state()
                logger.info(
                    f"Reconciled orchestrator workflow '{skill.name}' with "
                    f"current definition; added={added or 'none'}, "
                    f"preserved_dynamic={len(extras)}, retired={len(retired)}"
                )
            return
        steps: List[Dict[str, Any]] = []
        for index, step in enumerate(skill.metadata.steps, start=1):
            state_step: Dict[str, Any] = {
                "id": step.id or step.skill,
                "skill": step.skill,
                "description": step.description or step.skill.replace("-", " "),
                "status": "todo",
                "result": "",
                "order": index,
                "origin": "canonical",
            }
            if step.required:
                state_step["required"] = step.required
            steps.append(state_step)
        self._workflow_states_by_ws[self._current_workspace_key] = {
            "orchestrator": skill.name,
            "steps": steps,
        }
        logger.info(
            f"Started orchestrator workflow '{skill.name}' with {len(steps)} step(s)"
        )

    def _mark_workflow_step_in_progress(self, skill_name: str) -> None:
        canonical = self._canonical_skill_name(skill_name)
        for step in self._workflow_state.get("steps", []):
            if self._canonical_skill_name(str(step.get("skill", ""))) == canonical:
                step["status"] = "doing"
                step["result"] = ""
                return

    def _mark_workflow_step_done(self, skill_name: str, result: str = "") -> None:
        canonical = self._canonical_skill_name(skill_name)
        for step in self._workflow_state.get("steps", []):
            if self._canonical_skill_name(str(step.get("skill", ""))) == canonical:
                step["status"] = "done"
                if result:
                    step["result"] = result
                self._save_workflow_state()
                return

    def is_stage_in_current_scope(self, skill_name: str) -> bool:
        """Return whether a workflow step is in scope for the current task.

        A workspace workflow plan, or a skill's generic critical-stage script,
        may adapt a broad workflow to the current task. Stages outside the
        resulting set should not be suggested as autonomous next steps. If
        neither source resolves, all workflow steps remain in scope.
        """
        stage_id = self.workflow_stage_id(skill_name)
        if self.is_noncanonical_workflow_step(stage_id):
            return True
        if self.workflow_stage_order(stage_id) is None:
            return True
        critical_stage_ids = self._resolve_critical_stage_ids()
        if critical_stage_ids is None:
            return True
        return stage_id in critical_stage_ids

    def next_workflow_step(self) -> Optional[Dict[str, Any]]:
        """Return the next in-scope workflow step to suggest."""
        steps = self._workflow_state.get("steps") or []
        if not steps:
            return None

        def _in_scope(step: Dict[str, Any]) -> bool:
            skill_name = str(step.get("skill") or "").strip()
            return bool(skill_name and self.is_stage_in_current_scope(skill_name))

        doing = next(
            (
                step for step in steps
                if step.get("status") == "doing" and _in_scope(step)
            ),
            None,
        )
        if doing is not None:
            return doing

        return next(
            (
                step for step in steps
                if step.get("status") == "todo" and _in_scope(step)
            ),
            None,
        )

    def is_workflow_step_skill(self, skill_name: str) -> bool:
        """Return True when ``skill_name`` is an ordinary step in a workflow."""
        canonical = self._canonical_skill_name(skill_name)
        for step in self._workflow_state.get("steps", []):
            if self._canonical_skill_name(str(step.get("skill", ""))) == canonical:
                return True

        skill = self.registry.get(skill_name)
        return bool(
            skill
            and skill.metadata.parent_skill
            and skill.metadata.kind != "orchestrator"
        )

    def complete_workflow_step(self, skill_name: str, result: str = "") -> None:
        """Mark a workflow step complete, accepting aliases and canonical names."""
        self._mark_workflow_step_done(skill_name, result=result)
        if not self._workflow_state.get("steps"):
            self._mark_direct_workflow_stage_complete(skill_name)
        else:
            self._completed_stages.add(self.workflow_stage_id(skill_name))
            self._save_workflow_state()

    def update_workflow(
        self,
        *,
        done: Optional[List[str]] = None,
        skipped: Optional[List[str]] = None,
        inserted: Optional[List[Dict[str, Any]]] = None,
        reason: str = "",
    ) -> Dict[str, Any]:
        """Update generic orchestrator workflow state."""
        state = self._workflow_state
        if not state.get("orchestrator"):
            return {"ok": False, "message": "No orchestrator workflow is active."}

        step_by_skill = {
            self._canonical_skill_name(str(step.get("skill", ""))): step
            for step in state.get("steps", [])
        }
        changed: List[str] = []
        rejected_done: List[str] = []
        rejected_validation: dict[str, str] = {}
        protected_stage_ids = {
            self.workflow_stage_id(skill)
            for skill in [self._active_skill, *self._suspended_skill_stack]
            if skill is not None and self.is_workflow_step_skill(skill.name)
        }
        for name in done or []:
            step = step_by_skill.get(self._canonical_skill_name(name))
            if not step or step.get("status") == "done":
                continue
            stage_id = self.workflow_stage_id(str(step.get("skill") or name))
            if stage_id not in self._activated_stages or stage_id in protected_stage_ids:
                rejected_done.append(str(step.get("skill") or name))
        if rejected_done:
            return {
                "ok": False,
                "changed": [],
                "rejected_done": rejected_done,
                "message": (
                    "Cannot mark unvisited or active workflow step(s) done: "
                    + ", ".join(rejected_done)
                    + ". Complete and deactivate them first, or use "
                    "mark_stages_completed with evidence for prior work."
                ),
                "state": state,
            }
        for name in done or []:
            step = step_by_skill.get(self._canonical_skill_name(name))
            if not step or step.get("status") == "done":
                continue
            validator = getattr(self, "validate_stage_completion", None)
            if callable(validator):
                validation_issue = validator(str(step.get("skill") or name))
                if validation_issue:
                    rejected_validation[str(step.get("skill") or name)] = str(
                        validation_issue
                    )
        if rejected_validation:
            validation_details = " ".join(
                f"{name}: {message}"
                for name, message in rejected_validation.items()
            )
            return {
                "ok": False,
                "changed": [],
                "rejected_done": [],
                "rejected_validation": rejected_validation,
                "message": (
                    "Completion validation rejected workflow step(s); they "
                    f"remain pending. {validation_details}"
                ),
                "state": state,
            }
        for name in done or []:
            step = step_by_skill.get(self._canonical_skill_name(name))
            if step:
                stage_id = self.workflow_stage_id(str(step.get("skill") or name))
                step["status"] = "done"
                if reason:
                    step["result"] = reason
                skill_name = str(step.get("skill") or "")
                skill = self.registry.get(skill_name)
                if skill and self.is_workflow_step_skill(skill.name):
                    self._activated_stages.add(self.workflow_stage_id(skill))
                changed.append(f"done:{step['skill']}")
        for name in skipped or []:
            step = step_by_skill.get(self._canonical_skill_name(name))
            if step:
                skill_name = str(step.get("skill") or "")
                if self.registry.get(skill_name):
                    self.skip_stages([skill_name], reason)
                    if self._tracking_name_for_input(skill_name) not in self._skipped_stages:
                        # The critical-stage guard refused this skip. Writing the
                        # row anyway would let the pipeline advance past a stage
                        # the workflow never agreed to skip.
                        continue
                step["status"] = "skipped"
                step["result"] = reason
                changed.append(f"skipped:{step['skill']}")
        for raw in inserted or []:
            skill_name = str(raw.get("skill") or "").strip()
            if not skill_name:
                continue
            canonical = self._canonical_skill_name(skill_name)
            if canonical in step_by_skill:
                continue
            requested_status = str(raw.get("status") or "todo")
            if requested_status == "done":
                requested_status = "todo"
            new_step: Dict[str, Any] = {
                "id": str(raw.get("id") or canonical),
                "skill": canonical,
                "description": str(raw.get("description") or canonical.replace("-", " ")),
                "status": requested_status,
                "result": "",
                "order": len(state.get("steps", [])) + 1,
                "origin": "dynamic",
            }
            if raw.get("required") is not None:
                new_step["required"] = str(raw.get("required"))
            state.setdefault("steps", []).append(new_step)
            step_by_skill[canonical] = new_step
            if requested_status == "skipped":
                # Route through the guard so an inserted row cannot skip a
                # critical stage that skip_stages would refuse.
                if self.registry.get(canonical):
                    self.skip_stages([canonical], reason)
                    if self._tracking_name_for_input(canonical) not in self._skipped_stages:
                        new_step["status"] = "todo"
                else:
                    self._skipped_stages.add(canonical)
                    self._skip_reasons[canonical] = reason
            changed.append(f"inserted:{canonical}")
        if changed:
            self._bump_completion_validation_generation("workflow state updated")
        return {
            "ok": True,
            "changed": changed,
            "rejected_done": [],
            "message": "",
            "state": state,
        }

    _FINGERPRINT_SKIP_DIRS = {
        ".git", "__pycache__", "logs", "tmp", "subagents", "tool_results",
        "subagent_reports", "agent-logs", "node_modules", ".venv",
    }

    def _workspace_fingerprint(self) -> Optional[str]:
        """Hash the workspace's file sizes and mtimes, or ``None`` if unbound.

        Dot-entries are skipped: the framework's own bookkeeping (notably
        ``.workflow_state.json``) lives there and would otherwise register as
        a content change on every save.
        """
        root = self.get_active_workspace_path()
        if not root or not os.path.isdir(root):
            return None
        orchestrator = self._active_orchestrator
        metadata = getattr(orchestrator, "metadata", None)
        ignore_paths = list(
            getattr(metadata, "workflow_fingerprint_ignore_paths", []) or []
        )
        json_ignores = dict(
            getattr(
                metadata,
                "workflow_fingerprint_ignore_json_fields",
                {},
            )
            or {}
        )
        digest = hashlib.sha256()
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames
                if not d.startswith(".") and d not in self._FINGERPRINT_SKIP_DIRS
            )
            for name in sorted(filenames):
                if name.startswith("."):
                    continue
                path = os.path.join(dirpath, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                rel = os.path.relpath(path, root).replace(os.sep, "/")
                if any(fnmatch.fnmatch(rel, pattern) for pattern in ignore_paths):
                    continue
                ignored_fields = json_ignores.get(rel)
                if ignored_fields:
                    try:
                        payload = json.loads(Path(path).read_text(encoding="utf-8"))
                        for dotted_field in ignored_fields:
                            parent = payload
                            parts = dotted_field.split(".")
                            for part in parts[:-1]:
                                if not isinstance(parent, dict):
                                    break
                                parent = parent.get(part)
                            else:
                                if isinstance(parent, dict):
                                    parent.pop(parts[-1], None)
                        canonical = json.dumps(
                            payload,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                        digest.update(f"{rel}:json:{canonical}\n".encode())
                        continue
                    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                        pass
                digest.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode())
        return digest.hexdigest()

    def _resolve_rollback_watch(self, *, final: bool = False) -> None:
        """Discard downstream stage state if the revisited stage changed anything.

        Without ``final`` an unchanged workspace leaves the watch armed, so
        this stays safe to call repeatedly while the revisit is still open.
        """
        watch = self._rollback_watch
        if not watch:
            return
        stage_id = watch["stage_id"]
        stage_order = watch["stage_order"]
        current = self._workspace_fingerprint()
        # An unreadable workspace cannot prove the revisit changed nothing.
        if current is not None and current == watch["fingerprint"]:
            if final:
                self._rollback_watch = None
                logger.info(
                    f"Workflow revisit of {stage_id} changed nothing; downstream "
                    "stage state kept"
                )
            return

        self._rollback_watch = None
        downstream = {
            s for s in self._activated_stages
            if (self.workflow_stage_order(s) or 0) > stage_order
        }
        if downstream:
            self._activated_stages.difference_update(downstream)
            self._completed_stages.difference_update(downstream)
            self._skipped_stages.difference_update(
                s for s in self._skipped_stages
                if (self.workflow_stage_order(s) or 0) > stage_order
            )
            for s in list(self._skip_reasons):
                if (self.workflow_stage_order(s) or 0) > stage_order:
                    self._skip_reasons.pop(s, None)
            logger.info(
                f"Workflow rollback to {stage_id}: invalidated downstream "
                f"stage visit state {sorted(downstream)}"
            )
        status_changed = False
        for step in self._workflow_state.get("steps", []):
            order = step.get("order")
            if isinstance(order, int) and order > stage_order:
                if step.get("status") != "todo" or step.get("result"):
                    step["status"] = "todo"
                    step["result"] = ""
                    status_changed = True
        if downstream or status_changed:
            self._bump_completion_validation_generation(
                f"workflow rollback to {stage_id}"
            )

    def _active_workflow_step_index(self, steps: List[Dict[str, Any]]) -> Optional[int]:
        """Index of the active skill's own workflow step, if it is one.

        Returns ``None`` for the orchestrator itself, whose completion legitimately
        depends on every step.
        """
        active = self.get_active_skill()
        active_name = getattr(active, "name", "") if active else ""
        if not active_name:
            return None
        tracked = self._tracking_name_for_input(active_name)
        for idx, step in enumerate(steps):
            if self._tracking_name_for_input(step.get("skill", "")) == tracked:
                return idx
        return None

    def get_active_workflow_context(self, *, include_upcoming: bool = True) -> str:
        """Return dynamic context for the active orchestrator workflow.

        Set ``include_upcoming`` to ``False`` to trim the block to the step
        being worked on and the ones before it. Later steps are pending by
        definition while the current step is still open, so surfacing them is
        misleading whenever the reader is judging that single step.
        """
        state = self._workflow_state
        orchestrator = state.get("orchestrator")
        steps = state.get("steps") or []
        if not orchestrator or not steps:
            return ""

        cutoff: Optional[int] = None
        if not include_upcoming:
            cutoff = self._active_workflow_step_index(steps)

        lines = [
            "## Active Orchestrator Workflow",
            f"orchestrator: {orchestrator}",
            "",
            "These are ordinary skills, not legacy substages. Follow the suggested order when useful, but adapt it to the user's actual request.",
            "You may skip irrelevant steps or insert a missing skill using update_workflow_steps, especially for follow-up edits to an existing project.",
            "",
            "Workflow steps:",
        ]
        for idx, step in enumerate(steps, start=1):
            if cutoff is not None and idx - 1 > cutoff:
                break
            status = step.get("status", "todo")
            skill_name = step.get("skill", "")
            desc = step.get("description") or skill_name
            result = step.get("result")
            line = f"- {idx}. [{status}] {skill_name}: {desc}"
            if result:
                line += f" -> {result}"
            lines.append(line)

        next_step = self.next_workflow_step() if include_upcoming else None
        if next_step:
            lines.extend(
                [
                    "",
                    f"Suggested next skill: activate_skill('{next_step.get('skill')}')",
                    "If an earlier todo step is out of scope for the user's current request, call update_workflow_steps to skip it with a reason.",
                ]
            )
        return "\n".join(lines)

    def get_active_workflow_status(self) -> Dict[str, Any]:
        """Return structured status for UI/event consumers.

        This mirrors ``get_active_workflow_context()`` without making the
        prompt-oriented text block the renderer contract.
        """

        state = self._workflow_state
        orchestrator = state.get("orchestrator")
        raw_steps = state.get("steps") or []
        if not orchestrator or not raw_steps:
            return self._direct_execution_workflow_status()

        steps: List[Dict[str, Any]] = []
        for idx, step in enumerate(raw_steps, start=1):
            skill_name = str(step.get("skill") or "")
            description = str(step.get("description") or skill_name)
            status = str(step.get("status") or "todo")
            entry: Dict[str, Any] = {
                "id": str(idx),
                "step_id": str(step.get("id") or skill_name or idx),
                "skill": skill_name,
                "status": status,
                "label": description,
                "description": description,
                "required": step.get("required"),
            }
            result = step.get("result")
            if result:
                entry["result"] = str(result)
            steps.append(entry)

        complete = sum(
            1 for step in steps
            if str(step.get("status") or "").lower() in {"done", "skipped", "skip"}
        )
        next_step = self.next_workflow_step()
        orchestrator_skill = self.registry.get(str(orchestrator))
        plan_projection = (
            getattr(orchestrator_skill.metadata, "plan_projection", None)
            if orchestrator_skill is not None
            else None
        )
        workflow_plan = self._load_workflow_plan()
        return {
            "workflow": {
                "id": str(orchestrator),
                "goal": str(orchestrator),
                "kind": "orchestrator",
                "plan_projection": plan_projection,
                "planned_stages": workflow_plan,
            },
            "steps": steps,
            "progress": {
                "completed": complete,
                "total": len(steps),
                "label": f"{complete}/{len(steps)} workflow steps",
            },
            "next_step": dict(next_step) if next_step else None,
        }

    def _direct_execution_workflow_status(self) -> Dict[str, Any]:
        """Project an explicit direct-stage plan onto its parent workflow.

        Delegated jobs may intentionally activate workflow stages directly
        instead of activating the orchestrator. In that mode there are no
        durable workflow rows, but ``workflow_plan.json`` still names the
        in-scope stages and parent metadata supplies canonical order/labels.
        """
        planned = self._load_workflow_plan()
        master = self.get_master_skill_metadata()
        if planned and (not master or master.kind != "orchestrator"):
            parent_names = {
                skill.metadata.parent_skill
                for name in planned
                if (skill := self.registry.get(name)) is not None
                and skill.metadata.parent_skill
            }
            if len(parent_names) == 1:
                parent = self.registry.get(next(iter(parent_names)))
                master = parent.metadata if parent is not None else None
        if not planned or not master or master.kind != "orchestrator":
            return {}

        canonical = [
            (
                self.workflow_stage_id(step.skill),
                str(step.id or step.skill),
                str(step.description or step.skill),
                step.required,
            )
            for step in master.steps
            if step.skill
        ]
        canonical_ids = [stage_id for stage_id, _, _, _ in canonical]
        planned_ids = [self.workflow_stage_id(name) for name in planned]
        if not canonical_ids or any(stage_id not in canonical_ids for stage_id in planned_ids):
            return {}

        completed_stages = set(self._completed_stages)
        active = self.get_active_skill()
        active_id = self.workflow_stage_id(active) if active else ""
        skipped = self.get_skipped_stages()
        steps: List[Dict[str, Any]] = []
        for index, (stage_id, step_id, description, required) in enumerate(canonical):
            if stage_id == active_id:
                status = "doing"
            elif stage_id in completed_stages:
                status = "done"
            elif stage_id in skipped:
                status = "skipped"
            else:
                status = "todo"
            steps.append({
                "id": str(index + 1),
                "step_id": step_id,
                "skill": stage_id,
                "status": status,
                "label": description,
                "description": description,
                "required": required,
            })

        completed = sum(
            step["status"] in {"done", "skipped"} for step in steps
        )
        return {
            "workflow": {
                "id": str(master.name),
                "goal": str(master.name),
                "kind": "orchestrator",
                # A delegated subset has its own scoped plan; never replace it
                # with every row from the parent orchestrator.
                "plan_projection": None,
            },
            "steps": steps,
            "progress": {
                "completed": completed,
                "total": len(steps),
                "label": f"{completed}/{len(steps)} workflow steps",
            },
            "next_step": next(
                (
                    dict(step) for step in steps
                    if step["status"] == "todo" and step["skill"] in planned_ids
                ),
                None,
            ),
        }

    def _mark_direct_workflow_stage_complete(self, skill_name: str) -> None:
        """Persist direct-stage completion in framework workflow state."""
        data = self._load_workflow_plan_data()
        planned = data["planned_stages"] if data is not None else None
        stage_id = self.workflow_stage_id(skill_name)
        if not planned or stage_id not in planned:
            return
        if stage_id in self._completed_stages:
            return
        self._completed_stages.add(stage_id)
        self._save_workflow_state()

    def _stage_ids_for_legacy_prefixes(self, prefixes: set[str]) -> set[str]:
        """Map legacy numeric stage prefixes to semantic workflow stage IDs."""
        stage_ids: set[str] = set()
        for prefix in prefixes:
            if not re.match(r"^\d{2}$", str(prefix)):
                continue
            step = self._workflow_step_for_order(int(prefix))
            if step and step.get("skill"):
                stage_ids.add(str(step["skill"]))
                continue
            # Fallback for legacy ordinal stage aliases when no orchestrator
            # workflow state exists.
            for skill_name in self.registry.list_skills():
                skill = self.registry.get(skill_name)
                tracking = self.stage_tracking_name(skill or skill_name)
                if tracking.startswith(f"{prefix}-"):
                    stage_ids.add(self.workflow_stage_id(skill or skill_name))
        return stage_ids

    def mark_stages_completed(
        self, stage_names: list[str], evidence: str = ""
    ) -> list[str]:
        """Mark stages as already-completed in a previous session.

        Used for the resume case: when the agent has inspected the
        workspace (typically via a sub-agent) and judged that some
        stages were finished by an earlier process, it calls this to
        seed ``_activated_stages`` so the stage-ordering gate doesn't
        block subsequent activations of later stages.

        For auto-research, the framework must also have classified the task as
        ``pipeline_resume``, and restoration must occur before the first child
        stage is activated. Other orchestrators retain the generic behavior.

        Unknown names and names that are already activated are
        ignored. Names that were previously ``skip_stages``-skipped
        are NOT moved — caller must use ``unskip_stages`` first if
        the intent is to reverse a prior skip.

        Args:
            stage_names: Semantic workflow skill names already completed.
                Legacy aliases are accepted at the boundary.
                (for example, ``research-topic-init``).
            evidence: Human-readable note describing what the agent
                saw in the workspace that justified marking these
                stages as done. Logged for audit.

        Returns:
            List of names actually newly-marked (excluding unknowns,
            already-activated, currently-skipped, and stages outside the
            current task's critical-stage scope).
        """
        self._last_mark_stages_policy_failure = ""
        restores_auto_research = (
            self._workflow_state.get("orchestrator") == "auto-research"
            or any(
                getattr(
                    getattr(self.registry.get(name), "metadata", None),
                    "parent_skill",
                    None,
                )
                == "auto-research"
                for name in stage_names
            )
        )
        if restores_auto_research:
            active = self.get_active_skill()
            active_is_stage = bool(
                active is not None and self.is_workflow_step_skill(active.name)
            )
            if not self._is_framework_pipeline_resume():
                self._last_mark_stages_policy_failure = (
                    "auto-research stages can be restored only when the framework "
                    "classified the current task as a pipeline resume. This is a "
                    "new run, so execute each stage through activate, completion "
                    "validation, and deactivate instead of marking stages complete."
                )
                return []
            if active_is_stage:
                self._last_mark_stages_policy_failure = (
                    f"auto-research stage '{active.name}' is already active. Historical "
                    "stage restoration must happen before entering the first resumed "
                    "stage; complete and deactivate the active stage normally."
                )
                return []

        newly_marked: list[str] = []
        rejected_skipped: list[str] = []
        ignored_noncritical: list[str] = []
        validation_failures: dict[str, str] = {}
        self._last_mark_stages_validation_failures = validation_failures
        critical_stage_ids = self._resolve_critical_stage_ids()
        for raw_name in stage_names:
            skill = self.registry.get(raw_name)
            name = self.workflow_stage_id(skill or raw_name)
            workflow_step = next(
                (
                    step
                    for step in self._workflow_state.get("steps", [])
                    if self._canonical_skill_name(str(step.get("skill") or ""))
                    == self._canonical_skill_name(name)
                ),
                None,
            )
            if not skill and workflow_step is None:
                logger.debug(f"mark_stages_completed: unknown stage '{raw_name}' ignored")
                continue
            if self.workflow_stage_order(name) is None:
                logger.debug(
                    f"mark_stages_completed: '{name}' is not a workflow stage — ignored"
                )
                continue
            noncanonical = bool(
                workflow_step and workflow_step.get("origin") != "canonical"
            )
            if (
                critical_stage_ids is not None
                and name not in critical_stage_ids
                and not noncanonical
            ):
                ignored_noncritical.append(name)
                continue
            if name in self._completed_stages:
                continue
            if name in self._skipped_stages:
                # The stage was explicitly skipped earlier in this
                # session and the caller now wants to mark it
                # completed. Refuse silently here — the caller must
                # call ``unskip_stages`` first to make the intent
                # explicit. This avoids hiding a genuine state
                # conflict (skip vs complete) behind an automatic
                # rewrite.
                rejected_skipped.append(name)
                continue
            validator = getattr(self, "validate_stage_completion", None)
            if callable(validator):
                validation_issue = validator(name)
                if validation_issue:
                    validation_failures[name] = str(validation_issue)
                    continue
            self._activated_stages.add(name)
            self._completed_stages.add(name)
            self._mark_workflow_step_done(name, result=evidence)
            newly_marked.append(name)
        if newly_marked:
            self._save_workflow_state()
            logger.info(
                f"Marked {len(newly_marked)} stage(s) as completed from prior "
                f"session: {newly_marked}"
                + (f" — evidence: {evidence}" if evidence else "")
            )
            self._bump_completion_validation_generation(
                "workflow stages marked completed"
            )
        if rejected_skipped:
            logger.warning(
                f"mark_stages_completed: refused to mark previously-skipped "
                f"stages — call unskip_stages first to reverse the skip: "
                f"{rejected_skipped}"
            )
        if ignored_noncritical:
            logger.info(
                "mark_stages_completed: ignored non-critical stage(s) for "
                f"the active task type: {ignored_noncritical}"
            )
        if validation_failures:
            logger.warning(
                "mark_stages_completed: completion validation rejected stage(s): "
                f"{sorted(validation_failures)}"
            )
        return newly_marked

    def skip_stages(self, stage_names: list[str], reason: str = "") -> list[str]:
        """Mark stages as explicitly skipped (partial execution).

        Skipped stages are treated as visited by ``get_unvisited_stages()``
        and ``get_critical_unvisited_stages()``, so they no longer block
        task completion.  This is used when the user's request is narrow
        and does not require the full pipeline.

        Args:
            stage_names: Workflow stage skill names to skip. Legacy
                ordinal aliases are accepted at the boundary.
            reason: Human-readable explanation for why these stages are being skipped.

        Returns:
            List of stage names that were actually newly skipped (ignoring
            stages already activated, already skipped, or REJECTED because
            they are required by ``workflow_plan.json`` or the active skill's
            generic critical-stage policy). Caller can detect rejections by
            comparing the input to the returned list combined with
            :meth:`get_critical_blocked_skips` (kept on the executor as
            ``self._last_skip_blocked``).
        """
        # Compute the explicit required-stage set once. Workflow-plan stages,
        # or IDs returned by a generic critical-stage script, are binding for
        # the current task — the agent cannot bypass them via skip_stages.
        # When neither source resolves, no critical-stage protection is
        # enforced (preserves behavior for unplanned generic workflows).
        critical_stage_ids = self._resolve_critical_stage_ids()
        paper_type_pending = False
        try:
            data = self._run_critical_stages_script()
            paper_type_pending = (
                isinstance(data, dict)
                and data.get("paper_type_status") in {"missing", "workspace_missing"}
            )
        except Exception:
            paper_type_pending = False

        newly_skipped = []
        blocked_critical: list[tuple[str, str]] = []
        blocked_pending_type: list[str] = []
        for raw_name in stage_names:
            name = self._tracking_name_for_input(raw_name)
            if name in self._activated_stages:
                logger.debug(f"Stage '{name}' already activated — cannot skip")
                continue
            if name in self._skipped_stages:
                logger.debug(f"Stage '{name}' already skipped")
                continue
            if critical_stage_ids is not None and name in critical_stage_ids:
                if paper_type_pending and name != "research-topic-init":
                    logger.warning(
                        f"skip_stages: deferring skip decision for '{name}' "
                        "because .paper_type has not been written by "
                        "research-topic-init yet. Reason agent gave: "
                        f"{reason!r}"
                    )
                    blocked_pending_type.append(name)
                else:
                    logger.warning(
                        f"skip_stages: refusing to skip critical stage '{name}' "
                        f"(stage ID is in the resolved required-stage set "
                        f"{sorted(critical_stage_ids)}). Reason agent gave: "
                        f"{reason!r}"
                    )
                    blocked_critical.append((name, name))
                continue
            self._skipped_stages.add(name)
            self._skip_reasons[name] = (reason or "").strip()
            newly_skipped.append(name)
        # Stash the rejection list so the caller (SkipStagesTool) can
        # echo a clear error back to the agent in the same turn.
        self._last_skip_blocked = blocked_critical
        self._last_skip_paper_type_pending = blocked_pending_type
        if newly_skipped:
            logger.info(
                f"Skipped {len(newly_skipped)} stages: {newly_skipped}"
                + (f" — reason: {reason}" if reason else "")
            )
            self._bump_completion_validation_generation("workflow stages skipped")
        return newly_skipped

    def unskip_stages(self, stage_names: list[str], reason: str = "") -> list[str]:
        """Reverse a prior ``skip_stages`` call for the given stages.

        Used as the recovery path when ``activate_skill`` rejects a
        backward transition into a stage that was previously skipped.
        The agent must justify the reversal in ``reason`` so the audit
        log shows *why* the pipeline plan changed mid-run.

        Args:
            stage_names: Workflow stage names previously passed to
                ``skip_stages`` (e.g., ``['research-method-design']``).
            reason: Human-readable explanation for why the stage is
                being re-enabled. Logged at INFO level.

        Returns:
            Stage names that were actually unskipped (i.e., were in
            ``_skipped_stages`` at call time).
        """
        newly_unskipped = []
        for raw_name in stage_names:
            name = self._tracking_name_for_input(raw_name)
            if name in self._skipped_stages:
                self._skipped_stages.discard(name)
                self._skip_reasons.pop(name, None)
                newly_unskipped.append(name)
            else:
                logger.debug(f"Stage '{name}' was not skipped — nothing to unskip")
        if newly_unskipped:
            logger.info(
                f"Unskipped {len(newly_unskipped)} stages: {newly_unskipped}"
                + (f" — reason: {reason}" if reason else "")
            )
            self._bump_completion_validation_generation("workflow stages unskipped")
        return newly_unskipped

    def get_skipped_stages(self) -> set[str]:
        """Return the set of explicitly skipped stage names."""
        return set(self._skipped_stages)

    def get_skip_reason(self, stage_name: str) -> Optional[str]:
        """Return the reason that ``stage_name`` was skipped, or None.

        Returns ``None`` for stages that are not currently skipped.
        Returns an empty string for stages skipped without a reason.
        """
        stage_name = self._tracking_name_for_input(stage_name)
        if stage_name not in self._skipped_stages:
            return None
        return self._skip_reasons.get(stage_name, "")

    def get_unvisited_stages(self) -> list[str]:
        """Return workflow steps that are not yet done or skipped.

        Only considers steps that belong to the SAME parent workflow as the
        currently (or last) active skill.
        This prevents auto-research stages from being enforced when a
        different skill (or no skill) is active.

        **Resume protocol.** Durable workflow row status is authoritative when
        an orchestrator workflow exists; activation alone leaves a row
        ``doing`` and therefore unfinished. Without durable rows, this method
        falls back to stages activated in the current process or marked complete
        via :meth:`mark_stages_completed`. It deliberately does NOT
        treat the mere presence of ``completion_evidence`` files as
        proof of completion — a half-written ``main.tex`` would
        otherwise be misjudged as done. When resuming a prior task,
        the agent should call :meth:`get_evidence_hints`, read each
        existing artifact, judge its content, then call
        :meth:`mark_stages_completed` for the stages that are
        genuinely done.

        Returns an empty list if no matching stages exist or all are done/skipped.
        """
        blocked = self._activated_stages | self._skipped_stages
        workflow_rows = self._workflow_state.get("steps") or []
        if workflow_rows:
            return [
                self.workflow_stage_id(str(step.get("skill") or ""))
                for step in workflow_rows
                if step.get("skill")
                and str(step.get("status") or "todo").lower()
                not in {"done", "skipped"}
            ]

        planned = self._load_workflow_plan()
        if planned:
            completed = set(self._completed_stages)
            skipped = self.get_skipped_stages()
            active = self.get_active_skill()
            active_id = self.workflow_stage_id(active) if active else ""
            return [
                stage for stage in planned
                if stage not in completed
                and stage not in skipped
                and stage != active_id
            ]

        steps = self._workflow_step_skills_for_current_family()
        if not steps:
            return []
        stage_ids = [self.workflow_stage_id(step) for step in steps]
        return [stage for stage in stage_ids if stage not in blocked]

    def get_final_stage_id(self) -> Optional[str]:
        """Return the semantic ID of the final step for the active workflow."""
        workflow_rows = self._workflow_state.get("steps") or []
        if workflow_rows:
            final_item = max(
                (
                    (index, step)
                    for index, step in enumerate(workflow_rows)
                    if step.get("skill")
                ),
                key=lambda item: self._coerce_workflow_order(
                    item[1].get("order"), item[0] + 1
                ),
                default=None,
            )
            if final_item is not None:
                return self.workflow_stage_id(str(final_item[1].get("skill")))
        steps = self._workflow_step_skills_for_current_family()
        if not steps:
            return None
        ordered = sorted(
            ((self.workflow_stage_order(step) or 0, self.workflow_stage_id(step)) for step in steps),
            key=lambda item: item[0],
        )
        return ordered[-1][1] if ordered else None

    def get_final_stage_prefix(self) -> Optional[str]:
        """Deprecated compatibility wrapper returning the final legacy order.

        New code should use :meth:`get_final_stage_id`.
        """
        final_id = self.get_final_stage_id()
        if not final_id:
            return None
        order = self.workflow_stage_order(final_id)
        return f"{order:02d}" if order is not None else None
