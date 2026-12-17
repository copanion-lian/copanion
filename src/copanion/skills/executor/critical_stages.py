"""SkillExecutor · CriticalStagesMixin (verbatim method group; see executor/core.py)."""

from copanion.skills.executor._common import (
    glob, json, os, re, shutil, subprocess, sys, tempfile, time,
    Path, Any, Dict, List, Optional, TYPE_CHECKING, logger,
    Skill, SkillLoader, SkillRegistry, get_skill_registry, WorkspaceRegistry,
    _SESSION_WORKSPACE_KEY, WORKFLOW_PLAN_FILENAME,
    _PRIOR_OWN_WORKSPACE_STALENESS_SEC, _DEFAULT_WORKSPACE_FALLBACK_MAX_AGE_HOURS,
    _glob_fallback_max_age_hours, _safe_mtime, _slug_from_workspace_path,
)


class CriticalStagesMixin:
    def _stages_visited_by_evidence(self) -> set[str]:
        """Return names of stages whose ``completion_evidence`` files
        exist inside the current workspace.

        **This is a HINT, not a hard signal.** File existence alone
        cannot prove a stage is genuinely complete — the agent might
        have been interrupted mid-write, leaving a half-finished
        ``paper/main.tex`` or a ``results.jsonl`` with only a few of
        the planned rows. Hardcoded byte/row thresholds are brittle
        because the right minimum depends on the task (a survey paper
        vs. a benchmark paper want very different draft sizes).

        Therefore this method is **no longer consumed by**
        :meth:`get_unvisited_stages` to auto-mark stages as done.
        Instead it is exposed via :meth:`get_evidence_hints` so that
        an LLM agent following the "Resuming a Prior Task" protocol
        can see which evidence files exist on disk, read them, and
        make a content-aware judgement before calling
        :meth:`mark_stages_completed` explicitly.
        """
        workspace = self._current_workspace_path()
        if workspace is None:
            return set()
        visited: set[str] = set()
        # Iterate over workflow-step skills in the same family as the
        # currently-active skill. Public workflow IDs are semantic; old
        # ordinal aliases are accepted only at compatibility boundaries.
        steps = self._workflow_step_skills_for_current_family()
        if not steps:
            return set()
        for sub in steps:
            name = self.workflow_stage_id(sub)
            evidence = sub.metadata.completion_evidence
            if not evidence:
                continue
            for rel in evidence:
                pattern = str(workspace / rel)
                if glob.glob(pattern):
                    visited.add(name)
                    break
        return visited

    def get_evidence_hints(self) -> dict[str, list[dict]]:
        """Return per-stage evidence-file metadata for the active pipeline.

        For each workflow step in the current pipeline, list the
        ``completion_evidence`` paths that EXIST on disk along with
        their size and modification time. The agent uses this to
        decide which stages might already be done — but is required
        to read the file content and judge before calling
        :meth:`mark_stages_completed`.

        Shape::

            {
              "research-paper-draft": [
                {"path": "paper/main.tex", "size": 23468, "mtime": 1778..., "exists": True},
              ],
              "research-latex-export": [
                {"path": "deliverables/paper.pdf", "exists": False},
              ],
              ...
            }
        """
        workspace = self._current_workspace_path()
        if workspace is None:
            return {}
        steps = self._workflow_step_skills_for_current_family()
        if not steps:
            return {}
        hints: dict[str, list[dict]] = {}
        for sub in steps:
            name = self.workflow_stage_id(sub)
            evidence = sub.metadata.completion_evidence
            if not evidence:
                continue
            entries: list[dict] = []
            for rel in evidence:
                pattern = str(workspace / rel)
                matches = sorted(glob.glob(pattern))
                if not matches:
                    entries.append({"path": rel, "exists": False})
                    continue
                for match in matches:
                    try:
                        stat = os.stat(match)
                        entries.append({
                            "path": os.path.relpath(match, workspace),
                            "exists": True,
                            "size": stat.st_size,
                            "mtime": stat.st_mtime,
                        })
                    except OSError:
                        entries.append({"path": rel, "exists": False})
            hints[name] = entries
        return hints

    def _load_workflow_plan_data(self) -> Optional[Dict[str, Any]]:
        """Return a validated workflow-plan object or ``None``.

        Reads ``<workspace>/workflow_plan.json``. Expected shape:

            {"schema_version": 2,
             "planned_stages": ["research-topic-init", ...],
             "rationale": "why these stages are required"}

        The plan controls routing only. Completion state is owned by the
        framework and persisted separately in ``.workflow_state.json``. Every
        stage entry must be a string; malformed plans fail closed instead of
        silently reducing task scope.
        """
        workspace = self._current_workspace_path()
        if workspace is None:
            return None
        plan_file = workspace / WORKFLOW_PLAN_FILENAME
        if not plan_file.exists():
            return None
        try:
            data = json.loads(plan_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            logger.debug(f"Could not read {plan_file}: {e}")
            return None
        if not isinstance(data, dict):
            logger.warning(f"Invalid workflow plan object in {plan_file}")
            return None
        planned = data.get("planned_stages")
        if not isinstance(planned, list) or not all(
            isinstance(stage, (str, bytes)) for stage in planned
        ):
            logger.warning(f"Invalid planned_stages in {plan_file}; ignoring plan")
            return None
        validated = dict(data)
        validated["planned_stages"] = [
            self._tracking_name_for_input(str(s))
            for s in planned
        ]
        return validated

    def _load_workflow_plan(self) -> Optional[List[str]]:
        """Return validated ``planned_stages`` for the current workspace."""
        data = self._load_workflow_plan_data()
        return list(data["planned_stages"]) if data is not None else None

    def _run_critical_stages_script(self) -> "dict[str, Any] | None":
        """Run the active skill's critical-stage script, if configured."""
        import json as _json

        script_name = None
        skill_dir = None
        if self._active_skill:
            script_name = self._active_skill.metadata.critical_stages_script
            skill_dir = self._active_skill.path
        if not script_name:
            master_name = self._get_master_skill_name()
            if master_name:
                master = self.registry.get(master_name)
                if master and master.metadata.critical_stages_script:
                    script_name = master.metadata.critical_stages_script
                    skill_dir = master.path

        if not script_name and not self._active_skill and self._last_skill_path:
            for s in self.registry.list_skills():
                if self.is_legacy_stage_alias(s):
                    continue
                candidate = self.registry.get(s)
                if (
                    candidate
                    and candidate.metadata.critical_stages_script
                    and candidate.path == self._last_skill_path
                ):
                    script_name = candidate.metadata.critical_stages_script
                    skill_dir = candidate.path
                    break

        if not script_name or not skill_dir:
            return None

        script_path = skill_dir / "scripts" / script_name
        if not script_path.exists():
            logger.warning(f"critical_stages_script not found: {script_path}")
            return None

        log_dir = os.environ.get("FILE_BASE_PATH", "/tmp")
        try:
            sub_env = self._build_subprocess_env()
            ws = self._resolve_validator_workspace()
            self._bind_subprocess_workspace(sub_env, ws)
            result = subprocess.run(
                [sys.executable, str(script_path), log_dir],
                capture_output=True, text=True, timeout=30,
                cwd=str(skill_dir),
                env=sub_env,
            )
            if result.returncode != 0:
                logger.warning(
                    f"critical_stages_script failed (rc={result.returncode}): "
                    f"{result.stderr[:200]}"
                )
                return None
            return _json.loads(result.stdout.strip())
        except Exception as e:
            logger.warning(f"critical_stages_script error: {e}")
            return None

    def _resolve_critical_stage_ids(self) -> "set[str] | None":
        """Resolve required stages as semantic workflow stage IDs.

        A workspace ``workflow_plan.json`` is authoritative when present. This
        lets task-specific routing, scope checks, completion checks, and skip
        guards share the same stage selection without an adapter script.

        Skills that do not use a workflow plan may still provide a
        ``critical_stages_script`` as a generic extension point.

        Returns:
            A ``set`` of stage skill names (e.g.
            ``{"research-topic-init", "research-latex-export"}``)
            from the current workflow plan, or from a working
            ``critical_stages_script`` when no plan is available. Returns
            ``None`` when neither source resolves; callers then apply their
            generic fallback behavior.
        """
        planned = self._load_workflow_plan()
        if planned is not None:
            return {
                self.workflow_stage_id(stage_id)
                for stage_id in planned
                if str(stage_id).strip()
            }

        # Compatibility for older tests/extensions that monkeypatch the
        # legacy prefix resolver directly. Native code should emit
        # ``critical_stage_ids`` from the script instead.
        compat_resolver = getattr(self, "_resolve_critical_prefixes", None)
        if callable(compat_resolver):
            bound_func = getattr(compat_resolver, "__func__", None)
            if bound_func is not CriticalStagesMixin._resolve_critical_prefixes:
                prefixes = compat_resolver()
                if prefixes is None:
                    return None
                return self._stage_ids_for_legacy_prefixes({
                    str(prefix).zfill(2) for prefix in prefixes
                })

        data = self._run_critical_stages_script()
        if data is None:
            return None
        explicit_ids = {
            self.workflow_stage_id(str(stage_id))
            for stage_id in data.get("critical_stage_ids", [])
            if str(stage_id).strip()
        }
        legacy_prefixes = {
            str(prefix).zfill(2)
            for prefix in data.get("critical_prefixes", [])
            if str(prefix).strip()
        }
        resolved = explicit_ids | self._stage_ids_for_legacy_prefixes(legacy_prefixes)
        if not resolved:
            logger.warning(
                "critical_stages_script returned no usable stage ids; "
                "falling back to generic all-stages-critical behavior"
            )
            return None
        return resolved

    def _resolve_critical_prefixes(self) -> "set[str] | None":
        """Deprecated compatibility wrapper returning legacy prefixes."""
        data = self._run_critical_stages_script()
        if data is None:
            return None
        prefixes = {
            str(prefix).zfill(2)
            for prefix in data.get("critical_prefixes", [])
            if str(prefix).strip()
        }
        if prefixes:
            return prefixes
        ids = {
            self.workflow_stage_id(str(stage_id))
            for stage_id in data.get("critical_stage_ids", [])
            if str(stage_id).strip()
        }
        if not ids:
            logger.warning(
                "critical_stages_script returned no usable stage ids; "
                "falling back to generic all-stages-critical behavior"
            )
            return None
        return {
            f"{order:02d}"
            for stage_id in ids
            for order in [self.workflow_stage_order(stage_id)]
            if order is not None
        }

    def get_critical_unvisited_stages(self) -> list[str]:
        """Return unvisited stages required for skill completion.

        A workspace ``workflow_plan.json`` determines the required stage IDs
        when available. Otherwise, a configured ``critical_stages_script``
        may determine them. Scripts may still return legacy
        ``critical_prefixes`` for compatibility.

        When no script is configured, ALL unvisited stages are considered
        critical (generic fallback).

        Returns:
            List of unvisited stage names that are critical.
        """
        unvisited = self.get_unvisited_stages()
        if not unvisited:
            return []

        noncanonical_ids = {
            self.workflow_stage_id(str(step.get("skill") or ""))
            for step in self._workflow_state.get("steps", [])
            if self.is_noncanonical_workflow_step(str(step.get("skill") or ""))
        }
        critical_stage_ids = self._resolve_critical_stage_ids()
        if critical_stage_ids is None:
            # No plan or script selection — all unvisited stages are critical.
            filtered = unvisited
        else:
            filtered = [
                s for s in unvisited
                if (
                    self.workflow_stage_id(s) in critical_stage_ids
                    or self.workflow_stage_id(s) in noncanonical_ids
                )
            ]
            logger.debug(
                f"Required stage_ids={sorted(critical_stage_ids)}, "
                f"required_unvisited={filtered}"
            )

        # Interactive-only filter: stages whose metadata declares
        # ``requires_human_channel: true`` only do meaningful work when
        # a real human is reachable through the ``ask_human`` tool. In
        # non-interactive runs (no input function bound, BYPASS_APPROVALS
        # enabled, or no stdin TTY) forcing such a stage just stalls the
        # pipeline — the agent has no human to ask. Drop these stages
        # from the critical list so they don't block downstream stages.
        # The agent may still activate them voluntarily.
        if filtered and not self._has_human_channel():
            kept: list[str] = []
            dropped: list[str] = []
            for stage_name in filtered:
                skill = self.registry.get(stage_name)
                if skill and getattr(
                    skill.metadata, "requires_human_channel", False
                ):
                    dropped.append(stage_name)
                else:
                    kept.append(stage_name)
            if dropped:
                logger.info(
                    f"Non-interactive run: dropping interactive-only "
                    f"stage(s) from critical list: {dropped}"
                )
            filtered = kept

        return filtered

    def _has_human_channel(self) -> bool:
        """Return True if a real human is reachable via ``ask_human``.

        Used to decide whether interactive-only stages should be
        enforced as critical (they make no sense to require when no
        human will answer). Three signals are checked, in order:

        1. ``BYPASS_APPROVALS`` setting is True \u2192 no human (auto-approve).
        2. An ``ask_human_input_fn_var`` ContextVar is bound \u2192 human.
        3. Stdin is a real TTY \u2192 CLI human.

        Errors during detection are treated as "human present" so the
        framework defaults to the safer (more strict) behavior.
        """
        try:
            from copanion.utils.config import get_settings
            if get_settings().bypass_approvals:
                return False
        except Exception:
            pass
        try:
            from copanion.tools.human_ai_coo.ask_human import (
                ask_human_input_fn_var,
            )
            if ask_human_input_fn_var.get(None) is not None:
                return True
        except Exception:
            return True
        try:
            return bool(sys.stdin and sys.stdin.isatty())
        except Exception:
            return True
