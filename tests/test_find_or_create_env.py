import importlib.util
import json
import sys
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / "skills"
    / "auto-research"
    / "scripts"
    / "find_or_create_env.py"
)
SPEC = importlib.util.spec_from_file_location("find_or_create_env", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
env_helper = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = env_helper
SPEC.loader.exec_module(env_helper)


def _fake_python(prefix: Path) -> Path:
    python = prefix / "bin" / "python"
    python.parent.mkdir(parents=True, exist_ok=True)
    if not python.exists():
        python.symlink_to(sys.executable)
    return python


def test_run_treats_shell_metacharacters_as_plain_arguments():
    value = "alpha&echo injected;$(false)"

    returncode, output = env_helper.run(
        [sys.executable, "-c", "import sys; print(sys.argv[1])", value]
    )

    assert returncode == 0
    assert output == value


def test_list_uv_envs_finds_workspace_dot_venv(tmp_path, monkeypatch):
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    python = _fake_python(tmp_path / ".venv")

    environments = env_helper.list_uv_envs(str(tmp_path))

    assert environments == [
        (str((tmp_path / ".venv").resolve()), str(python.absolute()))
    ]


def test_relative_uv_project_environment_is_workspace_relative(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "envs/research")
    python = _fake_python(tmp_path / "envs" / "research")

    environments = env_helper.list_uv_envs(str(tmp_path))

    assert environments[0] == (
        str((tmp_path / "envs" / "research").resolve()),
        str(python.absolute()),
    )


def test_external_uv_project_environment_is_not_repaired(tmp_path, monkeypatch):
    external = tmp_path.parent / "shared-env"
    _fake_python(external)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(external))

    environments = env_helper.list_uv_envs(str(tmp_path))

    assert all(environment != str(external.resolve()) for environment, _ in environments)


def test_symlinked_workspace_venv_cannot_target_external_env(tmp_path, monkeypatch):
    external = tmp_path.parent / "shared-env"
    _fake_python(external)
    (tmp_path / ".venv").symlink_to(external, target_is_directory=True)
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)

    assert env_helper.list_uv_envs(str(tmp_path)) == []


def test_list_conda_envs_preserves_base_and_prefixes(monkeypatch):
    payload = {
        "root_prefix": "/opt/conda",
        "envs": ["/opt/conda", "/opt/conda/envs/research"],
    }
    monkeypatch.setattr(
        env_helper,
        "run",
        lambda command, timeout=60: (0, json.dumps(payload)),
    )

    assert env_helper.list_conda_envs() == [
        env_helper.CondaEnv("base", "/opt/conda"),
        env_helper.CondaEnv("research", "/opt/conda/envs/research"),
    ]


def test_check_uv_env_uses_uv_for_installs(tmp_path, monkeypatch):
    python = _fake_python(tmp_path / ".venv")

    def fake_run(command, timeout=60):
        script = command[-1] if command and command[-2:-1] == ["-c"] else ""
        if "torch.__version__" in script:
            return 0, "2.8.0"
        if "transformers.__version__" in script:
            return 0, "4.55.0"
        if "datasets.__version__" in script:
            return 0, "4.0.0"
        if "sentencepiece.__version__" in script:
            return 0, "0.2.1"
        if "sklearn.__version__" in script:
            return 0, "1.7.0"
        if "matplotlib.__version__" in script:
            return 0, "3.10.0"
        if "torch.cuda.is_available" in script:
            return 0, "CUDA: True GPUs: 2"
        raise AssertionError(command)

    monkeypatch.setattr(env_helper, "run", fake_run)
    info = env_helper.check_uv_env(str(tmp_path / ".venv"), str(python))

    assert info.manager == "uv"
    assert info.python_cmd == str(python)
    uv = env_helper.shutil.which("uv") or "uv"
    assert info.install_cmd == f"{uv} pip install --python {python}"
    assert info.cuda_available is True
    assert info.gpu_count == 2
    assert info.has_sklearn is True
    assert info.has_matplotlib is True


