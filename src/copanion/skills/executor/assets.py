"""SkillExecutor · AssetsMixin (verbatim method group; see executor/core.py)."""

import importlib.util

from copanion.skills.executor._common import (
    glob, json, os, re, shutil, subprocess, sys, tempfile, time,
    Path, Any, Dict, List, Optional, TYPE_CHECKING, logger,
    Skill, SkillLoader, SkillRegistry, get_skill_registry, WorkspaceRegistry,
    _SESSION_WORKSPACE_KEY, WORKFLOW_PLAN_FILENAME,
    _PRIOR_OWN_WORKSPACE_STALENESS_SEC, _DEFAULT_WORKSPACE_FALLBACK_MAX_AGE_HOURS,
    _glob_fallback_max_age_hours, _safe_mtime, _slug_from_workspace_path,
)


class AssetsMixin:
    def _load_prerequisites(self, skill: Skill) -> str:
        """Recursively load ``skill.metadata.requires`` and return their
        concatenated instructions for prepending to the dependent
        skill's context.

        Behaviour:
          * Each prerequisite is loaded at most once per session
            (memoization by name).
          * Cycles are broken at the first repeat via the
            ``_requires_in_progress`` guard \u2014 a warning is logged and
            the cyclic edge is skipped silently.
          * Prerequisites are loaded in the order declared in
            frontmatter so the cacheable prompt prefix is deterministic.
          * Missing prerequisites are logged as warnings; they do not
            abort the activation (the agent's prose ``## Prerequisites``
            section still gives the LLM a chance to react).
        """
        prereq_names = list(skill.metadata.requires or [])
        if not prereq_names:
            return ""
        parts: List[str] = []
        for req in prereq_names:
            if req in self._loaded_skills_session:
                continue
            if req in self._requires_in_progress:
                logger.warning(
                    f"Prerequisite cycle detected: '{skill.name}' requires "
                    f"'{req}' which is already being loaded. Skipping "
                    f"cyclic edge."
                )
                continue
            req_skill = self.registry.get(req)
            if req_skill is None:
                logger.warning(
                    f"Skill '{skill.name}' declares prerequisite '{req}' "
                    f"but no such skill is registered. Skipping."
                )
                continue
            self._requires_in_progress.add(req)
            try:
                # Depth-first: load the prerequisite's own prerequisites
                # before its body, so the final concatenation is in
                # bottom-up dependency order.
                deeper = self._load_prerequisites(req_skill)
                self._loader.load_skill_resources(req_skill)
                self._ensure_skill_deps(req_skill)
                body = req_skill.get_full_context(include_references=False)
                self._loaded_skills_session.add(req)
                logger.info(
                    f"Auto-loaded prerequisite '{req}' for '{skill.name}'"
                )
                if deeper:
                    parts.append(deeper)
                parts.append(body)
            finally:
                self._requires_in_progress.discard(req)
        if not parts:
            return ""
        header = (
            f"# Prerequisite skills auto-loaded for '{skill.name}'\n"
            f"# (declared via 'requires:' frontmatter). These are NOT\n"
            f"# the active skill \u2014 they provide context only. Do NOT\n"
            f"# re-read them; use ``is_skill_loaded(name)`` to verify.\n"
        )
        return header + "\n\n---\n\n".join(parts) + "\n\n---\n\n"

    def _ensure_skill_deps(self, skill: Skill) -> None:
        """Install skill-specific dependencies on first activation.

        Checks the skill directory for:
        - ``requirements.txt`` — pip dependencies, installed via ``pip install -r``
        - ``setup.sh`` — non-pip dependencies (system packages, binary tools),
          executed via ``bash setup.sh``

        Results are cached per skill path so workflow-step skills that share a
        parent directory only trigger one install. Failures are logged but
        never block activation.
        """
        cache_key = str(skill.path)
        if cache_key in self._installed_skill_deps:
            return

        self._install_pip_deps(skill)
        self._run_setup_script(skill)

        # Mark as attempted regardless of outcome to avoid retrying every activation
        self._installed_skill_deps.add(cache_key)

    def _install_pip_deps(self, skill: Skill) -> None:
        """Run ``pip install -r requirements.txt`` if present in the skill dir."""
        req_file = skill.path / "requirements.txt"
        if not req_file.exists():
            return

        logger.info(f"Installing pip dependencies for skill '{skill.name}' from {req_file}")
        try:
            command = [
                sys.executable, "-m", "pip", "install", "-r", str(req_file)
            ]
            if importlib.util.find_spec("pip") is None:
                uv = shutil.which("uv")
                if uv:
                    command = [
                        uv, "pip", "install", "--python", sys.executable,
                        "-r", str(req_file),
                    ]
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=300,
                env=self._build_subprocess_env(),
            )
            if result.returncode == 0:
                logger.info(f"Skill '{skill.name}' pip dependencies installed successfully")
            else:
                logger.warning(
                    f"pip install for skill '{skill.name}' failed (rc={result.returncode}): "
                    f"{result.stderr[:500]}"
                )
        except subprocess.TimeoutExpired:
            logger.warning(f"pip install for skill '{skill.name}' timed out")
        except Exception as e:
            logger.warning(f"Failed to install pip deps for skill '{skill.name}': {e}")

    def _run_setup_script(self, skill: Skill) -> None:
        """Run a platform setup script if present in the skill dir."""
        command, setup_file = self._setup_command_for_skill(skill)
        if command is None or setup_file is None:
            return

        logger.info(f"Running setup script for skill '{skill.name}': {setup_file}")
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=600,
                cwd=str(skill.path),
                env=self._build_subprocess_env(),
            )
            if result.returncode == 0:
                logger.info(f"Skill '{skill.name}' setup script completed successfully")
                if result.stdout.strip():
                    for line in result.stdout.strip().split('\n')[-5:]:
                        logger.info(f"  [setup] {line}")
            else:
                logger.warning(
                    f"setup script for skill '{skill.name}' failed (rc={result.returncode}): "
                    f"{result.stderr[:500]}"
                )
        except subprocess.TimeoutExpired:
            logger.warning(f"setup script for skill '{skill.name}' timed out (600s)")
        except Exception as e:
            logger.warning(f"Failed to run setup script for skill '{skill.name}': {e}")

    def _setup_command_for_skill(self, skill: Skill) -> tuple[Optional[List[str]], Optional[Path]]:
        if os.name == "nt":
            ps1 = skill.path / "setup.ps1"
            if ps1.exists():
                powershell = shutil.which("pwsh") or shutil.which("powershell")
                if powershell:
                    return (
                        [
                            powershell,
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-File",
                            str(ps1),
                        ],
                        ps1,
                    )
                logger.warning(
                    f"Skill '{skill.name}' has setup.ps1 but no PowerShell executable was found: {ps1}"
                )
                return None, None

            for name in ("setup.cmd", "setup.bat"):
                script = skill.path / name
                if script.exists():
                    return (["cmd", "/c", str(script)], script)

        setup_sh = skill.path / "setup.sh"
        if not setup_sh.exists():
            return None, None

        bash = shutil.which("bash")
        if bash:
            return ([bash, str(setup_sh)], setup_sh)

        logger.warning(
            f"Skill '{skill.name}' has setup.sh but bash is not available; "
            f"setup was not run and skill dependencies may be incomplete: {setup_sh}"
        )
        return None, None

    def get_reference(self, reference_name: str) -> Optional[str]:
        """Get a reference document from the active skill.
        
        Args:
            reference_name: Name of reference document
            
        Returns:
            Reference content or None
        """
        if not self._active_skill:
            return None
        
        return self._active_skill.get_reference(reference_name)

    def get_script(self, script_name: str) -> Optional[str]:
        """Get a script from the active skill.
        
        Args:
            script_name: Name of script
            
        Returns:
            Script content or None
        """
        if not self._active_skill:
            return None
        
        return self._active_skill.get_script(script_name)

    def run_script(
        self,
        script_name: str,
        args: Optional[List[str]] = None,
        cwd: Optional[Path] = None,
        timeout: int = 60,
    ) -> Dict[str, Any]:
        """Run a script from the active skill.
        
        Args:
            script_name: Name of script to run
            args: Command line arguments
            cwd: Working directory (defaults to the active task workspace,
                then the skill path)
            timeout: Execution timeout in seconds
            
        Returns:
            Dict with 'success', 'stdout', 'stderr', 'returncode'
        """
        if not self._active_skill:
            return {
                "success": False,
                "error": "No active skill",
                "stdout": "",
                "stderr": "No skill is currently active",
                "returncode": -1,
            }
        
        script_content = self._active_skill.get_script(script_name)
        if not script_content:
            return {
                "success": False,
                "error": f"Script not found: {script_name}",
                "stdout": "",
                "stderr": f"Script '{script_name}' not found in skill '{self._active_skill.name}'",
                "returncode": -1,
            }
        
        # Determine script path
        scripts_dir = self._active_skill.path / "scripts"
        script_path = None
        
        for ext in ['', '.py', '.sh', '.bash']:
            candidate = scripts_dir / f"{script_name}{ext}"
            if candidate.exists():
                script_path = candidate
                break
        
        if not script_path:
            # Write script to temp file
            suffix = '.py' if 'python' in script_content[:100].lower() or script_content.startswith('#!') and 'python' in script_content[:50] else '.sh'
            with tempfile.NamedTemporaryFile(mode='w', suffix=suffix, delete=False) as f:
                f.write(script_content)
                script_path = Path(f.name)
        
        # Determine interpreter
        if script_path.suffix == '.py':
            cmd = [sys.executable, str(script_path)]
        elif script_path.suffix in ['.sh', '.bash']:
            cmd = ['bash', str(script_path)]
        else:
            cmd = [str(script_path)]
        
        if args:
            cmd.extend(args)

        workspace_path = self._script_workspace_path()
        if cwd is not None:
            run_cwd = Path(cwd).expanduser()
            if not run_cwd.is_absolute():
                run_cwd = run_cwd.resolve()
            run_cwd.mkdir(parents=True, exist_ok=True)
        else:
            run_cwd = workspace_path or self._active_skill.path

        sub_env = self._build_subprocess_env()
        sub_env["SKILL_DIR"] = str(self._active_skill.path)
        sub_env["SKILL_SCRIPTS_DIR"] = str(scripts_dir)
        env_workspace = workspace_path or (run_cwd if cwd is not None else None)
        self._bind_subprocess_workspace(sub_env, env_workspace)
        
        try:
            result = subprocess.run(
                cmd,
                cwd=str(run_cwd),
                capture_output=True,
                text=True,
                timeout=timeout,
                env=sub_env,
            )
            
            # Echo stderr to console for visibility (progress bars, etc.)
            if result.stderr:
                for line in result.stderr.strip().split('\n'):
                    if line.strip():
                        logger.info(f"[skill] {line}")
            
            return {
                "success": result.returncode == 0,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "returncode": result.returncode,
                "cwd": str(run_cwd),
            }
            
        except subprocess.TimeoutExpired:
            return {
                "success": False,
                "error": "Timeout",
                "stdout": "",
                "stderr": f"Script timed out after {timeout}s",
                "returncode": -1,
            }
        except Exception as e:
            return {
                "success": False,
                "error": str(e),
                "stdout": "",
                "stderr": str(e),
                "returncode": -1,
            }

    def get_asset_path(self, asset_name: str) -> Optional[Path]:
        """Get path to an asset from the active skill.
        
        Args:
            asset_name: Name of asset
            
        Returns:
            Full path to asset or None
        """
        if not self._active_skill:
            return None
        
        return self._active_skill.get_asset_path(asset_name)

    def list_skills(self) -> List[Dict[str, Any]]:
        """List all available skills.
        
        Returns:
            List of skill info dictionaries
        """
        return [skill.to_dict() for skill in self.registry.get_all().values()]

    def get_skills_for_prompt(self) -> str:
        """Get skill descriptions for injection into system prompt.
        
        This returns a formatted list of all skills with their descriptions,
        which helps the LLM understand what skills are available.
        
        Returns:
            Formatted string of skill descriptions
        """
        return self.registry.get_skills_for_prompt()

    def get_active_skill_context(self, *, include_workflow: bool = True) -> str:
        """Get the full context of the active skill for prompt injection.

        When the active skill declares ``requires:`` prerequisites,
        their SKILL.md bodies (already loaded and memoized in
        ``self._loaded_skills_session``) are prepended in declared
        order so the LLM sees rules from parent skills alongside the
        active skill's own body. Cycles are broken at the first repeat
        via the in-progress guard; missing prereqs are silently
        skipped (they were already warned about at load time).

        Returns:
            Skill instructions and resources, or empty string

        ``include_workflow=False`` excludes changing progress/status so prompt
        assembly can cache the instructions and send workflow state separately.
        """
        # Prompt assembly requests the stable instructions separately from the
        # changing workflow state. Keep the combined view for other consumers.
        workflow_context = self.get_active_workflow_context() if include_workflow else ""
        if not self._active_skill:
            return workflow_context

        prereq_parts: List[str] = []
        seen: set[str] = set()

        def _collect(skill: Skill) -> None:
            for req in (skill.metadata.requires or []):
                if req in seen:
                    continue
                seen.add(req)
                req_skill = self.registry.get(req)
                if req_skill is None:
                    continue
                _collect(req_skill)
                try:
                    prereq_parts.append(
                        req_skill.get_full_context(include_references=False)
                    )
                except Exception:
                    logger.exception(
                        f"get_active_skill_context: failed to render "
                        f"prerequisite '{req}' for '{skill.name}'"
                    )

        _collect(self._active_skill)

        # Reference bodies belong in explicit tool reads, not in every prompt.
        # The compact index rendered here keeps them discoverable.
        own = self._active_skill.get_full_context(include_references=False)
        if workflow_context:
            own = workflow_context + "\n\n" + own
        if not prereq_parts:
            return own
        header = (
            f"# Prerequisite skills auto-loaded for "
            f"'{self._active_skill.name}'\n"
            f"# (declared via 'requires:' frontmatter). Provided here\n"
            f"# as context for the active skill below.\n"
        )
        return header + "\n\n---\n\n".join(prereq_parts) + "\n\n---\n\n" + own

    def validate_skill(self, skill_path: Path) -> tuple[bool, str]:
        """Validate a skill directory.
        
        Args:
            skill_path: Path to skill directory
            
        Returns:
            Tuple of (is_valid, message)
        """
        return self.registry.validate_skill(skill_path)
