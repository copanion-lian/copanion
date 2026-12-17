"""Tests for SkillExecutor, including skill-specific dependency installation."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import Skill, SkillLoader, SkillMetadata, SkillStep
from copanion.tools.skill_tools import GetSkillReferenceTool


@pytest.fixture
def mock_agent():
    agent = MagicMock()
    return agent


@pytest.fixture
def executor(mock_agent):
    registry = MagicMock()
    registry.list_skills.return_value = []
    return SkillExecutor(agent=mock_agent, registry=registry)


def test_static_skill_context_keeps_prerequisites_and_resources_without_workflow(executor, tmp_path):
    prerequisite = Skill(
        path=tmp_path / "common", metadata=SkillMetadata(name="common", description="shared"),
        instructions="PREREQUISITE RULES",
    )
    active = Skill(
        path=tmp_path / "active",
        metadata=SkillMetadata(name="active", description="active", requires=["common"]),
        instructions="CURRENT SKILL RULES", references={"guide.md": "REFERENCE RULES"},
        scripts={"check.py": "print('ok')"}, assets=[tmp_path / "template.json"],
    )
    executor.registry.get.side_effect = {"common": prerequisite}.get
    executor._active_skill = active
    workflow = ["WORKFLOW STATUS: doing"]
    executor.get_active_workflow_context = lambda: workflow[0]
    before = executor.get_active_skill_context(include_workflow=False)
    assert before.index("PREREQUISITE RULES") < before.index("CURRENT SKILL RULES")
    assert "REFERENCE RULES" not in before
    assert "guide.md" in before
    assert str(active.path / "references" / "guide.md") in before
    assert "get_skill_reference" in before
    assert "check.py" in before and "template.json" in before
    assert "WORKFLOW STATUS" not in before
    assert "WORKFLOW STATUS: doing" in executor.get_active_skill_context()
    workflow[0] = "WORKFLOW STATUS: done"
    assert executor.get_active_skill_context(include_workflow=False) == before
    assert "WORKFLOW STATUS: done" in executor.get_active_skill_context()


@pytest.mark.asyncio
async def test_reference_reads_return_only_requested_body_without_expanding_skill_context(
    executor, tmp_path
):
    skill_dir = tmp_path / "writing"
    refs = skill_dir / "references"
    refs.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: writing\ndescription: Test writing skill\n---\n"
        "Read references/figures.md before preparing figures.\n",
        encoding="utf-8",
    )
    (refs / "figures.md").write_text("FIGURE GUIDE BODY " * 100, encoding="utf-8")
    (refs / "citations.md").write_text("CITATION GUIDE BODY " * 100, encoding="utf-8")
    # Production activation loads resources into the Skill object. Even after
    # that, prompt assembly must expose only their index until a tool read.
    skill = SkillLoader(lazy_load_resources=False).load(skill_dir)
    executor._active_skill = skill
    executor.get_active_workflow_context = lambda: ""
    before = executor.get_active_skill_context(include_workflow=False)
    assert "Read references/figures.md before preparing figures." in before
    assert str(refs / "figures.md") in before
    assert str(refs / "citations.md") in before
    assert "FIGURE GUIDE BODY" not in before
    assert "CITATION GUIDE BODY" not in before

    tool = GetSkillReferenceTool(executor)
    assert await tool.execute(reference_name="figures.md") == "FIGURE GUIDE BODY " * 100
    assert await tool.execute(reference_name="citations") == "CITATION GUIDE BODY " * 100
    missing = await tool.execute(reference_name="missing")
    assert "not found" in missing and "figures.md" in missing and "citations.md" in missing
    assert executor.get_active_skill_context(include_workflow=False) == before
    assert "FIGURE GUIDE BODY" not in executor.get_active_skill_context()


def test_prerequisite_references_are_indexed_without_inlining(executor, tmp_path):
    prerequisite = Skill(
        path=tmp_path / "common", metadata=SkillMetadata(name="common", description="shared"),
        instructions="PREREQUISITE RULES",
        references={"shared.md": "SHARED REFERENCE BODY"},
    )
    executor._active_skill = Skill(
        path=tmp_path / "writing",
        metadata=SkillMetadata(name="writing", description="write", requires=["common"]),
        instructions="WRITING RULES",
    )
    executor.registry.get.side_effect = {"common": prerequisite}.get
    executor.get_active_workflow_context = lambda: ""
    context = executor.get_active_skill_context(include_workflow=False)
    assert "PREREQUISITE RULES" in context and "WRITING RULES" in context
    assert str(prerequisite.path / "references" / "shared.md") in context
    assert "SHARED REFERENCE BODY" not in context


def test_static_skill_context_is_empty_without_active_skill(executor):
    executor._active_skill = None
    executor.get_active_workflow_context = lambda: "WORKFLOW WITHOUT ACTIVE SKILL"
    assert executor.get_active_skill_context(include_workflow=False) == ""
    assert executor.get_active_skill_context() == "WORKFLOW WITHOUT ACTIVE SKILL"


def test_revisit_counts_follow_workspace_and_survive_session_reset(executor, tmp_path):
    first, second = str(tmp_path / "first"), str(tmp_path / "second")
    executor.bind_workspace_scope(first)
    executor._stage_revisit_counts["research-method-design"] = 2
    executor.bind_workspace_scope(second)
    assert executor._stage_revisit_counts == {}
    executor._stage_revisit_counts["research-method-design"] = 1
    executor.reset_live_state()
    assert executor._stage_revisit_counts == {}
    executor.bind_workspace_scope(first)
    assert executor._stage_revisit_counts["research-method-design"] == 2
    executor.bind_workspace_scope(second)
    assert executor._stage_revisit_counts["research-method-design"] == 1


def test_session_revisit_counts_migrate_once_and_reset(executor, tmp_path):
    executor._stage_revisit_counts["research-topic-init"] = 1
    executor.bind_workspace_scope(str(tmp_path / "first"))
    assert executor._stage_revisit_counts["research-topic-init"] == 1
    executor.reset_live_state()
    assert executor._stage_revisit_counts == {}
    executor._stage_revisit_counts["research-topic-init"] = 2
    executor.reset_live_state()
    executor.bind_workspace_scope(str(tmp_path / "second"))
    assert executor._stage_revisit_counts == {}


def _make_skill(
    tmp_path: Path,
    name: str,
    requirements: str | None = None,
    setup_sh: str | None = None,
    setup_ps1: str | None = None,
    setup_cmd: str | None = None,
) -> Skill:
    """Create a minimal Skill object with optional dependency scripts."""
    skill_dir = tmp_path / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    if requirements is not None:
        (skill_dir / "requirements.txt").write_text(requirements)
    if setup_sh is not None:
        (skill_dir / "setup.sh").write_text(setup_sh)
    if setup_ps1 is not None:
        (skill_dir / "setup.ps1").write_text(setup_ps1)
    if setup_cmd is not None:
        (skill_dir / "setup.cmd").write_text(setup_cmd)
    return Skill(
        path=skill_dir,
        metadata=SkillMetadata(name=name, description=f"test skill {name}"),
        instructions=f"# {name}\nDo stuff.",
    )


class TestTaskLocalSubprocessEnvironment:
    """Task-scoped runtime state reaches every executor-owned subprocess."""

    sentinel_name = "COPANION_TEST_SCOPED_VALUE"
    sentinel_value = "present"

    def _set_task_env(self, mock_agent):
        mock_agent._exec_ctx = SimpleNamespace(
            subprocess_env={self.sentinel_name: self.sentinel_value},
        )

    def _assert_sentinel(self, mock_run):
        assert mock_run.call_args.kwargs["env"][self.sentinel_name] == self.sentinel_value

    def test_setup_script_receives_task_environment(
        self, executor, mock_agent, tmp_path
    ):
        self._set_task_env(mock_agent)
        skill = _make_skill(tmp_path, "setup-env", setup_sh="echo done\n")
        result = MagicMock(returncode=0, stdout="", stderr="")

        with (
            patch("copanion.skills.executor.assets.shutil.which", return_value="bash"),
            patch(
                "copanion.skills.executor.assets.subprocess.run", return_value=result
            ) as mock_run,
        ):
            executor._run_setup_script(skill)

        self._assert_sentinel(mock_run)

    def test_skill_script_receives_task_environment(
        self, executor, mock_agent, tmp_path
    ):
        self._set_task_env(mock_agent)
        skill = _make_skill(tmp_path, "script-env")
        scripts_dir = skill.path / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "check.py").write_text("print('ok')\n", encoding="utf-8")
        skill.scripts["check.py"] = "print('ok')\n"
        executor._active_skill = skill
        result = MagicMock(returncode=0, stdout="ok\n", stderr="")

        with patch(
            "copanion.skills.executor.assets.subprocess.run", return_value=result
        ) as mock_run:
            executor.run_script("check.py")

        self._assert_sentinel(mock_run)

    def test_completion_validator_receives_task_environment(
        self, executor, mock_agent, tmp_path
    ):
        self._set_task_env(mock_agent)
        skill = _make_skill(tmp_path, "validator-env")
        skill.metadata.on_complete = "validate.py"
        scripts_dir = skill.path / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "validate.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
        executor._active_skill = skill
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        executor._current_workspace_key = str(workspace)
        result = MagicMock(returncode=0, stdout="", stderr="")

        with patch(
            "copanion.skills.executor.completion.subprocess.run", return_value=result
        ) as mock_run:
            assert executor.validate_completion() is None

        self._assert_sentinel(mock_run)

    def test_transition_hook_receives_task_environment(
        self, executor, mock_agent, tmp_path
    ):
        self._set_task_env(mock_agent)
        skill = _make_skill(tmp_path, "transition-env")
        skill.metadata.kind = "orchestrator"
        skill.metadata.on_step_transition = "transition.py"
        scripts_dir = skill.path / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "transition.py").write_text("print('ok')\n", encoding="utf-8")
        result = MagicMock(returncode=0, stdout="ok\n", stderr="")

        with patch(
            "copanion.skills.executor.completion.subprocess.run", return_value=result
        ) as mock_run:
            executor.run_step_transition_hook(
                skill, "activate", workspace=str(tmp_path / "workspace")
            )

        self._assert_sentinel(mock_run)

    def test_terminal_hook_is_blocking_and_receives_task_environment(
        self, executor, mock_agent, tmp_path
    ):
        self._set_task_env(mock_agent)
        skill = _make_skill(tmp_path, "terminal-env")
        skill.metadata.kind = "orchestrator"
        skill.metadata.on_terminal = "terminal.py"
        scripts_dir = skill.path / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "terminal.py").write_text(
            "raise SystemExit(1)\n", encoding="utf-8"
        )
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        executor._active_orchestrator = skill
        executor._current_workspace_key = str(workspace)
        result = MagicMock(returncode=1, stdout="budget stale\n", stderr="")

        with patch(
            "copanion.skills.executor.completion.subprocess.run",
            return_value=result,
        ) as mock_run:
            assert executor.run_terminal_hook() == "budget stale"

        self._assert_sentinel(mock_run)
        assert mock_run.call_args.args[0][-1] == str(workspace)

    @pytest.mark.parametrize(
        ("returncode", "expected"),
        [(0, None), (2, "reserve active")],
    )
    def test_transition_guard_uses_pre_activate_exit_status(
        self, executor, mock_agent, tmp_path, returncode, expected
    ):
        self._set_task_env(mock_agent)
        parent = _make_skill(tmp_path, "orchestrator")
        parent.metadata.kind = "orchestrator"
        parent.metadata.on_step_transition = "transition.py"
        scripts_dir = parent.path / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "transition.py").write_text("raise SystemExit(2)\n")
        child = _make_skill(tmp_path, "child")
        child.metadata.parent_skill = parent.name
        executor.registry.get.side_effect = (
            lambda name: parent if name == parent.name else child
        )
        result = MagicMock(
            returncode=returncode,
            stdout="reserve active\n" if returncode else "",
            stderr="",
        )

        with patch(
            "copanion.skills.executor.completion.subprocess.run",
            return_value=result,
        ) as mock_run:
            assert executor.run_step_transition_guard(
                child,
                workspace=str(tmp_path / "workspace"),
            ) == expected

        assert mock_run.call_args.args[0][-2:] == ["pre_activate", "child"]
        self._assert_sentinel(mock_run)

    def test_critical_stage_script_receives_task_environment(
        self, executor, mock_agent, tmp_path
    ):
        self._set_task_env(mock_agent)
        skill = _make_skill(tmp_path, "critical-env")
        skill.metadata.critical_stages_script = "critical.py"
        scripts_dir = skill.path / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "critical.py").write_text("print('{}')\n", encoding="utf-8")
        executor._active_skill = skill
        result = MagicMock(returncode=0, stdout="{}\n", stderr="")

        with patch(
            "copanion.skills.executor.critical_stages.subprocess.run",
            return_value=result,
        ) as mock_run:
            assert executor._run_critical_stages_script() == {}

        self._assert_sentinel(mock_run)

    def test_task_environment_is_absent_without_execution_context(
        self, executor, mock_agent, monkeypatch
    ):
        monkeypatch.delenv(self.sentinel_name, raising=False)
        mock_agent._exec_ctx = SimpleNamespace()

        assert self.sentinel_name not in executor._build_subprocess_env()


class TestRunScriptWorkspace:
    """Tests for running skill scripts inside the active task workspace."""

    def test_relative_outputs_default_to_active_workspace(self, executor, mock_agent, tmp_path):
        skill = _make_skill(tmp_path, "writer")
        scripts_dir = skill.path / "scripts"
        scripts_dir.mkdir()
        script_body = """