def test_auto_mode_prefers_uv_for_creation(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--workspace", str(tmp_path)],
    )
    monkeypatch.setattr(env_helper, "list_uv_envs", lambda workspace: [])

    def fake_run(command, timeout=60):
        if command == ["uv", "--version"]:
            return 0, "uv 0.11.12"
        if command == ["conda", "--version"]:
            return 1, "not found"
        raise AssertionError(command)

    selected = env_helper.EnvScore(
        name=str(tmp_path / ".venv"),
        manager="uv",
        python=str(tmp_path / ".venv" / "bin" / "python"),
        python_cmd=str(tmp_path / ".venv" / "bin" / "python"),
        install_cmd=(
            "uv pip install --python "
            + str(tmp_path / ".venv" / "bin" / "python")
        ),
        has_torch=True,
        has_transformers=True,
        has_datasets=True,
        has_sentencepiece=True,
        has_sklearn=True,
        has_matplotlib=True,
        cuda_available=True,
        gpu_count=1,
    )
    monkeypatch.setattr(env_helper, "run", fake_run)
    monkeypatch.setattr(
        env_helper,
        "create_uv_env",
        lambda prefix: selected,
    )

    env_helper.main()

    result_line = capsys.readouterr().out.strip().splitlines()[-1]
    assert result_line.startswith("ENV_RESULT_JSON:")
    payload = json.loads(result_line.removeprefix("ENV_RESULT_JSON:"))
    assert payload["manager"] == "uv"
    assert payload["environment"] == str(tmp_path / ".venv")
    assert payload["python_cmd"] == selected.python_cmd


def test_auto_mode_falls_back_to_conda_when_uv_creation_fails(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--workspace", str(tmp_path)],
    )
    monkeypatch.setattr(env_helper, "list_uv_envs", lambda workspace: [])
    monkeypatch.setattr(env_helper, "list_conda_envs", lambda: [])

    def fake_run(command, timeout=60):
        if command in (["uv", "--version"], ["conda", "--version"]):
            return 0, "available"
        raise AssertionError(command)

    selected = env_helper.EnvScore(
        name="research_exp",
        manager="conda",
        python="/opt/conda/envs/research_exp/bin/python",
        python_cmd="/opt/conda/envs/research_exp/bin/python",
        install_cmd=(
            "/opt/conda/envs/research_exp/bin/python -m pip install"
        ),
        has_torch=True,
        has_transformers=True,
        has_datasets=True,
        has_sentencepiece=True,
        has_sklearn=True,
        has_matplotlib=True,
        cuda_available=True,
    )
    monkeypatch.setattr(env_helper, "run", fake_run)
    monkeypatch.setattr(env_helper, "create_uv_env", lambda prefix: None)
    monkeypatch.setattr(
        env_helper,
        "create_conda_env",
        lambda name: selected,
    )

    env_helper.main()

    result_line = capsys.readouterr().out.strip().splitlines()[-1]
    payload = json.loads(result_line.removeprefix("ENV_RESULT_JSON:"))
    assert payload["manager"] == "conda"
    assert payload["environment"] == "research_exp"


def test_auto_mode_tries_conda_after_cpu_only_uv_creation(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--workspace", str(tmp_path)],
    )
    monkeypatch.setattr(env_helper, "list_uv_envs", lambda workspace: [])
    monkeypatch.setattr(env_helper, "list_conda_envs", lambda: [])
    monkeypatch.setattr(
        env_helper,
        "run",
        lambda command, timeout=60: (0, "available")
        if command in (["uv", "--version"], ["conda", "--version"])
        else (_ for _ in ()).throw(AssertionError(command)),
    )
    uv_cpu = env_helper.EnvScore(
        name=str(tmp_path / ".venv"),
        manager="uv",
        python=str(tmp_path / ".venv" / "bin" / "python"),
        python_cmd=str(tmp_path / ".venv" / "bin" / "python"),
        install_cmd="uv pip install",
        has_torch=True,
        has_transformers=True,
        has_datasets=True,
        has_sentencepiece=True,
        has_sklearn=True,
        has_matplotlib=True,
        cuda_available=False,
    )
    conda_gpu = env_helper.EnvScore(
        name="research_exp",
        manager="conda",
        manager_executable="conda",
        prefix="/opt/conda/envs/research_exp",
        python="/opt/conda/envs/research_exp/bin/python",
        python_cmd=(
            "conda run -p /opt/conda/envs/research_exp "
            "--no-capture-output python"
        ),
        install_cmd="conda install placeholder",
        has_torch=True,
        has_transformers=True,
        has_datasets=True,
        has_sentencepiece=True,
        has_sklearn=True,
        has_matplotlib=True,
        cuda_available=True,
        gpu_count=1,
    )
    monkeypatch.setattr(env_helper, "create_uv_env", lambda prefix: uv_cpu)
    monkeypatch.setattr(
        env_helper,
        "create_conda_env",
        lambda name: conda_gpu,
    )

    env_helper.main()

    payload = json.loads(
        capsys.readouterr().out.strip().splitlines()[-1].removeprefix(
            "ENV_RESULT_JSON:"
        )
    )
    assert payload["manager"] == "conda"
    assert payload["cuda_available"] is True


