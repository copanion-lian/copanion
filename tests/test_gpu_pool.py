"""Tests for the work-stealing GPU pool scheduler (copanion.experiment.gpu_pool).

These run real child processes (no GPU required) to verify: correctness,
CUDA_VISIBLE_DEVICES binding, dynamic work-stealing overlap, per-job timeout,
progress.json accounting, and that the reference implementation is clean under
the experiment-code validator's idle-GPU checks.
"""

import json
import os
import sys
import time

import pytest

from copanion.experiment.gpu_pool import (
    discover_gpu_ids,
    gpu_pool_map,
)


def _py(code: str):
    """Build an argv that runs a short inline Python snippet."""
    return [sys.executable, "-c", code]


class TestGpuDiscovery:
    def test_respects_cuda_visible_devices(self, monkeypatch):
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2,5,7")
        assert discover_gpu_ids() == ["2", "5", "7"]

    def test_empty_cuda_visible_devices_falls_back(self, monkeypatch):
        # Empty string means "no GPUs"; discovery should not return [""].
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
        ids = discover_gpu_ids()
        assert ids
        assert "" not in ids


class TestGpuPoolMap:
    def test_all_jobs_complete_successfully(self, tmp_path):
        jobs = [_py("import sys; sys.exit(0)") for _ in range(6)]
        results = gpu_pool_map(jobs, gpu_ids=[0, 1, 2], poll_interval=0.02)
        assert len(results) == 6
        assert all(r.ok for r in results)
        assert all(r.returncode == 0 for r in results)

    def test_binds_cuda_visible_devices_per_child(self, tmp_path):
        # Each child writes its CUDA_VISIBLE_DEVICES to a file named after it.
        out = tmp_path / "seen"
        out.mkdir()
        code = (
            "import os;"
            "open(os.path.join(os.environ['OUT'], os.environ['NAME']), 'w')"
            ".write(os.environ.get('CUDA_VISIBLE_DEVICES', 'UNSET'))"
        )
        jobs = [
            {"name": f"j{i}", "argv": _py(code), "extra_env": {"OUT": str(out), "NAME": f"j{i}"}}
            for i in range(4)
        ]
        gpu_pool_map(jobs, gpu_ids=[3, 4], poll_interval=0.02)
        seen = {p.name: p.read_text() for p in out.iterdir()}
        assert len(seen) == 4
        # Every child saw exactly one of the two GPU ids we scheduled on.
        assert set(seen.values()) <= {"3", "4"}

    def test_dynamic_work_stealing_overlaps(self, tmp_path):
        # 6 jobs of 0.3s on 3 GPUs. Work-stealing => ~2 waves (~0.6-0.9s).
        # A sequential/one-GPU implementation would take ~1.8s.
        jobs = [_py("import time; time.sleep(0.3)") for _ in range(6)]
        start = time.monotonic()
        results = gpu_pool_map(jobs, gpu_ids=[0, 1, 2], poll_interval=0.02)
        elapsed = time.monotonic() - start
        assert len(results) == 6
        assert all(r.ok for r in results)
        assert elapsed < 1.4, f"expected concurrent execution, took {elapsed:.2f}s"

    def test_per_job_timeout_is_enforced(self, tmp_path):
        jobs = [
            {"name": "slow", "argv": _py("import time; time.sleep(30)")},
            {"name": "fast", "argv": _py("import sys; sys.exit(0)")},
        ]
        results = gpu_pool_map(
            jobs, gpu_ids=[0, 1], per_job_timeout=0.5, poll_interval=0.05
        )
        by_name = {r.name: r for r in results}
        assert by_name["slow"].timed_out is True
        assert by_name["slow"].ok is False
        assert by_name["fast"].ok is True

    def test_progress_json_is_written_and_final(self, tmp_path):
        progress = tmp_path / "progress.json"
        jobs = [_py("import sys; sys.exit(0)") for _ in range(4)]
        gpu_pool_map(
            jobs, gpu_ids=[0, 1], progress_path=str(progress), poll_interval=0.02
        )
        payload = json.loads(progress.read_text())
        assert payload["total"] == 4
        assert payload["done"] == 4
        assert payload["active"] == 0

    def test_results_jsonl_appended(self, tmp_path):
        results_file = tmp_path / "results.jsonl"
        jobs = [_py("import sys; sys.exit(0)") for _ in range(3)]
        gpu_pool_map(
            jobs, gpu_ids=[0], results_path=str(results_file), poll_interval=0.02
        )
        rows = [json.loads(line) for line in results_file.read_text().splitlines() if line]
        assert len(rows) == 3
        assert all(row["returncode"] == 0 for row in rows)

    def test_nonzero_exit_marked_failed(self, tmp_path):
        jobs = [
            {"name": "boom", "argv": _py("import sys; sys.exit(3)")},
            {"name": "good", "argv": _py("import sys; sys.exit(0)")},
        ]
        results = gpu_pool_map(jobs, gpu_ids=[0, 1], poll_interval=0.02)
        by_name = {r.name: r for r in results}
        assert by_name["boom"].ok is False
        assert by_name["boom"].returncode == 3
        assert by_name["good"].ok is True

    def test_empty_jobs_returns_empty(self, tmp_path):
        assert gpu_pool_map([], gpu_ids=[0]) == []

    def test_bad_job_type_raises(self):
        with pytest.raises((TypeError, ValueError)):
            gpu_pool_map([123], gpu_ids=[0])  # type: ignore[list-item]


