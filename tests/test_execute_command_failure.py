import sys
import json

import pytest

from copanion.core.exceptions import ShellError
from copanion.core.execution_context import ExecutionContext
from copanion.tools.shell.tools import (
    ExecuteCommandTool,
    StartBackgroundCommandTool,
    _cmd_log_path_var,
    _gpu_policy_var,
)
from copanion.tools.research.validate_code import ValidateExperimentCodeTool


@pytest.mark.asyncio
async def test_execute_command_nonzero_exit_raises_shell_error():
    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    command = f'"{sys.executable}" -c "import sys; print(\'boom\', file=sys.stderr); sys.exit(7)"'

    with pytest.raises(ShellError) as excinfo:
        await tool.execute(command=command)

    message = str(excinfo.value)
    assert "Command failed with code 7" in message


@pytest.mark.asyncio
async def test_execute_command_binds_workspace_environment(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    context = ExecutionContext(
        session_id="session-test",
        cwd=str(workspace),
        workspace_root=str(workspace),
        subprocess_env={
            "COPANION_WORKSPACE_ROOT": "/stale",
        },
    )
    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    command = (
        f'"{sys.executable}" -c "import os; '
        "print(os.environ['COPANION_WORKSPACE_ROOT'])\""
    )

    output = await tool.execute_with_context(context, command=command)

    assert str(workspace) in output


@pytest.mark.asyncio
async def test_background_command_binds_workspace_environment(tmp_path, monkeypatch):
    import copanion.tools.shell.tools as shell_tools

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    context = ExecutionContext(
        session_id="session-test",
        cwd=str(workspace),
        workspace_root=str(workspace),
        subprocess_env={
            "COPANION_WORKSPACE_ROOT": "/stale",
        },
    )
    captured = {}
    tool = StartBackgroundCommandTool(log_dir=str(tmp_path), safe_mode=False)

    async def fake_execute(**kwargs):
        captured.update(shell_tools._build_subprocess_env())
        return "started"

    monkeypatch.setattr(tool, "execute", fake_execute)

    assert await tool.execute_with_context(context, command="printf ok") == "started"
    assert captured["COPANION_WORKSPACE_ROOT"] == str(workspace)


def test_windows_python_inline_rewrite_preserves_shell_suffix(monkeypatch):
    import copanion.tools.shell.tools as shell_tools

    monkeypatch.setattr(shell_tools.os, "name", "nt")
    command = 'python -u -c "print(\'ok\')" && echo done'

    rewritten = ExecuteCommandTool._rewrite_windows_python_multiline_c(command)

    assert " -c " not in rewritten
    assert rewritten.startswith("python -u ")
    assert rewritten.endswith(" && echo done")
    assert ExecuteCommandTool._windows_python_exec_args(rewritten) is None


def test_windows_python_exec_args_only_for_simple_script(monkeypatch):
    import copanion.tools.shell.tools as shell_tools

    monkeypatch.setattr(shell_tools.os, "name", "nt")
    simple = '"C:\\Python\\python.exe" "C:\\tmp\\script.py" --flag value'
    compound = '"C:\\Python\\python.exe" "C:\\tmp\\script.py" && echo done'

    assert ExecuteCommandTool._windows_python_exec_args(simple) == [
        "C:\\Python\\python.exe",
        "C:\\tmp\\script.py",
        "--flag",
        "value",
    ]
    assert ExecuteCommandTool._windows_python_exec_args(compound) is None


@pytest.mark.asyncio
async def test_execute_command_returns_stdout_for_success():
    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    command = f'"{sys.executable}" -c "print(\'hello from stdout\')"'

    result = await tool.execute(command=command)

    assert "hello from stdout" in result


@pytest.mark.asyncio
async def test_start_background_command_ignores_unsafe_custom_log_file(tmp_path):
    tool = StartBackgroundCommandTool(log_dir=str(tmp_path), safe_mode=False)
    unsafe_log_file = "for i in 1 2 3; do\n  echo $i\ndone && " + ("x" * 300)

    result = await tool.execute(
        command=f'"{sys.executable}" -c "print(\'background ok\')"',
        log_file=unsafe_log_file,
    )

    assert "Background job started successfully" in result
    assert "Ignored unsafe custom log_file" in result
    assert "/bg_jobs/" in result
    assert "output.log" in result


@pytest.mark.asyncio
async def test_execute_command_injects_dynamic_gpu_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("COPANION_GPU_LOCK_DIR", str(tmp_path / "gpu-locks"))
    token = _gpu_policy_var.set({
        "max_gpus": 1,
        "allowed_devices": ["2"],
        "source": "test",
        "constrained": True,
    })
    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    command = (
        f'"{sys.executable}" -c "import os; '
        "print(os.environ.get('CUDA_VISIBLE_DEVICES', '<missing>'))\""
    )
    try:
        result = await tool.execute(command=command)
    finally:
        _gpu_policy_var.reset(token)

    assert "2" in result


@pytest.mark.asyncio
async def test_execute_command_rejects_cuda_visible_devices_over_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("COPANION_GPU_LOCK_DIR", str(tmp_path / "gpu-locks"))
    token = _gpu_policy_var.set({
        "max_gpus": 1,
        "allowed_devices": ["0"],
        "source": "test",
        "constrained": True,
    })
    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    try:
        with pytest.raises(ShellError) as excinfo:
            await tool.execute(
                command=f"CUDA_VISIBLE_DEVICES=0,1 {sys.executable} -c \"print('bad')\""
            )
    finally:
        _gpu_policy_var.reset(token)

    assert "GPU QUOTA" in str(excinfo.value)


@pytest.mark.asyncio
async def test_execute_command_does_not_reserve_gpu_for_plain_cpu_command(tmp_path, monkeypatch):
    monkeypatch.setenv("COPANION_GPU_LOCK_DIR", str(tmp_path / "gpu-locks"))
    token = _gpu_policy_var.set({
        "max_gpus": 2,
        "allowed_devices": ["7", "8"],
        "source": "test",
        "constrained": True,
    })
    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    try:
        result = await tool.execute(command=f"{sys.executable} -c \"print('cpu probe')\"")
    finally:
        _gpu_policy_var.reset(token)

    assert "cpu probe" in result
    assert not list((tmp_path / "gpu-locks").glob("*.lock"))


@pytest.mark.asyncio
async def test_execute_command_soft_masks_plain_command_without_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("COPANION_GPU_LOCK_DIR", str(tmp_path / "gpu-locks"))
    token = _gpu_policy_var.set({
        "max_gpus": 2,
        "allowed_devices": ["7", "8"],
        "source": "test",
        "constrained": True,
    })
    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    command = (
        f'"{sys.executable}" -c "import os; '
        "print(os.environ.get(chr(67)+chr(85)+chr(68)+chr(65)+chr(95)+"
        "chr(86)+chr(73)+chr(83)+chr(73)+chr(66)+chr(76)+chr(69)+"
        "chr(95)+chr(68)+chr(69)+chr(86)+chr(73)+chr(67)+chr(69)+chr(83)))\""
    )
    try:
        result = await tool.execute(command=command)
    finally:
        _gpu_policy_var.reset(token)

    assert "7,8" in result
    assert not list((tmp_path / "gpu-locks").glob("*.lock"))


@pytest.mark.asyncio
async def test_execute_command_gpu_quota_error_suggests_human_choice(tmp_path, monkeypatch):
    monkeypatch.setenv("COPANION_GPU_LOCK_DIR", str(tmp_path / "gpu-locks"))
    token = _gpu_policy_var.set({
        "max_gpus": 1,
        "allowed_devices": [],
        "source": "test",
        "constrained": True,
    })
    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    try:
        with pytest.raises(ShellError) as excinfo:
            await tool.execute(command=f"{sys.executable} train.py")
    finally:
        _gpu_policy_var.reset(token)

    message = str(excinfo.value)
    assert "GPU QUOTA" in message
    assert "wait for GPUs" in message
    assert "change the task plan" in message


@pytest.mark.asyncio
async def test_execute_command_timeout_raises_shell_error():
    tool = ExecuteCommandTool(timeout=1, safe_mode=False)
    command = f'"{sys.executable}" -c "import time; time.sleep(5)"'

    with pytest.raises(ShellError) as excinfo:
        await tool.execute(command=command)

    message = str(excinfo.value)
    assert "Command timeout" in message
    assert "recovery hint" in message
    assert "start_background_command" in message
    assert "Do not proceed to result analysis" in message


@pytest.mark.asyncio
async def test_execute_command_timeout_hint_points_to_existing_log(tmp_path):
    tool = ExecuteCommandTool(timeout=1, safe_mode=False)
    log_path = tmp_path / "cmd_output" / "timeout.log"
    token = _cmd_log_path_var.set(log_path)
    command = f'"{sys.executable}" -c "import time; time.sleep(5)"'

    try:
        with pytest.raises(ShellError) as excinfo:
            await tool.execute(command=command)
    finally:
        _cmd_log_path_var.reset(token)

    message = str(excinfo.value)
    assert str(log_path) in message
    assert log_path.exists()


@pytest.mark.asyncio
async def test_execute_command_blocks_unchanged_failed_validated_python(tmp_path):
    script = tmp_path / "experiment.py"
    script.write_text(
        "import ctypes\n"
        "if __name__ == '__main__': print('would run')\n",
        encoding="utf-8",
    )
    validator = ValidateExperimentCodeTool()
    validation = await validator.execute(directory_path=str(tmp_path))
    assert "FAILED" in validation

    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    with pytest.raises(ShellError) as excinfo:
        await tool.execute(command=f"cd {tmp_path} && {sys.executable} experiment.py")

    message = str(excinfo.value)
    assert "VALIDATION GATE" in message
    assert "validate_experiment_code" in message
    assert "experiment.py" in message


@pytest.mark.asyncio
async def test_execute_command_allows_after_validation_passes(tmp_path):
    script = tmp_path / "experiment.py"
    script.write_text(
        "import ctypes\n"
        "if __name__ == '__main__': print('unsafe')\n",
        encoding="utf-8",
    )
    validator = ValidateExperimentCodeTool()
    assert "FAILED" in await validator.execute(directory_path=str(tmp_path))
    script.write_text(
        "if __name__ == '__main__': print('fixed')\n",
        encoding="utf-8",
    )
    assert "PASSED" in await validator.execute(directory_path=str(tmp_path))

    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    result = await tool.execute(command=f"cd {tmp_path} && {sys.executable} experiment.py")

    assert "fixed" in result
    receipt_path = tmp_path / ".copanion_experiment_run_receipt.json"
    assert receipt_path.is_file()
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["exit_code"] == 0
    assert receipt["script"].endswith("experiment.py")
    assert receipt["validation_status"] == "passed"


@pytest.mark.asyncio
async def test_execute_command_blocks_stale_validation_after_edit(tmp_path):
    script = tmp_path / "experiment.py"
    script.write_text(
        "if __name__ == '__main__': print('first version')\n",
        encoding="utf-8",
    )
    validator = ValidateExperimentCodeTool()
    assert "PASSED" in await validator.execute(directory_path=str(tmp_path))
    script.write_text(
        "if __name__ == '__main__': print('edited after validation')\n",
        encoding="utf-8",
    )

    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    with pytest.raises(ShellError) as excinfo:
        await tool.execute(command=f"cd {tmp_path} && {sys.executable} experiment.py")

    message = str(excinfo.value)
    assert "VALIDATION GATE" in message
    assert "stale fingerprints" in message
    assert "current passing validate_experiment_code" in message


@pytest.mark.asyncio
async def test_execute_command_blocks_unvalidated_experiment_launcher(tmp_path):
    exp_dir = tmp_path / "experiment"
    exp_dir.mkdir()
    script = exp_dir / "experiment.py"
    script.write_text(
        "if __name__ == '__main__': print('unvalidated experiment')\n",
        encoding="utf-8",
    )

    tool = ExecuteCommandTool(timeout=10, safe_mode=False)
    with pytest.raises(ShellError) as excinfo:
        await tool.execute(command=f"cd {tmp_path} && {sys.executable} experiment/experiment.py")

    message = str(excinfo.value)
    assert "VALIDATION GATE" in message
    assert "has not been validated" in message
    assert "validate_experiment_code" in message


@pytest.mark.asyncio
async def test_start_background_command_uses_validation_gate(tmp_path):
    script = tmp_path / "experiment.py"
    script.write_text(
        "import ctypes\n"
        "if __name__ == '__main__': print('unsafe')\n",
        encoding="utf-8",
    )
    validator = ValidateExperimentCodeTool()
    assert "FAILED" in await validator.execute(directory_path=str(tmp_path))

    tool = StartBackgroundCommandTool(log_dir=str(tmp_path), safe_mode=False)
    with pytest.raises(ShellError) as excinfo:
        await tool.execute(
            command=f"{sys.executable} experiment.py",
            working_dir=str(tmp_path),
        )

    assert "VALIDATION GATE" in str(excinfo.value)


@pytest.mark.asyncio
async def test_start_background_command_blocks_shell_c_experiment_launcher(tmp_path):
    exp_dir = tmp_path / "experiment"
    exp_dir.mkdir()
    script = exp_dir / "run_matrix.py"
    script.write_text(
        "if __name__ == '__main__': print('unvalidated matrix')\n",
        encoding="utf-8",
    )

    tool = StartBackgroundCommandTool(log_dir=str(tmp_path), safe_mode=False)
    with pytest.raises(ShellError) as excinfo:
        await tool.execute(
            command=f"bash -lc 'cd {exp_dir} && {sys.executable} run_matrix.py'",
            working_dir=str(tmp_path),
        )

    message = str(excinfo.value)
    assert "VALIDATION GATE" in message
    assert "run_matrix.py" in message
    assert "has not been validated" in message


@pytest.mark.asyncio
async def test_start_background_command_blocks_shell_c_python_module_launcher(tmp_path):
    exp_dir = tmp_path / "experiment"
    exp_dir.mkdir()
    (exp_dir / "run_matrix.py").write_text(
        "if __name__ == '__main__': print('module launcher')\n",
        encoding="utf-8",
    )

    tool = StartBackgroundCommandTool(log_dir=str(tmp_path), safe_mode=False)
    with pytest.raises(ShellError) as excinfo:
        await tool.execute(
            command=f"bash -lc 'cd {exp_dir} && {sys.executable} -m run_matrix'",
            working_dir=str(tmp_path),
        )

    message = str(excinfo.value)
    assert "VALIDATION GATE" in message
    assert "run_matrix.py" in message
    assert "has not been validated" in message


def test_validation_gate_detects_python_inside_shell_c_cd(tmp_path):
    exp_dir = tmp_path / "experiment"
    exp_dir.mkdir()
    (exp_dir / "run_matrix.py").write_text("print('x')\n", encoding="utf-8")

    scripts = ExecuteCommandTool._direct_scripts_for_command(
        f"bash -lc 'cd {exp_dir} && {sys.executable} run_matrix.py'",
        str(tmp_path),
    )

    assert exp_dir / "run_matrix.py" in scripts


def test_validation_gate_detects_python_module_inside_shell_c_cd(tmp_path):
    exp_dir = tmp_path / "experiment"
    exp_dir.mkdir()
    (exp_dir / "run_matrix.py").write_text("print('x')\n", encoding="utf-8")

    scripts = ExecuteCommandTool._direct_scripts_for_command(
        f"bash -lc 'cd {exp_dir} && {sys.executable} -m run_matrix'",
        str(tmp_path),
    )

    assert exp_dir / "run_matrix.py" in scripts


def test_validation_gate_detects_shell_c_with_compact_separator(tmp_path):
    exp_dir = tmp_path / "experiment"
    exp_dir.mkdir()
    (exp_dir / "run_matrix.py").write_text("print('x')\n", encoding="utf-8")

    scripts = ExecuteCommandTool._direct_scripts_for_command(
        f"bash -lc 'cd {exp_dir};{sys.executable} run_matrix.py'",
        str(tmp_path),
    )

    assert exp_dir / "run_matrix.py" in scripts


def test_validation_gate_detects_python_after_cd_newline(tmp_path):
    exp_dir = tmp_path / "experiment"
    exp_dir.mkdir()
    script = exp_dir / "run_matrix.py"
    script.write_text("print('x')\n", encoding="utf-8")

    scripts = ExecuteCommandTool._direct_scripts_for_command(
        f"cd {exp_dir}\n{sys.executable} run_matrix.py",
        str(tmp_path),
    )

    assert scripts == [script]


def test_validation_gate_tracks_chained_relative_cd(tmp_path):
    exp_dir = tmp_path / "work" / "experiment"
    exp_dir.mkdir(parents=True)
    script = exp_dir / "train.py"
    script.write_text("print('x')\n", encoding="utf-8")

    scripts = ExecuteCommandTool._direct_scripts_for_command(
        "cd work && cd experiment && python train.py",
        str(tmp_path),
    )

    assert scripts == [script]


def test_validation_gate_detects_pythonpath_module_launcher(tmp_path):
    exp_dir = tmp_path / "experiment"
    exp_dir.mkdir()
    script = exp_dir / "train.py"
    script.write_text("print('x')\n", encoding="utf-8")

    scripts = ExecuteCommandTool._direct_scripts_for_command(
        f"PYTHONPATH={exp_dir} python -m train",
        str(tmp_path),
    )

    assert script in scripts


def test_validation_gate_ignores_python_paths_inside_heredoc_source(tmp_path):
    scripts = ExecuteCommandTool._direct_scripts_for_command(
        """python - <<'PY'
entry = 'exp' + 'eriment.py'
print('diagnostic.py', entry)
PY
""",
        str(tmp_path),
    )

    assert scripts == []


def test_validation_gate_ignores_python_paths_inside_command_string(tmp_path):
    scripts = ExecuteCommandTool._direct_scripts_for_command(
        "python -c \"target='not_a_launcher.py'\"",
        str(tmp_path),
    )

    assert scripts == []


def test_validation_gate_detects_script_after_python_stdin_segment(tmp_path):
    script = tmp_path / "run_matrix.py"
    script.write_text("print('x')\n", encoding="utf-8")
    scripts = ExecuteCommandTool._direct_scripts_for_command(
        """python - <<'PY'; python run_matrix.py
print('not_a_launcher.py')
PY
""",
        str(tmp_path),
    )

    assert scripts == [script]


def test_validation_gate_detects_script_after_python_command_string_newline(tmp_path):
    script = tmp_path / "run_matrix.py"
    script.write_text("print('x')\n", encoding="utf-8")
    scripts = ExecuteCommandTool._direct_scripts_for_command(
        "python -c \"target='not_a_launcher.py'\"\npython run_matrix.py",
        str(tmp_path),
    )

    assert scripts == [script]


def test_validation_gate_detects_script_after_ordinary_heredoc(tmp_path):
    script = tmp_path / "run_matrix.py"
    script.write_text("print('x')\n", encoding="utf-8")
    scripts = ExecuteCommandTool._direct_scripts_for_command(
        """python - <<'PY'
print('not_a_launcher.py')
PY
python run_matrix.py
""",
        str(tmp_path),
    )

    assert scripts == [script]


def test_validation_gate_ignores_python_assignment_inside_heredoc(tmp_path):
    scripts = ExecuteCommandTool._direct_scripts_for_command(
        """python - <<'PY'
x = 1; python = child.py
PY
""",
        str(tmp_path),
    )

    assert scripts == []


def test_validation_gate_does_not_treat_quoted_heredoc_marker_as_operator(tmp_path):
    script = tmp_path / "run_matrix.py"
    script.write_text("print('x')\n", encoding="utf-8")
    scripts = ExecuteCommandTool._direct_scripts_for_command(
        "python -c \"print('<<EOF')\"\npython run_matrix.py",
        str(tmp_path),
    )

    assert scripts == [script]


def test_validation_gate_handles_python_options_and_output_redirects(tmp_path):
    assert ExecuteCommandTool._direct_scripts_for_command(
        "python -ic \"target='not_a_launcher.py'\"",
        str(tmp_path),
    ) == []
    assert ExecuteCommandTool._direct_scripts_for_command(
        "python -X pycache_prefix=cache.py -c \"print('x')\"",
        str(tmp_path),
    ) == []
    assert ExecuteCommandTool._direct_scripts_for_command(
        "python -c \"print('x')\" > output.py",
        str(tmp_path),
    ) == []


def test_validation_gate_detects_shell_c_after_option_value(tmp_path):
    script = tmp_path / "run_matrix.py"
    script.write_text("print('x')\n", encoding="utf-8")
    scripts = ExecuteCommandTool._direct_scripts_for_command(
        "bash -o pipefail -c 'python run_matrix.py'",
        str(tmp_path),
    )

    assert scripts == [script]

    scripts = ExecuteCommandTool._direct_scripts_for_command(
        "bash -O extglob -c 'python run_matrix.py'",
        str(tmp_path),
    )

    assert scripts == [script]

    scripts = ExecuteCommandTool._direct_scripts_for_command(
        "bash --command 'python run_matrix.py'",
        str(tmp_path),
    )

    assert scripts == [script]


def test_compound_command_signature_uses_failing_script_stage():
    tool = ExecuteCommandTool(safe_mode=False)
    command = """python - <<'PY'
from pathlib import Path
Path('paper.tex').write_text('broken')
PY
cd deliverables && xelatex -interaction=nonstopmode paper.tex > build.log 2>&1
"""

    assert tool._command_signature(command) == "xelatex paper.tex"


def test_document_build_timeout_cap_applies_without_override():
    tool = ExecuteCommandTool(timeout=7200, safe_mode=False)

    assert tool._document_build_timeout_cap(
        "cd deliverables && xelatex -interaction=nonstopmode paper.tex"
    ) == 300
    assert tool._document_build_timeout_cap("python train.py") is None


def test_import_name_error_is_not_reported_as_missing_package():
    tool = ExecuteCommandTool(safe_mode=False)
    command = "conda run -n research_exp python script.py"
    error = (
        "ImportError: cannot import name 'Client' from 'installed_pkg' "
        "(/env/site-packages/installed_pkg/__init__.py)"
    )

    hint = tool._missing_import_recovery_hint(command, output="", error=error)

    assert "installed module API mismatch" in hint
    assert "cannot import Client from installed_pkg" in hint
    assert "Missing Python package" not in hint
    assert "pip install installed_pkg" not in hint


def test_missing_package_hint_preserves_conda_prefix_with_spaces():
    tool = ExecuteCommandTool(safe_mode=False)
    command = (
        "/opt/conda/bin/conda run -p '/work/envs/research env' "
        "--no-capture-output "
        "python script.py"
    )

    hint = tool._missing_import_recovery_hint(
        command,
        output="",
        error="ModuleNotFoundError: No module named 'datasets'",
    )

    assert (
        "/opt/conda/bin/conda run -p '/work/envs/research env' "
        "--no-capture-output "
        "python -m pip install datasets"
    ) in hint


def test_missing_package_hint_ignores_script_prefix_flag():
    tool = ExecuteCommandTool(safe_mode=False)
    command = "conda run -n research python train.py -p config.toml"

    hint = tool._missing_import_recovery_hint(
        command,
        output="",
        error="ModuleNotFoundError: No module named 'datasets'",
    )

    assert "conda run -n research pip install datasets" in hint
    assert "conda run -p config.toml" not in hint


def test_missing_package_hint_uses_uv_for_direct_interpreter(monkeypatch):
    tool = ExecuteCommandTool(safe_mode=False)
    interpreter = "/work/research/.venv/bin/python"
    monkeypatch.setattr(
        "copanion.tools.shell.tools.shutil.which",
        lambda name: "/usr/bin/uv" if name == "uv" else None,
    )

    hint = tool._missing_import_recovery_hint(
        f"{interpreter} experiment.py",
        output="",
        error="ModuleNotFoundError: No module named 'sklearn'",
    )

    assert (
        f"/usr/bin/uv pip install --python {interpreter} sklearn" in hint
    )


def test_missing_package_hint_uses_uv_for_resolved_conda_interpreter(monkeypatch):
    tool = ExecuteCommandTool(safe_mode=False)
    interpreter = "/opt/conda/envs/research/bin/python"
    monkeypatch.setattr(
        "copanion.tools.shell.tools.shutil.which",
        lambda name: "/usr/bin/uv" if name == "uv" else None,
    )

    hint = tool._missing_import_recovery_hint(
        "conda run -p /opt/conda/envs/research --no-capture-output "
        f"{interpreter} experiment.py",
        output="",
        error="ModuleNotFoundError: No module named 'sklearn'",
    )

    assert (
        f"/usr/bin/uv pip install --python {interpreter} sklearn" in hint
    )


# ---------------------------------------------------------------------------
# Same-turn validate + experiment-launch must be split into two turns
# ---------------------------------------------------------------------------

def _barrier_stub(cwd):
    from types import SimpleNamespace

    return SimpleNamespace(_exec_ctx=SimpleNamespace(cwd=str(cwd)))


def test_same_turn_validate_and_launch_blocks_experiment_launch(tmp_path):
    from copanion.core.agent import Agent

    exp_dir = tmp_path / "experiment"
    exp_dir.mkdir()
    (exp_dir / "experiment.py").write_text("print('x')\n", encoding="utf-8")

    calls = [
        {"name": "validate_experiment_code", "input": {"directory_path": str(exp_dir)}},
        {
            "name": "start_background_command",
            "input": {
                "command": f"{sys.executable} experiment/experiment.py",
                "working_dir": str(tmp_path),
            },
        },
    ]

    Agent._mark_experiment_validation_barrier_violations(_barrier_stub(tmp_path), calls)

    assert "blocked_error" not in calls[0]
    assert "blocked_error" in calls[1]
    assert "separate turns" in calls[1]["blocked_error"]


def test_same_turn_validate_and_launch_allows_non_experiment_command(tmp_path):
    from copanion.core.agent import Agent

    exp_dir = tmp_path / "experiment"
    exp_dir.mkdir()
    (exp_dir / "experiment.py").write_text("print('x')\n", encoding="utf-8")

    calls = [
        {"name": "validate_experiment_code", "input": {"directory_path": str(exp_dir)}},
        {"name": "execute_command", "input": {"command": "ls -la", "working_dir": str(tmp_path)}},
    ]

    Agent._mark_experiment_validation_barrier_violations(_barrier_stub(tmp_path), calls)

    assert "blocked_error" not in calls[1]


def test_launch_without_same_turn_validate_is_not_blocked(tmp_path):
    from copanion.core.agent import Agent

    calls = [
        {
            "name": "start_background_command",
            "input": {
                "command": f"{sys.executable} experiment/experiment.py",
                "working_dir": str(tmp_path),
            },
        },
    ]

    Agent._mark_experiment_validation_barrier_violations(_barrier_stub(tmp_path), calls)

    assert "blocked_error" not in calls[0]