def test_create_uv_env_refuses_active_runtime(tmp_path, monkeypatch):
    active = tmp_path / ".venv"
    monkeypatch.setattr(env_helper.sys, "prefix", str(active))
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.setattr(
        env_helper,
        "run",
        lambda command, timeout=60: (_ for _ in ()).throw(
            AssertionError(command)
        ),
    )

    assert env_helper.create_uv_env(str(active)) is None


def test_create_conda_env_keeps_existing_prefix(tmp_path, monkeypatch):
    prefix = tmp_path / "conda" / "envs" / "research_exp"
    python = _fake_python(prefix)
    conda_env = env_helper.CondaEnv("research_exp", str(prefix))
    monkeypatch.setattr(env_helper, "list_conda_envs", lambda: [conda_env])
    monkeypatch.setattr(
        env_helper,
        "check_env",
        lambda name, prefix=None: env_helper.EnvScore(
            name=name,
            manager="conda",
            manager_executable="conda",
            prefix=prefix or "",
            python=str(python),
            python_cmd=(
                f"conda run -p {prefix} --no-capture-output python"
            ),
            install_cmd="conda install placeholder",
        ),
    )

    def fake_install(info, packages, **kwargs):
        info.has_torch = True
        info.has_transformers = True
        info.has_datasets = True
        info.has_sentencepiece = True
        info.has_sklearn = True
        info.has_matplotlib = True
        info.cuda_available = True
        return info

    monkeypatch.setattr(env_helper, "install_packages", fake_install)

    selected = env_helper.create_conda_env("research_exp")

    assert selected is not None
    assert selected.prefix == str(prefix)
    assert env_helper.result_payload(selected)["python_argv"][:4] == [
        "conda", "run", "-p", str(prefix),
    ]


def test_auto_mode_skips_active_conda_prefix(tmp_path, monkeypatch, capsys):
    active = tmp_path / "conda" / "envs" / "agents"
    research = tmp_path / "conda" / "envs" / "research"
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--manager", "conda", "--workspace", str(tmp_path)],
    )
    monkeypatch.setattr(env_helper.sys, "prefix", str(active))
    monkeypatch.setenv("CONDA_PREFIX", str(active))
    monkeypatch.setattr(
        env_helper,
        "list_conda_envs",
        lambda: [
            env_helper.CondaEnv("agents", str(active)),
            env_helper.CondaEnv("research", str(research)),
        ],
    )
    checked = []

    def fake_run(command, timeout=60):
        if command == ["uv", "--version"]:
            return 1, "not found"
        if command == ["conda", "--version"]:
            return 0, "conda 25"
        raise AssertionError(command)

    selected = env_helper.EnvScore(
        name="research",
        manager="conda",
        manager_executable="conda",
        prefix=str(research),
        python=str(research / "bin" / "python"),
        python_cmd=(
            f"conda run -p {research} --no-capture-output python"
        ),
        install_cmd=(
            f"conda run -p {research} --no-capture-output python "
            "-m pip install"
        ),
        has_torch=True,
        has_transformers=True,
        has_datasets=True,
        has_sentencepiece=True,
        has_sklearn=True,
        has_matplotlib=True,
        cuda_available=True,
    )

    def fake_check(name, prefix=None):
        checked.append((name, prefix))
        return selected

    monkeypatch.setattr(env_helper, "run", fake_run)
    monkeypatch.setattr(env_helper, "check_env", fake_check)

    env_helper.main()

    assert checked == [("research", str(research))]
    payload = json.loads(
        capsys.readouterr().out.strip().splitlines()[-1].removeprefix(
            "ENV_RESULT_JSON:"
        )
    )
    assert payload["environment"] == str(research)