import json
import os
from pathlib import Path

out = Path("crawl") / "result.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps({
    "cwd": os.getcwd(),
    "active_workspace": os.environ.get("ACTIVE_WORKSPACE"),
    "skill_workspace": os.environ.get("SKILL_WORKSPACE"),
    "skill_dir": os.environ.get("SKILL_DIR"),
}), encoding="utf-8")
print(out)
"""
        (scripts_dir / "write_relative.py").write_text(script_body, encoding="utf-8")
        skill.scripts["write_relative.py"] = script_body

        workspace = tmp_path / "session" / "workspaces" / "T001__topic"
        mock_agent._exec_ctx = SimpleNamespace(
            workspace_root=str(workspace),
            cwd=str(workspace),
        )
        executor._active_skill = skill

        result = executor.run_script("write_relative")

        assert result["success"] is True
        output_path = workspace / "crawl" / "result.json"
        assert output_path.exists()
        assert not (skill.path / "crawl" / "result.json").exists()
        payload = json.loads(output_path.read_text(encoding="utf-8"))
        assert payload["cwd"] == str(workspace)
        assert payload["active_workspace"] == str(workspace)
        assert payload["skill_workspace"] == str(workspace)
        assert payload["skill_dir"] == str(skill.path)
        assert result["cwd"] == str(workspace)


class TestInstallPipDeps:
    """Tests for _install_pip_deps."""

    def test_no_requirements_file(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "no-deps")
        with patch("copanion.skills.executor.assets.subprocess") as mock_sub:
            executor._install_pip_deps(skill)
            mock_sub.run.assert_not_called()

    def test_runs_pip_install(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "has-deps", requirements="matplotlib>=3.7.0\n")
        mock_result = MagicMock(returncode=0)
        with patch("copanion.skills.executor.assets.subprocess.run", return_value=mock_result) as mock_run:
            executor._install_pip_deps(skill)
            mock_run.assert_called_once()
            args = mock_run.call_args
            assert args[0][0] == [
                sys.executable,
                "-m",
                "pip",
                "install",
                "-r",
                str(skill.path / "requirements.txt"),
            ]

    def test_pip_failure_logged_not_raised(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "bad-deps", requirements="nonexistent-pkg-xyz\n")
        mock_result = MagicMock(returncode=1, stderr="ERROR: No matching distribution")
        with patch("copanion.skills.executor.assets.subprocess.run", return_value=mock_result):
            executor._install_pip_deps(skill)  # Should not raise

    def test_timeout_handled(self, executor, tmp_path):
        import subprocess
        skill = _make_skill(tmp_path, "slow-deps", requirements="big-package\n")
        with patch(
            "copanion.skills.executor.assets.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="pip", timeout=300),
        ):
            executor._install_pip_deps(skill)  # Should not raise


class TestRunSetupScript:
    """Tests for _run_setup_script."""

    def test_no_setup_file(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "no-setup")
        with patch("copanion.skills.executor.assets.subprocess") as mock_sub:
            executor._run_setup_script(skill)
            mock_sub.run.assert_not_called()

    def test_runs_bash_setup(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "has-setup", setup_sh="#!/bin/bash\necho done\n")
        mock_result = MagicMock(returncode=0, stdout="done\n", stderr="")
        with (
            patch("copanion.skills.executor.assets.shutil.which", return_value="bash"),
            patch("copanion.skills.executor.assets.subprocess.run", return_value=mock_result) as mock_run,
        ):
            executor._run_setup_script(skill)
            mock_run.assert_called_once()
            args = mock_run.call_args
            assert args[0][0] == ["bash", str(skill.path / "setup.sh")]
            assert args[1]["cwd"] == str(skill.path)
            assert args[1]["timeout"] == 600

    def test_setup_failure_logged_not_raised(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "bad-setup", setup_sh="exit 1\n")
        mock_result = MagicMock(returncode=1, stderr="something broke")
        with (
            patch("copanion.skills.executor.assets.shutil.which", return_value="bash"),
            patch("copanion.skills.executor.assets.subprocess.run", return_value=mock_result),
        ):
            executor._run_setup_script(skill)  # Should not raise

    def test_setup_timeout_handled(self, executor, tmp_path):
        import subprocess
        skill = _make_skill(tmp_path, "slow-setup", setup_sh="sleep 999\n")
        with (
            patch("copanion.skills.executor.assets.shutil.which", return_value="bash"),
            patch(
                "copanion.skills.executor.assets.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="bash", timeout=600),
            ),
        ):
            executor._run_setup_script(skill)  # Should not raise

    def test_windows_setup_prefers_powershell_script(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "win-setup", setup_sh="echo sh\n", setup_ps1="Write-Output ok\n")
        with (
            patch("copanion.skills.executor.assets.os.name", "nt"),
            patch("copanion.skills.executor.assets.shutil.which", side_effect=lambda name: "pwsh" if name == "pwsh" else None),
        ):
            command, path = executor._setup_command_for_skill(skill)

        assert path == skill.path / "setup.ps1"
        assert command[:4] == ["pwsh", "-NoProfile", "-ExecutionPolicy", "Bypass"]
        assert command[-2:] == ["-File", str(skill.path / "setup.ps1")]

    def test_windows_setup_uses_cmd_script(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "cmd-setup", setup_cmd="echo ok\n")
        with patch("copanion.skills.executor.assets.os.name", "nt"):
            command, path = executor._setup_command_for_skill(skill)

        assert path == skill.path / "setup.cmd"
        assert command == ["cmd", "/c", str(skill.path / "setup.cmd")]

    def test_setup_sh_without_bash_is_not_silent_success(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "sh-only", setup_sh="echo ok\n")
        with patch("copanion.skills.executor.assets.shutil.which", return_value=None):
            command, path = executor._setup_command_for_skill(skill)

        assert command is None
        assert path is None


class TestEnsureSkillDeps:
    """Integration tests for _ensure_skill_deps orchestration."""

    def test_no_deps_no_setup(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "bare")
        with patch("copanion.skills.executor.assets.subprocess") as mock_sub:
            executor._ensure_skill_deps(skill)
            mock_sub.run.assert_not_called()
        assert str(skill.path) in executor._installed_skill_deps

    def test_calls_both_pip_and_setup(self, executor, tmp_path):
        skill = _make_skill(
            tmp_path, "full",
            requirements="requests\n",
            setup_sh="#!/bin/bash\necho ok\n",
        )
        mock_result = MagicMock(returncode=0, stdout="ok\n", stderr="")
        with (
            patch("copanion.skills.executor.assets.shutil.which", return_value="bash"),
            patch("copanion.skills.executor.assets.subprocess.run", return_value=mock_result) as mock_run,
        ):
            executor._ensure_skill_deps(skill)
            assert mock_run.call_count == 2
            # First call: pip install
            assert mock_run.call_args_list[0][0][0][:3] == [sys.executable, "-m", "pip"]
            # Second call: bash setup.sh
            assert mock_run.call_args_list[1][0][0][0] == "bash"
        assert str(skill.path) in executor._installed_skill_deps

    def test_skips_second_activation(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "cached", requirements="requests\n")
        mock_result = MagicMock(returncode=0, stdout="", stderr="")
        with patch("copanion.skills.executor.assets.subprocess.run", return_value=mock_result) as mock_run:
            executor._ensure_skill_deps(skill)
            executor._ensure_skill_deps(skill)
            assert mock_run.call_count == 1  # pip only, once

    def test_marked_even_on_pip_failure(self, executor, tmp_path):
        skill = _make_skill(tmp_path, "fail", requirements="bad\n")
        mock_result = MagicMock(returncode=1, stderr="error")
        with patch("copanion.skills.executor.assets.subprocess.run", return_value=mock_result):
            executor._ensure_skill_deps(skill)
        assert str(skill.path) in executor._installed_skill_deps

    def test_stages_sharing_path_skip_redundant_install(self, executor, tmp_path):
        """Stage sub-skills that share a parent path should only install once."""
        shared_dir = tmp_path / "shared-skill"
        shared_dir.mkdir()
        (shared_dir / "requirements.txt").write_text("requests\n")
        stage1 = Skill(
            path=shared_dir,
            metadata=SkillMetadata(name="01-stage", description="stage 1"),
            instructions="# stage 1",
        )
        stage2 = Skill(
            path=shared_dir,
            metadata=SkillMetadata(name="02-stage", description="stage 2"),
            instructions="# stage 2",
        )
        mock_result = MagicMock(returncode=0, stdout="", stderr="")
        with patch("copanion.skills.executor.assets.subprocess.run", return_value=mock_result) as mock_run:
            executor._ensure_skill_deps(stage1)
            executor._ensure_skill_deps(stage2)
            assert mock_run.call_count == 1  # pip only once for shared path


# ---------------------------------------------------------------------------
# Skip stages (partial execution) tests
# ---------------------------------------------------------------------------


def _make_stage_skill(tmp_path: Path, name: str) -> Skill:
    """Create a minimal numbered stage sub-skill."""
    skill_dir = tmp_path / "pipeline"
    skill_dir.mkdir(parents=True, exist_ok=True)
    return Skill(
        path=skill_dir,
        metadata=SkillMetadata(name=name, description=f"stage {name}"),
        instructions=f"# {name}\nDo stage work.",
    )


def _setup_pipeline_executor(mock_agent, tmp_path, stage_names):
    """Set up an executor with a registy of numbered stage skills sharing one path."""
    skill_dir = tmp_path / "pipeline"
    skill_dir.mkdir(parents=True, exist_ok=True)

    skills = {}
    for name in stage_names:
        skills[name] = Skill(
            path=skill_dir,
            metadata=SkillMetadata(name=name, description=f"stage {name}"),
            instructions=f"# {name}\nDo stage work.",
        )

    registry = MagicMock()
    registry.list_skills.return_value = list(stage_names)
    registry.get.side_effect = lambda n: skills.get(n)

    ex = SkillExecutor(agent=mock_agent, registry=registry)
    return ex, skills


class TestMarkStagesCompleted:
    def test_auto_research_rejects_marking_during_new_run(
        self,
        mock_agent,
        tmp_path,
    ):
        ex, _skills = _setup_pipeline_executor(
            mock_agent,
            tmp_path,
            ["01-topic-init", "02-literature-search"],
        )
        ex._workflow_state["orchestrator"] = "auto-research"
        mock_agent._exec_ctx.metadata = {
            "workspace_continuation_scope": "new_task"
        }

        marked = ex.mark_stages_completed(
            ["01-topic-init"], evidence="file created during this run"
        )

        assert marked == []
        assert "new run" in ex._last_mark_stages_policy_failure

    def test_auto_research_allows_marking_before_resumed_stage(
        self,
        mock_agent,
        tmp_path,
    ):
        ex, _skills = _setup_pipeline_executor(
            mock_agent,
            tmp_path,
            ["01-topic-init", "02-literature-search"],
        )
        ex._workflow_state["orchestrator"] = "auto-research"
        mock_agent._exec_ctx.metadata = {
            "workspace_continuation_scope": "pipeline_resume"
        }

        marked = ex.mark_stages_completed(
            ["01-topic-init"], evidence="validated historical checkpoint"
        )

        assert marked == ["01-topic-init"]

    def test_empty_critical_stage_script_output_falls_back_to_generic_scope(
        self,
        mock_agent,
        tmp_path,
        monkeypatch,
    ):
        ex, _skills = _setup_pipeline_executor(
            mock_agent,
            tmp_path,
            ["01-topic-init", "02-problem-decompose"],
        )
        monkeypatch.setattr(ex, "_run_critical_stages_script", lambda: {})

        assert ex._resolve_critical_stage_ids() is None

    def test_ignores_noncritical_stages_when_critical_set_is_resolved(
        self,
        mock_agent,
        tmp_path,
        monkeypatch,
    ):
        stages = [
            "01-topic-init",
            "02-problem-decompose",
            "08-code-generation",
            "09-experiment-run",
            "11-paper-draft",
            "12-review-verification",
        ]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)
        ex._active_skill = skills["11-paper-draft"]
        ex._activated_stages.add("11-paper-draft")
        ex._last_skill_path = skills["11-paper-draft"].path
        monkeypatch.setattr(
            ex,
            "_resolve_critical_stage_ids",
            lambda: {
                "01-topic-init",
                "02-problem-decompose",
                "11-paper-draft",
                "12-review-verification",
            },
        )

        marked = ex.mark_stages_completed(
            [
                "01-topic-init",
                "08-code-generation",
                "09-experiment-run",
                "12-review-verification",
            ],
            evidence="final paper artifacts exist from a prior position-paper run",
        )

        assert marked == [
            "01-topic-init",
            "12-review-verification",
        ]
        assert "08-code-generation" not in ex._activated_stages
        assert "09-experiment-run" not in ex._activated_stages


class TestSkipStages:
    """Tests for skip_stages, get_skipped_stages, and their effect on get_unvisited_stages."""

    def test_skip_stages_basic(self, mock_agent, tmp_path):
        stages = ["01-query", "02-search", "03-investigate", "04-synthesis", "05-report"]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)

        # Activate stage 01 to set the skill path context
        ex._active_skill = skills["01-query"]
        ex._activated_stages.add("01-query")
        ex._last_skill_path = skills["01-query"].path

        # Skip stages 03-05
        newly = ex.skip_stages(["03-investigate", "04-synthesis", "05-report"], "narrow task")
        assert set(newly) == {"03-investigate", "04-synthesis", "05-report"}
        assert ex.get_skipped_stages() == {"03-investigate", "04-synthesis", "05-report"}

    def test_skip_stages_excluded_from_unvisited(self, mock_agent, tmp_path):
        stages = ["01-query", "02-search", "03-investigate", "04-synthesis", "05-report"]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)

        # Activate stage 01
        ex._active_skill = skills["01-query"]
        ex._activated_stages.add("01-query")
        ex._last_skill_path = skills["01-query"].path

        # Before skip: 4 unvisited
        unvisited_before = ex.get_unvisited_stages()
        assert len(unvisited_before) == 4

        # Skip 04 and 05
        ex.skip_stages(["04-synthesis", "05-report"], "user wants sources only")

        unvisited_after = ex.get_unvisited_stages()
        assert "04-synthesis" not in unvisited_after
        assert "05-report" not in unvisited_after
        assert "02-search" in unvisited_after
        assert "03-investigate" in unvisited_after

    def test_skip_already_activated_is_noop(self, mock_agent, tmp_path):
        stages = ["01-query", "02-search", "03-investigate"]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)

        ex._active_skill = skills["01-query"]
        ex._activated_stages.add("01-query")
        ex._last_skill_path = skills["01-query"].path

        newly = ex.skip_stages(["01-query"], "already done")
        assert newly == []
        assert "01-query" not in ex.get_skipped_stages()

    def test_skip_already_skipped_is_noop(self, mock_agent, tmp_path):
        stages = ["01-query", "02-search"]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)

        ex._active_skill = skills["01-query"]
        ex._activated_stages.add("01-query")
        ex._last_skill_path = skills["01-query"].path

        ex.skip_stages(["02-search"], "first skip")
        newly = ex.skip_stages(["02-search"], "second skip")
        assert newly == []

    def test_skip_all_remaining_clears_unvisited(self, mock_agent, tmp_path):
        stages = ["01-query", "02-search", "03-investigate", "04-synthesis", "05-report"]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)

        # Activate stages 01 and 02
        ex._active_skill = skills["02-search"]
        ex._activated_stages.update(["01-query", "02-search"])
        ex._last_skill_path = skills["02-search"].path

        # Skip all remaining
        ex.skip_stages(["03-investigate", "04-synthesis", "05-report"], "narrow lookup")

        assert ex.get_unvisited_stages() == []

    def test_skip_stages_excluded_from_critical_unvisited(self, mock_agent, tmp_path):
        """Skipped stages should also be excluded from get_critical_unvisited_stages."""
        stages = ["01-query", "02-search", "03-investigate", "04-synthesis", "05-report"]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)

        ex._active_skill = skills["01-query"]
        ex._activated_stages.add("01-query")
        ex._last_skill_path = skills["01-query"].path

        # Without critical_stages_script, all unvisited are critical
        critical_before = ex.get_critical_unvisited_stages()
        assert len(critical_before) == 4

        ex.skip_stages(["03-investigate", "04-synthesis", "05-report"], "narrow task")

        critical_after = ex.get_critical_unvisited_stages()
        assert len(critical_after) == 1
        assert critical_after == ["02-search"]

    def test_critical_stage_ids_match_promoted_workflow_steps(self, mock_agent, tmp_path):
        """Critical-stage scripts should use semantic workflow stage IDs."""
        skill_dir = tmp_path / "auto-research"
        skill_dir.mkdir(parents=True, exist_ok=True)
        master = Skill(
            path=skill_dir,
            metadata=SkillMetadata(
                name="auto-research",
                description="orchestrator",
                kind="orchestrator",
                steps=[
                    SkillStep(skill="research-topic-init"),
                    SkillStep(skill="research-literature-search"),
                    SkillStep(skill="research-paper-draft"),
                ],
            ),
            instructions="# auto-research",
        )
        skills = {
            "auto-research": master,
            "research-topic-init": Skill(
                path=skill_dir / "research-topic-init",
                metadata=SkillMetadata(
                    name="research-topic-init",
                    description="stage 1",
                    parent_skill="auto-research",
                ),
                instructions="# topic",
            ),
            "research-literature-search": Skill(
                path=skill_dir / "research-literature-search",
                metadata=SkillMetadata(
                    name="research-literature-search",
                    description="stage 2",
                    parent_skill="auto-research",
                ),
                instructions="# search",
            ),
            "research-paper-draft": Skill(
                path=skill_dir / "research-paper-draft",
                metadata=SkillMetadata(
                    name="research-paper-draft",
                    description="stage 3",
                    parent_skill="auto-research",
                ),
                instructions="# draft",
            ),
        }
        registry = MagicMock()
        registry.list_skills.return_value = list(skills)
        registry.get.side_effect = lambda n: skills.get(n)

        ex = SkillExecutor(agent=mock_agent, registry=registry)
        ex._active_skill = master
        ex._last_skill_family_key = "parent:auto-research"
        ex._start_orchestrator_workflow(master)
        ex._resolve_critical_stage_ids = lambda: {  # type: ignore[method-assign]
            "research-topic-init",
            "research-paper-draft",
        }

        assert ex.get_critical_unvisited_stages() == [
            "research-topic-init",
            "research-paper-draft",
        ]

    def test_critical_unvisited_preserves_workflow_order_after_stage_filtering(self, mock_agent, tmp_path):
        """Critical unvisited stages must follow orchestrator order, not
        alphabetical order, so auto-activation cannot run export before
        drafting or result analysis."""
        skill_dir = tmp_path / "auto-research"
        skill_dir.mkdir(parents=True, exist_ok=True)
        stage_names = [
            "research-topic-init",
            "research-literature-search",
            "research-code-generation",
            "research-experiment-run",
            "research-result-analysis",
            "research-paper-draft",
            "research-latex-export",
            "research-review-verification",
            "research-presentation-review",
        ]
        master = Skill(
            path=skill_dir,
            metadata=SkillMetadata(
                name="auto-research",
                description="orchestrator",
                kind="orchestrator",
                steps=[SkillStep(skill=name) for name in stage_names],
            ),
            instructions="# auto-research",
        )
        skills = {"auto-research": master}
        for name in stage_names:
            skills[name] = Skill(
                path=skill_dir / name,
                metadata=SkillMetadata(
                    name=name,
                    description=name,
                    parent_skill="auto-research",
                ),
                instructions=f"# {name}",
            )
        registry = MagicMock()
        registry.list_skills.return_value = list(skills)
        registry.get.side_effect = lambda n: skills.get(n)

        ex = SkillExecutor(agent=mock_agent, registry=registry)
        ex._active_skill = master
        ex._last_skill_family_key = "parent:auto-research"
        ex._start_orchestrator_workflow(master)
        ex._activated_stages.update(stage_names[:4])
        for stage_name in stage_names[:4]:
            ex.complete_workflow_step(stage_name)
        ex._resolve_critical_stage_ids = lambda: set(stage_names)  # type: ignore[method-assign]

        assert ex.get_critical_unvisited_stages() == [
            "research-result-analysis",
            "research-paper-draft",
            "research-latex-export",
            "research-review-verification",
            "research-presentation-review",
        ]

    def test_skip_stages_returns_only_newly_skipped(self, mock_agent, tmp_path):
        stages = ["01-query", "02-search", "03-investigate"]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)

        ex._active_skill = skills["01-query"]
        ex._activated_stages.add("01-query")
        ex._last_skill_path = skills["01-query"].path

        # Mix of activated, already-skipped, and new
        ex.skip_stages(["02-search"], "first batch")
        newly = ex.skip_stages(["01-query", "02-search", "03-investigate"], "second batch")
        # 01-query is activated, 02-search already skipped → only 03-investigate is new
        assert newly == ["03-investigate"]


# ---------------------------------------------------------------------------
# SkipStagesTool tests
# ---------------------------------------------------------------------------

import asyncio

from copanion.tools.skill_tools import SkipStagesTool


class TestSkipStagesTool:
    """Tests for the skip_stages tool."""

    def _run(self, coro):
        # ``asyncio.run`` creates a fresh loop per call and tears it down
        # cleanly. Using ``asyncio.get_event_loop().run_until_complete``
        # here is fragile under ``asyncio_mode = "auto"`` (configured in
        # pyproject.toml): once an earlier async test runs, pytest-asyncio
        # closes its loop, and a subsequent ``get_event_loop`` call from a
        # SYNC test method like the ones in this class returns the closed
        # loop — leading to cascading ``RuntimeError: Event loop is closed``
        # failures whose ordering depends on which other test files run
        # first. ``asyncio.run`` sidesteps that entirely.
        return asyncio.run(coro)

    def test_tool_name(self, mock_agent, tmp_path):
        ex, _ = _setup_pipeline_executor(mock_agent, tmp_path, ["01-a"])
        tool = SkipStagesTool(ex)
        assert tool.name == "skip_stages"

    def test_tool_schema_has_required_fields(self, mock_agent, tmp_path):
        ex, _ = _setup_pipeline_executor(mock_agent, tmp_path, ["01-a"])
        tool = SkipStagesTool(ex)
        schema = tool.input_schema
        assert "stage_names" in schema["properties"]
        assert "reason" in schema["properties"]
        assert "stage_names" in schema["required"]
        assert "reason" in schema["required"]

    def test_execute_skips_and_reports(self, mock_agent, tmp_path):
        stages = ["01-query", "02-search", "03-investigate"]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)
        ex._active_skill = skills["01-query"]
        ex._activated_stages.add("01-query")
        ex._last_skill_path = skills["01-query"].path

        tool = SkipStagesTool(ex)
        result = self._run(tool.execute(
            stage_names=["02-search", "03-investigate"],
            reason="simple lookup",
        ))
        assert "Skipped 2 stage(s)" in result
        assert "All stages are now visited or skipped" in result

    def test_execute_empty_list(self, mock_agent, tmp_path):
        ex, _ = _setup_pipeline_executor(mock_agent, tmp_path, ["01-a"])
        tool = SkipStagesTool(ex)
        result = self._run(tool.execute(stage_names=[], reason="test"))
        assert "No stage names provided" in result

    def test_execute_empty_reason(self, mock_agent, tmp_path):
        ex, _ = _setup_pipeline_executor(mock_agent, tmp_path, ["01-a"])
        tool = SkipStagesTool(ex)
        result = self._run(tool.execute(stage_names=["01-a"], reason="  "))
        assert "reason is required" in result

    def test_execute_shows_remaining_unvisited(self, mock_agent, tmp_path):
        stages = ["01-query", "02-search", "03-investigate"]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)
        ex._active_skill = skills["01-query"]
        ex._activated_stages.add("01-query")
        ex._last_skill_path = skills["01-query"].path

        tool = SkipStagesTool(ex)
        result = self._run(tool.execute(
            stage_names=["03-investigate"],
            reason="not needed",
        ))
        assert "Still unvisited: 02-search" in result

    def test_skip_rejects_critical_stage(self, mock_agent, tmp_path, monkeypatch):
        """skip_stages must refuse stages whose ID is returned by the
        master skill's critical_stages_script — agents cannot self-bypass
        the empirical core of a research pipeline by faking a survey
        classification."""
        stages = [
            "01-classify", "02-survey", "03-related", "04-method",
            "05-experiment", "06-results", "07-paper",
        ]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)
        ex._active_skill = skills["01-classify"]
        ex._activated_stages.add("01-classify")
        ex._last_skill_path = skills["01-classify"].path
        # Pretend the master skill's script declares method/experiment/results critical.
        monkeypatch.setattr(
            ex,
            "_resolve_critical_stage_ids",
            lambda: {"04-method", "05-experiment", "06-results"},
        )

        tool = SkipStagesTool(ex)
        result = self._run(tool.execute(
            stage_names=["04-method", "05-experiment", "06-results", "07-paper"],
            reason="task is narrow — survey only",
        ))
        # 07-paper allowed (not in critical set); 04/05/06 rejected.
        assert "Skipped 1 stage(s): 07-paper" in result
        assert "REJECTED 3 stage(s) as critical" in result
        assert "04-method" in result and "05-experiment" in result and "06-results" in result
        # Executor state confirms the rejection.
        assert "07-paper" in ex._skipped_stages
        assert "04-method" not in ex._skipped_stages
        assert "05-experiment" not in ex._skipped_stages
        assert "06-results" not in ex._skipped_stages

    def test_skip_rejects_critical_canonical_stage_names(self, mock_agent, tmp_path, monkeypatch):
        """Critical-stage protection must also work for promoted workflow
        steps whose skill names are not numbered."""
        stages = [
            "research-topic-init",
            "research-problem-decompose",
            "research-method-design",
            "research-experiment-design",
            "research-paper-draft",
        ]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)
        ex._active_skill = skills["research-topic-init"]
        ex._activated_stages.add("research-topic-init")
        ex._workflow_state["steps"] = [
            {"order": idx, "skill": name, "status": "pending"}
            for idx, name in enumerate(stages, start=1)
        ]
        monkeypatch.setattr(
            ex,
            "_resolve_critical_stage_ids",
            lambda: {
                "research-method-design",
                "research-experiment-design",
                "research-paper-draft",
            },
        )

        tool = SkipStagesTool(ex)
        result = self._run(tool.execute(
            stage_names=[
                "research-method-design",
                "research-experiment-design",
                "research-paper-draft",
            ],
            reason="user says these steps are unnecessary",
        ))

        assert "REJECTED 3 stage(s) as critical" in result
        assert "research-method-design" in result
        assert "research-experiment-design" in result
        assert "research-paper-draft" in result
        assert "research-method-design" not in ex._skipped_stages
        assert "research-experiment-design" not in ex._skipped_stages
        assert "research-paper-draft" not in ex._skipped_stages

    def test_skip_defers_paper_type_sensitive_stages_until_llm_type_exists(
        self, mock_agent, tmp_path, monkeypatch,
    ):
        """When .paper_type is missing, do not guess from task text.
        Ask the agent to run research-topic-init before skipping empirical
        stages that may or may not be critical for the judged paper type.
        """
        stages = [
            "research-topic-init",
            "research-method-design",
            "research-experiment-design",
            "research-paper-draft",
        ]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)
        ex._active_skill = skills["research-topic-init"]
        ex._activated_stages.add("research-topic-init")
        ex._workflow_state["steps"] = [
            {"order": idx, "skill": name, "status": "pending"}
            for idx, name in enumerate(stages, start=1)
        ]
        monkeypatch.setattr(
            ex,
            "_resolve_critical_stage_ids",
            lambda: {
                "research-topic-init",
                "research-method-design",
                "research-experiment-design",
                "research-paper-draft",
            },
        )
        monkeypatch.setattr(
            ex,
            "_run_critical_stages_script",
            lambda: {
                "paper_type_status": "missing",
                "critical_stage_ids": [
                    "research-topic-init",
                    "research-method-design",
                    "research-experiment-design",
                    "research-paper-draft",
                ],
            },
        )

        tool = SkipStagesTool(ex)
        result = self._run(tool.execute(
            stage_names=[
                "research-method-design",
                "research-experiment-design",
            ],
            reason="the user requested a survey, but type has not been judged",
        ))

        assert "DEFERRED paper-type-sensitive skip decision" in result
        assert "research-topic-init" in result
        assert "research-method-design" not in ex._skipped_stages
        assert "research-experiment-design" not in ex._skipped_stages

    def test_skip_defers_when_paper_type_workspace_is_unresolved(
        self, mock_agent, tmp_path, monkeypatch,
    ):
        stages = [
            "research-topic-init",
            "research-experiment-run",
            "research-paper-draft",
        ]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)
        ex._active_skill = skills["research-topic-init"]
        ex._workflow_state["steps"] = [
            {"order": idx, "skill": name, "status": "pending"}
            for idx, name in enumerate(stages, start=1)
        ]
        monkeypatch.setattr(
            ex,
            "_resolve_critical_stage_ids",
            lambda: set(stages),
        )
        monkeypatch.setattr(
            ex,
            "_run_critical_stages_script",
            lambda: {
                "paper_type_status": "workspace_missing",
                "critical_stage_ids": stages,
            },
        )

        tool = SkipStagesTool(ex)
        result = self._run(tool.execute(
            stage_names=["research-experiment-run"],
            reason="paper type has not been judged yet",
        ))

        assert "DEFERRED paper-type-sensitive skip decision" in result
        assert "research-experiment-run" not in ex._skipped_stages

    def test_skip_allowed_when_no_script_configured(self, mock_agent, tmp_path, monkeypatch):
        """When no critical_stages_script is configured, skip_stages must
        retain its legacy permissive behavior (backward compatibility)."""
        stages = ["01-a", "02-b", "03-c"]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)
        ex._active_skill = skills["01-a"]
        ex._activated_stages.add("01-a")
        # No script configured → returns None.
        monkeypatch.setattr(ex, "_resolve_critical_stage_ids", lambda: None)

        tool = SkipStagesTool(ex)
        result = self._run(tool.execute(
            stage_names=["02-b", "03-c"],
            reason="narrow",
        ))
        assert "Skipped 2 stage(s)" in result
        assert "REJECTED" not in result


class TestRejectedSkipDoesNotReachDurableState:
    """A refused skip must not survive as a durable ``skipped`` row.

    ``update_workflow`` used to write the row status before delegating to
    ``skip_stages``, so a skip the critical-stage guard rejected still let the
    pipeline advance past that stage.
    """

    def _executor_with_workflow(self, mock_agent, tmp_path):
        stages = ["01-query", "02-search", "03-investigate"]
        ex, skills = _setup_pipeline_executor(mock_agent, tmp_path, stages)
        ex._workflow_state.update({
            "orchestrator": "pipeline",
            "steps": [
                {
                    "id": name,
                    "skill": name,
                    "description": name,
                    "status": "todo",
                    "result": "",
                    "order": index + 1,
                    "origin": "canonical",
                }
                for index, name in enumerate(stages)
            ],
        })
        return ex

    def _row_status(self, ex, skill):
        return next(
            step["status"]
            for step in ex._workflow_state["steps"]
            if step["skill"] == skill
        )

    def test_guard_rejected_skip_leaves_row_untouched(self, mock_agent, tmp_path, monkeypatch):
        ex = self._executor_with_workflow(mock_agent, tmp_path)
        # Guard treats every stage as critical, so the skip must be refused.
        monkeypatch.setattr(ex, "_resolve_critical_stage_ids", lambda: {"03-investigate"})

        ex.update_workflow(skipped=["03-investigate"], reason="blocked; moving on")

        assert ex.get_skipped_stages() == set()
        assert self._row_status(ex, "03-investigate") == "todo"

    def test_allowed_skip_still_records_normally(self, mock_agent, tmp_path, monkeypatch):
        ex = self._executor_with_workflow(mock_agent, tmp_path)
        monkeypatch.setattr(ex, "_resolve_critical_stage_ids", lambda: set())

        ex.update_workflow(skipped=["03-investigate"], reason="not applicable")

        assert "03-investigate" in ex.get_skipped_stages()
        assert self._row_status(ex, "03-investigate") == "skipped"


class TestInsertedSkipRespectsGuard:
    """An inserted row must not skip a stage the guard refuses."""

    def _executor(self, mock_agent, tmp_path):
        ex, _ = _setup_pipeline_executor(
            mock_agent, tmp_path, ["01-query", "02-search", "03-investigate"]
        )
        ex._workflow_state.update({"orchestrator": "pipeline", "steps": []})
        return ex

    def _row(self, ex, skill):
        return next(
            step for step in ex._workflow_state["steps"] if step["skill"] == skill
        )

    def test_inserted_skip_of_critical_stage_is_downgraded(
        self, mock_agent, tmp_path, monkeypatch
    ):
        ex = self._executor(mock_agent, tmp_path)
        monkeypatch.setattr(ex, "_resolve_critical_stage_ids", lambda: {"03-investigate"})

        ex.update_workflow(
            inserted=[{"skill": "03-investigate", "status": "skipped"}],
            reason="blocked; moving on",
        )

        assert ex.get_skipped_stages() == set()
        assert self._row(ex, "03-investigate")["status"] == "todo"

    def test_inserted_skip_of_normal_stage_is_kept(
        self, mock_agent, tmp_path, monkeypatch
    ):
        ex = self._executor(mock_agent, tmp_path)
        monkeypatch.setattr(ex, "_resolve_critical_stage_ids", lambda: set())

        ex.update_workflow(
            inserted=[{"skill": "03-investigate", "status": "skipped"}],
            reason="not applicable",
        )

        assert "03-investigate" in ex.get_skipped_stages()
        assert self._row(ex, "03-investigate")["status"] == "skipped"


def test_direct_executor_activation_honors_transition_guard(
    executor, tmp_path, monkeypatch
):
    parent = _make_skill(tmp_path, "orchestrator")
    parent.metadata.kind = "orchestrator"
    parent.metadata.on_step_transition = "transition.py"
    child = _make_skill(tmp_path, "child")
    child.metadata.parent_skill = parent.name
    executor.registry.get.side_effect = (
        lambda name: parent if name == parent.name else child
    )
    monkeypatch.setattr(
        executor,
        "run_step_transition_guard",
        lambda *args, **kwargs: "reserve active",
    )

    assert executor.activate_skill("child") is None
    assert executor.get_active_skill() is None
    assert executor._last_activation_guard == "reserve active"