def _fake_nvidia_smi(util_by_index, mem_used=1024, mem_total=46068):
    """A stand-in for ``subprocess.run(["nvidia-smi", ...])`` that answers the
    ``--version`` probe and the utilisation query with canned CSV rows."""

    class _R:
        returncode = 0
        stdout = ""

    def _run(argv, *args, **kwargs):
        r = _R()
        tokens = [str(t) for t in argv]
        if "--version" in tokens:
            r.stdout = "NVIDIA-SMI 550.00\n"
            return r
        if any("--query-gpu" in t for t in tokens):
            r.stdout = "\n".join(
                f"{idx}, {util}, {mem_used}, {mem_total}"
                for idx, util in util_by_index.items()
            ) + "\n"
            return r
        r.stdout = ""
        return r

    return _run


class TestGpuUtilisationSampling:
    def test_sampler_aggregates_only_scheduled_gpus(self, monkeypatch):
        from copanion.experiment import gpu_pool as gp

        # nvidia-smi reports 4 devices, but the pool only scheduled on 0 and 1.
        monkeypatch.setattr(
            gp.subprocess, "run",
            _fake_nvidia_smi({"0": 80, "1": 20, "2": 99, "3": 5}),
        )
        s = gp._GpuSampler(["0", "1"], enabled=True, min_interval=0.0)
        s.maybe_sample(100.0)
        s.maybe_sample(101.0)
        summ = s.summary()
        assert summ is not None
        assert summ["gpu_count"] == 2
        assert set(summ["per_gpu"]) == {"0", "1"}
        assert summ["per_gpu"]["0"]["util_mean_pct"] == 80.0
        assert summ["per_gpu"]["0"]["mem_total_mib"] == 46068.0
        assert summ["util_mean_pct"] == 50.0  # (80 + 20) / 2
        assert summ["util_peak_pct"] == 80.0
        assert summ["low_utilization"] is False  # 50% >= 30%

    def test_sampler_flags_low_utilization(self, monkeypatch):
        from copanion.experiment import gpu_pool as gp

        monkeypatch.setattr(
            gp.subprocess, "run", _fake_nvidia_smi({"0": 10, "1": 20})
        )
        s = gp._GpuSampler(["0", "1"], enabled=True, min_interval=0.0)
        s.maybe_sample(100.0)
        summ = s.summary()
        assert summ["util_mean_pct"] == 15.0
        assert summ["low_utilization"] is True

    def test_sampler_respects_min_interval(self, monkeypatch):
        from copanion.experiment import gpu_pool as gp

        calls = []

        def _run(argv, *args, **kwargs):
            calls.append([str(t) for t in argv])

            class _R:
                returncode = 0
                stdout = "0, 50, 1, 2\n"

            return _R()

        monkeypatch.setattr(gp.subprocess, "run", _run)
        s = gp._GpuSampler(["0"], enabled=True, min_interval=5.0)
        s.maybe_sample(100.0)  # first sample fires
        s.maybe_sample(101.0)  # throttled (<5s)
        s.maybe_sample(106.0)  # fires again
        queries = [c for c in calls if any("--query-gpu" in t for t in c)]
        assert len(queries) == 2

    def test_sampler_disabled_never_calls_nvidia_smi(self, monkeypatch):
        from copanion.experiment import gpu_pool as gp

        def _boom(*args, **kwargs):
            raise AssertionError("nvidia-smi must not run when sampling is off")

        monkeypatch.setattr(gp.subprocess, "run", _boom)
        s = gp._GpuSampler(["0"], enabled=False)
        s.maybe_sample(100.0)
        assert s.summary() is None

    def test_pool_publishes_gpu_block_to_progress(self, tmp_path, monkeypatch):
        from copanion.experiment import gpu_pool as gp

        monkeypatch.setattr(
            gp.subprocess, "run", _fake_nvidia_smi({"0": 70, "1": 90})
        )
        progress = tmp_path / "progress.json"
        jobs = [_py("import sys; sys.exit(0)") for _ in range(2)]
        gpu_pool_map(
            jobs, gpu_ids=[0, 1], progress_path=str(progress),
            poll_interval=0.02, sample_gpu=True, gpu_sample_interval=0.0,
        )
        payload = json.loads(progress.read_text())
        assert "gpu" in payload
        assert payload["gpu"]["sampled"] is True
        assert set(payload["gpu"]["per_gpu"]) <= {"0", "1"}

    def test_pool_opt_out_omits_gpu_block(self, tmp_path, monkeypatch):
        from copanion.experiment import gpu_pool as gp

        def _boom(*args, **kwargs):
            raise AssertionError("nvidia-smi must not run when opted out")

        monkeypatch.setattr(gp.subprocess, "run", _boom)
        progress = tmp_path / "progress.json"
        jobs = [_py("import sys; sys.exit(0)")]
        gpu_pool_map(
            jobs, gpu_ids=[0], progress_path=str(progress),
            poll_interval=0.02, sample_gpu=False,
        )
        payload = json.loads(progress.read_text())
        assert "gpu" not in payload

    def test_pool_without_progress_skips_sampling(self, monkeypatch):
        from copanion.experiment import gpu_pool as gp

        def _boom(*args, **kwargs):
            raise AssertionError("no progress sink → no sampling")

        monkeypatch.setattr(gp.subprocess, "run", _boom)
        jobs = [_py("import sys; sys.exit(0)")]
        results = gpu_pool_map(
            jobs, gpu_ids=[0], poll_interval=0.02, sample_gpu=True
        )
        assert len(results) == 1 and results[0].ok


@pytest.mark.asyncio
async def test_reference_impl_passes_idle_gpu_validator(tmp_path):
    """The shipped scheduler must itself be clean under the validator's
    idle-GPU checks — otherwise agents copying it would be blocked."""
    from copanion.tools.research.validate_code import ValidateExperimentCodeTool

    src = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "src",
        "copanion",
        "experiment",
        "gpu_pool.py",
    )
    code = open(src, "r", encoding="utf-8").read()
    tool = ValidateExperimentCodeTool()
    result = await tool.execute(code=code)
    assert "BLOCKING subprocess" not in result
    assert "fixed waves" not in result