def test_cpu_uv_candidate_repairs_cuda_only_once(tmp_path, monkeypatch, capsys):
    prefix = tmp_path / ".venv"
    python = prefix / "bin" / "python"
    candidate = env_helper.EnvScore(
        name=str(prefix),
        manager="uv",
        python=str(python),
        python_cmd=str(python),
        install_cmd=f"uv pip install --python {python}",
        has_torch=True,
        has_transformers=True,
        has_datasets=True,
        has_sentencepiece=True,
        has_sklearn=True,
        has_matplotlib=True,
        cuda_available=False,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--manager", "uv", "--workspace", str(tmp_path)],
    )
    monkeypatch.setattr(
        env_helper,
        "run",
        lambda command, timeout=60: (0, "uv")
        if command == ["uv", "--version"]
        else (1, "not found"),
    )
    monkeypatch.setattr(
        env_helper,
        "list_uv_envs",
        lambda workspace: [(str(prefix), str(python))],
    )
    monkeypatch.setattr(
        env_helper,
        "check_python_env",
        lambda name, python_path, manager: candidate,
    )
    monkeypatch.setattr(env_helper, "install_missing", lambda info: info)
    repairs = []

    def fake_repair(info):
        repairs.append(info.name)
        return info

    monkeypatch.setattr(env_helper, "repair_cuda", fake_repair)

    env_helper.main()

    assert repairs == [str(prefix)]
    assert "ENV_RESULT_JSON:" in capsys.readouterr().out


def test_cuda_repair_is_skipped_without_nvidia_runtime(monkeypatch):
    info = env_helper.EnvScore(
        name="cpu",
        manager="venv",
        python=sys.executable,
        python_cmd=sys.executable,
        install_cmd=f"{sys.executable} -m pip install",
        has_torch=True,
    )
    monkeypatch.setattr(
        env_helper,
        "run",
        lambda command, timeout=60: (1, "not found")
        if command == ["nvidia-smi", "-L"]
        else (_ for _ in ()).throw(AssertionError(command)),
    )

    assert env_helper.repair_cuda(info) is info


def test_no_manager_fallback_creates_isolated_venv(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--workspace", str(tmp_path)],
    )
    monkeypatch.setattr(
        env_helper,
        "run",
        lambda command, timeout=60: (1, "not found"),
    )
    selected = env_helper.EnvScore(
        name=str(tmp_path / ".venv"),
        manager="venv",
        python=str(tmp_path / ".venv" / "bin" / "python"),
        python_cmd=str(tmp_path / ".venv" / "bin" / "python"),
        install_cmd=(
            str(tmp_path / ".venv" / "bin" / "python")
            + " -m pip install"
        ),
        has_torch=True,
        has_transformers=True,
        has_datasets=True,
        has_sentencepiece=True,
        has_sklearn=True,
        has_matplotlib=True,
    )
    created = []
    monkeypatch.setattr(
        env_helper,
        "create_venv_env",
        lambda prefix: created.append(prefix) or selected,
    )

    env_helper.main()

    assert created == [str(tmp_path / ".venv")]
    payload = json.loads(
        capsys.readouterr().out.strip().splitlines()[-1].removeprefix(
            "ENV_RESULT_JSON:"
        )
    )
    assert payload["manager"] == "venv"
    assert payload["python"] != sys.executable


def test_existing_project_venv_is_used_without_uv(tmp_path, monkeypatch, capsys):
    python = _fake_python(tmp_path / ".venv")
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--workspace", str(tmp_path)],
    )
    monkeypatch.setattr(
        env_helper,
        "run",
        lambda command, timeout=60: (1, "not found"),
    )
    selected = env_helper.EnvScore(
        name=str(tmp_path / ".venv"),
        manager="venv",
        python=str(python),
        python_cmd=str(python),
        install_cmd=f"{python} -m pip install",
        has_torch=True,
        has_transformers=True,
        has_datasets=True,
        has_sentencepiece=True,
        has_sklearn=True,
        has_matplotlib=True,
    )
    monkeypatch.setattr(
        env_helper,
        "check_python_env",
        lambda name, python_path, manager: selected,
    )

    env_helper.main()

    payload = json.loads(
        capsys.readouterr().out.strip().splitlines()[-1].removeprefix(
            "ENV_RESULT_JSON:"
        )
    )
    assert payload["manager"] == "venv"
    assert payload["environment"] == str(tmp_path / ".venv")


def test_active_workspace_venv_uses_experiment_fallback(
    tmp_path, monkeypatch, capsys
):
    active = tmp_path / ".venv"
    monkeypatch.setattr(env_helper.sys, "prefix", str(active))
    monkeypatch.delenv("CONDA_PREFIX", raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [str(SCRIPT), "--workspace", str(tmp_path)],
    )
    monkeypatch.setattr(
        env_helper,
        "run",
        lambda command, timeout=60: (1, "not found"),
    )
    fallback = tmp_path / "experiment" / ".venv"
    selected = env_helper.EnvScore(
        name=str(fallback),
        manager="venv",
        python=str(fallback / "bin" / "python"),
        python_cmd=str(fallback / "bin" / "python"),
        install_cmd=f"{fallback / 'bin' / 'python'} -m pip install",
        has_torch=True,
        has_transformers=True,
        has_datasets=True,
        has_sentencepiece=True,
        has_sklearn=True,
        has_matplotlib=True,
    )
    created = []
    monkeypatch.setattr(
        env_helper,
        "create_venv_env",
        lambda prefix: created.append(prefix) or selected,
    )

    env_helper.main()

    assert created == [str(fallback)]
    assert "ENV_RESULT_JSON:" in capsys.readouterr().out


def test_uv_path_cannot_escape_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(SCRIPT),
            "--manager", "uv",
            "--workspace", str(tmp_path),
            "--uv-path", "../outside",
        ],
    )
    monkeypatch.setattr(env_helper, "list_uv_envs", lambda workspace: [])
    monkeypatch.setattr(
        env_helper,
        "run",
        lambda command, timeout=60: (0, "uv")
        if command == ["uv", "--version"]
        else (1, "not found"),
    )

    try:
        env_helper.main()
    except SystemExit as exc:
        assert exc.code == 1
    else:
        raise AssertionError("workspace-escaping uv path was accepted")


def test_existing_custom_uv_path_is_reused(tmp_path, monkeypatch, capsys):
    custom = tmp_path / "envs" / "custom"
    python = _fake_python(custom)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(SCRIPT),
            "--manager", "uv",
            "--workspace", str(tmp_path),
            "--uv-path", "envs/custom",
        ],
    )
    monkeypatch.setattr(env_helper, "list_uv_envs", lambda workspace: [])
    monkeypatch.setattr(
        env_helper,
        "run",
        lambda command, timeout=60: (0, "uv")
        if command == ["uv", "--version"]
        else (1, "not found"),
    )
    selected = env_helper.EnvScore(
        name=str(custom),
        manager="uv",
        python=str(python.absolute()),
        python_cmd=str(python.absolute()),
        install_cmd=f"uv pip install --python {python.absolute()}",
        has_torch=True,
        has_transformers=True,
        has_datasets=True,
        has_sentencepiece=True,
        has_sklearn=True,
        has_matplotlib=True,
        cuda_available=True,
    )
    monkeypatch.setattr(
        env_helper,
        "check_python_env",
        lambda name, python_path, manager: selected,
    )
    monkeypatch.setattr(env_helper, "install_missing", lambda info: info)

    env_helper.main()

    payload = json.loads(
        capsys.readouterr().out.strip().splitlines()[-1].removeprefix(
            "ENV_RESULT_JSON:"
        )
    )
    assert payload["environment"] == str(custom)
    assert payload["python"] == str(python.absolute())


def test_result_payload_preserves_conda_execution_contract():
    info = env_helper.EnvScore(
        name="research",
        manager="conda",
        manager_executable="conda",
        prefix="/opt/conda/envs/research",
        python="/opt/conda/envs/research/bin/python",
        python_cmd=(
            "conda run -p /opt/conda/envs/research "
            "--no-capture-output python"
        ),
        install_cmd=(
            "conda run -p /opt/conda/envs/research "
            "--no-capture-output python -m pip install"
        ),
    )

    assert env_helper.result_payload(info) == {
        "manager": "conda",
        "environment": "/opt/conda/envs/research",
        "python": "/opt/conda/envs/research/bin/python",
        "python_cmd": (
            "conda run -p /opt/conda/envs/research "
            "--no-capture-output /opt/conda/envs/research/bin/python"
        ),
        "install_cmd": (
            "conda run -p /opt/conda/envs/research "
            "--no-capture-output /opt/conda/envs/research/bin/python "
            "-m pip install"
        ),
        "python_argv": [
            "conda", "run", "-p", "/opt/conda/envs/research",
            "--no-capture-output", "/opt/conda/envs/research/bin/python",
        ],
        "install_argv": [
            "conda", "run", "-p", "/opt/conda/envs/research",
            "--no-capture-output", "/opt/conda/envs/research/bin/python",
            "-m", "pip", "install",
        ],
        "cuda_available": False,
        "gpu_count": 0,
    }


def test_core_ready_requires_analysis_stack():
    info = env_helper.EnvScore(
        name="incomplete",
        has_torch=True,
        has_transformers=True,
        has_datasets=True,
        has_sentencepiece=True,
    )

    assert env_helper._core_ready(info) is False
    info.has_sklearn = True
    info.has_matplotlib = True
    assert env_helper._core_ready(info) is True